"""The hosted server (serve --http): a real HTTP round trip, the result cap, rate limits, deadlines, privacy."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import signal
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http import StreamableHTTPServerTransport
from starlette.requests import ClientDisconnect

from health_data_registry import cli, crawl, deadline, hosted, tools
from health_data_registry.deadline import DeadlineExceeded, call_deadline
from health_data_registry.fetch import PROXY_ENV, FetchRefused
from health_data_registry.hosted import (
    CallGuard,
    HostedConfig,
    Metrics,
    PrivacyFilter,
    build_hosted,
    configure_logging,
    uvicorn_config,
)
from health_data_registry.hub import Hub
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.server import build_server
from health_data_registry.store import RawFetch
from tests.hosted_helpers import Running, cfg
from tests.publish_helpers import RUN, make_lake, write_hub_registry

SECRET = "zz-private-question-0xBEEF"  # noqa: S105 - not a password: stands in for a clinician's words


@pytest.fixture
def reg(tmp_path: Path) -> Registry:
    return load_registry(write_hub_registry(tmp_path / "reg"))


@pytest.fixture
def hub_engine(tmp_path: Path, reg: Registry) -> Engine:
    """Reads only a hub release (a local directory stands in for hf://datasets/...); no lake."""
    from health_data_registry.publish import export_public

    lake = make_lake(tmp_path / "maint-lake", reg, tmp_path)
    out = tmp_path / "hub-release"
    export_public(reg, lake, str(out), run_date=RUN)
    h = Hub(url=str(out), cache=tmp_path / "cache")
    return Engine(registry=reg, lake=tmp_path / "no-local-lake", hub=h, cache=tmp_path / "cache")


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    stream = io.StringIO()
    configure_logging(stream)
    root.setLevel(logging.DEBUG)  # even at DEBUG, nothing about a request gets through
    yield stream
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved[0]:
        root.addHandler(h)
    root.setLevel(saved[1])


async def _session_calls(url: str) -> tuple[set[str], str, str]:
    async with streamable_http_client(url + "/mcp") as (read, write), ClientSession(read, write) as s:
        await s.initialize()
        names = {t.name for t in (await s.list_tools()).tools}
        out = await s.call_tool("get_series", {"condition": "legionellosis", "locations": ["Michigan"]})
        series = out.content[0].text  # type: ignore[union-attr]
        await s.call_tool("suggest_datasets", {"question": f"is {SECRET} rising in my clinic?"})
        await s.call_tool("get_series", {"condition": "legionellosis", "locations": [SECRET]})
        bad = await s.call_tool("query_sql", {"sql": f"DROP TABLE {SECRET}"})
        refused = bad.content[0].text  # type: ignore[union-attr]
    return names, series, refused


def test_http_round_trip_with_the_sdk_client_and_no_logging(
    tmp_path: Path, reg: Registry, hub_engine: Engine, log_stream: io.StringIO
) -> None:
    app, state = build_hosted(cfg(tmp_path), reg, hub_engine)
    with Running(app) as srv:
        names, series, refused = asyncio.run(_session_calls(srv.url))
        health = httpx2.get(srv.url + "/healthz").json()
        state.metrics.flush()
    assert {"get_series", "query_sql", "list_sources"} <= names
    assert series.startswith("Place,Year,Reported value")  # numbers from the hub release, over HTTP
    assert "Traceback" not in series and "Traceback" not in refused and refused.strip()
    assert health["status"] == "ok"
    logged = log_stream.getvalue()
    assert SECRET not in logged and "DROP TABLE" not in logged and "legionellosis" not in logged
    assert "get_series|" in logged  # the counters: tool name, status, latency bucket, and nothing else
    assert state.engine.manifests["toy_cases"].origin == "hub"  # read from the hub release, not a lake


def _sentinel_arguments(schema: dict[str, Any], tag: str) -> dict[str, Any]:
    """Every argument a tool takes, filled with a sentinel: text and lists of text carry SECRET, numbers a year."""
    args: dict[str, Any] = {}
    for name, prop in (schema.get("properties") or {}).items():
        if name in ("fmt", "page", "pin"):
            continue  # a page or a pin is checked before any work; fmt picks the answer's shape
        kinds = {prop.get("type")} | {p.get("type") for p in prop.get("anyOf", [])}
        choices = [v for p in (prop, *prop.get("anyOf", [])) for v in p.get("enum", [])]
        if choices:  # a fixed choice: the SDK rejects anything else before the tool (and the guard) runs
            args[name] = choices[0]
        elif "string" in kinds:
            args[name] = f"{SECRET}-{tag}-{name}"
        elif "array" in kinds:
            args[name] = [f"{SECRET}-{tag}-{name}"]
        elif "integer" in kinds or "number" in kinds:
            args[name] = 1987  # a year no fixture holds, so it can be told apart if it ever showed up
        elif "boolean" in kinds:
            args[name] = True
    return args


async def _sentinel_calls(url: str) -> dict[str, str]:
    """Calls every tool the server lists with sentinel arguments; returns each tool's first content text."""
    got: dict[str, str] = {}
    async with streamable_http_client(url + "/mcp") as (read, write), ClientSession(read, write) as s:
        await s.initialize()
        for t in (await s.list_tools()).tools:
            out = await s.call_tool(t.name, _sentinel_arguments(t.input_schema, t.name))
            got[t.name] = getattr(out.content[0], "text", "") if out.content else ""
    return got


def test_no_argument_value_reaches_the_counters_or_the_log(
    tmp_path: Path, reg: Registry, hub_engine: Engine, log_stream: io.StringIO
) -> None:
    """The maintainer's decision of 9 Dec 2026: counters hold tool, outcome and latency only, never an argument."""
    app, state = build_hosted(cfg(tmp_path), reg, hub_engine)
    with Running(app) as srv:
        answers = asyncio.run(_sentinel_calls(srv.url))
        summary = state.metrics._summary()
        state.metrics.flush()
    assert set(answers) == state.metrics.tool_names  # every tool was called
    assert any(
        SECRET in a for a in answers.values()
    )  # the sentinels did reach the tools (echoed in declines)
    assert summary and sum(summary.values()) == len(answers)  # each call counted once
    logged = log_stream.getvalue()
    for text in (json.dumps(summary), logged):
        assert SECRET not in text and "1987" not in text
    for key in summary:
        tool, outcome, bucket = key.split("|")
        assert tool in state.metrics.tool_names and bucket in {"<1s", "1-5s", "5-30s", "30-120s", ">120s"}
        kind = outcome.partition(":")[2]
        assert outcome == "answered" or kind in hosted.REFUSAL_KINDS | hosted.FAILURE_KINDS | {"other"}
    assert any(
        k.startswith("get_series|refused:") for k in summary
    )  # a decline is counted as one, with its kind
    for line in logged.splitlines():  # no log line is timed finer than the hour
        assert line[:17].endswith(":00Z"), line


async def _marked_reads(url: str) -> None:
    """Calls that read a source, each carrying the marker where an argument allows one, and a few that answer."""
    async with streamable_http_client(url + "/mcp") as (read, write), ClientSession(read, write) as s:
        await s.initialize()
        await s.call_tool("get_series", {"condition": "legionellosis", "locations": ["Michigan"]})
        await s.call_tool("get_series", {"condition": "legionellosis", "locations": ["Michigan", SECRET]})
        await s.call_tool(
            "query_sql", {"sql": f"SELECT year FROM toy_cases WHERE reporting_area = '{SECRET}'"}
        )
        await s.call_tool("query_sql", {"sql": "SELECT year, cases FROM toy_cases WHERE year = 1987"})
        await s.call_tool("describe_dataset", {"source_id": SECRET})
        # A read the engine refuses: its own message would quote a cell value.
        await s.call_tool(
            "query_sql",
            {
                "sql": f"SELECT CAST(reporting_area AS INTEGER) FROM toy_cases WHERE reporting_area <> '{SECRET}'"
            },
        )


def test_no_argument_question_or_value_reaches_the_answer_shapes(
    tmp_path: Path, reg: Registry, hub_engine: Engine, log_stream: io.StringIO
) -> None:
    """The maintainer's decision of 12 Dec 2026 counts rows, answer size and the catalog source_id a call read. Every tool with marked arguments, then calls that read a source with marks in them, some of whose reads fail: no
    mark, no argument value and no result value reaches the shapes or the log; every label is from an enumeration."""
    app, state = build_hosted(cfg(tmp_path), reg, hub_engine)
    with Running(app) as srv:
        answers = asyncio.run(_sentinel_calls(srv.url))
        asyncio.run(_marked_reads(srv.url))
        shapes = state.metrics._shapes()
        state.metrics.flush()
    assert sum(shapes.values()) >= len(answers) + 5  # every call counted, once per source it read
    logged = log_stream.getvalue()
    assert hosted.SHAPE_LOG in logged
    for text in (json.dumps(shapes), logged):
        # the marker, a year that is only an argument, and values the answers held (place labels, case counts)
        for mark in (
            SECRET,
            "1987",
            "MICHIGAN",
            "Michigan",
            "legionellosis",
            "reporting_area",
            "SELECT",
            "310",
        ):
            assert mark not in text, mark
    rows = {"0", "1-50", "51-500", f"501-{hosted.MANY_ROWS - 1}", hosted.MANY, hosted.FAILED_READ}
    sizes = {"<1k", "1k-10k", "10k-50k", "50k+", hosted.VERY_LARGE}
    for key in shapes:
        tool, source, row, size = key.split("|")
        assert tool in state.metrics.tool_names, key
        assert source in set(reg.datasets) | {hosted.NO_SOURCE, hosted.OTHER_SOURCE}, key
        assert row in rows and size in sizes, key
    assert any(k.startswith("get_series|toy_cases|1-50|") for k in shapes)  # the source a real answer read
    assert any(k.startswith("query_sql|toy_cases|failed|") for k in shapes)  # and the one a failed read named
    assert any(k.startswith("query_sql|toy_cases|0|") for k in shapes)  # a read that matched no row
    assert any(
        k.startswith("describe_dataset|(none)|") for k in shapes
    )  # an unknown source_id is never a label


def test_hosted_queries_run_in_a_child_and_a_poisoned_engine_shows_on_health(
    tmp_path: Path, reg: Registry, hub_engine: Engine, log_stream: io.StringIO
) -> None:
    from health_data_registry.isolation import Isolation

    hub_engine.isolation = Isolation()
    app, state = build_hosted(cfg(tmp_path), reg, hub_engine)
    with Running(app) as srv:
        _, series, _ = asyncio.run(_session_calls(srv.url))
        health = httpx2.get(srv.url + "/healthz")
        state.guard._stuck.append(threading.Thread())  # stand-in for a worker that outlived its call
        state.guard._stuck[0].is_alive = lambda: True  # type: ignore[method-assign]
        sick = httpx2.get(srv.url + "/healthz")
    assert series.startswith("Place,Year,Reported value")  # the same numbers, from a child process
    assert health.status_code == 200 and health.json()["poisoned"] is False
    iso = health.json()["query_isolation"]
    assert iso["memory_limit_mb"] == 4096 and iso["poisoned"] is False
    assert sick.status_code == 503 and sick.json()["status"] == "poisoned" and sick.json()["poisoned"] is True
    assert sick.json()["poisoned_reasons"] == ["a tool call is still running past its deadline"]
    assert sick.json()["poisoned_since"] and sick.json()["restarts_after_s"] == 900
    assert health.json()["poisoned_since"] is None and health.json()["poisoned_reasons"] == []
    assert "engine poisoned: a tool call is still running past its deadline" in log_stream.getvalue()


def test_an_unexpected_failure_is_worded_never_a_bare_internal_server_error(
    tmp_path: Path, reg: Registry, hub_engine: Engine, log_stream: io.StringIO
) -> None:
    from starlette.requests import Request

    from health_data_registry.hosted import UNEXPECTED_FAILURE, _unexpected_failure

    app, _ = build_hosted(cfg(tmp_path), reg, hub_engine)

    async def boom(_: object) -> None:
        raise RuntimeError(f"failed while reading {SECRET}")

    app.app.add_route("/boom", boom, methods=["GET"])
    with Running(app) as srv:
        r = httpx2.get(srv.url + "/boom")
    assert r.status_code == 500 and "Internal Server Error" not in r.text
    assert r.text == UNEXPECTED_FAILURE  # a route other than /mcp gets plain text, not a JSON-RPC envelope
    assert SECRET not in r.text and SECRET not in log_stream.getvalue()  # the exception's text is never shown
    assert "RuntimeError" in log_stream.getvalue()  # uvicorn's record, cut down to the type by PrivacyFilter
    on_mcp = asyncio.run(
        _unexpected_failure(Request({"type": "http", "path": "/mcp", "headers": []}), RuntimeError())
    )
    assert on_mcp.status_code == 500
    assert json.loads(bytes(on_mcp.body))["error"] == {"code": -32603, "message": UNEXPECTED_FAILURE}


def test_no_session_id_and_no_rate_limit(
    tmp_path: Path, reg: Registry, hub_engine: Engine, log_stream: io.StringIO
) -> None:
    """The maintainer's decision of 12 Dec 2026: no rate limit, so many calls in a row from one conversation, or
    without one, are all answered; and with nothing to key a limit on, no session id is handed out."""
    app, _ = build_hosted(cfg(tmp_path), reg, hub_engine)
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    }
    call = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "list_caveats", "arguments": {}},
    }
    with Running(app) as srv, httpx2.Client(base_url=srv.url, headers=headers) as c:
        r = c.post("/mcp", json=init)
        assert r.status_code == 200 and "mcp-session-id" not in r.headers
        h = {"mcp-protocol-version": "2025-06-18"}
        answers = [c.post("/mcp", json={**call, "id": i}, headers=h) for i in range(40)]
    assert all(a.status_code == 200 for a in answers)
    assert not any("Too many questions" in a.text for a in answers)


