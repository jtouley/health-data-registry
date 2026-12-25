"""A call's budget runs from when its request arrived (#864)."""

from __future__ import annotations

import time
from pathlib import Path

from health_data_registry import deadline
from health_data_registry.hosted import CallGuard, Metrics
from tests.hosted_helpers import cfg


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
