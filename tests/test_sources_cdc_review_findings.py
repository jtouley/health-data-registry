"""What the review of the CDC data portal batch found: how its new sources read a clinician's words.

The rows are invented (hard rule 5) under CDC's own column names and labels.
"""

from __future__ import annotations

from pathlib import Path

from health_data_registry import tools
from tests.fixture_lake_helpers import built, registry, series

ENTERIC = "cdc_nrevss_enteric_positivity"
HOMES = "cdc_nursing_home_vax_coverage"


def _first(question: str) -> str:
    out = tools.suggest_datasets(registry(), question, fmt="json")
    assert isinstance(out, dict)
    return str(out["rows"][0][out["columns"].index("source_id")])


def _enteric(level: str, virus: str, percent: str) -> dict[str, str]:
    return {
        "surveillance_year": "2023-24",
        "pathogen": virus,
        "mmwrweek_end": "2024-01-06T00:00:00.000",
        "level": level,
        "tests": "100",
        "percent_positive_3wma": percent,
        "posted": "2026-12-18T00:00:00.000",
    }


def _home(period: str, group_type: str, group: str, percent: str, vaccine: str) -> dict[str, str]:
    return {
        "vaccine": vaccine,
        "geography_type": "States",
        "geography": "Michigan",
        "year_season": period,
        "dimension_type": group_type,
        "dimension": group,
        "coverage_estimate": percent,
        "population_sample_size": "100",
    }


def test_the_northeast_is_never_served_as_nebraska(tmp_path: Path) -> None:
    rows = [_enteric("National", "Norovirus", "10.0"), _enteric("NE", "Norovirus", "20.0")]
    engine, _ = built(tmp_path, ENTERIC, rows)
    got = series(engine, condition="Norovirus", source_id=ENTERIC)
    assert [(r["location"], r["value"]) for r in got] == [("United States", 10.0)]


def test_a_bare_adenovirus_question_is_not_answered_from_stool_tests() -> None:
    assert not tools.series_for(registry(), "adenovirus")
    assert [ds.id for ds, _ in tools.series_for(registry(), "enteric adenovirus")] == [ENTERIC]


def test_pneumococcal_years_are_read_and_a_sex_is_answered_from_its_own_row(tmp_path: Path) -> None:
    shot = "Pneumococcal"
    rows = [
        _home("2018", "All Residents", ">=18 Years", "70.0", shot),
        _home("2019", "All Residents", ">=18 Years", "72.0", shot),
        _home("2019", "Sex", "Female", "74.0", shot),
    ]
    engine, _ = built(tmp_path, HOMES, rows)
    asked = "Pneumococcal vaccination of nursing home residents"
    got = series(engine, condition=asked, source_id=HOMES)
    assert [(str(r["year"]), r["value"]) for r in got] == [("2018", 70.0), ("2019", 72.0)]
    women = series(engine, condition=asked, source_id=HOMES, sex="women")
    assert [(str(r["year"]), r["value"]) for r in women] == [("2019", 74.0)]


def test_variant_questions_still_start_at_the_variant_source() -> None:
    assert _first("COVID-19 variants") == "cdc_covid_variants"


def test_a_serotype_question_is_told_how_to_read_one_serotype() -> None:
    out = str(tools.describe_dataset(registry(), "cdc_abcs_pneumococcal_serotypes"))
    assert "use query_sql, filtering ipd_serotype" in out
