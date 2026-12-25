"""eval/drive.py with a scripted API client and the real server in memory: no network, no key, no real question.

Every question and answer here is synthetic. The scripted client returns the tool_use and text blocks a test lays
out, as the SDK's own Message objects, and records each request it was sent.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import runpy
import sys
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import anthropic
import anyio
import httpx2
import pytest
from anthropic.types import Message
from mcp import ClientSession, types
from mcp.client._memory import InMemoryTransport
from mcp.shared.exceptions import MCPError

from eval import drive
from eval.drive import DriveError, Limits, Outcome, Question, Setup
from eval.label_check import run_git
from eval.scorer import (
    DRIVE_HEADER_KEY,
    ExpectedRecord,
    ScorerError,
    answers_by_question,
    score_question,
    transcript_by_question,
)
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.server import build_server

ROOT = Path(__file__).resolve().parents[1]
# drive_prompt.md's sha256 for each PROMPT_VERSION. A change to the prompt bumps the version and adds a line here.
PROMPT_SHA256 = {"1": "dfdcb758ba1c70d4efe63defd671d71276e2e4d5704b1425bd2d945e17528cba"}
MODEL = "model-under-test"
ENV = {"EVAL_MODEL": MODEL}

# ---------------------------------------------------------------------------------------------------------
# Scripted API client, fake MCP session, the real server in memory


def block_text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def block_tool(name: str, args: dict[str, Any] | None = None, tid: str = "t1") -> dict[str, Any]:
    return {"type": "tool_use", "id": tid, "name": name, "input": args or {}}


def message(*blocks: dict[str, Any], stop: str = "end_turn", usage: dict[str, int] | None = None) -> Message:
    return Message.model_validate(
        {
            "id": "msg",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": list(blocks),
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": usage or {"input_tokens": 10, "output_tokens": 5},
        }
    )


Step = Message | Exception | Callable[[dict[str, Any]], Message]


class ScriptedAPI:
    """Stands in for `AsyncAnthropic().messages.create`: returns (or raises) each step in turn; the last repeats."""

    def __init__(self, *steps: Step, hang: bool = False) -> None:
        self.steps = list(steps)
        self.requests: list[dict[str, Any]] = []
        self.hang = hang

    async def __call__(self, **request: Any) -> Message:
        self.requests.append({**request, "messages": copy.copy(request["messages"])})
        if self.hang:
            await anyio.sleep_forever()
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        return step(request) if callable(step) else step


def mcp_tool(name: str, description: str | None = "does a thing") -> types.Tool:
    return types.Tool(
        name=name,
        description=description,
        input_schema={"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
    )


class FakeSession:
    """An MCP session with fixed tools, paged `per_page` at a time; each call answers "rows for <name>"."""

    def __init__(
        self, names: Sequence[str] = ("get_series", "query_sql"), *, per_page: int = 100, hang: bool = False
    ) -> None:
        self.tools = [mcp_tool(n) for n in names]
        self.per_page = per_page
        self.hang = hang
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.error: Exception | None = None
        self.is_error = False
        self.stamp = ""  # set to " retrieved_at 2026-01-01T00:00:00" for a result from loaded data
        self.pages: list[str | None] = []

    async def list_tools(self, *, params: Any = None) -> types.ListToolsResult:
        cursor = params.cursor if params is not None else None
        assert cursor not in self.pages, "the same page was asked for twice"
        self.pages.append(cursor)
        start = int(cursor) if cursor is not None else 0
        end = start + self.per_page
        nxt = str(end) if end < len(self.tools) else None
        return types.ListToolsResult(tools=self.tools[start:end], next_cursor=nxt)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> types.CallToolResult:
        self.calls.append((name, arguments))
        if self.hang:
            await anyio.sleep_forever()
        if self.error is not None:
            raise self.error
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"rows for {name}{self.stamp}")],
            is_error=self.is_error,
        )


@asynccontextmanager
async def memory_session(
    registry: Registry, lake: Path
) -> AsyncIterator[tuple[ClientSession, str, str | None]]:
    server = build_server(registry, Engine(registry=registry, lake=lake))
    async with InMemoryTransport(server) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        yield session, init.server_info.name, init.instructions


def setup(
    tools: Sequence[str] = ("get_series", "query_sql"), protocol: drive.Protocol_ = "A", **limits: Any
) -> Setup:
    api_tools = drive.to_api_tools([mcp_tool(n) for n in tools], protocol)
    return Setup(MODEL, "system", api_tools, protocol, Limits(**limits))


def ask(
    api: ScriptedAPI,
    session: FakeSession | None = None,
    s: Setup | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> tuple[Outcome, list[dict[str, Any]]]:
    recorded: list[dict[str, Any]] = []
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    async def go() -> Outcome:
        return await drive.ask(
            Question("syn-1", "synthetic question"),
            s or setup(),
            session or FakeSession(),
            api,
            recorded.append,
            sleep=sleep or no_sleep,
        )

    return anyio.run(go), recorded


def api_error(cls: type[anthropic.APIStatusError], status: int, retry_after: str | None = None) -> Exception:
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return cls("synthetic", response=httpx2.Response(status, request=req, headers=headers), body=None)


def git_checkout(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-q"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
    ):
        git(path, *args)
    return path


def git(path: Path, *args: str) -> str:
    return run_git(path, *args).strip()


@dataclass
class RecordingConnect:
    """A `connect` for drive.run/main that serves the real server in memory, and keeps what it was given."""

    registry: Registry
    lake: Path
    env: dict[str, str] = field(default_factory=dict)
    server_dir: Path | None = None
    errlog: str | None = None

    @asynccontextmanager
    async def __call__(
        self, server_dir: Path, env: Mapping[str, str], errlog: TextIO
    ) -> AsyncIterator[tuple[ClientSession, str, str | None]]:
        self.env = dict(env)
        self.server_dir = server_dir
        self.errlog = errlog.name
        async with memory_session(self.registry, self.lake) as got:
            yield got


@pytest.fixture
def connect(registry: Registry, lake: Path) -> RecordingConnect:
    return RecordingConnect(registry, lake)


@pytest.fixture
def run_env(tmp_path: Path, lake: Path) -> Iterator[dict[str, str]]:
    yield {
        **ENV,
        "HDR_LAKE": str(lake),
        "ANTHROPIC_API_KEY": "sk-test-not-a-key",
        "HTTPS_PROXY": "http://p:1",
    }


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# ---------------------------------------------------------------------------------------------------------
# Tool conversion


@pytest.mark.parametrize(
    ("protocol", "expected"),
    [("A", ["get_series", "query_sql", "age_adjust"]), ("B", ["get_series", "age_adjust"])],
)
def test_to_api_tools_keeps_each_tool_in_order_and_b_drops_query_sql(
    protocol: drive.Protocol_, expected: list[str]
) -> None:
    # Arrange
    tools = [mcp_tool("get_series"), mcp_tool("query_sql"), mcp_tool("age_adjust", description=None)]
    # Act
    got = drive.to_api_tools(tools, protocol)
    # Assert
    assert [t["name"] for t in got] == expected
    assert got[0] == {
        "name": "get_series",
        "description": "does a thing",
        "input_schema": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
    }
    assert got[-1]["description"] == ""


def test_to_api_tools_converts_every_tool_the_real_server_lists(registry: Registry, lake: Path) -> None:
    # Arrange
    async def go() -> tuple[list[Any], list[dict[str, Any]], list[dict[str, Any]]]:
        async with memory_session(registry, lake) as (session, _, _):
            listed = await drive.list_all_tools(session)
            return listed, drive.to_api_tools(listed, "A"), drive.to_api_tools(listed, "B")

    # Act
    listed, a, b = anyio.run(go)
    # Assert
    assert [t["name"] for t in a] == [t.name for t in listed]
    assert "query_sql" in {t["name"] for t in a}
    assert {t["name"] for t in b} == {t.name for t in listed} - {"query_sql"}
    assert all(t["input_schema"]["type"] == "object" and t["description"] for t in a)


def test_list_all_tools_follows_every_page() -> None:
    # Arrange
    session = FakeSession(["a", "b", "c", "d", "e"], per_page=2)
    # Act
    got = anyio.run(drive.list_all_tools, session)
    # Assert
    assert [t.name for t in got] == ["a", "b", "c", "d", "e"]


def test_result_text_joins_text_and_names_other_blocks() -> None:
    # Arrange
    result = types.CallToolResult(
        content=[
            types.TextContent(type="text", text="a,b"),
            types.ImageContent(type="image", data="AA==", mime_type="image/png"),
            types.TextContent(type="text", text="1,2"),
        ]
    )
    # Act / Assert
    assert drive.result_text(result) == "a,b\n[image content]\n1,2"


# ---------------------------------------------------------------------------------------------------------
# The loop


def test_ask_runs_tool_calls_and_records_the_final_answer() -> None:
    # Arrange
    api = ScriptedAPI(
        message(block_text("Let me look."), block_tool("get_series", {"x": "1"}), stop="tool_use"),
        message(block_text("Toyland had 3 cases."), usage={"input_tokens": 7, "output_tokens": 2}),
    )
    session = FakeSession()
    # Act
    out, recorded = ask(api, session)
    # Assert
    assert (out.answer, out.status, out.turns, out.tool_calls, out.stop_reason) == (
        "Toyland had 3 cases.",
        "answered",
        2,
        1,
        "end_turn",
    )
    assert out.usage == {"input_tokens": 17, "output_tokens": 7}
    assert session.calls == [("get_series", {"x": "1"})]
    assert [(r["id"], r["tool"], r["args"], r["result"], r["turn"], r["is_error"]) for r in recorded] == [
        ("syn-1", "get_series", {"x": "1"}, "rows for get_series", 1, False)
    ]
    first, second = api.requests
    assert first["model"] == MODEL and first["system"] == "system" and first["max_tokens"] == drive.MAX_TOKENS
    assert first["cache_control"] == {"type": "ephemeral"}
    assert "temperature" not in first
    assert first["messages"] == [{"role": "user", "content": "synthetic question"}]
    assert second["messages"][2] == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "rows for get_series", "is_error": False}
        ],
    }


def test_ask_sends_the_assistant_content_back_unchanged_with_its_thinking_block() -> None:
    # Arrange
    first = message(
        {"type": "thinking", "thinking": "", "signature": "sig"},
        block_tool("get_series", {"x": "1"}),
        stop="tool_use",
    )
    api = ScriptedAPI(first, message(block_text("done")))
    # Act
    ask(api)
    # Assert
    assert api.requests[1]["messages"][1] == {"role": "assistant", "content": first.content}


def test_ask_sends_tool_errors_back_marked_as_errors() -> None:
    # Arrange
    session = FakeSession()
    session.error = MCPError(-32602, "bad argument")
    api = ScriptedAPI(
        message(block_tool("get_series", {"x": "1"}), stop="tool_use"), message(block_text("ok"))
    )
    # Act
    out, recorded = ask(api, session)
    # Assert
    assert recorded[0]["is_error"] is True and recorded[0]["result"].startswith("The tool call failed:")
    assert api.requests[1]["messages"][2]["content"][0]["is_error"] is True
    assert out.status == "answered"


@pytest.mark.parametrize(
    ("stop", "status"),
    [
        ("end_turn", "answered"),
        ("stop_sequence", "answered"),
        ("refusal", "refusal"),
        ("max_tokens", "max_tokens"),
        ("model_context_window_exceeded", "stopped"),
    ],
)
def test_ask_ends_on_each_final_stop_reason(stop: str, status: str) -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("partial"), stop=stop))
    # Act
    out, _ = ask(api)
    # Assert
    assert (out.status, out.stop_reason, out.answer, out.turns) == (status, stop, "partial", 1)


def test_ask_continues_after_pause_turn() -> None:
    # Arrange
    api = ScriptedAPI(
        message(block_text("thinking out loud"), stop="pause_turn"), message(block_text("final"))
    )
    # Act
    out, _ = ask(api)
    # Assert
    assert (out.answer, out.turns, out.status) == ("final", 2, "answered")


# Protocol B


def test_protocol_b_hides_query_sql_and_refuses_it_without_reaching_the_server() -> None:
    # Arrange
    session = FakeSession()
    s = setup(protocol="B")
    api = ScriptedAPI(
        message(block_tool("query_sql", {"sql": "SELECT 1"}), stop="tool_use"), message(block_text("no sql"))
    )
    # Act
    out, recorded = ask(api, session, s)
    # Assert
    assert [t["name"] for t in api.requests[0]["tools"]] == ["get_series"]
    assert session.calls == [] and recorded == []
    assert out.refused_calls == [{"tool": "query_sql", "args": {"sql": "SELECT 1"}, "turn": 1}]
    assert out.tool_calls == 0
    result = api.requests[1]["messages"][2]["content"][0]
    assert result["is_error"] is True and "query_sql is not available" in result["content"]


def test_protocol_a_runs_query_sql() -> None:
    # Arrange
    session = FakeSession()
    api = ScriptedAPI(
        message(block_tool("query_sql", {"sql": "SELECT 1"}), stop="tool_use"), message(block_text("x"))
    )
    # Act
    out, recorded = ask(api, session)
    # Assert
    assert session.calls == [("query_sql", {"sql": "SELECT 1"})] and out.refused_calls == []
    assert [r["tool"] for r in recorded] == ["query_sql"]


def test_a_tool_the_server_did_not_list_is_refused() -> None:
    # Arrange
    session = FakeSession()
    api = ScriptedAPI(message(block_tool("made_up", {"x": "1"}), stop="tool_use"), message(block_text("x")))
    # Act
    out, recorded = ask(api, session)
    # Assert
    assert session.calls == [] and recorded == []
    assert out.refused_calls == [{"tool": "made_up", "args": {"x": "1"}, "turn": 1}]
    assert "no tool named 'made_up'" in api.requests[1]["messages"][2]["content"][0]["content"]


@pytest.mark.parametrize(
    ("name", "protocol", "calls_made", "says"),
    [
        ("query_sql", "B", 0, "not available"),
        ("query_sql", "A", 0, ""),
        ("nope", "A", 0, "no tool named"),
        ("get_series", "A", 3, "limit of 3 tool calls"),
        ("get_series", "A", 2, ""),
        ("get_series", "B", 4, "limit of 3 tool calls"),
    ],
)
def test_refusal_reasons(name: str, protocol: drive.Protocol_, calls_made: int, says: str) -> None:
    # Act
    got = drive.refusal(name, protocol, frozenset({"get_series", "query_sql"}), calls_made, Limits(calls=3))
    # Assert
    assert (says in got) if says else got == ""


# Caps and timeouts


@pytest.mark.parametrize("turns", [1, 3, 12])
def test_turn_cap_stops_a_model_that_never_answers(turns: int) -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("again"), block_tool("get_series", {"x": "1"}), stop="tool_use"))
    # Act
    out, recorded = ask(api, s=setup(turns=turns))
    # Assert
    assert (out.status, out.turns, len(api.requests), len(recorded)) == ("turn_cap", turns, turns, turns)
    assert out.answer == ""  # interim text from a tool-use turn is never kept as the answer


def test_a_deadline_after_a_tool_use_turn_keeps_no_interim_answer() -> None:
    # Arrange: the first turn asks for a tool with some interim text, then the next request hangs to the deadline
    calls = 0

    class HangSecond(ScriptedAPI):
        async def __call__(self, **request: Any) -> Message:
            nonlocal calls
            calls += 1
            if calls == 2:
                await anyio.sleep_forever()
            return await super().__call__(**request)

    api = HangSecond(
        message(block_text("Let me look up 42."), block_tool("get_series", {"x": "1"}), stop="tool_use")
    )
    # Act
    out, _ = ask(api, s=setup(question_timeout_s=0.2, api_timeout_s=0.2))
    # Assert
    assert (out.status, out.turns, out.answer) == ("deadline", 1, "")


def test_call_cap_runs_the_first_calls_and_refuses_the_rest() -> None:
    # Arrange
    session = FakeSession()
    blocks = [block_tool("get_series", {"x": str(i)}, tid=f"t{i}") for i in range(4)]
    api = ScriptedAPI(message(*blocks, stop="tool_use"), message(block_text("done")))
    # Act
    out, recorded = ask(api, session, setup(calls=3))
    # Assert
    assert [a for _, a in session.calls] == [{"x": "0"}, {"x": "1"}, {"x": "2"}]
    assert out.tool_calls == 3 and len(recorded) == 3
    assert out.refused_calls == [{"tool": "get_series", "args": {"x": "3"}, "turn": 1}]
    results = api.requests[1]["messages"][2]["content"]
    assert [r["tool_use_id"] for r in results] == ["t0", "t1", "t2", "t3"]
    assert [r["is_error"] for r in results] == [False, False, False, True]


def test_default_limits_are_12_turns_and_25_calls() -> None:
    # Act
    d = Limits()
    # Assert
    assert (d.turns, d.calls) == (12, 25)
    assert d.tool_timeout_s > 0 and d.api_timeout_s > 0 and d.question_timeout_s >= d.api_timeout_s


def test_a_tool_that_hangs_times_out_and_the_question_goes_on() -> None:
    # Arrange
    session = FakeSession(hang=True)
    api = ScriptedAPI(
        message(block_tool("get_series", {"x": "1"}), stop="tool_use"), message(block_text("ok"))
    )
    # Act
    out, recorded = ask(api, session, setup(tool_timeout_s=0.05))
    # Assert
    assert recorded[0]["is_error"] is True
    assert recorded[0]["result"] == "The tool did not answer within 0.05 seconds."
    assert out.status == "answered" and out.answer == "ok"


def test_the_question_deadline_stops_an_api_call_that_hangs() -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("never")), hang=True)
    # Act
    out, _ = ask(api, s=setup(question_timeout_s=0.1))
    # Assert
    assert (out.status, out.turns, out.answer) == ("deadline", 0, "")


def test_an_api_call_that_times_out_before_the_deadline_is_tried_again() -> None:
    # Arrange
    calls = 0

    class SlowOnce(ScriptedAPI):
        async def __call__(self, **request: Any) -> Message:
            nonlocal calls
            calls += 1
            if calls == 1:
                await anyio.sleep_forever()
            return await super().__call__(**request)

    api = SlowOnce(message(block_text("ok")))
    # Act
    out, _ = ask(api, s=setup(api_timeout_s=0.05, question_timeout_s=30))
    # Assert
    assert (calls, out.status, out.answer) == (2, "answered", "ok")


def test_a_tool_call_with_no_time_left_ends_the_question() -> None:
    # Arrange
    clock = iter([0.0, 0.0, 10.0])  # the deadline, the request, then the tool call starts after it

    async def go() -> Outcome:
        return await drive.ask(
            Question("syn-1", "q"),
            setup(question_timeout_s=5),
            FakeSession(),
            ScriptedAPI(message(block_tool("get_series", {"x": "1"}), stop="tool_use")),
            lambda _: None,
            clock=lambda: next(clock),
        )

    # Act
    out = anyio.run(go)
    # Assert
    assert out.status == "deadline" and out.turns == 1


# Retries


def test_overload_and_rate_limits_are_retried_with_backoff() -> None:
    # Arrange
    api = ScriptedAPI(
        api_error(anthropic.RateLimitError, 429),
        api_error(anthropic.OverloadedError, 529, retry_after="7"),
        anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com")),
        message(block_text("ok")),
    )
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    # Act
    out, _ = ask(api, sleep=sleep)
    # Assert
    assert out.answer == "ok" and len(api.requests) == 4
    assert waits == [2.0, 7.0, 8.0]


def test_retries_stop_after_a_bounded_number_of_tries() -> None:
    # Arrange
    api = ScriptedAPI(api_error(anthropic.OverloadedError, 529))
    # Act / Assert
    with pytest.raises(DriveError, match=f"after {drive.API_ATTEMPTS} tries"):
        ask(api)
    assert len(api.requests) == drive.API_ATTEMPTS == 6


@pytest.mark.parametrize(
    "error",
    [
        api_error(anthropic.BadRequestError, 400),
        api_error(anthropic.AuthenticationError, 401),
        api_error(anthropic.NotFoundError, 404),
    ],
)
def test_errors_that_would_repeat_are_not_retried(error: Exception) -> None:
    # Arrange
    api = ScriptedAPI(error, message(block_text("never")))
    # Act / Assert
    with pytest.raises(type(error)):
        ask(api)
    assert len(api.requests) == 1


def test_a_wait_past_the_deadline_ends_the_question() -> None:
    # Arrange
    api = ScriptedAPI(api_error(anthropic.RateLimitError, 429, retry_after="50"), message(block_text("late")))
    # Act
    out, _ = ask(api, s=setup(question_timeout_s=10))
    # Assert
    assert out.status == "deadline" and len(api.requests) == 1


@pytest.mark.parametrize(
    ("attempt", "retry_after", "wait"),
    [
        (0, None, 2.0),
        (1, None, 4.0),
        (4, None, 32.0),
        (5, None, 60.0),
        (9, None, 60.0),
        (0, 0.0, 0.0),
        (3, 5.0, 5.0),
        (0, 600.0, 60.0),
        (1, -1.0, 4.0),
    ],
)
def test_backoff(attempt: int, retry_after: float | None, wait: float) -> None:
    assert drive.backoff(attempt, retry_after) == wait


@pytest.mark.parametrize(
    ("status", "retry"),
    [
        (408, True),
        (409, True),
        (429, True),
        (500, True),
        (529, True),
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (413, False),
    ],
)
def test_is_retryable_by_status(status: int, retry: bool) -> None:
    assert drive.is_retryable(api_error(anthropic.APIStatusError, status)) is retry


def test_is_retryable_other_errors() -> None:
    req = httpx2.Request("POST", "https://api.anthropic.com")
    assert drive.is_retryable(anthropic.APITimeoutError(request=req)) is True
    assert drive.is_retryable(ValueError("x")) is False


@pytest.mark.parametrize(("header", "got"), [("3", 3.0), ("1.5", 1.5), ("soon", None), (None, None)])
def test_retry_after_header(header: str | None, got: float | None) -> None:
    assert drive._retry_after(api_error(anthropic.RateLimitError, 429, retry_after=header)) == got
    assert drive._retry_after(ValueError("no response")) is None


# ---------------------------------------------------------------------------------------------------------
# Inputs


def test_read_questions_keeps_id_and_question_only(tmp_path: Path) -> None:
    # Arrange
    f = tmp_path / "q.jsonl"
    rows = [
        {"id": "syn-1", "question": "first", "expected_class": "ANSWER", "expected_datasets": ["x"]},
        {"id": "syn-2", "question": "second", "notes": "label"},
    ]
    f.write_text(json.dumps(rows[0]) + "\n\n" + json.dumps(rows[1]) + "\n\n")
    # Act
    got = drive.read_questions(f)
    # Assert
    assert got == [Question("syn-1", "first"), Question("syn-2", "second")]


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        (
            ['{"id": "a", "question": "secret words"}', "not json secret words"],
            "Line 2 of q.jsonl is not JSON.",
        ),
        (['{"question": "secret words"}'], "Line 1 of q.jsonl needs"),
        (['{"id": "", "question": "secret words"}'], "Line 1 of q.jsonl needs"),
        (['{"id": "a", "question": "  "}'], "Line 1 of q.jsonl needs"),
        (['{"id": 3, "question": "secret words"}'], "Line 1 of q.jsonl needs"),
        (['["secret words"]'], "Line 1 of q.jsonl needs"),
        (
            ['{"id": "a", "question": "secret words"}', "", '{"id": "a", "question": "secret words"}'],
            "Line 3 of q.jsonl repeats a question id. Give each question its own id.",
        ),
        ([""], "holds no questions"),
    ],
)
def test_read_questions_refuses_bad_files_without_quoting_them(
    tmp_path: Path, lines: list[str], says: str
) -> None:
    # Arrange
    f = tmp_path / "q.jsonl"
    f.write_text("\n".join(lines))
    # Act
    with pytest.raises(DriveError) as err:
        drive.read_questions(f)
    # Assert
    assert says in str(err.value) and "secret" not in str(err.value)


def test_read_questions_missing_file(tmp_path: Path) -> None:
    with pytest.raises(DriveError, match=r"Could not read the questions file q\.jsonl \(FileNotFoundError\)"):
        drive.read_questions(tmp_path / "q.jsonl")


@pytest.mark.parametrize("env", [{}, {"EVAL_MODEL": ""}, {"EVAL_MODEL": "   "}])
def test_require_model_has_no_default(env: dict[str, str]) -> None:
    with pytest.raises(DriveError, match="EVAL_MODEL is not set"):
        drive.require_model(env)


def test_require_model_strips() -> None:
    assert drive.require_model({"EVAL_MODEL": " m-1 "}) == "m-1"


def test_require_lake(tmp_path: Path) -> None:
    assert drive.require_lake({"HDR_LAKE": str(tmp_path)}) == tmp_path.resolve()
    with pytest.raises(DriveError, match="HDR_LAKE is not set"):
        drive.require_lake({"HDR_LAKE": " "})
    with pytest.raises(
        DriveError, match=r"not a directory\. Point it at a lake \(`make refresh` builds one\)\.$"
    ):
        drive.require_lake({"HDR_LAKE": str(tmp_path / "missing")})


def test_lake_snapshots_reads_each_latest_pointer(tmp_path: Path, lake: Path) -> None:
    # Arrange
    (tmp_path / "empty").mkdir()
    (lake / "datasets" / "no_pointer_yet").mkdir()
    # Act
    got = drive.lake_snapshots(lake)
    # Assert
    assert list(got) == ["toy_cases"]
    assert got["toy_cases"] == (lake / "datasets" / "toy_cases" / "LATEST").read_text().strip() != ""
    assert drive.lake_snapshots(tmp_path / "empty") == {}


def test_server_commit_and_dirty_flag(tmp_path: Path) -> None:
    # Arrange
    repo = git_checkout(tmp_path / "server")
    head = git(repo, "rev-parse", "HEAD")
    # Act / Assert
    assert drive.server_commit(repo) == (head, False)
    (repo / "new.txt").write_text("x")
    assert drive.server_commit(repo) == (head, True)
    (tmp_path / "plain").mkdir()
    with pytest.raises(DriveError, match="not a git checkout"):
        drive.server_commit(tmp_path / "plain")


def test_every_hdr_name_the_server_reads_is_passed_or_blocked() -> None:
    """#169: the server's environment is an allowlist. A new HDR_ name read in src/ fails here until it is listed as
    a setting to pass (SERVER_SETTINGS) or one never passed (SERVER_ENV_BLOCK)."""
    import re

    names = {
        m
        for f in (ROOT / "src").rglob("*.py")
        for m in re.findall(r"[\"'](HDR_[A-Z0-9_]+)[\"']", f.read_text(encoding="utf-8"))
    }
    assert names, "no HDR_ name found in src/: the pattern is wrong"
    assert names - drive.SERVER_SETTINGS - drive.SERVER_ENV_BLOCK == set()
    assert not drive.SERVER_SETTINGS & drive.SERVER_ENV_BLOCK
    assert not any(k in n for n in drive.SERVER_SETTINGS for k in ("TOKEN", "KEY", "SECRET", "PASSWORD"))


@pytest.mark.parametrize("name", ["ANTHROPIC_LOG", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"])
def test_an_ambient_sdk_setting_is_refused_before_the_run(
    tmp_path: Path,
    run_env: dict[str, str],
    connect: RecordingConnect,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    """#169: an SDK setting that would log requests, or send them elsewhere or as someone else, stops the run."""
    # Act
    code, _ = run_main(
        tmp_path, {**run_env, name: "x"}, connect, ScriptedAPI(), [{"id": "a", "question": "q"}]
    )
    # Assert
    assert code == 2 and f"{name} is set" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("outcomes", "says"),
    [
        ([], "it asked no question"),
        ([drive.Outcome("a", status="deadline"), drive.Outcome("b", status="turn_cap")], "none of its 2"),
        ([drive.Outcome("a", tool_calls=3, ok_calls=0)], "no tool call reached the server and succeeded"),
        ([drive.Outcome("a", tool_calls=1, ok_calls=1), drive.Outcome("b", status="deadline")], None),
    ],
)
def test_a_degraded_run_is_not_valid_to_score(outcomes: list[drive.Outcome], says: str | None) -> None:
    """#167: a run with no answered question, or with no tool call that succeeded, is not valid (exit 3)."""
    why = drive.invalid_run(outcomes)
    assert (why is None) if says is None else (why is not None and says in why)


