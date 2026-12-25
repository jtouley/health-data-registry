"""cdc_iis_covid_doses: its sql rules can fail, and the month each row counts through is read from the season."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from tests.fixture_lake_helpers import built, fixture_records, passing

DS = "cdc_iis_covid_doses"


def _status(tmp_path: Path, records: list[dict[str, Any]]) -> dict[str, str]:
    _, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    return {r["test"]: r["status"] for r in manifest.quality["results"]}


def _with(**changes: Any) -> list[dict[str, Any]]:
    """The fixture, its first row (Michigan, September) changed."""
    first, *rest = fixture_records(DS)
    return [{**first, **changes}, *rest]


def test_the_fixture_passes_every_rule(tmp_path: Path) -> None:
    passing(tmp_path, DS)


@pytest.mark.parametrize(
    ("rule", "status", "changes"),
    [
        ("season_written_as_years", "fail", {"current_season": "2024"}),
        ("season_written_as_years", "fail", {"current_season": "2024-26"}),
        (
            "total_not_below_its_parts",
            "warn",
            {"age_group_label": "50-64 years", "numerator": "301", "month": "JAN"},
        ),
        ("numerator_not_negative", "fail", {"numerator": "-1"}),
        ("population_positive", "fail", {"population": "0"}),
        ("estimate_not_negative", "fail", {"estimate": "-0.2"}),
        ("estimate_at_most_1", "warn", {"estimate": "20.0"}),
        ("estimate_is_numerator_over_population", "warn", {"estimate": "0.5"}),
        ("figures_filled_together", "warn", {"estimate": None}),
        ("cumulative_count_does_not_fall", "warn", {"numerator": "900"}),
    ],
)
def test_a_broken_row_trips_its_rule(tmp_path: Path, rule: str, status: str, changes: dict[str, Any]) -> None:
    assert _status(tmp_path, _with(**changes))[rule] == status


def test_a_repeated_row_trips_the_key_rule(tmp_path: Path) -> None:
    records = fixture_records(DS)
    assert _status(tmp_path, [*records, records[0]])["one_row_per_cell"] == "fail"


def test_an_emptied_count_column_fails(tmp_path: Path) -> None:
    records = [{k: v for k, v in r.items() if k != "numerator"} for r in fixture_records(DS)]
    assert _status(tmp_path, records)["numerator_filled"] == "fail"


@pytest.mark.parametrize(
    ("month", "first_day"), [("SEP", "2024-09-01"), ("JAN", "2025-01-01"), ("APR", "2025-04-01")]
)
def test_a_month_is_dated_in_the_right_year_of_its_season(tmp_path: Path, month: str, first_day: str) -> None:
    engine, _ = built(tmp_path, DS)
    sql = "SELECT DISTINCT month, month_start FROM cdc_iis_covid_doses"
    found = str(tools.query_sql(engine, sql))
    assert f"{month},{first_day}" in found
