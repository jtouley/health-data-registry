"""cdc_mmp_trends (the trend tables of CDC's Medical Monitoring Project 2022 report) through the real catalog.

Synthetic records only (hard rule 5): the figures are made up; the labels and marks are CDC's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_lake_helpers import built, fixture_records, passing, series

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
    _engine, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    assert {r["test"]: r["status"] for r in manifest.quality["results"]}[rule] == "fail"


def test_a_label_nobody_has_read_is_never_all_adults(tmp_path: Path) -> None:
    records = fixture_records(DS)
    next(r for r in records if r["row_label"] == "Persons who inject drugsg")["row_label"] = "Overall, adults"
    engine, _manifest = built(tmp_path, DS, records)
    got = series(engine, condition="HIV unstable housing", source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2021, 11.1), (2022, 12.2)]
