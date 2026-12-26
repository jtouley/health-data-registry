"""cdc_mmp_by_group (CDC's Medical Monitoring Project report tables) through the real catalog.

Synthetic records only (hard rule 5): the figures are made up; the headings, labels and marks are CDC's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.fixture_lake_helpers import built, fixture_records, passing, series

DS = "cdc_mmp_by_group"


def _row(records: list[dict[str, Any]], label: str) -> dict[str, Any]:
    return next(r for r in records if r["row_label"] == label)


def test_the_fixture_passes_every_rule(tmp_path: Path) -> None:
    passing(tmp_path, DS)


@pytest.mark.parametrize(
    ("label", "change", "rule"),
    [
        ("Cisgender meng", {"interval_text": "12.2–10.0"}, "interval_in_order"),
        ("Cisgender meng", {"estimate_text": "about 11"}, "estimate_read_or_withheld"),
        ("Cisgender meng", {"estimate_text": "111.1"}, "estimate_in_range"),
        ("Cisgender meng", {"estimate_text": "99.0"}, "estimate_inside_interval"),
        ("Cisgender meng", {"row_label": "Cisgender womeng"}, "one_row_per_key"),
        ("Cisgender meng", {"unplaced_text": "see"}, "every_cell_placed"),
        ("Cisgender meng", {"row_label": "Another genderg"}, "every_group_named"),
        ("Cisgender meng", {"interval_text": "10.0–"}, "interval_read"),
    ],
)
def test_a_broken_load_fails_its_rule(tmp_path: Path, label: str, change: dict[str, str], rule: str) -> None:
    records = fixture_records(DS)
    _row(records, label).update(change)
    _engine, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    status = {r["test"]: r["status"] for r in manifest.quality["results"]}
    assert status[rule] in ("fail", "warn")


@pytest.mark.parametrize(
    ("sex", "value"), [("transgender women", 29.9), ("transgender", 33.3), ("women", 12.2), ("men", 11.1)]
)
def test_housing_by_gender_reads_cdcs_own_row(tmp_path: Path, sex: str, value: float) -> None:
    got = series(passing(tmp_path, DS), condition="HIV unstable housing", sex=sex, source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2022, value)]


def test_everyone_is_the_total_row_and_not_a_priority_population(tmp_path: Path) -> None:
    got = series(passing(tmp_path, DS), condition="HIV unstable housing", source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2022, 12.0)]


def test_a_label_nobody_has_read_is_never_all_adults(tmp_path: Path) -> None:
    records = fixture_records(DS)
    _row(records, "Cisgender meng")["row_label"] = "Cisgender meng, h"
    engine, _manifest = built(tmp_path, DS, records)
    got = series(engine, condition="HIV unstable housing", source_id=DS)
    assert [(r["year"], r["value"]) for r in got] == [(2022, 12.0)]


def test_a_mark_printed_after_the_interval_is_kept(tmp_path: Path) -> None:
    records = fixture_records(DS)
    _row(records, "Cisgender meng")["interval_text"] = "10.0–12.2*"
    engine, _manifest = built(tmp_path, DS, records)
    got = series(engine, condition="HIV unstable housing", sex="men", source_id=DS)
    assert [r["flag"].count("*") > 0 for r in got] == [True]