def test_server_env_passes_lake_proxy_and_settings_but_no_key() -> None:
    # Arrange
    env = {
        "HDR_LAKE": "/l",
        "HDR_HUB": "off",
        "HTTPS_PROXY": "http://p",
        "no_proxy": "x",
        "SSL_CERT_FILE": "/ca",
        "ANTHROPIC_API_KEY": "secret",
        "EVAL_MODEL": "m",
        "HDR_PRIVATE_HF_TOKEN": "secret",
        "HDR_SIGNING_KEY": "secret",
        "HDR_SOME_NEW_TOKEN": "secret",  # not listed: an allowlist never passes it (#169)
        "OTHER": "x",
    }
    # Act / Assert
    assert drive.server_env(env) == {
        "HDR_LAKE": "/l",
        "HDR_HUB": "off",
        "HTTPS_PROXY": "http://p",
        "no_proxy": "x",
        "SSL_CERT_FILE": "/ca",
    }


def test_prompt_is_versioned_and_names_no_model() -> None:
    # Act
    text, sha = drive.read_prompt()
    # Assert
    assert sha == hashlib.sha256((ROOT / "eval" / "drive_prompt.md").read_bytes()).hexdigest()
    assert PROMPT_SHA256[drive.PROMPT_VERSION] == sha, (
        "drive_prompt.md changed: bump PROMPT_VERSION and pin it"
    )
    assert "clinician-researcher" in text and "Never state a number that no tool returned" in text
    for name in ("claude", "opus", "sonnet", "haiku", "fable"):
        assert name not in text.lower()


