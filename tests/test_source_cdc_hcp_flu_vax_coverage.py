"""cdc_hcp_flu_vax_coverage (influenza vaccination coverage among hospital health care personnel, data.cdc.gov
xerk-pcm8) through the catalog.

Synthetic records only (hard rule 5): the values are made up; the field names and labels are CDC's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests import vax_coverage_helpers as vax

DS = "cdc_hcp_flu_vax_coverage"
ALL = "All Health Care Personnel"


def _row(season: str, group: str, est: str) -> dict[str, str]:
    return {
        "vaccine": "Seasonal Influenza",
        "geography_type": "States",
        "geography": "Michigan",
        "year_season": season,
        "dimension": group,
        "coverage_estimate": est,
        "population_sample_size": "1000",
    }


RECORDS = [
    _row("2017-18", ALL, "86.0"),
    _row("2018-19", ALL, "88.0"),
    _row("2018-19", "Employees", "91.0"),
    _row("2018-19", "Licensed Independent Practitioners", "NR"),
]


@pytest.fixture
def personnel(tmp_path: Path) -> tuple[Registry, Engine]:
    return vax.loaded(tmp_path, DS, RECORDS)


def test_each_personnel_group_is_its_own_series(personnel: tuple[Registry, Engine]) -> None:
    rows = vax.series_rows(*personnel, DS, "influenza vaccination", "Michigan")
    by = {(r["condition"], r["year"]): r["value"] for r in rows}
    everyone = next(c for c, _ in by if "all health care personnel" in c)
    employees = next(c for c, _ in by if "employees" in c)
    assert by[(everyone, "2017-18")] == 86.0
    assert by[(everyone, "2018-19")] == 88.0
    assert by[(employees, "2018-19")] == 91.0
    assert all(r["lower"] is None and r["upper"] is None for r in rows)


def test_a_plain_vaccination_question_gets_no_personnel_figures() -> None:
    assert DS not in vax.sources_named("influenza vaccination")
    assert DS in vax.sources_named("healthcare worker influenza vaccination")


def test_a_load_without_the_interval_field_keeps_it_empty(personnel: tuple[Registry, Engine]) -> None:
    _, eng = personnel
    rows = vax.sql_rows(eng, f"SELECT ci_95, estimate_flag FROM {DS} WHERE coverage_estimate IS NULL")
    assert rows == [[None, "NR"]]


GOOD = _row("2018-19", ALL, "88.0")


@pytest.mark.parametrize(
    ("changed", "rule"),
    [
        *vax.BAD_IN_EITHER,
        ({"vaccine": "Tdap"}, "vaccines_known"),
        ({"dimension": "Volunteers"}, "personnel_groups_known"),
        ({"year_season": "2019"}, "seasons_are_seasons"),
        ({"geography_type": "National"}, "national_row_is_the_united_states"),
        ({"population_sample_size": "0"}, "estimate_has_a_sample"),
        ({"population_sample_size": "-5"}, "sample_sizes_not_negative"),
        ({"_95_ci": "90.0 to 80.0"}, "no_interval_published_yet"),
    ],
)
def test_a_bad_row_fails_its_rule(tmp_path: Path, changed: dict[str, str], rule: str) -> None:
    assert rule in vax.checks_not_passed(tmp_path, DS, [{**GOOD, **changed}])


def test_a_good_row_passes_every_rule(tmp_path: Path) -> None:
    assert vax.checks_not_passed(tmp_path, DS, [GOOD]) == set()


def test_a_repeated_cell_fails_the_grain_rule(tmp_path: Path) -> None:
    assert "one_row_per_cell" in vax.checks_not_passed(tmp_path, DS, [GOOD, GOOD])


def test_a_load_with_no_number_fails_the_presence_rule(tmp_path: Path) -> None:
    assert "estimates_present" in vax.checks_not_passed(tmp_path, DS, [{**GOOD, "coverage_estimate": "NR"}])
