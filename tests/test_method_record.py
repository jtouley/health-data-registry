"""A manifest's method (hard rule 8): a page's provenance never replaces the adapter type, digest or request
provenance (#641). store.build_snapshot and live.fetch_live both build it with store.method_record, and the crawl
and the live read refuse a clashing page as it arrives."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry.adapters import merge_provenance, method_digest
from health_data_registry.registry import Registry
from health_data_registry.store import (
    METHOD_KEYS,
    ProvenanceClash,
    build_snapshot,
    method_record,
    write_ndjson,
)


def test_page_provenance_sits_beside_the_method_type_and_digest(registry: Registry) -> None:
    ds = next(iter(registry.datasets.values()))
    got = method_record(
        ds.entry, {"resolved_from": "https://example.gov/meta", "resolved_from_sha256": "a" * 64}
    )
    assert got == {
        "type": ds.entry.source.kind,
        "digest": method_digest(ds.entry),
        "resolved_from": "https://example.gov/meta",
        "resolved_from_sha256": "a" * 64,
    }
    assert (
        method_record(ds.entry, None)
        == method_record(ds.entry, {})
        == {
            "type": ds.entry.source.kind,
            "digest": method_digest(ds.entry),
        }
    )


@pytest.mark.parametrize("key", sorted(METHOD_KEYS))
def test_a_page_provenance_key_that_would_replace_the_methods_own_is_refused(
    registry: Registry, key: str
) -> None:
    ds = next(iter(registry.datasets.values()))
    with pytest.raises(ProvenanceClash, match=f"names {key}, which the manifest's method keeps for its own"):
        method_record(ds.entry, {key: "from a page", "resolved_from": "https://example.gov/meta"})


def test_a_stored_snapshot_refuses_a_clashing_key_and_writes_nothing(
    registry: Registry, tmp_path: Path
) -> None:
    from tests.conftest import RECORDS, raw_fetch

    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "page.ndjson"
    write_ndjson(f, RECORDS)
    fetch = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)
    with pytest.raises(ValueError, match="names digest"):
        build_snapshot(
            lake, registry.get("toy_cases"), [fetch], [f], provenance={"digest": "not the method's"}
        )
    assert not (lake / "datasets").exists() and not (lake / "raw").exists()  # refused before write_raw
    kept = build_snapshot(lake, registry.get("toy_cases"), [fetch], [f], provenance={"member": "a.csv"})
    assert kept.method["member"] == "a.csv" and kept.method["digest"] == method_digest(
        registry.get("toy_cases").entry
    )


def _pages_with(provenances: list[dict[str, str]], taken: list[int]) -> Any:
    """A stand-in for adapters.pages: one page per provenance, counting how many pages the reader took."""
    from tests.conftest import RECORDS, raw_fetch

    def pages(*_a: Any, **_k: Any) -> Iterator[SimpleNamespace]:
        for i, prov in enumerate(provenances):
            taken.append(i)
            yield SimpleNamespace(
                fetch=raw_fetch(f"https://data.cdc.gov/resource/toy0-toy0.json?page={i}", RECORDS),
                layout={},
                provenance=prov,
                records=RECORDS,
                held=(),
            )

    return pages


def test_a_live_read_refuses_a_clashing_page_at_that_page(registry: Registry, monkeypatch: Any) -> None:
    from health_data_registry.live import fetch_live

    ds = registry.get("toy_cases")
    taken: list[int] = []
    monkeypatch.setattr(
        "health_data_registry.adapters.pages", _pages_with([{"member": "a.csv"}, {"type": "x"}, {}], taken)
    )
    with pytest.raises(ProvenanceClash, match="names type"):
        fetch_live(ds, lambda _u: None)
    assert taken == [0, 1]  # the third page is never requested

    taken.clear()
    monkeypatch.setattr("health_data_registry.adapters.pages", _pages_with([{"member": "a.csv"}], taken))
    assert fetch_live(ds, lambda _u: None).manifest.method == method_record(ds.entry, {"member": "a.csv"})


def test_a_refresh_refuses_a_clashing_page_before_its_bytes_land(
    registry: Registry, tmp_path: Path, monkeypatch: Any
) -> None:
    from health_data_registry.crawl import _refresh

    lake = tmp_path / "lake"
    lake.mkdir()
    taken: list[int] = []
    monkeypatch.setattr(
        "health_data_registry.adapters.pages", _pages_with([{"digest": "x"}, {"member": "a.csv"}], taken)
    )
    with pytest.raises(ProvenanceClash, match="names digest"):
        _refresh(registry.get("toy_cases"), lake, lambda _u: None, max_rows=None)
    assert taken == [0] and not (lake / "raw").exists() and not (lake / "datasets").exists()


def test_two_pages_values_for_one_key_are_both_kept(registry: Registry, monkeypatch: Any) -> None:
    """#737: a later page's value used to replace an earlier page's without a word."""
    from health_data_registry.live import fetch_live

    provs = [{"member": "a.csv", "same": "s"}, {"member": "b.csv", "same": "s"}, {"member": "a.csv"}]
    monkeypatch.setattr("health_data_registry.adapters.pages", _pages_with(provs, []))
    method = fetch_live(registry.get("toy_cases"), lambda _u: None).manifest.method
    assert method["member"] == '["a.csv", "b.csv"]' and method["same"] == "s"


def test_a_merged_value_is_a_list_only_when_pages_differ() -> None:
    read: dict[str, str] = {}
    merge_provenance(read, {"k": '["x"]'})  # a value that is itself JSON text stays as given
    merge_provenance(read, {"k": '["x"]'})
    assert read == {"k": '["x"]'}
    for value in ('["y"]', '["y"]', '["x"]', "z"):
        merge_provenance(read, {"k": value})
    assert json.loads(read["k"]) == ['["x"]', '["y"]', "z"]
    assert copy.deepcopy(read) == read  # a manifest's method is copied (dataclasses.asdict)


def test_a_refresh_keeps_both_values_two_pages_give_one_key(
    registry: Registry, tmp_path: Path, monkeypatch: Any
) -> None:
    """#737, for a stored load: the manifest names every member, not the last page's alone."""
    from health_data_registry.crawl import _Read

    ds = registry.get("toy_cases")
    pages = _pages_with([{"member": "a.csv"}, {"member": "b.csv"}], [])()
    read = _Read()
    read.take(
        ds, tmp_path, [SimpleNamespace(person_level="", rejected=(), **vars(p)) for p in pages], tmp_path
    )
    assert read.provenance == {"member": '["a.csv", "b.csv"]'}


def test_two_reads_of_several_pages_join_into_one_flat_list() -> None:
    """A live read extended with more pages (live.extend_live): each value once, in page order, never a list in a list."""
    first: dict[str, str] = {}
    second: dict[str, str] = {}
    for read, values in ((first, ("a", "b")), (second, ("b", "c"))):
        for value in values:
            merge_provenance(read, {"k": value})
    merge_provenance(first, second)
    assert first["k"] == '["a", "b", "c"]'