def test_system_prompt_appends_the_server_instructions() -> None:
    assert drive.system_prompt("Prompt.\n", "srv", None) == "Prompt.\n"
    assert drive.system_prompt("Prompt.\n", "srv", "") == "Prompt.\n"
    assert drive.system_prompt("Prompt.\n", "srv", "  Use tools.\n") == (
        "Prompt.\n\n# MCP Server Instructions\n\n## srv\n\nUse tools.\n"
    )


def test_prepare_out_refuses_a_directory_that_holds_a_run(tmp_path: Path) -> None:
    # Arrange
    out = tmp_path / "a" / "b"
    # Act
    drive.prepare_out(out)
    # Assert
    assert out.is_dir()
    for name in ("transcript.jsonl", "answers.jsonl"):
        (out / name).write_text("")
        with pytest.raises(DriveError, match=f"already holds .*{name}"):
            drive.prepare_out(out)
        (out / name).unlink()


@pytest.mark.parametrize(
    ("error", "says"),
    [
        (DriveError("ours"), "ours"),
        (api_error(anthropic.AuthenticationError, 401), "did not accept the credentials"),
        (anthropic.CredentialsError("no key"), "did not accept the credentials"),
        (api_error(anthropic.NotFoundError, 404), "Check EVAL_MODEL"),
        (
            api_error(anthropic.BadRequestError, 400),
            "status 400, BadRequestError). Check EVAL_MODEL and the request limits, then run the same command "
            "on DEV to see the cause.",
        ),
        (ValueError("secret words"), "The run stopped (ValueError). Details are withheld because"),
        (ExceptionGroup("g", [ExceptionGroup("h", [DriveError("ours, grouped")])]), "ours, grouped"),
        (ExceptionGroup("g", [ValueError("secret"), KeyError("secret")]), "The run stopped (ExceptionGroup)"),
    ],
)
def test_explain_never_quotes_a_library_message(error: Exception, says: str) -> None:
    got = drive.explain(error)
    assert says in got and "secret" not in got


