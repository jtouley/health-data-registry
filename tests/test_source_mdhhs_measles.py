"""MDHHS's redesigned measles dashboard: what its five sources read, and that their contract rules can fail.

Every row here is made up (hard rule 5); the field names and labels are the dashboard's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, history, tools
from health_data_registry.adapters.extensions import ExtensionLayoutRefused, field_by_value
from health_data_registry.cli import _drift
from health_data_registry.history import METADATA
from health_data_registry.staging import raw_fields
from tests.fixture_lake_helpers import built, fixture_records, registry
from tests.michigan_models_helpers import engine

COUNTY, STATE = "mdhhs_measles_county", "mdhhs_measles_state"
WEEKLY, SPLITS = "mdhhs_measles_weekly", "mdhhs_measles_breakdowns"
STATUS = "mdhhs_measles_county_status"


def failed(tmp_path: Path, dataset: str, records: list[dict[str, Any]]) -> set[str]:
    _engine, manifest = built(tmp_path, dataset, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    return {r["test"] for r in manifest.quality["results"] if r["status"] != "pass"}


def changed(dataset: str, at: int, **values: Any) -> list[dict[str, Any]]:
    records = fixture_records(dataset)
    records[at] = {**records[at], **values}
    return records


@pytest.mark.parametrize(
    ("dataset", "records", "rule"),
    [
        (COUNTY, changed(COUNTY, 0, **{"SUM(Outbreak case count) (alias)": "99"}), "outbreak_within_total"),
        (COUNTY, fixture_records(COUNTY)[1:], "every_county_once"),
        (STATE, changed(STATE, 0, **{"SUM(cases (By!Date)) (alias)": None}), "no_empty_counts"),
        (WEEKLY, changed(WEEKLY, 0, **{"Case Date": "2026-01-04"}), "weeks_end_saturday"),
        (WEEKLY, changed(WEEKLY, 0, **{"Case Date": "2025-12-27"}), "week_listed_in_its_saturday_year"),
        (SPLITS, changed(SPLITS, 0, **{"AGG(% age) (alias)": "150"}), "percent_in_range"),
        (SPLITS, changed(SPLITS, 0, **{"AGG(% age) (alias)": "0.5"}), "percent_is_count_over_total"),
        (STATUS, changed(STATUS, 0, **{"Transmission status (alias)": "Elevated"}), "status_known"),
    ],
)
def test_a_rule_fails_on_the_rows_it_guards_against(
    tmp_path: Path, dataset: str, records: list[dict[str, Any]], rule: str
) -> None:
    assert rule in failed(tmp_path, dataset, records)


def test_the_statewide_figures_come_from_the_worksheet_that_shows_each(tmp_path: Path) -> None:
    """Each statewide figure is read from its own worksheet's own field."""
    eng = engine(registry(), tmp_path, STATE, fixture_records(STATE))
    got = eng.query_sql(f"SELECT worksheet, figure_count FROM {STATE} ORDER BY ALL")["rows"]
    assert got == [["Case count", 50], ["County table", 20], ["Death count", 0], ["Hospitalized count", 5]]


def test_each_split_reads_its_own_fields(tmp_path: Path) -> None:
    eng = engine(registry(), tmp_path, SPLITS, fixture_records(SPLITS))
    got = eng.query_sql(f"SELECT category, cases, percent FROM {SPLITS} WHERE worksheet = 'Hospitalized'")
    assert sorted(got["rows"]) == [["Hospitalized", 1, 10.0], ["Not Hospitalized", 9, 90.0]]


def test_field_by_value_copies_the_field_each_row_s_table_publishes() -> None:
    args = field_by_value.Args(by="worksheet", fields={"cases": {"Old": "A", "New": "B (alias)"}})
    con = duckdb.connect()
    con.execute('CREATE TABLE raw ("worksheet" VARCHAR, "A" VARCHAR, "B (alias)" VARCHAR)')
    con.execute("INSERT INTO raw VALUES ('Old', '1', NULL), ('New', NULL, ' 2 '), ('Other', '3', '4')")
    step = field_by_value.staging(args, "raw", field_by_value.input_fields(args))
    assert step.rows_per_row == 1 and step.fields == ("worksheet", "A", "B (alias)", "cases")
    got = con.execute(f"SELECT worksheet, cases FROM {step.sql} ORDER BY ALL").fetchall()  # noqa: S608
    assert got == [("New", " 2 "), ("Old", "1"), ("Other", None)]


