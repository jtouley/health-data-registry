"""The two NREVSS tables by region, through the real catalog: cdc_nrevss_covid_regions (data.cdc.gov gvsb-yw6g) and
cdc_nrevss_enteric_positivity (yewv-3x24).

Synthetic records only (hard rule 5): the values below are made up; the field names and codes are the publisher's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.nrevss_helpers import check_rule_fails, series_values

COVID = "cdc_nrevss_covid_regions"
ENTERIC = "cdc_nrevss_enteric_positivity"


def _covid(level: str, week: str, posted: str, pct: str) -> dict[str, str]:
    return {
        "level": level,
        "mmwrweek_end": f"{week}T00:00:00.000",
        "posted": f"{posted}T10:00:00.000",
        "percent_pos": pct,
        "number_tested": "100",
        "percent_pos_2_week": pct,
        "number_tested_2_week": "200",
        "percent_pos_4_week": pct,
        "number_tested_4_week": "400",
        "perc_diff": "0.1",
    }


COVID_RECORDS = [
    _covid("National", "2024-01-06", "2024-01-11", "4.0"),
    _covid("National", "2024-01-06", "2024-01-18", "4.2"),
    _covid("Region 5", "2024-01-06", "2024-01-11", "5.5"),
    _covid("National", "2024-01-13", "2024-01-18", "3.9"),
]


def _enteric(pathogen: str, level: str, pct: str) -> dict[str, str]:
    return {
        "surveillance_year": "2023-24",
        "pathogen": pathogen,
        "mmwrweek_end": "2024-01-06T00:00:00.000",
        "level": level,
        "tests": "100",
        "percent_positive_3wma": pct,
        "posted": "2024-01-19T00:00:00.000",
    }


ENTERIC_RECORDS = [
    _enteric("Norovirus", "National", "12.5"),
    _enteric("Norovirus", "MID", "14.1"),
    _enteric("Enteric_Adenovirus", "National", "2.0"),
]


def test_each_covid_week_is_read_from_its_newest_release(tmp_path: Path) -> None:
    got, answer = series_values(tmp_path, COVID, COVID_RECORDS, "COVID-19", ["United States", "Region 5"])
    # The National week of 6 January was published twice: only the later release's 4.2 is read.
    assert got == [
        ("Region 5", "2024-01-06", 5.5),
        ("United States", "2024-01-06", 4.2),
        ("United States", "2024-01-13", 3.9),
    ], answer
    assert "newest release" in answer


@pytest.mark.parametrize(
    ("condition", "place", "value"),
    [
        ("Norovirus", "United States", 12.5),
        ("Norovirus", "Midwest", 14.1),
        ("Enteric adenovirus", "United States", 2.0),
    ],
)
def test_an_enteric_figure_is_read_as_published_and_said_to_be_an_average(
    tmp_path: Path, condition: str, place: str, value: float
) -> None:
    got, answer = series_values(tmp_path, ENTERIC, ENTERIC_RECORDS, condition, [place])
    assert [g[2] for g in got] == [value], answer
    assert "3-week centred moving average" in answer


COVID_TABLE = (
    COVID,
    "level VARCHAR, week_end DATE, posted TIMESTAMP, percent_positive DOUBLE, tests BIGINT, percent_positive_2_week DOUBLE, tests_2_week BIGINT, percent_positive_4_week DOUBLE, tests_4_week BIGINT, percent_change_from_prior_week DOUBLE",
    [
        ("National", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 1", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 2", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 3", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 4", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 5", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 6", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 7", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 8", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 9", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
        ("Region 10", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1),
    ],
)
ENTERIC_TABLE = (
    ENTERIC,
    "pathogen VARCHAR, level VARCHAR, week_end DATE, surveillance_year VARCHAR, tests BIGINT, percent_positive_3wma DOUBLE, posted TIMESTAMP",
    [
        ("Norovirus", "National", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19"),
        ("Rotavirus", "National", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19"),
        ("Enteric_Adenovirus", "National", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19"),
        ("Norovirus", "NE", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19"),
        ("Norovirus", "MID", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19"),
        ("Norovirus", "SOUTH", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19"),
        ("Norovirus", "WEST", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19"),
    ],
)


@pytest.mark.parametrize(
    ("table", "bad", "rule", "status"),
    [
        (
            COVID_TABLE,
            [("National", "2024-01-06", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1)],
            "one_row_per_cell",
            "fail",
        ),
        (
            COVID_TABLE,
            [("Region 11", "2024-01-13", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1)],
            "levels_known",
            "warn",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-12", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, 400, 0.1)],
            "week_end_is_a_saturday",
            "warn",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", 100.1, 100, 4.0, 200, 4.0, 400, 0.1)],
            "percent_between_0_and_100",
            "fail",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", -0.1, 100, 4.0, 200, 4.0, 400, 0.1)],
            "percent_between_0_and_100",
            "fail",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", 4.0, 100, 101.0, 200, 4.0, 400, 0.1)],
            "percent_2_week_between_0_and_100",
            "fail",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", 4.0, 100, 4.0, 200, 101.0, 400, 0.1)],
            "percent_4_week_between_0_and_100",
            "fail",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", 4.0, -1, 4.0, 200, 4.0, 400, 0.1)],
            "tests_not_negative",
            "fail",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", 4.0, 100, 4.0, -1, 4.0, 400, 0.1)],
            "tests_2_week_not_negative",
            "fail",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", 4.0, 100, 4.0, 200, 4.0, -1, 0.1)],
            "tests_4_week_not_negative",
            "fail",
        ),
        (
            COVID_TABLE,
            [("National", "2024-01-13", "2024-01-11", None, 100, 4.0, 200, 4.0, 400, 0.1)],
            "weekly_values_filled",
            "warn",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2024-01-06", "2023-24", 100, 5.0, "2024-01-19")],
            "one_row_per_cell",
            "fail",
        ),
        (
            ENTERIC_TABLE,
            [("Sapovirus", "National", "2024-01-13", "2023-24", 100, 5.0, "2024-01-19")],
            "pathogen_codes",
            "warn",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "Midwest", "2024-01-13", "2023-24", 100, 5.0, "2024-01-19")],
            "levels_known",
            "warn",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2024-01-12", "2023-24", 100, 5.0, "2024-01-19")],
            "week_end_is_a_saturday",
            "warn",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2024-01-13", "2023-24", 100, 100.1, "2024-01-19")],
            "percent_between_0_and_100",
            "fail",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2024-01-13", "2023-24", 100, -0.1, "2024-01-19")],
            "percent_between_0_and_100",
            "fail",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2024-01-13", "2023-24", -1, 5.0, "2024-01-19")],
            "tests_not_negative",
            "fail",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2024-01-13", "2023-24", 100, None, "2024-01-19")],
            "weekly_values_filled",
            "warn",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2025-10-04", "2023-24", 100, 5.0, "2024-01-19")],
            "week_in_its_surveillance_year",
            "warn",
        ),
        (
            ENTERIC_TABLE,
            [("Norovirus", "National", "2024-01-13", "2023-24", 100, 5.0, "2024-01-26")],
            "one_release_in_the_table",
            "warn",
        ),
    ],
)
def test_each_contract_rule_fails_on_its_own_bad_row(
    table: tuple[str, str, list[tuple[object, ...]]],
    bad: list[tuple[object, ...]],
    rule: str,
    status: str,
) -> None:
    dataset_id, columns, good = table
    check_rule_fails(dataset_id, columns, good, bad, rule, status)