# ---------------------------------------------------------------------------------------------------------
# A run: files, header, scorer round trip, privacy


def run_main(
    tmp_path: Path,
    env: dict[str, str],
    connect: RecordingConnect,
    api: ScriptedAPI,
    questions: Sequence[dict[str, Any]],
    *extra: str,
) -> tuple[int, Path]:
    qfile = tmp_path / "questions.jsonl"
    qfile.write_text("".join(json.dumps(q) + "\n" for q in questions))
    out = tmp_path / "out"
    server = git_checkout(tmp_path / "server")
    argv = ["--questions", str(qfile), "--server-dir", str(server), "--out", str(out), *extra]
    return drive.main(argv, env=env, create=api, connect=connect), out


def answer_from_series(request: dict[str, Any]) -> Message:
    """Answer with a number only if the get_series result holds it, as a careful client would."""
    result = request["messages"][-1]["content"][0]["content"]
    assert "310" in result
    return message(block_text("Michigan reported 310 legionellosis cases in 2023 (SENTINEL-ANSWER)."))


def test_a_run_round_trips_through_the_scorer(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect
) -> None:
    # Arrange
    api = ScriptedAPI(
        message(
            block_tool("get_series", {"condition": "Legionellosis", "locations": ["Michigan"]}),
            stop="tool_use",
        ),
        answer_from_series,
        message(block_text("Nothing to add.")),
    )
    questions = [
        {"id": "syn-1", "question": "SENTINEL-QUESTION one", "expected_class": "ANSWER"},
        {"id": "syn-2", "question": "two"},
    ]
    # Act
    code, out = run_main(tmp_path, run_env, connect, api, questions)
    # Assert
    assert code == 0
    transcript, answers = read_jsonl(out / "transcript.jsonl"), read_jsonl(out / "answers.jsonl")
    assert transcript[0] == answers[0] and DRIVE_HEADER_KEY in transcript[0]
    calls = transcript_by_question(transcript)
    given = answers_by_question(answers)
    assert list(calls) == ["syn-1"] and list(given) == ["syn-1", "syn-2"]
    assert [(c.tool, c.args) for c in calls["syn-1"][0]] == [
        ("get_series", {"condition": "Legionellosis", "locations": ["Michigan"]})
    ]
    assert calls["syn-1"][1] == [transcript[1]["result"]]
    expected = ExpectedRecord.model_validate(
        {"id": "syn-1", "expected_class": "ANSWER", "expected_datasets": ["toy_cases"]}
    )
    scored = score_question(expected, *calls["syn-1"], given["syn-1"])
    assert scored.a.fabricated is False and scored.unmatched_numbers == ()
    invented = score_question(expected, *calls["syn-1"], given["syn-1"].replace("310", "317"))
    assert invented.a.fabricated is True and invented.unmatched_numbers == ("317",)


