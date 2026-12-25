"""A call's budget runs from when its request arrived (#864), and no call blocks the event loop (#865)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import deadline, tools
from health_data_registry.hosted import CallGuard, Metrics
from health_data_registry.registry import Registry, load_registry
from health_data_registry.server import build_server
from tests.hosted_helpers import cfg


@pytest.fixture(scope="module")
def whole() -> Registry:
    return load_registry()


def test_a_call_whose_time_ran_out_before_its_turn_is_never_run(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=0.1), Metrics())
    ran: list[str] = []
    with deadline.arriving():
        time.sleep(0.15)  # every worker thread was taken for this long
        out = guard("q", lambda: ran.append("x") or "x", "json")
    assert isinstance(out, dict) and out["refused"] == "busy" and ran == []
    assert guard("q", lambda: "x", "csv") == "x"  # outside a request, the budget starts at the call


def test_the_wait_for_the_engine_gets_only_what_is_left(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=1.0), Metrics())
    assert guard._lock.acquire()  # another call holds the engine
    try:
        with deadline.arriving():
            time.sleep(0.8)
            start = time.monotonic()
            out = guard("q", lambda: "x", "json")
        assert isinstance(out, dict) and out["refused"] == "busy"
        assert time.monotonic() - start < 0.7  # about 0.2 s left, not the whole budget again
    finally:
        guard._lock.release()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("list_sources", {}), ("no_such_tool", {}), ("list_sources", {"nope": 1})],
)
def test_every_call_reaches_the_guard_off_the_loop_with_its_arrival(
    whole: Registry, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    monkeypatch.setattr(tools, "list_sources", lambda *a, **k: "ran")
    loop_ran = threading.Event()
    seen: list[tuple[bool, float | None]] = []

    def guard(name: str, fn: Any, fmt: Any) -> Any:
        # Waits for the event loop, which can only move if this isn't running on it.
        seen.append((loop_ran.wait(5), deadline.arrived_at()))
        return "answered"

    server = build_server(whole, guard=guard)

    async def both() -> float:
        before = time.monotonic()
        call = asyncio.ensure_future(server.call_tool(tool, arguments))
        await asyncio.sleep(0.05)
        loop_ran.set()
        await call
        return before

    before = asyncio.run(both())
    [(loop_moved, arrived)] = seen
    assert loop_moved and arrived is not None and before <= arrived < before + 1
