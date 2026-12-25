"""The answering harness for go-live runs: an MCP stdio client that logs every tool call it makes.

The answerer in a go-live run (eval/README.md, "Go-live runs") is an agent that sees only the questions and the MCP
server. It reaches the server through this harness, as a physician's client would, and nothing else: the harness
starts the real stdio server (`uv run --no-sync health-data-registry serve` in `--server-dir`, as eval/drive.py
does), runs the calls, and appends one JSON record per call to `--log`, with the full response. The evaluator
later reads that log in full.

    python -m eval.mcp_harness --server-dir . --log run/calls.jsonl tools
        the server's instructions and every tool with its description and input schema (logged as a "tools" record)
    python -m eval.mcp_harness --server-dir . --log run/calls.jsonl call <tool> '<json arguments>' [--question <id>]
        one tool call; prints the tool's text and logs it
    python -m eval.mcp_harness --server-dir . --log run/calls.jsonl batch calls.json [--question <id>]
        several calls in one server session: a JSON list of {"tool": ..., "args": {...}}

Each record: `seq` (one more than the last record in the log), `question` (the id the answerer is working on, when
given), `tool`, `args`, `is_error`, `result` (the text the tool returned), `seconds`, `at` (UTC), `server_commit`
and `server_dirty` (the checkout had uncommitted changes: eval/golive_run.py then refuses to record the run). The log is only appended to. The server gets the same environment eval/drive.py gives it
(`HDR_*` and the proxy and CA settings, never an API key).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio

from .drive import list_all_tools, result_text, server_commit, server_env, stdio_connect


class HarnessError(Exception):
    """A plain message for the answerer; the harness stops without logging a partial record."""


def next_seq(log: Path) -> int:
    if not log.is_file():
        return 1
    lines = [x for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
    return len(lines) + 1


def append(log: Path, record: Mapping[str, Any]) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n")


def parse_calls(text: str) -> list[tuple[str, dict[str, Any]]]:
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise HarnessError('the calls file must be a JSON list of {"tool": ..., "args": {...}}') from e
    if not isinstance(doc, list) or not all(
        isinstance(c, dict) and isinstance(c.get("tool"), str) for c in doc
    ):
        raise HarnessError('the calls file must be a JSON list of {"tool": ..., "args": {...}}')
    out = []
    for c in doc:
        args = c.get("args") or {}
        if not isinstance(args, dict):
            raise HarnessError(f"the arguments of {c['tool']} must be a JSON object")
        out.append((str(c["tool"]), args))
    return out


async def session_run(
    server_dir: Path,
    log: Path,
    calls: Sequence[tuple[str, dict[str, Any]]],
    *,
    question: str | None,
    list_tools: bool = False,
    env: Mapping[str, str] | None = None,
    transport: Any = None,
) -> list[str]:
    """Run `calls` (or list the tools) in one server session; log each; return the texts the answerer sees."""
    commit, dirty = server_commit(server_dir)
    shown: list[str] = []
    with (log.parent / "server.log").open("a", encoding="utf-8") as errlog:
        async with stdio_connect(server_dir, server_env(env or os.environ), errlog, transport=transport) as (
            session,
            name,
            instructions,
        ):
            if list_tools:
                tools = await list_all_tools(session)
                listing = {
                    "server": name,
                    "instructions": instructions or "",
                    "tools": [
                        {
                            "name": t.name,
                            "description": t.description or "",
                            "input_schema": dict(t.input_schema),
                        }
                        for t in tools
                    ],
                }
                text = json.dumps(listing, indent=1, ensure_ascii=False)
                append(log, {"seq": next_seq(log), "question": question, "tool": "__tools__", "args": {},
                             "is_error": False, "result": text, "seconds": 0.0,
                             "at": datetime.now(UTC).isoformat(timespec="seconds"), "server_commit": commit,
                             "server_dirty": dirty})  # fmt: skip
                shown.append(text)
            for tool, args in calls:
                started = time.monotonic()
                result = await session.call_tool(tool, args)
                text = result_text(result)
                append(
                    log,
                    {
                        "seq": next_seq(log),
                        "question": question,
                        "tool": tool,
                        "args": args,
                        "is_error": bool(result.is_error),
                        "result": text,
                        "seconds": round(time.monotonic() - started, 3),
                        "at": datetime.now(UTC).isoformat(timespec="seconds"),
                        "server_commit": commit,
                        "server_dirty": dirty,
                    },
                )
                shown.append(f"### {tool} {json.dumps(args, ensure_ascii=False)}\n{text}")
    return shown


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m eval.mcp_harness", description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--server-dir", type=Path, required=True, help="a git checkout of the server, after uv sync"
    )
    p.add_argument("--log", type=Path, required=True, help="the JSONL call log (appended to)")
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tools", help="the server's instructions and tools")
    t.add_argument("--question", default=None)
    c = sub.add_parser("call", help="one tool call")
    c.add_argument("tool")
    c.add_argument("args", nargs="?", default="{}", help="the arguments as a JSON object")
    c.add_argument("--question", default=None, help="the question id this call is for")
    b = sub.add_parser("batch", help="several calls in one session, from a JSON file")
    b.add_argument("calls", type=Path)
    b.add_argument("--question", default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        if a.cmd == "tools":
            calls: list[tuple[str, dict[str, Any]]] = []
        elif a.cmd == "call":
            calls = parse_calls(json.dumps([{"tool": a.tool, "args": json.loads(a.args)}]))
        else:
            calls = parse_calls(a.calls.read_text(encoding="utf-8"))
        shown = anyio.run(
            lambda: session_run(a.server_dir, a.log, calls, question=a.question, list_tools=a.cmd == "tools")
        )
    except (HarnessError, ValueError, OSError) as e:
        print(f"harness: {e}", file=sys.stderr)
        return 1
    print("\n\n".join(shown))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
