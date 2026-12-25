"""scripts/draft_fixture.py: a synthetic fixture drafted from a contract, never written over one a person has read."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import staging
from health_data_registry import transform_gen as tg
from health_data_registry.registry import load_registry
from scripts import draft_fixture
from tests.raw_layer_helpers import REPO, STORED

REGISTRY = load_registry(REPO)
EXTENDED = tuple(ds for ds in STORED if staging.made_fields(REGISTRY.get(ds).entry))
PLAIN = tuple(ds for ds in STORED if ds not in EXTENDED)


@pytest.mark.parametrize("dataset_id", PLAIN)
def test_a_draft_reads_by_the_contracts_types_with_unique_keys(dataset_id: str) -> None:
    """Whatever rules a source's own logic adds, its draft always parses: every cell reads as its column's type, no
    key repeats, every declared flag code (the first few) has a row, and nothing but text is written."""
    ds = REGISTRY.get(dataset_id)
    rows = draft_fixture.draft(ds)
    fields = {c.source_field for c in ds.contract.columns} | set(tg.number_format_fields(ds))
    assert all(set(r) == fields and all(isinstance(v, str) for v in r.values()) for r in rows)
    key = [ds.contract.column(name).source_field for name in tg.primary_key(ds.contract)]
    if key:
        assert len({tuple(r[k] for k in key) for r in rows}) == len(rows)
    for c in ds.contract.columns:
        written = {r[c.source_field] for r in rows}
        assert {code for code, _meaning in c.flag_codes[: draft_fixture.FLAG_ROWS]} <= written
    found = draft_fixture.problems(ds, rows)
    assert not [line for line in found if "no readable value" in line or "repeat the key" in line], found


def test_a_broken_rule_is_named_with_the_column_to_fix() -> None:
    ds = REGISTRY.get("cdc_svi_county")
    found = draft_fixture.problems(ds, draft_fixture.draft(ds))
    assert any("rank_overall" in line and "Percentile ranking" in line for line in found), found


def test_write_makes_the_three_files_once_and_never_overwrites(tmp_path: Path) -> None:
    ds = REGISTRY.get(PLAIN[0])
    latest, manifest, records = draft_fixture.write(ds, tmp_path)
    snapshot = latest.read_text(encoding="utf-8").strip()
    assert snapshot.startswith("20260108T000000Z-") and len(snapshot.rsplit("-", 1)[1]) == 12
    assert manifest.parent.name == snapshot and records.name == f"{snapshot}.ndjson"
    rows = [json.loads(line) for line in records.read_text(encoding="utf-8").splitlines()]
    assert json.loads(manifest.read_text(encoding="utf-8"))["row_count"] == len(rows)
    assert rows == draft_fixture.draft(ds)
    records.write_text("read and corrected by a person\n", encoding="utf-8")
    with pytest.raises(FileExistsError, match="never overwritten"):
        draft_fixture.write(ds, tmp_path)
    assert records.read_text(encoding="utf-8") == "read and corrected by a person\n"


def test_a_source_with_a_staging_extension_is_refused() -> None:
    assert EXTENDED
    with pytest.raises(ValueError, match="by hand"):
        draft_fixture.draft(REGISTRY.get(EXTENDED[0]))


@pytest.mark.parametrize(("declared", "example", "share"), [({"percent_sign": True}, "45.2%", False),
    ({"thousands_separator": ","}, "1,234.5", False), ({}, "0.4", True)])  # fmt: skip
def test_an_example_reads_as_its_column_declares(declared: dict[str, Any], example: str, share: bool) -> None:
    drafter = draft_fixture._Drafter(REGISTRY.get("cdc_svi_county"))
    column = replace(REGISTRY.get("cdc_svi_county").contract.column("rank_overall"), **declared)
    drafter.examples = {column.name: [example]}
    assert drafter._shares(column) is share
