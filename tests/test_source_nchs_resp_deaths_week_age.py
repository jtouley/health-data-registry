"""nchs_resp_deaths_week_age (NCHS weekly provisional death counts by residence and age group, data.cdc.gov
ynw2-4viq) through the real catalog. Synthetic records only (hard rule 5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests import cdc_data_catalog_lake_helpers as synthetic
from tests.source_nchs_resp_deaths_week_age_helpers import NOTE, RECORDS

DS = "nchs_resp_deaths_week_age"


@pytest.fixture
def resp_age_lake(tmp_path: Path) -> synthetic.Lake:
    return synthetic.engine_of(tmp_path, DS, RECORDS)


def test_a_week_reads_its_all_ages_row_and_says_provisional(resp_age_lake: synthetic.Lake) -> None:
    rows = synthetic.series_rows(resp_age_lake, DS, "COVID-19 deaths", "Michigan")
    assert sorted((str(r["year"])[:10], r["value"]) for r in rows) == [
        ("2022-12-31", 40),
        ("2023-01-07", 30),
    ], rows
    assert all("provisional" in r["period_status"] for r in rows), rows


def test_an_age_group_reads_its_own_row(resp_age_lake: synthetic.Lake) -> None:
    rows = synthetic.series_rows(
        resp_age_lake, DS, "COVID-19 deaths", "Michigan", age_group="65 years and over"
    )
    assert [r["value"] for r in rows] == [35], rows


def test_a_suppressed_count_is_empty_with_nchs_note(resp_age_lake: synthetic.Lake) -> None:
    rows = synthetic.series_rows(resp_age_lake, DS, "Influenza deaths", "Michigan", age_group="0-17 years")
    assert len(rows) == 1 and rows[0]["value"] is None, rows
    assert NOTE in str(rows[0]), rows


def test_the_city_and_the_nation_read_their_own_rows(resp_age_lake: synthetic.Lake) -> None:
    assert [
        r["value"] for r in synthetic.series_rows(resp_age_lake, DS, "COVID-19 deaths", "United States")
    ] == [1200]
    assert [
        r["value"] for r in synthetic.series_rows(resp_age_lake, DS, "COVID-19 deaths", "New York City")
    ] == [40]


def _good(jurisdiction: str = "Michigan", age: str = "All Ages", **cells: Any) -> dict[str, Any]:
    row = {"data_as_of": "2023-11-02", "start_date": "2022-12-25", "end_date": "2022-12-31",
           "mmwr_year": 2022, "mmwr_week": 52, "week_ending_date": "2022-12-31", "period_group": "By Week",
           "indicator": "Week-ending", "jurisdiction": jurisdiction, "age_group": age, "covid_19_deaths": 40,
           "total_deaths": 2000, "pneumonia_deaths": 160, "influenza_deaths": 20, "pneumonia_or_influenza": 175,
           "pneumonia_influenza_or_covid": 200}  # fmt: skip
    return {**row, **cells}


AGES = ["0-17 years", "18-64 years", "65 years and over"]
PLACES = [f"State {i}" for i in range(52)]
REGIONS = [f"HHS Region {i}" for i in range(1, 11)]


@pytest.mark.parametrize(
    ("rule", "bad", "status"),
    [
        ("one_row_per_place_age_week", [_good(), _good()], "fail"),
        ("weeks_run_sunday_to_saturday", [_good(start_date="2022-12-26")], "warn"),
        ("every_row_is_weekly", [_good(period_group="By Month")], "warn"),
        ("every_row_is_week_ending", [_good(indicator="Week-starting")], "warn"),
        ("mmwr_week_in_range", [_good(mmwr_week=54)], "fail"),
        ("mmwr_year_in_range", [_good(mmwr_year=2024)], "warn"),
        ("jurisdiction_codes", [_good("Puerto Rico")], "warn"),
        ("jurisdictions", [_good()], "warn"),
        ("every_place_has_counts", [_good(total_deaths=None)], "warn"),
        ("age_groups", [_good(age="Under 1 year")], "warn"),
        ("counts_not_negative", [_good(influenza_deaths=-1)], "fail"),
        ("small_counts_suppressed_outside_the_nation", [_good(influenza_deaths=4)], "warn"),
        ("causes_within_all_deaths", [_good(covid_19_deaths=2001)], "warn"),
        ("combined_at_least_each_part", [_good(pneumonia_influenza_or_covid=10)], "warn"),
        ("an_empty_count_carries_the_note", [_good(influenza_deaths=None)], "warn"),
        ("footnote_is_the_suppression_note", [_good(footnote="Another note")], "warn"),
        ("ages_add_up_to_all_ages", [_good(total_deaths=100), *(_good(age=a, total_deaths=30) for a in AGES)],
         "warn"),
        ("states_add_up_to_the_nation",
         [_good("United States", total_deaths=999), *(_good(p, total_deaths=10) for p in PLACES)], "warn"),
        ("regions_add_up_to_the_nation",
         [_good("United States", total_deaths=999), *(_good(r, total_deaths=10) for r in REGIONS)], "warn"),
    ],
)  # fmt: skip
def test_each_contract_rule_can_fail(rule: str, bad: list[dict[str, Any]], status: str) -> None:
    seen = synthetic.rule_status(DS, bad, rule)
    assert seen == status, (rule, seen)
