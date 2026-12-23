"""cdc_nssp_ed_demographics (NSSP emergency department visits by demographic group, data.cdc.gov 7xva-uux8)
through the real catalog, on the made-up records of its transform fixture."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_lake_helpers import passing, series, suggested

DS = "cdc_nssp_ed_demographics"


@pytest.mark.parametrize("question", ["ER visits for flu in kids", "ED visits for RSV in infants"])
def test_a_doctor_s_question_about_emergency_visits_finds_this_source(question: str) -> None:
    row = suggested(question, DS)
    assert row is not None and row["can_answer"] != "no", row


def test_a_children_s_age_group_is_the_publisher_s_own_row(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(engine, condition="Influenza", age_group="5-17 years", source_id=DS)
    assert [(str(r["year"]), r["value"]) for r in rows] == [("2026-12-05", 3.1), ("2026-12-12", 4.7)]
    assert all(r["condition"].endswith(", 5-17 years") for r in rows)
    assert {r["location"] for r in rows} == {"United States"}


def test_a_group_with_no_visits_stays_zero(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(engine, condition="Influenza", sex="Invalid", source_id=DS)
    assert [r["value"] for r in rows] == [0.0]


def test_every_group_s_row_comes_back_by_name_and_none_is_added(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(engine, condition="Influenza", source_id=DS)
    assert sorted(r["value"] for r in rows) == [0.0, 0.6, 2.2, 3.1, 3.4, 4.7, 5.2]
    other = series(engine, condition="Influenza")
    assert DS not in {r["source_id"] for r in other}, "a plain flu question gets the groups only when it asks"