def test_the_header_records_the_run(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect
) -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("x")))
    # Act
    code, out = run_main(
        tmp_path,
        run_env,
        connect,
        api,
        [{"id": "syn-1", "question": "q"}],
        "--protocol",
        "B",
        "--max-turns",
        "4",
    )
    # Assert: no tool call reached the server, so the run is kept but not valid to score (#167)
    assert code == drive.INVALID_RUN
    head = read_jsonl(out / "answers.jsonl")[0][DRIVE_HEADER_KEY]
    assert head == read_jsonl(out / "transcript.jsonl")[0][DRIVE_HEADER_KEY]
    assert len(head["run_id"]) == 32  # one random id, the same in both files (#170)
    # What the server read besides the lake (#168), and where the questions went (#169).
    from health_data_registry.hub import DEFAULT_HUB

    assert head["hub"] == f"{DEFAULT_HUB} (default)" and head["fetch_at_run_time"] == "1 (default)"
    assert head["server_settings"] == {"HDR_LAKE": run_env["HDR_LAKE"]}
    assert head["api_base_url"] == drive.API_BASE_URL == "https://api.anthropic.com"
    head_sha = git(tmp_path / "server", "rev-parse", "HEAD")
    _, prompt_sha = drive.read_prompt()
    assert head["model"] == MODEL and head["protocol"] == "B"
    assert head["prompt_version"] == drive.PROMPT_VERSION and head["prompt_sha256"] == prompt_sha
    assert head["server_commit"] == head_sha and head["server_dirty"] is False
    assert head["server_name"] == "health-data-registry"
    assert list(head["lake_snapshots"]) == ["toy_cases"]
    assert "query_sql" not in head["tools_offered"] and "get_series" in head["tools_offered"]
    assert head["limits"]["turns"] == 4 and head["questions"] == 1
    assert head["temperature"] == drive.TEMPERATURE_NOTE and head["driver_version"] == drive.DRIVER_VERSION
    from health_data_registry.server import INSTRUCTIONS

    assert head["server_instructions_sha256"] == hashlib.sha256(INSTRUCTIONS.encode()).hexdigest()
    system = api.requests[0]["system"]
    assert system.startswith(drive.read_prompt()[0].rstrip()) and INSTRUCTIONS.strip() in system
    assert "\n## health-data-registry\n" in system
    assert connect.env == {"HDR_LAKE": run_env["HDR_LAKE"], "HTTPS_PROXY": "http://p:1"}


def test_no_question_or_answer_reaches_stdout_or_stderr(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    api = ScriptedAPI(
        message(
            block_tool("get_series", {"condition": "SENTINEL-ARG", "locations": ["Michigan"]}),
            block_tool("list_sources", tid="t2"),  # reads the loaded lake, so the run is valid to score
            stop="tool_use",
        ),
        message(block_text("SENTINEL-ANSWER")),
    )
    questions = [
        {"id": "syn-1", "question": "SENTINEL-QUESTION"},
        {"id": "syn-2", "question": "SENTINEL-QUESTION 2"},
    ]
    # Act
    code, out = run_main(tmp_path, run_env, connect, api, questions)
    # Assert
    captured = capsys.readouterr()
    assert code == 0
    assert "SENTINEL" not in captured.out + captured.err
    assert captured.out.splitlines() == ["1/2 done", "2/2 done", "drive: answered 2"]
    assert captured.err == ""
    assert "SENTINEL-ANSWER" in (out / "answers.jsonl").read_text()
    assert sorted(p.name for p in out.iterdir()) == [
        "answers.jsonl",
        "drive.log",
        "server.log",
        "transcript.jsonl",
    ]


def test_a_failure_mid_run_prints_a_plain_message_only(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    api = ScriptedAPI(ValueError("SENTINEL-QUESTION leaked"))
    # Act
    code, _ = run_main(tmp_path, run_env, connect, api, [{"id": "syn-1", "question": "SENTINEL-QUESTION"}])
    # Assert
    captured = capsys.readouterr()
    assert code == 1 and "SENTINEL" not in captured.out + captured.err
    assert (
        captured.err
        == "drive: The run stopped (ValueError). Details are withheld because they could quote a question. "
        "Run the same command on DEV to see the cause, or read drive.log in --out.\n"
    )


@pytest.mark.parametrize("model", [None, "", " "])
def test_missing_eval_model_fails_with_a_plain_message(
    tmp_path: Path,
    run_env: dict[str, str],
    connect: RecordingConnect,
    capsys: pytest.CaptureFixture[str],
    model: str | None,
) -> None:
    # Arrange
    env = {k: v for k, v in run_env.items() if k != "EVAL_MODEL"}
    if model is not None:
        env["EVAL_MODEL"] = model
    api = ScriptedAPI(message(block_text("never")))
    # Act
    code, out = run_main(tmp_path, env, connect, api, [{"id": "syn-1", "question": "SENTINEL-QUESTION"}])
    # Assert
    captured = capsys.readouterr()
    assert code == 2 and api.requests == [] and not out.exists()
    assert captured.err == (
        "drive: EVAL_MODEL is not set. Set it to the id of the model that should answer; the driver has no default.\n"
    )
    assert captured.out == ""


def test_main_refuses_bad_inputs_before_starting(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    env = {**run_env, "HDR_LAKE": str(tmp_path / "missing")}
    # Act
    code, _ = run_main(
        tmp_path, env, connect, ScriptedAPI(message(block_text("x"))), [{"id": "a", "question": "q"}]
    )
    # Assert
    assert code == 2 and "HDR_LAKE" in capsys.readouterr().err


def test_main_refuses_an_out_directory_with_a_run(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "answers.jsonl").write_text("old")
    # Act
    code, out = run_main(
        tmp_path, run_env, connect, ScriptedAPI(message(block_text("x"))), [{"id": "a", "question": "q"}]
    )
    # Assert
    assert code == 2 and (out / "answers.jsonl").read_text() == "old"
    assert "Pick an empty --out directory" in capsys.readouterr().err


def test_main_leaves_logging_as_it_found_it(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect
) -> None:
    # Arrange
    import logging

    before = list(logging.getLogger().handlers)
    # Act
    run_main(
        tmp_path, run_env, connect, ScriptedAPI(message(block_text("x"))), [{"id": "a", "question": "q"}]
    )
    # Assert
    assert logging.getLogger().handlers == before


# ---------------------------------------------------------------------------------------------------------
# The scorer's readers


def test_scorer_readers_skip_the_drive_header() -> None:
    # Arrange
    head = {DRIVE_HEADER_KEY: {"model": "m"}}
    transcript = [head, {"id": "syn-1", "tool": "get_series", "args": {}, "result": "r"}]
    answers = [head, {"id": "syn-1", "answer": "a"}, {"id": "syn-2", "answer": None}, {"id": 3}]
    # Act / Assert
    assert list(transcript_by_question(transcript)) == ["syn-1"]
    assert answers_by_question(answers) == {"syn-1": "a", "syn-2": "", "3": ""}


def test_answers_by_question_refuses_a_question_answered_twice() -> None:
    with pytest.raises(
        ScorerError,
        match=r"^The answers file answers a question more than once: two runs were mixed\. "
        r"Score each run's --out on its own\.$",
    ):
        answers_by_question([{"id": "syn-1", "answer": "a"}, {"id": "syn-1", "answer": "b"}])


# ---------------------------------------------------------------------------------------------------------
# Edges: the deadline arithmetic, records and the command line


def retry(
    api: ScriptedAPI, clock: Callable[[], float], deadline: float, **limits: Any
) -> tuple[Any, list[float]]:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    async def go() -> Any:
        return await drive.create_with_retry(
            api, {"messages": []}, deadline=deadline, limits=Limits(**limits), clock=clock, sleep=sleep
        )

    return anyio.run(go), waits


@pytest.mark.parametrize(("now", "calls"), [(10.0, 0), (10.5, 0), (9.5, 1)])
def test_create_with_retry_needs_time_left_before_a_request(now: float, calls: int) -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("ok")))
    # Act
    if calls:
        got, _ = retry(api, lambda: now, deadline=10.0)
        assert got.content[0].text == "ok"
    else:
        with pytest.raises(drive.DeadlineReached):
            retry(api, lambda: now, deadline=10.0)
    # Assert
    assert len(api.requests) == calls


@pytest.mark.parametrize(("after", "waits"), [(100.0, None), (99.0, None), (97.0, [2.0])])
def test_a_request_timeout_is_retried_only_with_time_left(after: float, waits: list[float] | None) -> None:
    # Arrange: the first request hangs past its timeout, and the clock then reads `after`
    times = iter([0.0, after, after, after])
    calls = 0

    class HangOnce(ScriptedAPI):
        async def __call__(self, **request: Any) -> Message:
            nonlocal calls
            calls += 1
            if calls == 1:
                await anyio.sleep_forever()
            return await super().__call__(**request)

    api = HangOnce(message(block_text("ok")))
    # Act / Assert
    if waits is None:
        with pytest.raises(drive.DeadlineReached):
            retry(api, lambda: next(times), deadline=100.0, api_timeout_s=0.05)
        assert calls == 1
    else:
        got, slept = retry(api, lambda: next(times), deadline=100.0, api_timeout_s=0.05)
        assert (got.content[0].text, slept, calls) == ("ok", waits, 2)


def test_requests_that_keep_timing_out_stop_the_run() -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("never")), hang=True)
    # Act / Assert
    with pytest.raises(DriveError, match=r"after 6 tries \(TimeoutError\)"):
        retry(api, lambda: 0.0, deadline=1e9, api_timeout_s=0.01)
    assert len(api.requests) == 6