def test_a_session_header_from_the_client_changes_nothing(
    tmp_path: Path, reg: Registry, hub_engine: Engine
) -> None:
    """A client that sends a session id anyway (any value) is answered the same as one that doesn't."""
    app, _ = build_hosted(cfg(tmp_path), reg, hub_engine)
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "mcp-protocol-version": "2025-06-18"}  # fmt: skip
    call = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "list_caveats", "arguments": {}},
    }
    with Running(app) as srv, httpx2.Client(base_url=srv.url, headers=headers) as c:
        plain = c.post("/mcp", json=call)
        forged = c.post("/mcp", json=call, headers={"mcp-session-id": "not-one-this-server-signed"})
    assert plain.status_code == forged.status_code == 200


def test_a_long_answer_is_served_whole(tmp_path: Path) -> None:
    """No size backstop: an answer over HDR_MAX_RESULT_CHARS is sent as it is, and only counted as very_large."""
    guard = CallGuard(cfg(tmp_path, max_result_chars=1000), Metrics())
    long = "x" * 600 * 3
    assert guard("get_series", lambda: long, "csv") == long
    j = guard("get_series", lambda: {"rows": ["x" * 600] * 3}, "json")
    assert isinstance(j, dict) and "refused" not in j and len(j["rows"]) == 3
    assert guard("get_series", lambda: "short", "csv") == "short"
    assert ("other", "answered", "<1s") in guard.metrics.counts
    assert not any("too_large" in k[1] for k in guard.metrics.counts)
    assert any(k[3] == "very_large" for k in guard.metrics.shapes)