def test_field_by_value_makes_no_field_whose_published_fields_are_all_gone() -> None:
    args = field_by_value.Args(by="worksheet", fields={"cases": {"Old": "A"}, "flag": {"Old": "A flag"}})
    step = field_by_value.staging(args, "raw", ["worksheet", "A"])
    assert step.fields == ("worksheet", "A", "cases")  # "flag" is not counted: nothing in the load makes it
    con = duckdb.connect()
    con.execute('CREATE TABLE raw ("worksheet" VARCHAR, "A" VARCHAR)')
    con.execute("INSERT INTO raw VALUES ('Old', '1')")
    assert con.execute(f"SELECT flag FROM {step.sql}").fetchall() == [(None,)]  # noqa: S608
    with pytest.raises(ExtensionLayoutRefused, match="no field worksheet"):
        field_by_value.staging(args, "raw", ["A"])
    with pytest.raises(ExtensionLayoutRefused, match="already has a field"):
        field_by_value.staging(args, "raw", ["worksheet", "cases"])


@pytest.mark.parametrize("fields", [{"cases": {}}, {"Cases": {"Old": "A"}}, {"cases": {"Old": 'a "b"'}}])
def test_field_by_value_refuses_names_sql_cannot_hold(fields: dict[str, dict[str, str]]) -> None:
    with pytest.raises(ValueError):
        field_by_value.Args(by="worksheet", fields=json.loads(json.dumps(fields)))


def test_the_drift_check_asks_the_publisher_only_for_what_it_still_sends() -> None:
    ds = registry().get(COUNTY)
    reads = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    assert ds.entry.history is not None
    ours = set(ds.entry.history.retired_fields) | METADATA
    assert _drift(ds, reads, set(reads) - ours) == ""
    assert "SUM(County case count) (alias)" in _drift(
        ds, reads, set(reads) - ours - {"SUM(County case count) (alias)"}
    )


def test_a_category_the_dashboard_took_out_of_a_split_is_no_longer_served() -> None:
    rule = registry().get(SPLITS).entry.history
    assert rule is not None

    def row(category: str, cases: str, year: str = "2026") -> dict[str, str]:
        return {"view": "Caseinformation", "worksheet": "Hospitalized", "Year (str)": year,
                "Hospitalized (alias)": category, "SUM(cases (By!Hospitalization)) (alias)": cases}  # fmt: skip

    reads = [
        history.Read("2026-01-01", [row("Yes", "2"), row("Unknown", "1"), row("Yes", "5", "2025")]),
        history.Read("2026-01-02", [row("Yes", "3")]),
    ]
    got = {(r["Year (str)"], r["Hospitalized (alias)"]) for r in history.serve(rule, reads).rows}
    assert got == {("2026", "Yes"), ("2025", "Yes")}  # 2025 was not in the later read, so it stays


@pytest.mark.parametrize(("condition", "outbreak"), [("measles", False), ("outbreak measles", True)])
def test_outbreak_cases_answer_only_a_question_about_outbreaks(
    tmp_path: Path, condition: str, outbreak: bool
) -> None:
    eng = engine(registry(), tmp_path, STATE, fixture_records(STATE))
    got = tools.get_series(
        registry(), eng, condition=condition, locations=["Michigan"], measure="cases", fmt="json"
    )
    assert (20 in {r[2] for r in got["rows"]}) is outbreak


def test_a_week_is_in_the_year_mdhhs_lists_it_under_and_never_added_into_a_year(tmp_path: Path) -> None:
    """The week that spans New Year is MDHHS's new year's, though the MMWR calendar gives it to the old one."""

    def week(year: str, ending: str, cases: str) -> dict[str, str]:
        return {"view": "Summary", "worksheet": "Epi curve table", "Year (str)": year, "Case Date": ending,
                "SUM(cases (By!Date)) (alias)": cases, "hdr_read_date": "2026-01-08"}  # fmt: skip

    records = [
        week("2025", "2025-12-27", "3"),
        week("2026", "2026-01-03", "2"),
        week("2026", "2026-01-10", "4"),
    ]
    eng = engine(registry(), tmp_path, WEEKLY, records)
    got = tools.get_series(
        registry(), eng, condition="weekly measles cases", source_id=WEEKLY, year_start=2026, fmt="json"
    )
    assert [(str(r[1]), r[2]) for r in got["rows"]] == [("2026-01-03", 2), ("2026-01-10", 4)]
    said = analysis.get_trend(
        registry(), eng, condition="weekly measles cases", location="Michigan", source_id=WEEKLY, fmt="json"
    )
    assert "get_series only" in str(said)
