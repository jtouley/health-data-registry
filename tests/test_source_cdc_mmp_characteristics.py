"""cdc_mmp_characteristics (the item tables of CDC's Medical Monitoring Project reports) through the real catalog.

Synthetic records only (hard rule 5): the figures are made up; the headings, answers and marks are CDC's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_lake_helpers import built, fixture_records, passing, series

DS = "cdc_mmp_characteristics"
LABEL = "Adults with diagnosed HIV: {} (%), United States (CDC Medical Monitoring Project)"


def test_the_fixture_passes_every_rule(tmp_path: Path) -> None:
    passing(tmp_path, DS)


@pytest.mark.parametrize(
    ("words", "value"),
    [
        ("current cigarette smoking", 11.1),
        ("a test for all of gonorrhea, chlamydia and syphilis in the past 12 months (medical record)", 33.3),
    ],
)
def test_a_headline_item_reads_its_own_row_among_all_adults(tmp_path: Path, words: str, value: float) -> None:
    got = series(passing(tmp_path, DS), condition=LABEL.format(words), source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2022, value)]


@pytest.mark.parametrize(
    ("change", "rule"),
    [({"group_heading": None}, "one_row_per_answer"), ({"row_label": "Current smoker"}, "one_row_per_item")],
)
def test_a_broken_load_fails_its_rule(tmp_path: Path, change: dict[str, str | None], rule: str) -> None:
    records = fixture_records(DS)
    if "group_heading" in change:
        for r in records:
            if r["table_number"] == "Table 7":
                r.update(change)
    else:
        records.append(dict(records[0], cycle_year="2022", row_number="99", outcome="Total population"))
    _engine, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    assert {r["test"]: r["status"] for r in manifest.quality["results"]}[rule] == "fail"
