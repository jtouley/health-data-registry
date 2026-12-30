"""list_sources is one short row per source, a design choice for a better answer (#780), with no length enforced."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from health_data_registry import tools
from health_data_registry.registry import ATTRIBUTION_LICENCES, Registry, load_registry

REPO = Path(__file__).resolve().parents[1]
HEX = "0123456789abcdef" * 4  # a sha256's length


@dataclass
class _Manifest:
    retrieved_at: str = "2026-12-01T12:00:00+00:00"
    raw_sha256: list[str] = field(default_factory=lambda: [HEX, HEX, HEX])
    snapshot_id: str = "20261201T120000Z-000000000001"
    contract_version: str = "0.1.0"
    release_ref: str | None = None
    origin: str = "lake"
    notes: list[str] = field(default_factory=list)


class _FetchedEngine:
    """An engine that has fetched every source with three raw files: only what list_sources reads of one."""

    hosted = False  # the stdio server's and CLI's engine (not the hosted one)

    def __init__(self, registry: Any, **manifest: Any) -> None:
        self.manifests = {ds.id: _Manifest(**manifest) for ds in registry}

    def connect(self) -> None:
        return None

    def held_manifest(self, source_id: str) -> _Manifest | None:
        return self.manifests.get(source_id)

    def look_up(self, datasets: Any) -> None:
        return None

    def provenance(self, source_id: str) -> dict[str, str]:
        return {"data_from": f"the local lake, {source_id}"}


def _listed(registry: Registry, **manifest: Any) -> dict[str, Any]:
    engine: Any = _FetchedEngine(registry, **manifest)
    out = tools.list_sources(registry, engine, fmt="json")
    assert isinstance(out, dict)
    return out


def test_list_sources_lists_every_source_in_one_short_row() -> None:
    registry = load_registry(REPO)
    out = _listed(registry)
    assert out["columns"] == tools.LIST_SOURCES_COLUMNS
    assert [r[0] for r in out["rows"]] == [ds.id for ds in registry]
    row = dict(zip(out["columns"], out["rows"][0], strict=True))
    # Hard rule 8 stays on the row: the address, the fetch, the first raw file's sha256 and the version.
    assert row["retrieved_at"] == "2026-12-01T12:00:00"
    assert row["audit_raw_sha256"] == f"{HEX} (+2 more)"
    assert row["audit_snapshot_id"] == "20261201T120000Z-000000000001"
    assert row["audit_contract_version"] == "0.1.0"
    assert row["source_url"].startswith("https://")
    assert row["data_from"] == f"the local lake, {row['source_id']}"


def test_a_source_with_no_raw_hash_says_why() -> None:
    registry = load_registry(REPO)
    for origin, said in (
        ("publisher", "read live, not stored"),
        ("lake", "missing: this stored copy lists no raw file hash"),
    ):
        out = _listed(registry, raw_sha256=[], origin=origin)
        row = dict(zip(out["columns"], out["rows"][0], strict=True))
        assert row["audit_raw_sha256"].startswith(said), origin


def test_each_licence_is_named_once_and_terms_that_forbid_a_copy_carry_their_address() -> None:
    registry = load_registry(REPO)
    notes = [n for n in _listed(registry)["notes"] if n.startswith("Licence of ")]
    text = " ".join(notes)
    for ds in registry:
        lic = ds.entry.licence
        assert lic.plain_name in text, ds.id
        if not lic.redistribution or lic.id in ATTRIBUTION_LICENCES:  # forbids a copy, or needs attribution
            assert ds.id in text and lic.terms_url in text, ds.id
    # The most common licence comes last, for every source the other lines don't name.
    assert notes[-1].startswith("Licence of every other source listed (")


def test_a_licence_that_forbids_a_copy_is_never_the_catch_all_line() -> None:
    registry = load_registry(REPO)
    restricted = [ds for ds in registry if not ds.entry.licence.redistribution]
    copyable = [ds for ds in registry if ds.entry.licence.redistribution]
    assert restricted and copyable
    # One copyable source against more restricted ones: the restricted licences still name each of their sources.
    listed = [copyable[0], *restricted]
    notes = tools._licence_notes(listed)
    assert notes[-1] == f"Licence of every other source listed (1): {copyable[0].entry.licence.plain_name}."
    for ds in restricted:
        assert any(ds.id in n and ds.entry.licence.terms_url in n for n in notes[:-1]), ds.id
    # With only restricted sources, there is no catch-all line at all.
    assert all("every other source" not in n for n in tools._licence_notes(restricted))
