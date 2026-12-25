"""cdc_nssp_ed_demographics (NSSP emergency department visits by demographic group, data.cdc.gov 7xva-uux8)
through the real catalog, on the made-up records of its transform fixture."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from health_data_registry import analysis
from tests.fixture_lake_helpers import built, fixture_records, passing, series, suggested
from tests.release_blockers_helpers import rows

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


def _fourteen_weeks() -> list[dict]:
    one = next(r for r in fixture_records(DS) if r["demographics_values"] == "5-17 years")
    groups = (("Age Group", "5-17 years"), ("Age Group", "65+ years"), ("Sex", "Female"))
    return [
        {
            **one,
            "week_end": f"{date(2026, 9, 12) + timedelta(weeks=n)}T00:00:00.000",
            "demographics_type": kind,
            "demographics_values": value,
            "percent_visits": str(1 + g + n / 10),
        }
        for n in range(14)
        for g, (kind, value) in enumerate(groups)
    ]


def test_a_trend_fits_each_group_over_eight_weeks_and_names_it(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, DS, _fourteen_weeks())
    out = analysis.get_trend(
        engine.registry,
        engine,
        condition="Influenza emergency department visits",
        location="United States",
        fmt="json",
    )
    fitted = rows(out)
    assert [r["points_used"] for r in fitted] == [8, 8, 8]
    assert [r["condition"].split(" [")[1] for r in fitted] == [
        "group_kind: Age Group, group_value: 5-17 years]",
        "group_kind: Age Group, group_value: 65+ years]",
        "group_kind: Sex, group_value: Female]",
    ]


def test_a_signal_checks_each_group_apart(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, DS, _fourteen_weeks())
    out = analysis.check_signal(
        engine.registry,
        engine,
        condition="Influenza emergency department visits",
        location="United States",
        year=2026,
        week=48,
        fmt="json",
    )
    assert len({r["condition"] for r in rows(out)}) == 3, out
