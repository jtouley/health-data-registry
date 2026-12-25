"""prefetched_live and private stores : a question's stores are read side by side, one
failing store is its own, a store's live fallback is read with the publishers, and the call's deadline holds.

The store and publisher reads are stubbed: these tests are about the scheduling.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from health_data_registry import deadline
from health_data_registry.query import QueryRefused
from health_data_registry.registry import Dataset, Registry, load_registry
from tests.live_prefetch_helpers import AHEAD, DETROIT, Publishers, engine, sources


@pytest.fixture(scope="module")
def whole_registry() -> Registry:
    return load_registry()


@pytest.fixture(scope="module")
def stores(whole_registry: Registry) -> list[str]:
    """Two private-store sources whose stores hold rows (no live fallback)."""
    ids = sorted(d.id for d in whole_registry if d.entry.tier == "private" and not d.entry.models_in_memory)
    return ids[:2]


def reads(monkeypatch: pytest.MonkeyPatch, eng: Any, read: Any) -> None:
    monkeypatch.setattr(eng, "_read_private", read)


def unreachable(ds: Dataset) -> None:
    raise QueryRefused("private_store_unavailable", "That store can't be reached.")


def engine_without_stores(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An engine whose private stores can't be reached, and whose publishers answer at once."""
    eng = engine(reg, monkeypatch, Publishers(seconds=0.0))
    reads(monkeypatch, eng, unreachable)
    return eng


def test_private_stores_are_read_side_by_side(
    whole_registry: Registry, stores: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = engine(whole_registry, monkeypatch, Publishers())
    met = threading.Barrier(2, timeout=10)  # passes only if both reads are under way at once
    reads(monkeypatch, eng, lambda ds: (met.wait(), (["row"], ds.id))[1])
    with eng.prefetched_live(sources(whole_registry, *stores)):
        assert eng._prefetch_refused == {}
    assert sorted(eng._private) == stores


def test_a_store_and_a_publisher_are_read_at_once(
    whole_registry: Registry, stores: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    met = threading.Barrier(2, timeout=10)  # passes only if both reads are under way at once
    pub = Publishers(seconds=0.0)
    eng = engine(whole_registry, monkeypatch, pub)
    reads(monkeypatch, eng, lambda ds: (met.wait(), (["row"], ds.id))[1])
    monkeypatch.setattr(eng, "_fetch_live", lambda ds, fallback=None: (met.wait(), pub(ds, fallback))[1])
    with eng.prefetched_live(sources(whole_registry, stores[0], AHEAD)):
        assert eng._prefetch_refused == {}
    assert list(eng._private) == [stores[0]] and list(eng._live) == [AHEAD]


def test_one_failing_store_does_not_lose_the_others(
    whole_registry: Registry, stores: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bad, good = stores
    eng = engine(whole_registry, monkeypatch, Publishers(seconds=0.0))

    def read(ds: Dataset) -> tuple[list[str], str]:
        if ds.id == bad:
            raise QueryRefused("private_store_unavailable", "That store can't be reached.")
        return ["row"], ds.id

    reads(monkeypatch, eng, read)
    with eng.prefetched_live(sources(whole_registry, bad, good, AHEAD)):
        assert list(eng._private) == [good]
        with pytest.raises(QueryRefused, match="can't be reached"):
            eng._obtain(whole_registry.get(bad))  # worded as that source's own refusal, with no second read


def test_a_missing_dashboard_store_is_read_from_the_publisher(
    whole_registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = engine_without_stores(whole_registry, monkeypatch)
    with eng.prefetched_live(sources(whole_registry, DETROIT, AHEAD)):
        assert eng._prefetch_refused == {}
    assert sorted(eng._live) == sorted([DETROIT, AHEAD]) and eng._private == {}


def test_an_expired_copy_never_answers_in_the_live_reads_place(
    whole_registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = engine_without_stores(whole_registry, monkeypatch)
    # A dashboard's dated copy, held past its time, from a store whose pages were listed.
    eng._private[DETROIT] = (["old row"], DETROIT)  # type: ignore[assignment]
    eng._private_at[DETROIT] = -1e9
    eng._private_parts[DETROIT] = frozenset({"page"})
    with eng.prefetched_live(sources(whole_registry, DETROIT, AHEAD)):
        pass
    assert DETROIT in eng._live and DETROIT not in eng._private
    assert not eng._store_answers_now(whole_registry.get(DETROIT))  # so manifest() keeps the live read


def test_the_calls_deadline_stops_the_store_reads(
    whole_registry: Registry, stores: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = engine(whole_registry, monkeypatch, Publishers())

    def read(ds: Dataset) -> None:
        while True:
            deadline.check()
            threading.Event().wait(0.01)

    reads(monkeypatch, eng, read)
    with (
        deadline.call_deadline(0.2),
        pytest.raises(deadline.DeadlineExceeded),
        eng.prefetched_live(sources(whole_registry, *stores)),
    ):
        pytest.fail("the body ran past the deadline")
    assert eng._private == {} and eng._prefetch_refused == {}
