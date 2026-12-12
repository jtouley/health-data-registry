"""prefetch_live: a question's live sources are read from their publishers at the same time, each bounded.

The publisher read itself (Engine._fetch_live) is stubbed: these tests are about the scheduling, the bounds and how a
refusal reaches the source's own read, not about any adapter.
"""

from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import deadline, limits
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Dataset, Registry, load_registry

WHO = ("who_gho_hiv_incidence", "who_gho_tb_incidence")  # one publisher host
DETROIT = "detroit_dhd_epi_annual"
AHEAD = "ahead_ehe_indicators"


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry()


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


def test_publishers_on_different_hosts_are_read_at_the_same_time(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers(seconds=0.3)
    eng = engine(reg, monkeypatch, pub)
    start = time.monotonic()
    eng.prefetch_live(sources(reg, DETROIT, AHEAD, WHO[0]))
    took = time.monotonic() - start
    assert sorted(eng._live) == sorted([DETROIT, AHEAD, WHO[0]]) and pub.most == 3
    assert took < 0.8  # about one read's time, not three


def test_one_hosts_sources_are_read_one_after_another(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(seconds=0.1)
    eng = engine(reg, monkeypatch, pub)
    eng.prefetch_live(sources(reg, *WHO, DETROIT))
    assert set(eng._live) == {*WHO, DETROIT}
    assert pub.most_per_host[reg.get(WHO[0]).entry.source.host] == 1  # never two reads of one host at once


def test_at_most_live_workers_hosts_are_read_at_once(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(seconds=0.1)
    eng = engine(reg, monkeypatch, pub, live_workers=2)
    eng.prefetch_live(sources(reg, DETROIT, AHEAD, WHO[0]))
    assert set(eng._live) == {DETROIT, AHEAD, WHO[0]} and pub.most <= 2


def test_one_source_is_left_to_its_own_read(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers()
    eng = engine(reg, monkeypatch, pub)
    eng.prefetch_live(
        sources(reg, WHO[0], "cdc_nndss_weekly")
    )  # one live source; a hub source isn't read here
    assert pub.read == [] and eng._live == {}


def test_nothing_is_read_live_when_reading_live_is_off(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers()
    eng = engine(reg, monkeypatch, pub)
    eng.fetch_at_run_time = False
    eng.prefetch_live(sources(reg, DETROIT, AHEAD))
    assert pub.read == []


def test_a_slow_publisher_is_left_out_with_its_own_refusal_and_the_others_answer(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers(seconds=0.05, slow=frozenset({DETROIT}))
    eng = engine(reg, monkeypatch, pub, live_read_s=0.3)
    with deadline.call_deadline(30):
        start = time.monotonic()
        eng.prefetch_live(sources(reg, DETROIT, AHEAD))
        assert time.monotonic() - start < 5  # bounded by the read's share, not the call's 30 s
        assert set(eng._live) == {AHEAD}
        refused = eng._prefetch_refused[DETROIT]
        assert refused.code == "publisher_too_slow" and "didn't answer within 1 second for" in str(refused)
        assert "other sources are not affected" in str(refused)
        # The refusal reaches the source's own read once, as any live source that couldn't be read does.
        with pytest.raises(QueryRefused) as e:
            eng._obtain(reg.get(DETROIT))
        assert e.value.code == "publisher_too_slow" and DETROIT not in eng._prefetch_refused


def test_outside_a_deadline_reads_are_not_cut_short(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(seconds=0.3)
    eng = engine(reg, monkeypatch, pub, live_read_s=0.05)  # stdio and the CLI: reads keep their own timeouts
    eng.prefetch_live(sources(reg, DETROIT, AHEAD))
    assert set(eng._live) == {DETROIT, AHEAD}


def test_the_calls_own_deadline_running_out_is_raised(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(slow=frozenset({DETROIT, AHEAD}))
    eng = engine(reg, monkeypatch, pub, live_read_s=60)
    with deadline.call_deadline(0.3), pytest.raises(deadline.DeadlineExceeded):
        eng.prefetch_live(sources(reg, DETROIT, AHEAD))
    assert eng._prefetch_refused == {}


def test_a_dataset_the_hosted_server_does_not_serve_is_not_read(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers()
    eng = engine(reg, monkeypatch, pub, require_live=True)
    eng.prefetch_live([ds for ds in sources(reg, DETROIT, AHEAD, *WHO) if not ds.golive.served_hosted])
    assert pub.read == []


@pytest.mark.parametrize(
    ("name", "raw"), [("HDR_LIVE_READ_S", "0"), ("HDR_LIVE_READ_S", "nan"), ("HDR_LIVE_WORKERS", "1.5")]
)
def test_a_bound_that_would_switch_itself_off_is_refused(
    name: str, raw: str, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, raw)
    eng = Engine(registry=reg, lake=Path(tempfile.mkdtemp()), hub=None)  # building it reads no bound
    with pytest.raises(ValueError, match=f"^{name} must be"):
        eng.live_bounds()


def test_the_bounds_come_from_the_config_and_the_environment(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HDR_LIVE_READ_S", raising=False)
    monkeypatch.delenv("HDR_LIVE_WORKERS", raising=False)
    eng = Engine(registry=reg, lake=Path(tempfile.mkdtemp()), hub=None)
    config = limits.live_reads()  # control_plane/limits.yaml (hard rule 16)
    assert (eng.live_read_s, eng.live_workers) == (None, None)  # read only when first needed
    assert eng.live_bounds() == (config.read_s, config.workers)
    monkeypatch.setenv("HDR_LIVE_READ_S", "45")
    monkeypatch.setenv("HDR_LIVE_WORKERS", "2")
    eng = Engine(registry=reg, lake=Path(tempfile.mkdtemp()), hub=None)
    assert eng.live_bounds() == (45.0, 2)
