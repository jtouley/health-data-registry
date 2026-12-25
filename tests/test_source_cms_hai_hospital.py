"""cms_hai_hospital (CMS Care Compare infection ratios by hospital) through the real catalog, on the made-up
records of its transform fixture, whose rows carry an address and telephone number as CMS's do."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.adapters.row_guard import check_grain
from health_data_registry.registry import load_registry
from tests.fixture_lake_helpers import fixture_records, passing, suggested

DS = "cms_hai_hospital"
ROOT = Path(__file__).resolve().parents[1]


def test_the_fixture_rows_pass_the_guard_as_a_facility_table() -> None:
    records = fixture_records(DS)
    entry = load_registry(ROOT).get(DS).entry
    assert "Address" in records[0]
    check_grain(DS, list(records[0]), records, entry.facility_id)


def test_a_hospital_question_finds_the_source() -> None:
    row = suggested("C. difficile SIR by hospital", DS)
    assert row is not None and row["can_answer"] != "no", row


def test_a_hospital_is_named_with_its_state(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    out = tools.get_series(
        load_registry(ROOT), engine, condition="Clostridium Difficile (C.Diff)", source_id=DS, fmt="json"
    )
    assert isinstance(out, dict) and out["rows"], out
    assert "SYNTHETIC GENERAL HOSPITAL, MI" in str(out["rows"]), out


@pytest.mark.parametrize("asked", ["SYNTHETIC GENERAL HOSPITAL, Michigan", "Alphaville, Michigan"])
def test_a_hospital_or_city_with_its_state_spelled_out_is_pointed_to(tmp_path: Path, asked: str) -> None:
    out = tools.get_series(
        load_registry(ROOT), passing(tmp_path, DS), condition="Clostridium Difficile (C.Diff)",
        locations=[asked], source_id=DS, fmt="json",
    )  # fmt: skip
    assert "SYNTHETIC GENERAL HOSPITAL, MI" in str(out), out
