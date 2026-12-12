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


def test_at_most_live_workers_hosts_are_read_at_once(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(seconds=0.1)
    eng = engine(reg, monkeypatch, pub, live_workers=2)
    prefetch(eng, sources(reg, DETROIT, AHEAD, WHO[0]))
    assert set(eng._live) == {DETROIT, AHEAD, WHO[0]} and pub.most <= 2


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


def test_a_slow_publisher_is_left_out_with_its_own_refusal_and_the_others_answer(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers(seconds=0.05, slow=frozenset({DETROIT}))
    eng = engine(reg, monkeypatch, pub, live_read_s=0.3)
    with deadline.call_deadline(30), eng.prefetched_live(sources(reg, DETROIT, AHEAD)):
        assert set(eng._live) == {AHEAD}
        refused = eng._prefetch_refused[DETROIT]
        assert isinstance(refused, QueryRefused) and refused.code == "publisher_too_slow"
        assert "couldn't be read within the 1 second one source has" in str(refused)
        assert "other sources are not affected" in str(refused)
        # The refusal reaches the source's own read once, as any live source that couldn't be read does.
        with pytest.raises(QueryRefused) as e:
            eng._obtain(reg.get(DETROIT))
        assert e.value.code == "publisher_too_slow" and DETROIT not in eng._prefetch_refused


def test_a_refusal_never_outlives_its_question(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    """code-review 1, sharp-edges 1: a refusal the question's body didn't reach is forgotten when it ends, so a
    later question about that source reads the publisher afresh."""
    pub = Publishers(seconds=0.05, slow=frozenset({DETROIT}))
    eng = engine(reg, monkeypatch, pub, live_read_s=0.3)
    with deadline.call_deadline(30), eng.prefetched_live(sources(reg, DETROIT, AHEAD)):
        assert DETROIT in eng._prefetch_refused  # the body ends without reading it
    assert eng._prefetch_refused == {}
    pub.slow = frozenset()
    eng._obtain(reg.get(DETROIT))  # read afresh, not refused from memory
    assert DETROIT in pub.read


def test_a_refusal_beside_the_calls_own_deadline_is_not_kept(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sharp-edges 1's mixed case: DETROIT is refused on its own share while, on WHO's host, the second source starts
    with less than a share left and runs into the call's own deadline. The call stops, nothing read or refused for it
    is kept, and a later read of DETROIT reaches the publisher."""
    pub = Publishers(seconds=0.25, slow=frozenset({WHO[1], DETROIT}))
    eng = engine(reg, monkeypatch, pub, live_read_s=0.3)
    with deadline.call_deadline(0.5), pytest.raises(deadline.DeadlineExceeded):
        prefetch(eng, sources(reg, *WHO, DETROIT))
    assert WHO[0] in pub.read  # read, yet not kept: the call stopped
    assert eng._prefetch_refused == {} and eng._live == {}
    pub.slow = frozenset()
    with deadline.call_deadline(30):
        eng._obtain(reg.get(DETROIT))  # under a fresh deadline: read, not a replayed refusal
    assert DETROIT in pub.read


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


def test_a_silent_host_costs_one_read_not_one_per_source(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """code-review 4: once a host's source is too slow, its other sources are left out without a read."""
    pub = Publishers(seconds=0.01, slow=frozenset(WHO))
    eng = engine(reg, monkeypatch, pub, live_read_s=0.3)
    with deadline.call_deadline(30):
        start = time.monotonic()
        got = prefetch(eng, sources(reg, *WHO, AHEAD))
        assert time.monotonic() - start < 5  # one read's share for the silent host, not two
    assert set(eng._live) == {AHEAD} and set(got) == set(WHO)
    first, second = (got[i] for i in WHO)
    assert {getattr(first, "code", ""), getattr(second, "code", "")} == {"publisher_too_slow"}
    assert any("wasn't asked for this answer either" in str(e) for e in (first, second))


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


def test_outside_a_deadline_reads_are_not_cut_short(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(seconds=0.3)
    eng = engine(reg, monkeypatch, pub, live_read_s=0.05)  # stdio and the CLI: reads keep their own timeouts
    prefetch(eng, sources(reg, DETROIT, AHEAD))
    assert set(eng._live) == {DETROIT, AHEAD}


def test_the_calls_own_deadline_running_out_is_raised(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    pub = Publishers(slow=frozenset({DETROIT, AHEAD}))
    eng = engine(reg, monkeypatch, pub, live_read_s=60)
    with deadline.call_deadline(0.3), pytest.raises(deadline.DeadlineExceeded):
        prefetch(eng, sources(reg, DETROIT, AHEAD))
    assert eng._prefetch_refused == {} and eng._live == {}  # nothing read for this call is kept


def test_a_dataset_the_hosted_server_does_not_serve_is_not_read(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = Publishers()
    eng = engine(reg, monkeypatch, pub, require_live=True)
    prefetch(eng, [ds for ds in sources(reg, DETROIT, AHEAD, *WHO) if not ds.golive.served_hosted])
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


def test_the_hosted_server_checks_the_bounds_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """code-review 3, sharp-edges 2: a bad bound stops the hosted server in plain words before any question."""
    from health_data_registry import hosted
    from health_data_registry.query import live_bounds

    monkeypatch.setenv("HDR_LIVE_WORKERS", "1.5")
    with pytest.raises(ValueError, match="^HDR_LIVE_WORKERS must be a whole number"):
        live_bounds()
    monkeypatch.setattr(hosted, "check_egress", lambda: None)
    monkeypatch.setattr(hosted, "configure_logging", lambda: None)
    with pytest.raises(
        hosted.StartRefused, match="^The hosted server did not start: HDR_LIVE_WORKERS must be"
    ):
        hosted.main()