def test_many_calls_wait_their_turn_instead_of_busy(tmp_path: Path) -> None:
    """No queue cap: more calls than the old MAX_WAITING (8) at once all wait for the engine and are answered."""
    import threading as th

    guard = CallGuard(cfg(tmp_path), Metrics())
    outs: list[Any] = []
    lock = th.Lock()

    def one() -> None:
        out = guard("get_series", lambda: (time.sleep(0.02), "ok")[1], "csv")
        with lock:
            outs.append(out)

    threads = [th.Thread(target=one) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outs == ["ok"] * 20


def test_a_long_answer_leads_with_its_notes(tmp_path: Path) -> None:
    # Over the mark (#780), a client that cuts a long result keeps the notes: licence, provenance, caveats.
    guard = CallGuard(cfg(tmp_path, max_result_chars=1000), Metrics())
    rows = "a,b\n" + "1,2\n" * 300
    csv_out = guard(
        "get_series", lambda: rows + "\n# Licence of every source listed: x.\n# Source: y.\n", "csv"
    )
    assert csv_out == "# Licence of every source listed: x.\n# Source: y.\n\n" + rows
    json_out = guard("get_series", lambda: {"columns": ["a"], "rows": [["1" * 600]], "notes": ["n"]}, "json")
    assert isinstance(json_out, dict) and list(json_out) == ["notes", "columns", "rows"]
    # Under the mark, the answer is as the tool gave it.
    short = "a,b\n1,2\n\n# n\n"
    assert guard("get_series", lambda: short, "csv") == short
    assert hosted.notes_first("a,b\n1,2\n") == "a,b\n1,2\n"  # no notes: nothing to move


def test_guard_deadline_and_failures_are_plain_words(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=0.3), Metrics())

    def boom() -> str:
        raise RuntimeError("internal 0x7f")

    failed = guard("get_series", boom, "csv")
    assert isinstance(failed, str) and "0x7f" not in failed and "Something's wrong" in failed
    monkey_grace = hosted.GRACE_S
    hosted.GRACE_S = 0.1
    try:
        slow = guard("get_series", lambda: time.sleep(1) or "late", "csv")  # type: ignore[func-returns-value]
    finally:
        hosted.GRACE_S = monkey_grace
    assert isinstance(slow, str) and "more time than the hosted server allows" in slow
    assert ("other", "failed:timeout", "<1s") in guard.metrics.counts
    time.sleep(1)  # let the slow body finish and release the engine


