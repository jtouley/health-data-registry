"""Another process holding a host's crawl lock. Started with spawn, never a fork of the pytest worker, which can be
too large for the runner to copy (os.fork: "Cannot allocate memory")."""

from __future__ import annotations

import contextlib
import multiprocessing
from collections.abc import Iterator
from multiprocessing.context import SpawnProcess
from pathlib import Path
from typing import Any

from health_data_registry.access import HostLock


def _hold(host: str, path: str, ready: Any, done: Any) -> None:
    lock = HostLock(host, Path(path))
    ready.set()
    done.wait(30)
    lock.release()


@contextlib.contextmanager
def holding(host: str, path: Path) -> Iterator[SpawnProcess]:
    """A second process that holds `host`'s lock at `path` until the block ends (or the test kills it)."""
    ctx = multiprocessing.get_context("spawn")
    ready, done = ctx.Event(), ctx.Event()
    p = ctx.Process(target=_hold, args=(host, str(path), ready, done))
    p.start()
    try:
        assert ready.wait(30), "the second process never took the lock"
        yield p
    finally:
        if p.is_alive():  # setting an event a killed process was waiting on would hang
            done.set()
        p.join(30)