def test_a_wait_that_ends_exactly_at_the_deadline_ends_the_question() -> None:
    # Arrange: the first wait is 2 seconds, and exactly 2 seconds are left
    api = ScriptedAPI(api_error(anthropic.RateLimitError, 429), message(block_text("ok")))
    # Act / Assert
    with pytest.raises(drive.DeadlineReached):
        retry(api, lambda: 0.0, deadline=2.0)
    got, waits = retry(
        ScriptedAPI(api_error(anthropic.RateLimitError, 429), message(block_text("ok"))),
        lambda: 0.0,
        deadline=2.5,
    )
    assert waits == [2.0] and got.content[0].text == "ok"


def test_run_tool_measures_seconds_and_keeps_the_error_flag() -> None:
    # Arrange
    session = FakeSession()
    session.is_error = True
    times = iter([1.0, 3.1234567])

    async def go() -> tuple[str, bool, float]:
        return await drive.run_tool(session, "get_series", {"x": "1"}, 100.0, Limits(), lambda: next(times))

    # Act
    text, is_error, seconds = anyio.run(go)
    # Assert
    assert (text, is_error, seconds) == ("rows for get_series", True, 2.123)


def test_run_tool_with_no_time_left_does_not_call() -> None:
    # Arrange
    session = FakeSession()

    async def go() -> Any:
        return await drive.run_tool(session, "get_series", {}, 5.0, Limits(), lambda: 5.0)

    # Act / Assert
    with pytest.raises(drive.DeadlineReached):
        anyio.run(go)
    assert session.calls == []


def test_usage_sums_cache_tokens_and_skips_missing_fields() -> None:
    # Arrange
    total: dict[str, int] = {"input_tokens": 1}

    class Partial:
        output_tokens = 4

    # Act
    drive._usage(
        total,
        Message.model_validate(
            {
                **message().model_dump(),
                "usage": {
                    "input_tokens": 2,
                    "output_tokens": 3,
                    "cache_creation_input_tokens": 5,
                    "cache_read_input_tokens": 7,
                },
            }
        ).usage,
    )
    drive._usage(total, Partial())
    # Assert
    assert total == {
        "input_tokens": 3,
        "output_tokens": 7,
        "cache_creation_input_tokens": 5,
        "cache_read_input_tokens": 7,
    }


def test_text_joins_text_blocks_only() -> None:
    m = message(block_text("a"), block_tool("get_series"), block_text("b "), stop="tool_use")
    assert drive._text(m.content) == "a\nb"


def test_records_keep_seconds_and_non_ascii_text(tmp_path: Path) -> None:
    # Arrange
    api = ScriptedAPI(
        message(block_tool("get_series", {"x": "1"}), stop="tool_use"), message(block_text("Québec, ≥ 5"))
    )
    # Act
    out, recorded = ask(api)
    drive.prepare_out(tmp_path)
    with (tmp_path / "f.jsonl").open("w", encoding="utf-8") as fh:
        drive._write(fh, out.to_row())
    # Assert
    assert isinstance(recorded[0]["seconds"], float) and recorded[0]["seconds"] >= 0
    assert "Québec, ≥ 5" in (tmp_path / "f.jsonl").read_text(encoding="utf-8")


def test_drive_passes_its_clock_and_sleep_and_hashes_absent_instructions(tmp_path: Path) -> None:
    # Arrange
    api = ScriptedAPI(api_error(anthropic.RateLimitError, 429), message(block_text("ok")))
    waits: list[float] = []
    progress: list[str] = []

    class Progress:
        def write(self, text: str) -> None:
            progress.append(text)

        def flush(self) -> None:
            pass

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    async def go() -> list[Outcome]:
        return await drive.drive(
            [Question("syn-1", "q")],
            FakeSession(),
            api,
            model=MODEL,
            prompt="P.",
            prompt_sha256="s",
            server_name="srv",
            instructions=None,
            protocol="A",
            limits=Limits(),
            out_dir=tmp_path,
            run_info={},
            progress=Progress(),
            clock=lambda: 0.0,
            sleep=sleep,
        )

    # Act
    outcomes = anyio.run(go)
    # Assert
    assert waits == [2.0] and outcomes[0].answer == "ok" and progress == ["1/1 done\n"]
    head = read_jsonl(tmp_path / "answers.jsonl")[0][DRIVE_HEADER_KEY]
    assert head["server_instructions_sha256"] == hashlib.sha256(b"").hexdigest()
    assert head["max_tokens"] == drive.MAX_TOKENS == 16000
    assert api.requests[0]["system"] == "P."


def test_drive_uses_its_clock_for_the_deadline(tmp_path: Path) -> None:
    # Arrange: each reading of the clock is 1000 seconds later, so the question has no time
    ticks = iter(range(0, 10**6, 1000))
    api = ScriptedAPI(message(block_text("ok")))

    async def go() -> list[Outcome]:
        return await drive.drive(
            [Question("syn-1", "q")],
            FakeSession(),
            api,
            model=MODEL,
            prompt="P.",
            prompt_sha256="s",
            server_name="srv",
            instructions="I.",
            protocol="A",
            limits=Limits(question_timeout_s=10),
            out_dir=tmp_path,
            run_info={},
            progress=io.StringIO(),
            clock=lambda: float(next(ticks)),
        )

    # Act
    outcomes = anyio.run(go)
    # Assert
    assert outcomes[0].status == "deadline" and api.requests == []


@pytest.mark.parametrize(
    ("error", "message_"),
    [
        (
            api_error(anthropic.AuthenticationError, 401),
            "The Claude API did not accept the credentials. Check ANTHROPIC_API_KEY.",
        ),
        (
            api_error(anthropic.NotFoundError, 404),
            "The Claude API does not serve the model EVAL_MODEL names. Check EVAL_MODEL.",
        ),
    ],
)
def test_explain_exact_messages(error: Exception, message_: str) -> None:
    assert drive.explain(error) == message_


def test_require_lake_unset_exact_message() -> None:
    with pytest.raises(DriveError) as err:
        drive.require_lake({})
    assert str(err.value) == "HDR_LAKE is not set. Point it at the lake the server should read."


def test_prepare_out_names_every_file_it_finds(tmp_path: Path) -> None:
    (tmp_path / "transcript.jsonl").write_text("")
    (tmp_path / "answers.jsonl").write_text("")
    with pytest.raises(DriveError, match="already holds transcript.jsonl, answers.jsonl. Pick"):
        drive.prepare_out(tmp_path)


