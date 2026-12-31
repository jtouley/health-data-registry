"""cdc_nursing_home_vax_coverage (vaccination coverage among nursing home residents, data.cdc.gov 8w4j-reb4) through
the catalog.

Synthetic records only (hard rule 5): the values are made up; the field names, labels and texts are CDC's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests.vax_coverage_helpers import (
    BAD_IN_EITHER,
    checks_not_passed,
    loaded,
    series_rows,
    sources_named,
    sql_rows,
)

DS = "cdc_nursing_home_vax_coverage"


def _row(season: str, group_type: str, group: str, est: str, n: str | None = "800") -> dict[str, str]:
    row = {
        "vaccine": "Seasonal Influenza",
        "geography_type": "States",
        "geography": "Michigan",
        "year_season": season,
        "dimension_type": group_type,
        "dimension": group,
        "coverage_estimate": est,
    }
    return row if n is None else {**row, "population_sample_size": n}


RECORDS = [
    _row("2018-19", "All Residents", ">=18 Years", "66.0", "30000"),
    _row("2019-20", "All Residents", ">=18 Years", "68.5", "31000"),
    _row("2019-20", "Sex", "Female", "70.0"),
    _row("2017-18", "Race and Ethnicity", "Multiple Races, Non-Hispanic", "1,614.0", "79"),
    _row("2019-20", "Age", "18-24 Years", "NA", None),
    _row("2019-20", "Age", "25-44 Years", "."),
]


@pytest.fixture
def nursing_home(tmp_path: Path) -> tuple[Registry, Engine]:
    return loaded(tmp_path, DS, RECORDS)


def test_the_series_read_all_residents_by_season(nursing_home: tuple[Registry, Engine]) -> None:
    got = series_rows(*nursing_home, DS, "influenza vaccination", "Michigan")
    assert [(r["year"], r["value"]) for r in got] == [("2018-19", 66.0), ("2019-20", 68.5)]
    assert {r["measure"] for r in got} == {"percent"}


@pytest.mark.parametrize("asked", ["influenza vaccination", "influenza in nursing homes"])
def test_a_question_not_about_residents_coverage_gets_none(asked: str) -> None:
    assert DS not in sources_named(asked)


def test_a_nursing_home_vaccination_question_finds_the_series() -> None:
    assert DS in sources_named("nursing home influenza vaccination")


def test_texts_come_back_as_no_value_and_above_100_as_published(
    nursing_home: tuple[Registry, Engine],
) -> None:
    _, eng = nursing_home
    rows = sql_rows(eng, f"SELECT dimension, coverage_estimate, estimate_flag FROM {DS}")
    got = {r[0]: (r[1], r[2]) for r in rows}
    assert got["18-24 Years"] == (None, "NA")
    assert got["25-44 Years"] == (None, ".")
    assert got["Multiple Races, Non-Hispanic"] == (1614.0, None)


GOOD = _row("2019-20", "All Residents", ">=18 Years", "68.5", "31000")
PNEUMOCOCCAL = {**GOOD, "vaccine": "Pneumococcal", "year_season": "2019"}


@pytest.mark.parametrize(
    ("changed", "rule"),
    [
        *BAD_IN_EITHER,
        ({"vaccine": "Zoster"}, "vaccines_known"),
        ({"dimension_type": "Income"}, "group_kinds_known"),
        ({"dimension": "Homeowner"}, "resident_groups_known"),
        ({"year_season": "2015-2020"}, "periods_are_years_or_seasons"),
        ({"year_season": "2019"}, "period_form_matches_vaccine"),
        ({"dimension": "Female"}, "all_residents_is_one_group"),
        ({"geography_type": "HHS Regions/National"}, "place_type_matches_place"),
        ({"population_sample_size": ""}, "estimate_has_a_resident_count"),
        ({"population_sample_size": "0"}, "no_estimate_from_no_residents"),
        ({"population_sample_size": "-5"}, "resident_counts_not_negative"),
    ],
)
def test_a_bad_row_fails_its_rule(tmp_path: Path, changed: dict[str, str], rule: str) -> None:
    assert rule in checks_not_passed(tmp_path, DS, [PNEUMOCOCCAL, {**GOOD, **changed}])


def test_good_rows_pass_every_rule(tmp_path: Path) -> None:
    assert checks_not_passed(tmp_path, DS, [PNEUMOCOCCAL, GOOD]) == set()


def test_a_repeated_cell_fails_the_grain_rule(tmp_path: Path) -> None:
    assert "one_row_per_cell" in checks_not_passed(tmp_path, DS, [GOOD, GOOD])


def test_a_load_with_no_number_fails_the_presence_rule(tmp_path: Path) -> None:
    assert "estimates_present" in checks_not_passed(tmp_path, DS, [{**GOOD, "coverage_estimate": "NA"}])
