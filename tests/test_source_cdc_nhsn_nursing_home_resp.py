"""cdc_nhsn_nursing_home_resp (NHSN nursing home respiratory infections and vaccination, data.cdc.gov tscn-ryh9)
through the real catalog, on the made-up records of its transform fixture."""

from __future__ import annotations

from pathlib import Path

from health_data_registry import analysis
from tests.fixture_lake_helpers import passing, series, suggested

DS = "cdc_nhsn_nursing_home_resp"


def test_a_nursing_home_question_finds_this_source() -> None:
    row = suggested("flu cases in nursing homes in Michigan", DS)
    assert row is not None and row["can_answer"] != "no", row


def test_weeks_before_flu_reporting_was_required_stay_empty_not_zero(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(engine, condition="Influenza", locations=["Michigan"], source_id=DS)
    cases = [(str(r["year"]), r["value"]) for r in rows if r["measure"] == "cases"]
    assert cases == [("2024-11-03", None), ("2026-12-06", 5), ("2026-12-13", 5)]


def test_vaccination_is_cdc_s_own_percent(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(
        engine, condition="COVID-19 vaccination in nursing home residents", locations=["United States"]
    )
    assert [r["value"] for r in rows] == [25.0]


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
    assert isinstance(out, dict) and out.get("refused") == "no_population_by_group", out