def test_busy_engine_answers_plainly(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=0.2), Metrics())
    guard._lock.acquire()
    try:
        out = guard("list_sources", lambda: "never", "json")
    finally:
        guard._lock.release()
    assert isinstance(out, dict) and out["refused"] == "busy" and "busy" in out["message"]


# --- #303: engine-free tools run outside the engine lock -----------------------------------------------------


def test_engine_free_tools_are_real_tools(reg: Registry) -> None:
    """Every name in ENGINE_FREE_TOOLS is a tool the server registers, and each answers from the package's files."""
    mcp = build_server(reg)
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names >= hosted.ENGINE_FREE_TOOLS
    args = {
        "get_publication_outlook": {"conference": "IDWeek"},
        "choose_output_format": {"contribution": "empirical", "data_maturity": "frozen_dataset",
                                 "worked_examples": 1, "needs_methods_section": True},
    }  # fmt: skip
    assert set(args) == hosted.ENGINE_FREE_TOOLS
    for tool, kw in args.items():
        text = str(asyncio.run(mcp.call_tool(tool, kw)))
        assert "Something's wrong" not in text and "refused" not in text, tool


def test_an_engine_free_call_takes_no_engine_lock_and_never_waits_for_it(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=5.0), Metrics(frozenset({"choose_output_format"})))
    seen: list[bool] = []
    guard._lock.acquire()  # a data question holds the engine
    try:
        began = time.monotonic()
        out = guard("choose_output_format", lambda: (seen.append(guard._lock.locked()), "ok")[1], "csv")
        took = time.monotonic() - began
    finally:
        guard._lock.release()
    assert out == "ok" and took < 1.0 and seen == [True]  # answered while the lock was held by someone else
    assert guard._owner is None and not guard._free_owners  # took neither the lock nor kept its slot
    assert ("choose_output_format", "answered", "<1s") in guard.metrics.counts
    assert any(k[0] == "choose_output_format" for k in guard.metrics.shapes)  # counted as every call is


def test_a_slow_engine_free_call_does_not_hold_up_a_data_question(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path), Metrics())
    started = threading.Event()
    finish = threading.Event()

    def slow() -> str:
        started.set()
        finish.wait(5)
        return "format"

    t = threading.Thread(target=lambda: guard("choose_output_format", slow, "csv"))
    t.start()
    try:
        assert started.wait(5)
        began = time.monotonic()
        assert guard("get_series", lambda: "rows", "csv") == "rows"
        assert time.monotonic() - began < 1.0
    finally:
        finish.set()
        t.join()


def test_engine_free_calls_past_their_bound_are_busy(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path, engine_free_calls=1), Metrics(frozenset({"get_publication_outlook"})))
    started = threading.Event()
    finish = threading.Event()

    def slow() -> str:
        started.set()
        finish.wait(5)
        return "outlook"

    first: list[Any] = []
    t = threading.Thread(target=lambda: first.append(guard("get_publication_outlook", slow, "csv")))
    t.start()
    try:
        assert started.wait(5)
        out = guard("get_publication_outlook", lambda: "never", "json")
        assert guard("get_series", lambda: "rows", "csv") == "rows"  # the engine path is untouched
    finally:
        finish.set()
        t.join()
    assert isinstance(out, dict) and out["refused"] == "busy" and out["message"] == hosted.BUSY
    assert first == ["outlook"]
    assert ("get_publication_outlook", "refused:busy", "<1s") in guard.metrics.counts
    assert guard("get_publication_outlook", lambda: "again", "csv") == "again"  # the slot came back


def test_the_deadline_still_applies_to_an_engine_free_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosted, "GRACE_S", 0.1)
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=0.2, engine_free_calls=1), Metrics())
    finish = threading.Event()

    def bounded() -> str:
        deadline.cap(30.0)  # inside the call's deadline, as every tool body is
        time.sleep(0.3)
        deadline.cap(30.0)  # raises: the deadline has passed
        return "late"

    out = guard("choose_output_format", bounded, "csv")
    assert isinstance(out, str) and "more time than the hosted server allows" in out
    # The overrun body keeps its one slot until its thread ends (just after the answer); wait for it, or the next
    # call races it for the slot on a slow runner.
    for _ in range(100):
        if not guard._free_owners:
            break
        time.sleep(0.05)
    assert not guard._free_owners

    stuck = guard("choose_output_format", lambda: (finish.wait(5), "late")[1], "csv")  # ignores its deadline
    try:
        assert isinstance(stuck, str) and "more time than the hosted server allows" in stuck
        assert not guard.poisoned()  # it holds no engine, so data questions go on
        assert guard("get_series", lambda: "rows", "csv") == "rows"
        busy = guard("choose_output_format", lambda: "never", "json")  # it still holds its one slot
        assert isinstance(busy, dict) and busy["refused"] == "busy"
    finally:
        finish.set()
    for _ in range(50):
        if not guard._free_owners:
            break
        time.sleep(0.05)
    assert guard("choose_output_format", lambda: "ok", "csv") == "ok"


def test_stuck_engine_free_calls_show_in_healthz_and_trigger_restart_when_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosted, "GRACE_S", 0.05)
    now = [100.0]
    exited: list[bool] = []
    guard = CallGuard(
        cfg(tmp_path, tool_timeout_s=0.1, engine_free_calls=2, poisoned_exit_s=60.0),
        Metrics(),
        clock=lambda: now[0],
        exit_fn=lambda: exited.append(True),
    )
    finish = threading.Event()
    try:
        guard("choose_output_format", lambda: (finish.wait(5), "late")[1], "csv")
        st1 = guard.poison_status()
        assert st1["engine_free_stuck"] == 1
        assert not st1["poisoned"] and not exited
        # Second slot also hangs: all engine-free slots are now stuck; after poisoned_exit_s it triggers restart.
        guard("get_publication_outlook", lambda: (finish.wait(5), "late")[1], "csv")
        st2 = guard.poison_status()
        assert st2["engine_free_stuck"] == 2
        assert not st2["poisoned"] and not exited
        now[0] += 61.0
        guard.poison_status()
        assert exited == [True]
    finally:
        finish.set()


