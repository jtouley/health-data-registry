"""cdc_nhsn_admission_levels (NHSN weekly admission rates and levels as first reported, data.cdc.gov vdzy-6i9v)
through the real catalog, on the made-up records of its transform fixture."""

from __future__ import annotations

from pathlib import Path

from tests.fixture_lake_helpers import passing, series

DS = "cdc_nhsn_admission_levels"
FLU = "Influenza hospital admission level"


def test_the_rate_comes_with_cdc_s_own_level(tmp_path: Path) -> None:
    rows = series(passing(tmp_path, DS), condition=FLU, locations=["Michigan"])
    assert [(r["value"], r["flag"]) for r in rows] == [(5.26, "Moderate"), (5.74, "Moderate")]


def test_a_place_with_no_data_stays_empty_and_says_so(tmp_path: Path) -> None:
    [row] = series(passing(tmp_path, DS), condition="COVID-19 hospital admission level", locations=["AS"])
    assert row["value"] is None
    assert row["flag"] == "Data Unavailable"


def test_a_plain_admissions_question_is_left_to_the_revised_table(tmp_path: Path) -> None:
    rows = series(passing(tmp_path, DS), condition="Influenza", locations=["Michigan"], source_id=DS)
    assert {r["source_id"] for r in rows} == {DS}
    assert all("as first reported" in r["condition"] for r in rows)
