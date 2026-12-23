"""cdc_nhsn_nursing_home_resp (NHSN nursing home respiratory infections and vaccination, data.cdc.gov tscn-ryh9)
through the real catalog, on the made-up records of its transform fixture."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from health_data_registry import analysis
from tests.fixture_lake_helpers import built, fixture_records, passing, registry, series, suggested
from tests.release_blockers_helpers import rows

DS = "cdc_nhsn_nursing_home_resp"


def test_a_nursing_home_question_finds_this_source() -> None:
    row = suggested("flu cases in nursing homes in Michigan", DS)
    assert row is not None and row["can_answer"] != "no", row


def test_weeks_before_flu_reporting_was_required_stay_empty_not_zero(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(engine, condition="Influenza", locations=["Michigan"], source_id=DS)
    cases = [
        (str(r["year"]), r["value"])
        for r in rows
        if "with a positive test" in r["condition"] and "hospitalized" not in r["condition"]
    ]
    assert cases == [("2024-11-03", None), ("2026-12-06", 5), ("2026-12-13", 5)]


def test_vaccination_is_cdc_s_own_percent(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(
        engine, condition="COVID-19 vaccine uptake among nursing home residents", locations=["United States"]
    )
    assert [r["value"] for r in rows] == [25.0]


def _weeks(value: int = 10) -> list[dict]:
    """Twelve Sundays of one state's made-up figures."""
    michigan = next(r for r in fixture_records(DS) if r["jurisdiction"] == "MI" and "numresflupostest" in r)
    first = date(2026, 9, 27)
    return [
        {
            **michigan,
            "survweekend": f"{first + timedelta(weeks=n)}T00:00:00.000",
            "numresc19postest": str(value + n),
            "pct_totresuptodate": "25.0",
        }
        for n in range(12)
    ]


def _trend(tmp_path: Path, condition: str) -> list[dict]:
    engine, _ = built(tmp_path, DS, _weeks())
    out = analysis.get_trend(engine.registry, engine, condition=condition, location="Michigan", fmt="json")
    return rows(out)


def test_an_infection_question_is_never_answered_with_vaccination(tmp_path: Path) -> None:
    [row] = _trend(tmp_path, "COVID-19 in nursing home residents")
    assert "positive test" in row["condition"] and "up to date" not in row["condition"]


def test_the_trend_is_weekly_over_the_latest_eight_weeks(tmp_path: Path) -> None:
    [row] = _trend(tmp_path, "COVID-19 in nursing home residents")
    assert row["points_used"] == 8
    assert row["change_is"].startswith("percent change per week")


def test_a_week_ending_sunday_is_the_mmwr_week_holding_six_of_its_days(tmp_path: Path) -> None:
    """Sunday 6 December 2026 ends Monday 30 November's week: MMWR week 48, not week 49."""
    engine, _ = built(tmp_path, DS, _weeks())
    out = analysis.compare_rates(
        engine.registry,
        engine,
        condition="COVID-19 in nursing home residents",
        location="Michigan",
        year=2026,
        week=48,
        other_week=47,
        fmt="json",
    )
    assert "MMWR week 48" in rows(out)[0]["what"], out


def test_a_count_of_residents_is_never_divided_by_the_state_s_people(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    out = analysis.get_rate(
        engine.registry,
        engine,
        condition="COVID-19 in nursing home residents",
        year=2026,
        locations=["Michigan"],
        fmt="json",
    )
    assert {r["unit"] for r in rows(out)} == {"residents"}, out


def test_reporting_homes_are_counted_as_homes() -> None:
    assert registry().get(DS).contract.column("faccount").unit == "nursing homes"
