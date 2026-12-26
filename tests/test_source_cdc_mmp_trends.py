"""cdc_mmp_trends (the trend tables of CDC's Medical Monitoring Project 2022 report) through the real catalog.

Synthetic records only (hard rule 5): the figures are made up; the labels and marks are CDC's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_lake_helpers import built, fixture_records, passing, rule_statuses, series

DS = "cdc_mmp_trends"


def test_the_fixture_passes_every_rule(tmp_path: Path) -> None:
    passing(tmp_path, DS)


def test_all_adults_and_transgender_women_read_their_own_rows_by_cycle_year(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    everyone = series(engine, condition="HIV unstable housing", source_id=DS)
    women = series(engine, condition="HIV unstable housing", sex="transgender women", source_id=DS)
    assert [(r["year"], r["value"]) for r in everyone] == [(2021, 11.1), (2022, 12.2)]
    assert [(r["year"], r["value"]) for r in women] == [(2021, 22.2), (2022, 33.3)]


@pytest.mark.parametrize(
    ("label", "rule"), [("Another groupg", "every_group_named"), ("Overall", "one_row_per_key")]
)
def test_a_broken_load_fails_its_rule(tmp_path: Path, label: str, rule: str) -> None:
    records = fixture_records(DS)
    next(r for r in records if r["row_label"] == "Persons who inject drugsg")["row_label"] = label
    if label == "Overall":
        records.append(
            dict(next(r for r in records if r["row_label"] == "Overall" and r["outcome"] == "2022"))
        )
    assert rule_statuses(tmp_path, DS, records)[rule] == "fail"


def test_a_label_nobody_has_read_is_never_all_adults(tmp_path: Path) -> None:
    records = fixture_records(DS)
    next(r for r in records if r["row_label"] == "Persons who inject drugsg")["row_label"] = "Overall, adults"
    engine, _manifest = built(tmp_path, DS, records)
    got = series(engine, condition="HIV unstable housing", source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2021, 11.1), (2022, 12.2)]


@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ("art_prescription", 82.2),
        ("art_dose_adherence", 61.1),
        ("sustained_viral_suppression", 62.2),
        ("cd4_200_or_more", 93.3),
        ("good_self_rated_health", 23.0),
        ("unmet_need_mental_health", 24.0),
        ("unstable_housing_or_homelessness", 12.2),
        ("unemployment", 26.0),
        ("food_insecurity", 27.0),
    ],
)
def test_each_table_and_column_reads_its_own_measure(tmp_path: Path, metric: str, value: float) -> None:
    engine = passing(tmp_path, DS)
    label = next(s.label for s in engine.registry.datasets[DS].semantic.series if s.metric == metric)
    got = series(engine, condition=label, source_id=DS)
    assert [r["value"] for r in got if r["year"] == 2022] == [value]


def test_ages_18_to_24_read_their_own_row(tmp_path: Path) -> None:
    got = series(passing(tmp_path, DS), condition="HIV unstable housing", age_group="18-24", source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2022, 55.5)]
