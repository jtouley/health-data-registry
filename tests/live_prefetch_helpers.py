"""Stand-ins for publishers and an engine for the prefetched_live tests (test_live_prefetch.py,
test_private_prefetch.py)."""

from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import deadline
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry

WHO = ("who_gho_hiv_incidence", "who_gho_tb_incidence")  # one publisher host
DETROIT = "detroit_dhd_epi_annual"
AHEAD = "ahead_ehe_indicators"


class Publishers:
    """Stands in for every publisher: records who is being read at once, per host and overall."""

    def __init__(self, seconds: float = 0.2, slow: frozenset[str] = frozenset()) -> None:
        self.seconds = seconds
        self.slow = slow  # sources that never answer (they stop only at the deadline)
        self.lock = threading.Lock()
        self.now: dict[str, int] = {}
        self.most_per_host: dict[str, int] = {}
        self.most = 0
        self.read: list[str] = []

    def __call__(self, ds: Dataset, fallback: str | None = None) -> object:
        host = ds.entry.source.host
        with self.lock:
            self.now[host] = self.now.get(host, 0) + 1
            self.most_per_host[host] = max(self.most_per_host.get(host, 0), self.now[host])
            self.most = max(self.most, sum(self.now.values()))
        try:
            end = time.monotonic() + (1e9 if ds.id in self.slow else self.seconds)
            while time.monotonic() < end:
                deadline.check()  # as every fetch does: it stops when its budget runs out
                time.sleep(0.01)
            with self.lock:
                self.read.append(ds.id)
            return f"table of {ds.id}"
        finally:
            with self.lock:
                self.now[host] -= 1


def engine(reg: Registry, monkeypatch: pytest.MonkeyPatch, pub: Publishers, **kw: Any) -> Engine:
    eng = Engine(registry=reg, lake=Path(tempfile.mkdtemp()), hub=None, fetch_at_run_time=True, **kw)
    monkeypatch.setattr(eng, "_fetch_live", pub)
    monkeypatch.setattr(eng, "_reconnect", lambda: None)  # the stubbed tables are never attached
    return eng


def sources(reg: Registry, *ids: str) -> list[Dataset]:
    return [reg.get(i) for i in ids]