def test_parser_defaults_types_and_help() -> None:
    # Arrange
    ap = drive.parser()
    # Act
    a = ap.parse_args(["--questions", "q", "--server-dir", "s", "--out", "o"])
    b = ap.parse_args(
        [
            "--questions",
            "q",
            "--server-dir",
            "s",
            "--out",
            "o",
            "--protocol",
            "B",
            "--max-turns",
            "3",
            "--max-calls",
            "4",
            "--tool-timeout",
            "1.5",
            "--api-timeout",
            "2.5",
            "--question-timeout",
            "9.5",
        ]
    )
    help_text = " ".join(ap.format_help().split())
    # Assert
    assert (a.questions, a.server_dir, a.out, a.protocol) == (Path("q"), Path("s"), Path("o"), "A")
    assert (a.max_turns, a.max_calls, a.tool_timeout, a.api_timeout, a.question_timeout) == (
        12,
        25,
        120.0,
        300.0,
        900.0,
    )
    assert (b.protocol, b.max_turns, b.max_calls, b.tool_timeout, b.api_timeout, b.question_timeout) == (
        "B",
        3,
        4,
        1.5,
        2.5,
        9.5,
    )
    assert isinstance(b.max_calls, int) and isinstance(b.question_timeout, float)
    assert help_text.startswith(
        "usage: python -m eval.drive [-h] (--questions QUESTIONS | --check) --server-dir SERVER_DIR --out OUT"
    )
    for phrase in (
        "Ask each question through the MCP server with the Claude API (eval/README.md).",
        "--questions QUESTIONS jsonl with id and question on each line",
        "--server-dir SERVER_DIR the server checkout to run (after uv sync)",
        "--check ask the first DEV question alone; exit 0 only if it was answered",
        "--max-turns MAX_TURNS API requests per question (default 12)",
        "--max-calls MAX_CALLS tool calls per question (default 25)",
        "--tool-timeout TOOL_TIMEOUT seconds per tool call (default 120.0)",
        "--api-timeout API_TIMEOUT seconds per API request (default 300.0)",
        "--question-timeout QUESTION_TIMEOUT seconds per question, retries included (default 900.0)",
        "--out OUT an empty directory for the run's files",
        "--protocol {A,B} B hides and refuses query_sql",
        "--max-calls MAX_CALLS",
        "--tool-timeout TOOL_TIMEOUT",
        "--api-timeout API_TIMEOUT",
        "--question-timeout QUESTION_TIMEOUT",
    ):
        assert phrase in help_text


@pytest.mark.parametrize("missing", ["--questions", "--server-dir", "--out"])
def test_parser_requires_each_path(missing: str) -> None:
    argv = {"--questions": "q", "--server-dir": "s", "--out": "o"}
    with pytest.raises(SystemExit):
        drive.parser().parse_args([x for k, v in argv.items() if k != missing for x in (k, v)])
    with pytest.raises(SystemExit):
        drive.parser().parse_args(["--questions", "q", "--server-dir", "s", "--out", "o", "--protocol", "a"])


def test_main_maps_every_limit_flag_and_sums_statuses(
    tmp_path: Path,
    run_env: dict[str, str],
    connect: RecordingConnect,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    monkeypatch.setattr(drive.time, "gmtime", lambda: drive.time.struct_time((2026, 1, 2, 3, 4, 5, 4, 2, 0)))
    api = ScriptedAPI(
        message(block_text("ok")), message(block_tool("get_series", {"x": "1"}), stop="tool_use")
    )
    flags = [
        "--max-turns",
        "1",
        "--max-calls",
        "2",
        "--tool-timeout",
        "3",
        "--api-timeout",
        "4",
        "--question-timeout",
        "50",
    ]
    # Act
    code, out = run_main(
        tmp_path, run_env, connect, api, [{"id": "a", "question": "q"}, {"id": "b", "question": "q"}], *flags
    )
    # Assert: no tool call ran (the cap stopped the second question first), so not valid to score (#167)
    assert code == drive.INVALID_RUN
    head = read_jsonl(out / "answers.jsonl")[0][DRIVE_HEADER_KEY]
    assert head["limits"] == {
        "turns": 1,
        "calls": 2,
        "tool_timeout_s": 3.0,
        "api_timeout_s": 4.0,
        "question_timeout_s": 50.0,
    }
    assert head["started_at"] == "2026-01-02T03:04:05Z"
    assert capsys.readouterr().out.splitlines()[-1] == "drive: answered 1, turn_cap 1"
    assert connect.server_dir == (tmp_path / "server").resolve()
    assert connect.errlog == str(out / "server.log")


def test_main_reads_the_process_environment_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange
    monkeypatch.delenv("EVAL_MODEL", raising=False)
    # Act
    code = drive.main(["--questions", "q", "--server-dir", ".", "--out", str(tmp_path / "o")])
    # Assert
    assert code == 2 and "EVAL_MODEL is not set" in capsys.readouterr().err


def test_running_the_module_calls_main_and_exits_with_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: `python -m eval.drive` with no EVAL_MODEL, so main returns 2 before it starts anything
    monkeypatch.delenv("EVAL_MODEL", raising=False)
    argv = ["drive", "--questions", "q", "--server-dir", ".", "--out", str(tmp_path / "o")]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.delitem(sys.modules, "eval.drive")
    # Act
    with pytest.raises(SystemExit) as exited:
        runpy.run_module("eval.drive", run_name="__main__")
    # Assert
    assert exited.value.code == 2 and "EVAL_MODEL is not set" in capsys.readouterr().err


def test_stdio_connect_launches_the_server_with_uv_in_the_server_dir(
    tmp_path: Path, registry: Registry, lake: Path
) -> None:
    # Arrange: a transport that records the launch parameters and serves the real server in memory
    launched: list[tuple[Any, Any]] = []

    @asynccontextmanager
    async def transport(params: Any, errlog: TextIO) -> AsyncIterator[tuple[Any, Any]]:
        launched.append((params, errlog))
        async with InMemoryTransport(build_server(registry, Engine(registry=registry, lake=lake))) as streams:
            yield streams

    async def go() -> tuple[str, str | None, list[str]]:
        with (tmp_path / "server.log").open("w", encoding="utf-8") as errlog:
            async with drive.stdio_connect(
                tmp_path, {"HDR_LAKE": str(lake)}, errlog, transport=transport
            ) as (session, name, instructions):
                tools = await drive.list_all_tools(session)
                return name, instructions, [t.name for t in tools]

    # Act
    name, instructions, tools = anyio.run(go)
    # Assert
    from health_data_registry.server import INSTRUCTIONS

    [(params, errlog)] = launched
    assert params.command == "uv" and params.args == ["run", "--no-sync", "health-data-registry", "serve"]
    assert Path(params.cwd) == tmp_path and params.env == {"HDR_LAKE": str(lake)}
    assert errlog.name == str(tmp_path / "server.log")
    assert name == "health-data-registry" and instructions == INSTRUCTIONS and "get_series" in tools


def test_main_builds_the_sdk_client_with_its_own_retries_off(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Arrange
    built: list[dict[str, Any]] = []
    api = ScriptedAPI(message(block_text("ok")))

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            built.append(kwargs)
            self.messages = type("M", (), {"create": staticmethod(api)})()

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeClient)
    qfile = tmp_path / "questions.jsonl"
    qfile.write_text('{"id": "a", "question": "q"}\n')
    server = git_checkout(tmp_path / "server")
    # Act
    code = drive.main(
        [
            "--questions",
            str(qfile),
            "--server-dir",
            str(server),
            "--out",
            str(tmp_path / "out"),
            "--api-timeout",
            "7",
        ],
        env=run_env,
        connect=connect,
    )
    # Assert
    # The base URL is pinned and the key passed explicitly, so no ambient SDK setting decides where questions go.
    assert built == [
        {
            "api_key": "sk-test-not-a-key",
            "base_url": drive.API_BASE_URL,
            "open_telemetry": False,
            "max_retries": 0,
            "timeout": 7.0,
        }
    ]
    assert code == drive.INVALID_RUN and len(api.requests) == 1


# ---------------------------------------------------------------------------------------------------------
# Fix round of #165: --check, limits, the last retry at the deadline, warnings


@pytest.mark.parametrize(
    ("field_", "value", "says"),
    [
        ("turns", 0, "The limit turns is 0; it must be a whole number, 1 or more."),
        ("calls", -1, "The limit calls is -1; it must be a whole number, 1 or more."),
        ("turns", 1.5, "The limit turns is 1.5; it must be a whole number, 1 or more."),
        ("tool_timeout_s", 0.0, "The limit tool_timeout_s is 0.0; it must be a number of seconds above 0."),
        ("api_timeout_s", -2.0, "The limit api_timeout_s is -2.0; it must be a number of seconds above 0."),
        ("question_timeout_s", float("nan"), "The limit question_timeout_s is nan; it must be"),
        ("question_timeout_s", float("inf"), "The limit question_timeout_s is inf; it must be"),
    ],
)
def test_limits_refuse_values_that_would_end_every_question(field_: str, value: Any, says: str) -> None:
    with pytest.raises(DriveError) as err:
        Limits(**{field_: value})
    assert str(err.value).startswith(says)


def test_the_smallest_limits_are_allowed() -> None:
    got = Limits(turns=1, calls=1, tool_timeout_s=0.01, api_timeout_s=0.01, question_timeout_s=0.01)
    assert (got.turns, got.calls) == (1, 1)


@pytest.mark.parametrize(
    "flags",
    [["--question-timeout", "0"], ["--max-calls", "0"], ["--tool-timeout", "nan"], ["--max-turns", "-1"]],
)
def test_main_refuses_a_limit_that_would_end_every_question(
    tmp_path: Path,
    run_env: dict[str, str],
    connect: RecordingConnect,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("never")))
    # Act
    code, out = run_main(tmp_path, run_env, connect, api, [{"id": "a", "question": "q"}], *flags)
    # Assert
    assert code == 2 and api.requests == [] and not out.exists()
    assert capsys.readouterr().err.startswith("drive: The limit ")