def test_live_retries_stop_at_the_call_deadline(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    """Live WHO reads retry up to RETRIES x FETCH_TIMEOUT_S; inside a call deadline they stop at the budget."""
    asked: list[float] = []

    def slow_fetch(url: str, *, allowed_hosts: Any, headers: Any, timeout: float) -> Any:
        asked.append(timeout)
        raise FetchRefused("timeout", "The publisher took too long to answer, so the fetch was stopped.")

    monkeypatch.setattr("health_data_registry.fetch.fetch", slow_fetch)
    get = crawl.fetcher(reg, sleep=lambda s: None, robots=False)
    with call_deadline(3.0), pytest.raises(DeadlineExceeded) as e:
        get("https://data.cdc.gov/resource/x.json")
    assert len(asked) == 2 and all(t <= 3.0 for t in asked)  # never the full 180 s per attempt
    assert "more time than the hosted server allows" in str(e.value)
    with pytest.raises(FetchRefused):  # outside a deadline the maintainers' retries are unchanged
        get("https://data.cdc.gov/resource/x.json")
    assert len(asked) == 2 + crawl.RETRIES
    with call_deadline(0.0), pytest.raises(DeadlineExceeded):
        deadline.cap(1.0)
    assert deadline.remaining() is None


def test_live_deadline_reaches_the_clinician_as_plain_words(tmp_path: Path) -> None:
    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    restricted = next((ds for ds in reg if not ds.entry.licence.redistribution), None)
    if restricted is None:
        pytest.skip("the synthetic registry has no restricted source")

    def get(url: str) -> RawFetch:
        raise DeadlineExceeded(200)

    eng = Engine(registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=True, getter=get)
    with pytest.raises(DeadlineExceeded):
        eng.manifest(restricted.id)
    assert "more time" in str(tools.refusal(DeadlineExceeded(200)))


def test_privacy_filter_withholds_library_text() -> None:
    rec = logging.LogRecord("mcp.server", logging.WARNING, __file__, 1, "bad input %s", (SECRET,), None)
    assert PrivacyFilter().filter(rec) and SECRET not in rec.getMessage()
    debug = logging.LogRecord("uvicorn.error", logging.DEBUG, __file__, 1, SECRET, None, None)
    assert not PrivacyFilter().filter(debug)
    ours = logging.LogRecord(hosted.METRICS_LOGGER, logging.INFO, __file__, 1, "counts %s", ("{}",), None)
    assert PrivacyFilter().filter(ours) and ours.getMessage() == "counts {}"


def test_cli_serve_http_reaches_the_hosted_server(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(hosted, "main", lambda host, port: seen.update(host=host, port=port))
    assert cli.main(["serve", "--http", "--port", "9999"]) == 0
    assert seen == {"host": "127.0.0.1", "port": 9999}  # local by default; the Space passes --host 0.0.0.0
    assert cli.main(["serve", "--http", "--host", "0.0.0.0"]) == 0  # noqa: S104
    assert seen == {"host": "0.0.0.0", "port": 7860}  # noqa: S104


def test_cache_dir_and_config_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("HDR_TOOL_TIMEOUT_S", "120")
    monkeypatch.delenv("HDR_HUB", raising=False)
    c = HostedConfig()
    assert c.cache == tmp_path / "c" and c.tool_timeout_s == 120 and c.hub_url == hosted.HOSTED_HUB
    monkeypatch.delenv("HDR_CACHE_DIR")
    assert str(hosted.default_cache_dir()).startswith(("/data", "/tmp"))  # noqa: S108
    assert hosted.latency_bucket(0.5) == "<1s" and hosted.latency_bucket(500) == ">120s"


def test_metrics_summary_holds_only_counters(caplog: pytest.LogCaptureFixture) -> None:
    m = Metrics(frozenset({"get_series", "get_rate"}))
    m.record("get_series", "answered", SECRET, 0.2)  # an answer has no kind, whatever is passed
    m.record("get_rate", "refused", "no_denominator", 3)
    m.record("get_rate", "refused", SECRET, 3)  # a code outside the enumeration: "other"
    m.record(
        SECRET, "failed", SECRET, 500
    )  # a tool outside the server's list, a fault outside the enumeration
    m.record("get_rate", "failed", "timeout", 40)
    with caplog.at_level(logging.INFO, logger=hosted.METRICS_LOGGER):
        m.flush()
    line = caplog.records[-1].getMessage()
    assert json.loads(line.split(": ", 1)[1]) == {
        "get_rate|failed:timeout|30-120s": 1, "get_rate|refused:no_denominator|1-5s": 1,
        "get_rate|refused:other|1-5s": 1, "get_series|answered|<1s": 1, "other|failed:error|>120s": 1,
    }  # fmt: skip
    assert SECRET not in line and not m.counts


@pytest.mark.parametrize("raw", ["0", "-5", "inf", "nan", "fast", "-inf"])
def test_a_limit_that_would_switch_itself_off_stops_the_server(
    raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sharp-edges: 0, negative, inf, nan or junk in the call deadline never reads as "no deadline"; the server
    won't start."""
    monkeypatch.setenv("HDR_TOOL_TIMEOUT_S", raw)
    with pytest.raises(
        ValueError, match=r"^HDR_TOOL_TIMEOUT_S must be a positive number; got .*Unset it to use 200\."
    ):
        HostedConfig()
    monkeypatch.setenv("HDR_TOOL_TIMEOUT_S", "0.5")
    assert HostedConfig().tool_timeout_s == 0.5


def test_pages_must_fit_under_the_result_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page budget above HDR_MAX_RESULT_CHARS is a bad setting (every page would be over what claude.ai takes):
    the server refuses to start. It refuses a setting, never an answer."""
    monkeypatch.delenv("HDR_PAGE_CHARS", raising=False)
    hosted.check_limits(cfg(tmp_path))  # the defaults: 120,000 per page under 140,000
    hosted.check_limits(cfg(tmp_path, max_result_chars=120_000))  # exactly the mark still fits
    with pytest.raises(
        ValueError, match=r"HDR_PAGE_CHARS \(120,000\) is above HDR_MAX_RESULT_CHARS \(119,999\)"
    ):
        hosted.check_limits(cfg(tmp_path, max_result_chars=119_999))
    monkeypatch.setenv("HDR_PAGE_CHARS", "1999")
    with pytest.raises(ValueError, match=r"at least 2,000; got '1999'"):
        hosted.check_limits(cfg(tmp_path))
    monkeypatch.setenv("HDR_PAGE_CHARS", "2000")
    hosted.check_limits(cfg(tmp_path))


def test_main_checks_the_limits_before_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_PAGE_CHARS", "1999")
    monkeypatch.setattr(hosted, "configure_logging", lambda: None)  # leave other tests' logging alone
    monkeypatch.setattr(
        hosted, "build_hosted", lambda *a, **k: pytest.fail("built a server past a bad setting")
    )
    with pytest.raises(ValueError, match="HDR_PAGE_CHARS must be a whole number"):
        hosted.main()


def test_uvicorn_speaks_asgi3_without_guessing() -> None:
    app = object()
    c = uvicorn_config(app, "127.0.0.1", 1, drain_s=12.5)
    assert c.timeout_graceful_shutdown == 13
    assert (c.interface, c.factory, c.access_log, c.log_config, c.server_header, c.proxy_headers) == (
        "asgi3", True, False, None, False, False
    )  # fmt: skip
    assert c.app() is app
    assert (c.host, c.port) == ("127.0.0.1", 1)


def test_a_stop_lets_the_call_in_flight_answer(
    tmp_path: Path, reg: Registry, hub_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redeploy's stop signal once ended the reply stream at once: 200 with an empty body."""
    started, release = threading.Event(), threading.Event()

    def slow(*_: Any, **__: Any) -> str:
        started.set()
        release.wait(10)
        return "THE ANSWER"

    monkeypatch.setattr(tools, "list_sources", slow)
    app, _ = build_hosted(cfg(tmp_path), reg, hub_engine)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_sources"}}
    got: list[str] = []
    with Running(app) as srv:
        headers = {"accept": "application/json, text/event-stream"}
        ask = threading.Thread(
            target=lambda: got.append(httpx2.post(srv.url + "/mcp", json=body, headers=headers).text)
        )
        ask.start()
        assert started.wait(10)
        srv.server.handle_exit(signal.SIGTERM, None)
        time.sleep(1.0)  # sse_starlette polls for a stop twice a second
        release.set()
        ask.join(10)
    assert "THE ANSWER" in got[0]


def test_no_listen_stream_is_served(tmp_path: Path, reg: Registry, hub_engine: Engine) -> None:
    """An open subscriptions/listen stream would hold up every stop for the whole wait."""
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen",
            "params": {"notifications": {"toolsListChanged": True}, "_meta": meta}}  # fmt: skip
    headers = {"accept": "application/json, text/event-stream", "mcp-protocol-version": version,
               "mcp-method": "subscriptions/listen"}  # fmt: skip
    app, _ = build_hosted(cfg(tmp_path), reg, hub_engine)
    with Running(app) as srv:
        got = httpx2.post(srv.url + "/mcp", json=body, headers=headers, timeout=5)  # ends at once
    assert "acknowledged" not in got.text and "Method not found" in got.text


def test_deadline_words_and_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    tail = (
        ", so it was stopped and no numbers are shown. The publisher or the data hub may be slow right now. Try "
        "again in a few minutes, or narrow the question: one condition, fewer places or fewer years."
    )
    head = "This question needed more time than the hosted server allows for one answer"
    assert str(DeadlineExceeded(200)) == head + " (200 seconds)" + tail
    assert str(DeadlineExceeded()) == head + tail
    assert DeadlineExceeded.code == "too_slow" and isinstance(DeadlineExceeded(), TimeoutError)
    now = [100.0]
    monkeypatch.setattr(deadline.time, "monotonic", lambda: now[0])
    with call_deadline(10.0):
        assert deadline.cap(30.0) == 10.0 and deadline.cap(4.0) == 4.0
        now[0] = 109.5  # half a second left: still worth one short attempt
        assert deadline.cap(30.0) == 0.5
        now[0] = 110.0  # exactly nothing left
        with pytest.raises(DeadlineExceeded):
            deadline.cap(30.0)
    assert deadline.cap(30.0) == 30.0


# --- #270: fail closed under an egress proxy -------------------------------------------------------------------


def test_no_proxy_starts_without_the_opt_in(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=hosted.METRICS_LOGGER):
        hosted.check_egress({})
        hosted.check_egress({PROXY_ENV: "   "})  # blank reads as unset, as fetch.py reads it
    assert not caplog.records
    with caplog.at_level(logging.WARNING, logger=hosted.METRICS_LOGGER):
        hosted.check_egress({hosted.PROXY_OPT_IN_ENV: "1"})  # the opt-in alone starts, but says it is stale
    assert any("the opt-in has nothing to vouch for" in r.getMessage() for r in caplog.records)


def test_proxy_without_the_opt_in_refuses_to_start_in_plain_words() -> None:
    """sharp-edges: under a proxy the private-address check is advisory, so the hosted server fails closed."""
    with pytest.raises(hosted.StartRefused) as e:
        hosted.check_egress({PROXY_ENV: "http://proxy.internal:3128"})
    message = str(e.value)
    assert message.startswith("The hosted server did not start: HDR_HTTPS_PROXY is set")
    assert "private or loopback address" in message
    assert "Next step: unset HDR_HTTPS_PROXY" in message
    assert "set HDR_PROXY_ENFORCES_ALLOWLIST to its host:port" in message
    assert "proxy.internal" not in message  # the refusal never echoes the proxy's address


PROXY = "http://proxy.internal:3128"
VOUCHED = "proxy.internal:3128"  # the opt-in names the proxy it vouches for (#273)


def _check_egress_refused(opt_in: str, caplog: pytest.LogCaptureFixture) -> tuple[str, list[str]]:
    with (
        caplog.at_level(logging.WARNING, logger=hosted.METRICS_LOGGER),
        pytest.raises(hosted.StartRefused) as e,
    ):
        hosted.check_egress({PROXY_ENV: PROXY, hosted.PROXY_OPT_IN_ENV: opt_in})
    return str(e.value), [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize(
    "opt_in",
    ["1", "0", "false", "yes", "true", "01", " proxy.internal:3128", "proxy.internal:3128 ", "proxy.internal",
     "http://proxy.internal:3128", "user@proxy.internal:3128", "proxy.internal:3128/x", "proxy.internal:http",
     ":3128"],
)  # fmt: skip
def test_an_opt_in_that_isnt_host_port_vouches_for_no_proxy(
    opt_in: str, caplog: pytest.LogCaptureFixture
) -> None:
    """sharp-edges (#273): a stale `=1`, a "true" or a near miss is read as not set, with a warning that names the
    expected form and never the value."""
    message, lines = _check_egress_refused(opt_in, caplog)
    assert message.startswith("The hosted server did not start: HDR_HTTPS_PROXY is set. That proxy")
    assert "proxy.internal" not in message
    assert any(
        "is not a host:port, so it is read as not set and vouches for no proxy" in line for line in lines
    )
    assert not any("proxy.internal" in line for line in lines)  # content-free: never the value it was given


@pytest.mark.parametrize("opt_in", ["proxy.internal:3129", "other.internal:3128", "proxy.internal:80"])
def test_an_opt_in_for_another_proxy_is_void(opt_in: str, caplog: pytest.LogCaptureFixture) -> None:
    """sharp-edges (#273): pointing HDR_HTTPS_PROXY at a new proxy voids the old declaration."""
    message, lines = _check_egress_refused(opt_in, caplog)
    assert "vouches for a different proxy, so it doesn't cover this one" in message
    assert "Next step: unset HDR_HTTPS_PROXY, or set HDR_PROXY_ENFORCES_ALLOWLIST to the host:port" in message
    assert "proxy.internal" not in message and opt_in not in message
    assert any("names a different proxy than HDR_HTTPS_PROXY" in line and "declaration is void" in line
               for line in lines)  # fmt: skip
    assert not any("declares that the proxy" in line for line in lines)


@pytest.mark.parametrize(
    ("proxy", "opt_in"),
    [(PROXY, VOUCHED), (PROXY, "PROXY.Internal:3128"), ("http://proxy.internal", "proxy.internal:80"),
     ("http://[::1]:3128", "[::1]:3128")],
)  # fmt: skip
def test_an_opt_in_naming_the_same_proxy_starts(
    proxy: str, opt_in: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=hosted.METRICS_LOGGER):
        hosted.check_egress({PROXY_ENV: proxy, hosted.PROXY_OPT_IN_ENV: opt_in})
    assert any(
        "HDR_PROXY_ENFORCES_ALLOWLIST declares that the proxy at" in r.getMessage() for r in caplog.records
    )


def test_proxy_with_the_opt_in_starts_and_says_so(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=hosted.METRICS_LOGGER):
        hosted.check_egress({PROXY_ENV: PROXY, hosted.PROXY_OPT_IN_ENV: VOUCHED})
    lines = [r.getMessage() for r in caplog.records]
    assert any(
        "HDR_PROXY_ENFORCES_ALLOWLIST declares that the proxy at proxy.internal:3128" in line
        and "HDR_EXTRA_CA_FILE (if set) is trusted for every publisher" in line
        for line in lines
    )


def test_the_opt_in_warning_survives_the_privacy_filter(log_stream: io.StringIO) -> None:
    """The warning is the one content line at start-up; the real handler must let it through whole."""
    hosted.check_egress({PROXY_ENV: PROXY, hosted.PROXY_OPT_IN_ENV: VOUCHED})
    out = log_stream.getvalue()
    assert "HDR_PROXY_ENFORCES_ALLOWLIST declares that the proxy at proxy.internal:3128" in out
    assert "details withheld" not in out


@pytest.mark.parametrize(
    "proxy",
    ["socks5://proxy.internal:1080", "http://user:pw@proxy.internal:3128", "http://:3128", "http://[x"],
)
def test_a_bad_proxy_address_with_the_opt_in_stops_the_server_at_start(proxy: str) -> None:
    """sharp-edges: a proxy fetch.py would refuse is refused at start-up, not at a clinician's first question."""
    with pytest.raises(hosted.StartRefused) as e:
        hosted.check_egress({PROXY_ENV: proxy, hosted.PROXY_OPT_IN_ENV: VOUCHED})
    message = str(e.value)
    assert message.startswith("The hosted server did not start: HDR_HTTPS_PROXY ")
    assert "Next step: set HDR_HTTPS_PROXY to http://host:port" in message
    assert "proxy.internal" not in message and "pw" not in message  # never echoes the address or credentials


def test_build_hosted_checks_the_egress_when_it_builds_the_live_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sharp-edges: an entry point that calls build_hosted directly still gets the egress check."""
    monkeypatch.setenv(PROXY_ENV, "http://proxy.internal:3128")
    monkeypatch.delenv(hosted.PROXY_OPT_IN_ENV, raising=False)
    with pytest.raises(hosted.StartRefused, match="HDR_HTTPS_PROXY is set"):
        hosted.build_hosted()


def test_main_refuses_a_proxy_before_building_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROXY_ENV, "http://proxy.internal:3128")
    monkeypatch.delenv(hosted.PROXY_OPT_IN_ENV, raising=False)
    monkeypatch.setattr(hosted, "configure_logging", lambda: None)  # leave other tests' logging alone
    monkeypatch.setattr(hosted, "build_hosted", lambda *a, **k: pytest.fail("built a server behind a proxy"))
    with pytest.raises(hosted.StartRefused):
        hosted.main()


def test_main_starts_behind_a_proxy_with_the_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROXY_ENV, PROXY)
    monkeypatch.setenv(hosted.PROXY_OPT_IN_ENV, VOUCHED)
    monkeypatch.setattr(hosted, "configure_logging", lambda: None)

    class Built(Exception):
        pass

    def build(*a: Any, **k: Any) -> Any:
        raise Built  # got past the egress check to building the server; stop before serving

    monkeypatch.setattr(hosted, "build_hosted", build)
    with pytest.raises(Built):
        hosted.main()


def test_cli_serve_http_prints_the_refusal_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(PROXY_ENV, "http://proxy.internal:3128")
    monkeypatch.delenv(hosted.PROXY_OPT_IN_ENV, raising=False)
    monkeypatch.setattr(hosted, "configure_logging", lambda: None)
    monkeypatch.setattr(hosted, "build_hosted", lambda *a, **k: pytest.fail("built a server behind a proxy"))
    assert cli.main(["serve", "--http"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("The hosted server did not start:") and "Traceback" not in err


def test_local_serve_is_unchanged_behind_a_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stdio server and the CLI fetches keep fetch.py's proxy mode (with its warning); only --http refuses."""
    from health_data_registry import server

    monkeypatch.setenv(PROXY_ENV, "http://proxy.internal:3128")
    monkeypatch.delenv(hosted.PROXY_OPT_IN_ENV, raising=False)
    called: list[bool] = []
    monkeypatch.setattr(server, "main", lambda: called.append(True))
    assert cli.main(["serve"]) == 0 and called == [True]


def test_cli_serve_http_prints_a_bad_limit_plainly_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hard rule 12: every startup refusal of serve --http is plain words, never a traceback."""
    monkeypatch.delenv(PROXY_ENV, raising=False)
    monkeypatch.delenv(hosted.PROXY_OPT_IN_ENV, raising=False)
    monkeypatch.setenv("HDR_PAGE_CHARS", "999")
    monkeypatch.setattr(hosted, "configure_logging", lambda: None)
    monkeypatch.setattr(
        hosted, "build_hosted", lambda *a, **k: pytest.fail("built a server past a bad setting")
    )
    assert cli.main(["serve", "--http"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("The hosted server did not start: HDR_PAGE_CHARS must be a whole number")
    assert "Traceback" not in err


# ------------------------------------------------- #716: no generic error from the middleware or the SDK's handler

_POST = {"type": "http", "path": "/mcp", "method": "POST", "headers": []}


def _through(app: Any) -> tuple[list[dict[str, Any]], BaseException | None]:
    """One POST to /mcp through HostedMiddleware around `app`: what was sent, and what was raised."""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    try:
        asyncio.run(hosted.HostedMiddleware(app)(dict(_POST), receive, send))
    except BaseException as e:  # what the server underneath would see
        return sent, e
    return sent, None


def _sends(messages: list[dict[str, Any]], then: BaseException | None = None) -> Any:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        for m in messages:
            await send(m)
        if then is not None:
            raise then

    return app


def test_a_failure_before_any_answer_is_worded_and_only_its_type_is_logged(log_stream: io.StringIO) -> None:
    sent, raised = _through(_sends([], RuntimeError(f"failed while reading {SECRET}")))
    assert raised is None and [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert sent[0]["status"] == 500
    assert json.loads(sent[1]["body"]) == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32603, "message": hosted.UNEXPECTED_FAILURE},
    }
    assert "RuntimeError" in log_stream.getvalue() and SECRET not in log_stream.getvalue()


def test_a_started_answer_and_a_streamed_one_are_left_as_they_are() -> None:
    stream = [
        {"type": "http.response.start", "status": 200, "headers": []},
        {"type": "http.response.body", "body": b"one", "more_body": True},
        {"type": "http.response.body", "body": b"two", "more_body": False},
    ]
    assert _through(_sends(stream)) == (stream, None)
    boom = RuntimeError("late")
    assert _through(_sends(stream[:2], boom)) == (stream[:2], boom)
    other = [
        {"type": "http.response.start", "status": 500, "headers": []},
        {
            "type": "http.response.body",
            "body": b'{"error": {"message": "Error handling POST request, and more"}}',
        },
    ]
    assert _through(_sends(other)) == (other, None)  # only the SDK's exact message is replaced


@pytest.mark.parametrize(
    "gone",
    [ClientDisconnect(), BaseExceptionGroup("g", [ClientDisconnect()]), asyncio.CancelledError()],
    ids=["disconnect", "grouped", "cancelled"],
)
def test_a_cancelled_call_or_a_client_that_left_is_not_swallowed(gone: BaseException) -> None:
    sent, raised = _through(_sends([], gone))
    assert sent == [] and raised is gone


def test_the_sdks_own_post_500_is_worded(
    tmp_path: Path, reg: Registry, hub_engine: Engine, log_stream: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The SDK's handler answers its own failure; this also fails if the SDK changes that answer's message."""

    async def boom(*_: object) -> bool:
        raise RuntimeError(f"failed while reading {SECRET}")

    monkeypatch.setattr(StreamableHTTPServerTransport, "_validate_accept_header", boom)
    app, _ = build_hosted(cfg(tmp_path), reg, hub_engine)
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with Running(app) as srv:
        r = httpx2.post(srv.url + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)
    assert r.status_code == 500 and r.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32603, "message": hosted.UNEXPECTED_FAILURE},
    }
    assert int(r.headers["content-length"]) == len(r.content)
    assert SECRET not in r.text and SECRET not in log_stream.getvalue()
