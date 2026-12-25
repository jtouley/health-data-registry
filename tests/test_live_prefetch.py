"""prefetched_live: a question's live sources are read from their publishers at the same time, each bounded.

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

from health_data_registry import deadline
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Dataset, Registry, load_registry
from tests.michigan_models_helpers import read_live

WHO = ("who_gho_hiv_incidence", "who_gho_tb_incidence")  # one publisher host
DETROIT = "detroit_dhd_epi_annual"
AHEAD = "ahead_ehe_indicators"


@pytest.fixture(scope="module")
def reg() -> Registry:
    # No source read live with the browser is left in the catalog, so a dashboard with its private store taken out
    # stands in for one.
    return read_live(load_registry(), DETROIT)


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


def prefetch(eng: Engine, datasets: list[Dataset]) -> dict[str, Exception]:
    """Read them as a question does; the failures as the question's body saw them (forgotten once it ends)."""
    with eng.prefetched_live(datasets):
        return dict(eng._prefetch_refused)


def test_publishers_on_different_hosts_are_read_at_the_same_time(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers(seconds=0.0)
    met = threading.Barrier(3, timeout=10)  # every read waits here: it passes only if all three run at once
    inner = pub.__call__
    eng = engine(reg, monkeypatch, lambda ds, fallback=None: (met.wait(), inner(ds))[1])
    assert prefetch(eng, sources(reg, DETROIT, AHEAD, WHO[0])) == {}
    assert sorted(eng._live) == sorted([DETROIT, AHEAD, WHO[0]])


def test_one_hosts_sources_are_read_one_after_another(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(seconds=0.1)
    eng = engine(reg, monkeypatch, pub)
    prefetch(eng, sources(reg, *WHO, DETROIT))
    assert set(eng._live) == {*WHO, DETROIT}
    assert pub.most_per_host[reg.get(WHO[0]).entry.source.host] == 1  # never two reads of one host at once


def test_one_source_is_left_to_its_own_read(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers()
    eng = engine(reg, monkeypatch, pub)
    prefetch(eng, sources(reg, WHO[0], "cdc_nndss_weekly"))  # one live source; a hub source isn't read here
    assert pub.read == [] and eng._live == {}


def test_nothing_is_read_live_when_reading_live_is_off(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers()
    eng = engine(reg, monkeypatch, pub)
    eng.fetch_at_run_time = False
    prefetch(eng, sources(reg, DETROIT, AHEAD))
    assert pub.read == []


def test_one_sources_unexpected_error_is_its_own(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    """code-review 2: an error that isn't a refusal stays that source's; the others still answer."""
    pub = Publishers(seconds=0.01)

    def read(ds: Dataset, fallback: str | None = None) -> object:
        if ds.id == AHEAD:
            raise KeyError("a page scope this source can't build")
        return pub(ds)

    eng = engine(reg, monkeypatch, read)
    with eng.prefetched_live(sources(reg, DETROIT, AHEAD)):
        assert set(eng._live) == {DETROIT} and isinstance(eng._prefetch_refused[AHEAD], KeyError)
        with pytest.raises(KeyError):
            eng._obtain(reg.get(AHEAD))  # each tool's per-source handling words it beside the others' rows


def test_sources_sharing_a_host_or_the_browser_get_one_worker(reg: Registry) -> None:
    """sharp-edges 3 and 5: any shared host (spelled as the network sees it) and every browser read share one
    worker, so no host is read twice at once and the server runs one browser at a time."""
    from dataclasses import replace

    from health_data_registry.query import _one_worker_each

    detroit, ahead, who = reg.get(DETROIT), reg.get(AHEAD), reg.get(WHO[0])
    dotted = replace(
        who,
        entry=who.entry.model_copy(
            update={
                "source": who.entry.source.model_copy(update={"host": who.entry.source.host.upper() + "."})
            }
        ),
    )
    browser = replace(
        ahead,
        entry=ahead.entry.model_copy(
            update={"source": ahead.entry.source.model_copy(update={"browser": True})}
        ),
    )
    groups = _one_worker_each([detroit, who, dotted, browser])
    assert sorted(sorted(d.id for d in g) for g in groups) == sorted(
        [sorted([DETROIT, AHEAD]), [WHO[0], WHO[0]]]
    )


def test_the_calls_own_deadline_running_out_is_raised(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(slow=frozenset({DETROIT, AHEAD}))
    eng = engine(reg, monkeypatch, pub)
    with deadline.call_deadline(0.3), pytest.raises(deadline.DeadlineExceeded):
        prefetch(eng, sources(reg, DETROIT, AHEAD))
    assert eng._prefetch_refused == {} and eng._live == {}  # nothing read for this call is kept


def test_the_hosted_server_prefetches_sources_that_have_not_passed(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No question set holds a source back (ADR 0027)."""
    pub = Publishers(seconds=0.01)
    eng = engine(reg, monkeypatch, pub, hosted=True)
    prefetch(eng, sources(reg, DETROIT, AHEAD))
    assert set(pub.read) == {DETROIT, AHEAD}


def test_a_failure_never_outlives_its_question(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    """code-review 1, sharp-edges 1: a failure the question's body didn't reach is forgotten when it ends, so a
    later question about that source reads the publisher afresh."""
    pub = Publishers(seconds=0.01)

    def read(ds: Dataset, fallback: str | None = None) -> object:
        if ds.id == DETROIT and not pub.read:
            raise QueryRefused("publisher_unreachable", "The publisher could not be reached.")
        return pub(ds)

    eng = engine(reg, monkeypatch, read)
    with eng.prefetched_live(sources(reg, DETROIT, AHEAD)):
        assert DETROIT in eng._prefetch_refused  # the body ends without reading it
    assert eng._prefetch_refused == {}
    eng._obtain(reg.get(DETROIT))  # read afresh, not refused from memory
    assert DETROIT in pub.read


def test_a_failure_beside_the_calls_own_deadline_is_not_kept(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sharp-edges 1's mixed case: one source fails while another runs into the call's own deadline. The call stops,
    nothing read or failed for it is kept, and a later read of the first reaches the publisher."""
    pub = Publishers(seconds=0.01, slow=frozenset({AHEAD}))
    refused_once: list[str] = []

    def read(ds: Dataset, fallback: str | None = None) -> object:
        if ds.id == DETROIT and not refused_once:
            refused_once.append(ds.id)
            raise QueryRefused("publisher_unreachable", "The publisher could not be reached.")
        return pub(ds)

    eng = engine(reg, monkeypatch, read)
    with deadline.call_deadline(0.3), pytest.raises(deadline.DeadlineExceeded):
        prefetch(eng, sources(reg, DETROIT, AHEAD, WHO[0]))
    assert eng._prefetch_refused == {} and eng._live == {}  # WHO[0] was read, yet not kept: the call stopped
    with deadline.call_deadline(30):
        eng._obtain(reg.get(DETROIT))
    assert DETROIT in pub.read


def test_reads_have_no_limit_but_the_calls_deadline(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    """The maintainer's decisions of 12 Dec 2026: no per-read cap and no worker threshold. Every host is read at
    once, and a read takes what it needs within the call's deadline."""
    pub = Publishers(seconds=0.3)
    eng = engine(reg, monkeypatch, pub)
    with deadline.call_deadline(30):
        assert prefetch(eng, sources(reg, DETROIT, AHEAD, WHO[0])) == {}
    assert set(eng._live) == {DETROIT, AHEAD, WHO[0]}
    assert not hasattr(eng, "live_read_s") and not hasattr(eng, "live_workers")