def test_a_last_try_that_fails_at_the_deadline_ends_the_question_not_the_run() -> None:
    # Arrange: every request times out; the clock reaches the deadline exactly as the sixth one fails
    api = ScriptedAPI(message(block_text("never")), hang=True)
    # Act / Assert
    with pytest.raises(drive.DeadlineReached):
        retry(api, lambda: 0.0 if len(api.requests) < 6 else 100.0, deadline=100.0, api_timeout_s=0.01)
    assert len(api.requests) == 6


def test_a_retryable_error_at_the_deadline_ends_the_question() -> None:
    # Arrange: the first request is rate limited and the clock has reached the deadline when it fails
    api = ScriptedAPI(api_error(anthropic.RateLimitError, 429), message(block_text("ok")))
    times = iter([0.0, 50.0])
    # Act / Assert
    with pytest.raises(drive.DeadlineReached):
        retry(api, lambda: next(times), deadline=50.0)
    assert len(api.requests) == 1


@pytest.mark.filterwarnings("always")
def test_library_warnings_go_to_drive_log_not_stderr(
    tmp_path: Path, run_env: dict[str, str], connect: RecordingConnect, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arrange: the API client warns with text that could quote a question
    import logging
    import warnings

    def warn_then_answer(request: dict[str, Any]) -> Message:
        warnings.warn("SENTINEL-QUESTION in a library warning", UserWarning, stacklevel=1)
        return message(block_text("ok"))

    before, handlers = warnings.showwarning, list(logging.getLogger().handlers)
    # Act
    code, out = run_main(
        tmp_path, run_env, connect, ScriptedAPI(warn_then_answer), [{"id": "a", "question": "q"}]
    )
    # Assert
    captured = capsys.readouterr()
    assert code == drive.INVALID_RUN and "SENTINEL" not in captured.out + captured.err
    assert "SENTINEL-QUESTION in a library warning" in (out / "drive.log").read_text()
    assert warnings.showwarning is before and logging.getLogger().handlers == handlers


def check_main(
    tmp_path: Path,
    env: dict[str, str],
    connect: RecordingConnect,
    api: ScriptedAPI,
    monkeypatch: pytest.MonkeyPatch,
    *extra: str,
) -> tuple[int, Path]:
    dev = tmp_path / "dev.jsonl"
    dev.write_text(
        '{"id": "dev-1", "question": "first", "expected_class": "ANSWER"}\n{"id": "dev-2", "question": "second"}\n'
    )
    monkeypatch.setattr(drive, "DEV_QUESTIONS", dev)
    out = tmp_path / "out"
    server = git_checkout(tmp_path / "server")
    argv = ["--check", "--server-dir", str(server), "--out", str(out), *extra]
    return drive.main(argv, env=env, create=api, connect=connect), out


def test_check_asks_the_first_dev_question_alone_and_passes_when_answered(
    tmp_path: Path,
    run_env: dict[str, str],
    connect: RecordingConnect,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    api = ScriptedAPI(message(block_text("ok")))
    # Act
    code, out = check_main(tmp_path, run_env, connect, api, monkeypatch)
    # Assert
    assert code == 0 and len(api.requests) == 1
    assert api.requests[0]["messages"][0]["content"] == "first"
    answers = read_jsonl(out / "answers.jsonl")
    assert answers[0][DRIVE_HEADER_KEY]["questions"] == 1
    assert [a["id"] for a in answers[1:]] == ["dev-1"]
    assert capsys.readouterr().out.splitlines() == ["1/1 done", "drive: answered 1"]


@pytest.mark.parametrize(
    ("step", "status"),
    [
        (message(block_text("cut"), stop="max_tokens"), "max_tokens"),
        (message(block_tool("get_series", {"x": "1"}), stop="tool_use"), "turn_cap"),
    ],
)
def test_check_fails_unless_the_dev_question_was_answered(
    tmp_path: Path,
    run_env: dict[str, str],
    connect: RecordingConnect,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    step: Message,
    status: str,
) -> None:
    # Act
    code, _ = check_main(tmp_path, run_env, connect, ScriptedAPI(step), monkeypatch, "--max-turns", "1")
    # Assert
    assert code == 1
    assert capsys.readouterr().err == (
        f"drive: The DEV check question ended as {status}, not answered. "
        "Read answers.jsonl, server.log and drive.log in --out.\n"
    )


def test_check_and_questions_are_exclusive_and_one_is_required() -> None:
    ap = drive.parser()
    assert ap.parse_args(["--check", "--server-dir", "s", "--out", "o"]).check is True
    assert ap.parse_args(["--questions", "q", "--server-dir", "s", "--out", "o"]).check is False
    with pytest.raises(SystemExit):
        ap.parse_args(["--check", "--questions", "q", "--server-dir", "s", "--out", "o"])
    with pytest.raises(SystemExit):
        ap.parse_args(["--server-dir", "s", "--out", "o"])


def test_the_check_question_file_is_the_public_dev_set() -> None:
    assert drive.DEV_QUESTIONS == ROOT / "eval" / "dev" / "dev.jsonl"
    assert drive.read_questions(drive.DEV_QUESTIONS)


def test_a_run_over_an_empty_lake_is_not_valid_to_score(tmp_path: Path, registry: Registry) -> None:
    # The server answers without an error when it has nothing to read; only loaded data carries a retrieval time.
    empty = tmp_path / "empty"
    empty.mkdir()
    api = ScriptedAPI(
        message(block_tool("list_sources"), stop="tool_use"), message(block_text("Nothing is loaded."))
    )

    async def go() -> Outcome:
        async with memory_session(registry, empty) as (session, _name, _instructions):
            return await drive.ask(
                Question("syn-1", "q"), setup(("list_sources",)), session, api, lambda _row: None
            )

    outcome = anyio.run(go)
    assert outcome.status == "answered" and outcome.ok_calls == 0
    assert drive.invalid_run([outcome])


@pytest.mark.parametrize("name", [*drive.REFUSED_API_ENV])
def test_every_eval_client_refuses_the_sdk_settings_that_redirect_or_log(name: str) -> None:
    with pytest.raises(drive.DriveError, match=name):
        drive.api_client_options({"ANTHROPIC_API_KEY": "k", name: "x"})


def test_every_eval_client_needs_the_key_itself() -> None:
    with pytest.raises(drive.DriveError, match="ANTHROPIC_API_KEY"):
        drive.api_client_options({"ANTHROPIC_API_KEY": " "})
    assert drive.api_client_options({"ANTHROPIC_API_KEY": "k"})["open_telemetry"] is False


def test_the_header_reads_a_blank_hub_as_unset_and_withholds_proxy_credentials() -> None:
    got = drive.data_sources({"HDR_HUB": " ", "HDR_HTTPS_PROXY": "http://u:p@proxy:1"})
    assert got["hub"].endswith("(default)")
    assert got["server_settings"]["HDR_HTTPS_PROXY"] == "set (withheld)"
