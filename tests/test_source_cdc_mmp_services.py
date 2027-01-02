"""cdc_mmp_services (Table 19 of CDC's Medical Monitoring Project reports) through the real catalog.

Synthetic records only (hard rule 5): the figures are made up; the service names and marks are CDC's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from tests.fixture_lake_helpers import fixture_records, passing, registry, rule_statuses, series

DS = "cdc_mmp_services"


def test_the_fixture_passes_every_rule(tmp_path: Path) -> None:
    passing(tmp_path, DS)


LABEL = "Adults with diagnosed HIV: {} (%), United States (CDC Medical Monitoring Project)"


@pytest.mark.parametrize(
    ("asked", "value"),
    [
        ("received dental care in the past 12 months", 11.1),
        ("needed but did not receive dental care, of all adults with HIV", 2.2),
        ("needed but did not receive dental care, of those who needed it (2021 and 2022 cycles)", 16.7),
    ],
)
def test_each_measure_of_a_service_reads_its_own_yes_row(tmp_path: Path, asked: str, value: float) -> None:
    got = series(passing(tmp_path, DS), condition=LABEL.format(asked), source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2022, value)]


@pytest.mark.parametrize(
    ("asked", "service"),
    [
        ("HIV dental care", "Dental care"),
        ("HIV dental", "Dental care"),
        ("HIV patient navigation", "Patient navigation services"),
        ("HIV domestic violence", "Domestic violence services"),
    ],
)
def test_the_short_words_for_a_service_name_its_three_measures(asked: str, service: str) -> None:
    got = [s.filters["service"] for ds, s in tools.series_for(registry(), asked) if ds.id == DS]
    assert got == [service] * 3


@pytest.mark.parametrize(
    ("asked", "ask"), [("dental care", "HIV dental care"), ("domestic violence", "HIV domestic violence")]
)
def test_a_service_named_without_hiv_is_pointed_onwards(asked: str, ask: str) -> None:
    assert tools.series_for(registry(), asked) == []
    assert any(f"ask for '{ask}'" in line for line in tools.gated_hints(registry(), asked))


@pytest.mark.parametrize(
    ("group", "rule"), [("Another service", "every_row_named"), ("Dental care", "one_row_per_key")]
)
def test_a_broken_load_fails_its_rule(tmp_path: Path, group: str, rule: str) -> None:
    records = fixture_records(DS)
    if group == "Dental care":
        records.append(dict(records[0]))
    else:
        records[0]["row_group"] = group
    assert rule_statuses(tmp_path, DS, records)[rule] == "fail"


def test_counts_that_disagree_among_those_with_a_need_are_flagged(tmp_path: Path) -> None:
    records = fixture_records(DS)
    next(r for r in records if r["outcome"].startswith("Among") and r["row_label"] == "Yes")["count_text"] = (
        "1"
    )
    assert rule_statuses(tmp_path, DS, records)["need_counts_agree"] == "warn"
