"""A manifest's method (hard rule 8): a page's provenance never replaces the adapter type, digest or request
provenance (#641). store.build_snapshot and live.fetch_live both build it with store.method_record."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry.adapters import method_digest
from health_data_registry.registry import Registry
from health_data_registry.store import METHOD_KEYS, build_snapshot, method_record, write_ndjson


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
    with pytest.raises(ValueError, match=f"names {key}, which the manifest's method keeps for its own"):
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
    assert not (lake / "datasets").exists()
    kept = build_snapshot(lake, registry.get("toy_cases"), [fetch], [f], provenance={"member": "a.csv"})
    assert kept.method["member"] == "a.csv" and kept.method["digest"] == method_digest(
        registry.get("toy_cases").entry
    )
