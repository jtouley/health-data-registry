"""cdc_abcs_pneumococcal_serotypes (ABCs cases by serotype, data.cdc.gov qvzb-qs6p) through the real catalog.

The rows are invented for the test (hard rule 5) under CDC's own column names, age labels and serotype codes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_lake_helpers import built, registry, series
from tests.rule_rows_helpers import rule_statuses

DS = "cdc_abcs_pneumococcal_serotypes"
FIELDS = ("age_group_years", "site", "year", "ipd_serotype", "frequency_count")
ROWS = [
    ("Age <2", "All_Sites", "2023", "3", "3"),
    ("Age <2", "CA", "2023", "3", "3"),
    ("Age 65+", "All_Sites", "2023", "MISS", "5"),
    ("Age 65+", "GA", "2023", "MISS", "5"),
]


def test_cases_are_read_from_all_sites_only_and_keep_untyped_cases(tmp_path: Path) -> None:
    records = [dict(zip(FIELDS, row, strict=True)) for row in ROWS]
    engine, _manifest = built(tmp_path, DS, records)
    asked = "Streptococcus pneumoniae serotype"
    # 3 + 5 from All_Sites; the site rows, which repeat them, are not added again.
    assert [(r["year"], r["value"]) for r in series(engine, condition=asked, source_id=DS)] == [(2023, 8)]
    by_age = series(engine, condition=asked, age_group="Age 65+", source_id=DS)
    assert [r["value"] for r in by_age] == [5]


def test_a_plain_pneumococcal_question_is_not_answered_from_the_serotype_table() -> None:
    asks = registry().get(DS).semantic.series
    assert all("serotype" in s.asked_with for s in asks)


GOOD = [
    (age, site, 2023, "3", 1)
    for age in ("Age <2", "Age 2-4", "Age 5-17", "Age 18-49", "Age 50-64", "Age 65+")
    for site in ("All_Sites", "MN")
]


@pytest.mark.parametrize(
    ("bad", "rule"),
    [
        ([("Age <2", "MN", 2023, "3", 1)], "one_row_per_year_age_site_serotype"),
        ([("Age <2", "MN", 2024, "3", 2)], "all_sites_is_the_sites_combined"),
        ([("Age 0-1", "MN", 2023, "3", 1)], "age_group_codes"),
        ([("Age <2", "TX", 2023, "3", 1)], "site_codes"),
        ([("Age <2", "MN", 1997, "3", 1)], "year_not_before_1998"),
        ([("Age <2", "MN", 2023, "type 3", 1)], "serotype_label_shape"),
        ([("Age <2", "MN", 2023, "19A", 0)], "counts_are_at_least_one"),
    ],
)
def test_each_rule_fails_on_its_own_bad_row(bad: list[tuple[str, str, int, str, int]], rule: str) -> None:
    assert set(_statuses(GOOD).values()) == {"pass"}
    assert _statuses([*GOOD, *bad])[rule] != "pass"


def test_a_missing_total_fails_the_fill_rate() -> None:
    assert _statuses([r for r in GOOD if r[1] == "MN"])["every_age_group_and_the_total_present"] != "pass"


def _statuses(rows: list[tuple[str, str, int, str, int]]) -> dict[str, str]:
    columns = "age_group VARCHAR, site VARCHAR, year BIGINT, ipd_serotype VARCHAR, frequency_count BIGINT"
    return rule_statuses(DS, columns, rows)
