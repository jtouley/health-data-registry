"""cms_hai_hospital (CMS Care Compare infection ratios by hospital) through the real catalog, on the made-up
records of its transform fixture, whose rows carry an address and telephone number as CMS's do."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.adapters import PiiTags, check_tagged
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.registry import load_registry
from tests.fixture_lake_helpers import fixture_records, passing, suggested

DS = "cms_hai_hospital"
ROOT = Path(__file__).resolve().parents[1]


def tags() -> PiiTags:
    """Read from the contract alone, as every load and live read does."""
    return PiiTags.of(load_registry(ROOT).get(DS).contract)


def test_the_hospitals_own_contact_columns_are_tagged_and_the_rows_pass() -> None:
    records = fixture_records(DS)
    assert tags().not_pii == {"Address", "Telephone Number", "City/Town", "ZIP Code"} and not tags().pii
    check_tagged(DS, list(records[0]), records, tags())
    with pytest.raises(RowLevelRefused, match="Address, Telephone Number"):
        check_tagged(DS, list(records[0]), records)


@pytest.mark.parametrize("added", [("Patient ID",), ("Sex", "Age"), ("Patient ZIP", "Age")])
def test_an_untagged_person_column_in_the_same_file_is_still_flagged(added: tuple[str, ...]) -> None:
    records = [{**r, **dict.fromkeys(added, "1")} for r in fixture_records(DS)]
    with pytest.raises(RowLevelRefused, match=added[0]):
        check_tagged(DS, list(records[0]), records, tags())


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


@pytest.mark.parametrize("asked", ["C. difficile SIR", "Clostridioides difficile infection SIR"])
def test_a_hospital_answer_says_the_ratio_is_of_hospital_onset_events(tmp_path: Path, asked: str) -> None:
    out = tools.get_series(
        load_registry(ROOT), passing(tmp_path, DS), condition=asked, source_id=DS, fmt="json"
    )
    assert "hospital-onset" in str(out), out
