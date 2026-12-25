"""cdc_nrevss_rsv_2010_2020 (NREVSS RSV tests and detections by HHS region, data.cdc.gov 52kb-ccu2) through the real
catalog, on the made-up records of its transform fixture: the 10JUL2010 week date in the lake and the live load, the HHS region
number that is never a state, and the outlier mark."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import tools
from health_data_registry.live import load_live
from tests.fixture_lake_helpers import built, fixture_records, passing, registry, series, suggested

DS = "cdc_nrevss_rsv_2010_2020"


@pytest.mark.parametrize(
    "question",
    ["RSV detections by HHS region in 2012", "NREVSS RSV tests and detections 2010 to 2020"],
)
def test_a_question_about_rsv_laboratory_detections_finds_this_source(question: str) -> None:
    row = suggested(question, DS)
    assert row is not None and row["can_answer"] != "no", row


def _ask(engine: Any, **ask: Any) -> list[dict[str, Any]]:
    return series(engine, condition="RSV", source_id=DS, **ask)


def test_the_week_date_reads_in_the_lake(tmp_path: Path) -> None:
    held = _ask(passing(tmp_path, DS), locations=["Region 1"])
    assert {str(r["year"]) for r in held} == {"2012-01-07", "2012-01-14"}
    # PCR and antigen detections are two series, never added.
    assert sorted(r["value"] for r in held) == [6, 14, 19]


def test_the_week_date_reads_in_the_in_memory_load_a_live_read_uses() -> None:
    # This source is public, so no engine reads it live; load_live is the projection every live read goes through.
    con = duckdb.connect()
    load_live(con, registry().get(DS), fixture_records(DS))
    got = con.execute(f'SELECT DISTINCT week_end, region FROM "{DS}" ORDER BY ALL').fetchall()
    assert got == [
        (datetime.date(2012, 1, 7), "Region 1"),
        (datetime.date(2012, 1, 7), "Region 10"),
        (datetime.date(2012, 1, 14), "Region 1"),
        (datetime.date(2020, 6, 27), "Region 10"),
    ]


def test_a_region_number_is_never_read_as_a_state(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    assert {r["location"] for r in _ask(engine)} == {"Region 1", "Region 10"}
    assert {r["location"] for r in _ask(engine, locations=["Region 10"])} == {"Region 10"}
    # "10" is Delaware's FIPS code: a question about Delaware reads no region row.
    found = tools.get_series(
        engine.registry, engine, condition="RSV", source_id=DS, locations=["Delaware"], fmt="json"
    )
    assert isinstance(found, dict) and found["refused"] == "filter_matched_nothing", found


def test_the_outlier_mark_and_an_empty_count_are_kept(tmp_path: Path) -> None:
    rows = _ask(passing(tmp_path, DS), locations=["Region 10"])
    by_value = {r["value"]: r["flag"] for r in rows}
    # CDC's own code, 1 on the outlier week (its meaning is said in the answer's notes); an empty count stays empty.
    assert (by_value[33], by_value[0]) == ("1", "0")
    assert None in by_value


@pytest.mark.parametrize(
    "change,rule",
    [
        ({"repweekdate": "08JAN2012"}, "week_end_is_a_saturday"),
        ({"rsvpos": "-1"}, "detections_not_negative"),
        ({"rsvpos": "999"}, "detections_within_tests"),
        ({"rsvtest": "-1"}, "tests_not_negative"),
    ],
)
def test_a_broken_row_is_seen_by_its_rule(tmp_path: Path, change: dict[str, str], rule: str) -> None:
    records = fixture_records(DS)
    records[0] = {**records[0], **change}
    _, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    status = {r["test"]: r["status"] for r in manifest.quality["results"]}
    assert status[rule] in ("fail", "warn")


@pytest.mark.parametrize(
    "field,rule",
    [
        ("repweekdate", "weeks_present"),
        ("rsvpos", "some_detections_present"),
        ("rsvtest", "some_tests_present"),
    ],
)
def test_an_emptied_column_is_seen(tmp_path: Path, field: str, rule: str) -> None:
    records = [{k: v for k, v in r.items() if k != field} for r in fixture_records(DS)]
    _, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None
    assert {r["test"]: r["status"] for r in manifest.quality["results"]}[rule] == "fail"


def test_a_repeated_week_region_and_test_type_is_seen(tmp_path: Path) -> None:
    records = fixture_records(DS)
    _, manifest = built(tmp_path, DS, [*records, records[0]])
    assert manifest.quality is not None
    status = {r["test"]: r["status"] for r in manifest.quality["results"]}
    assert status["one_row_per_week_region_test_type"] == "fail"
