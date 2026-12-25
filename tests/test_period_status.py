"""How final a published row is, read from what each contract declares (idDimensions), never per source.

idDimensions.provisionalFlag names the column in which a publisher marks its provisional rows;
idDimensions.datasetStatus quotes a publisher's statement that holds for its whole table (issue #191);
idDimensions.periodStatuses quotes a status the publisher states in its notes for named periods, tied to the
file's sha256 (issue #594). Synthetic contracts only (hard rule 5).
"""

from __future__ import annotations

import copy
import dataclasses
import importlib
import sys
from functools import cache
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from health_data_registry import analysis
from health_data_registry import transform_gen as tg
from health_data_registry.period_status import (
    NO_PERIOD_STATUS,
    PART_YEAR,
    PERIOD_END_UNSTATED,
    PERIOD_STATUS,
    STALE_PERIOD_NOTES,
    UNMARKED_STATUS,
    YEAR_NOT_OVER,
    period_status_sql,
    summed_period_status_sql,
    year_not_over,
)
from health_data_registry.published import period
from health_data_registry.query import period_mark_sql
from health_data_registry.registry import (
    Registry,
    RegistryError,
    _check_period_status_readable,
    load_registry,
    parse_contract,
)

ROOT = Path(__file__).resolve().parents[1]

DOC: dict[str, Any] = {
    "apiVersion": "v3.2.0",
    "kind": "DataContract",
    "id": "toy",
    "version": "0.1.0",
    "status": "draft",
    "customProperties": [
        {"property": "unreliableRule", "value": {"kind": "none", "description": "None stated."}},
        {"property": "rawLoad", "value": {"mode": "snapshot"}},
    ],
    "schema": [
        {
            "name": "toy",
            "customProperties": [
                {"property": "totalRows", "value": "none"},
                {
                    "property": "idDimensions",
                    "value": {"condition": "cause", "period": "week", "provisionalFlag": None},
                },
            ],
            "properties": [
                {
                    "name": "cause",
                    "physicalType": "VARCHAR",
                    "logicalType": "string",
                    "description": "The cause.",
                    "customProperties": [{"property": "role", "value": "dimension"}],
                },
                {
                    "name": "pct",
                    "physicalType": "DOUBLE",
                    "logicalType": "number",
                    "description": "A percent.",
                    "customProperties": [{"property": "role", "value": "measure"}],
                },
                {
                    "name": "mark",
                    "physicalType": "VARCHAR",
                    "logicalType": "string",
                    "description": "The publisher's provisional mark.",
                    "customProperties": [{"property": "role", "value": "attribute"}],
                },
            ],
        }
    ],
}
STATEMENT = {
    "status": "provisional",
    "statement": "All data are provisional.",
    "source": "https://example.gov/a",
}


def _contract(**ids: Any) -> Any:
    doc = copy.deepcopy(DOC)
    doc["schema"][0]["customProperties"][1]["value"].update(ids)
    return parse_contract(doc, expected_id="toy")


def _cells(sql: str, rows: str = "") -> list[Any]:
    """The status SQL run over synthetic rows of the one column 'mark'."""
    return [r[0] for r in duckdb.connect().execute(f"SELECT {sql}" + rows).fetchall()]


@cache
def _registry() -> Registry:
    return load_registry(ROOT)


def _ids(raw: Any) -> dict[str, Any]:
    found = [p for p in raw["schema"][0].get("customProperties") or [] if p["property"] == "idDimensions"]
    return dict(found[0]["value"] or {}) if found else {}


def test_every_contract_s_declared_status_is_what_the_server_reads() -> None:
    """Whatever a contract declares in idDimensions is what every answer reads, for every source at once."""
    for ds in _registry().datasets.values():
        ids = _ids(ds.contract.raw)
        flag = ids.get("provisionalFlag")
        if flag is None:
            assert ds.contract.provisional_column is None, ds.id
        else:
            # Named by column or publisher field; a period column with periodMarks reads its marks from there.
            col = next(c for c in ds.contract.columns if flag in (c.name, c.source_field))
            assert ds.contract.provisional_column == (None if col.period_marks else col.name), ds.id
        declared = ids.get("datasetStatus")
        got = ds.contract.dataset_status
        assert (got is None) == (declared is None), ds.id
        if got is not None and declared is not None:
            assert (got.status, got.statement, got.source) == tuple(declared[k] for k in STATEMENT), ds.id
        notes = ids.get("periodStatuses")
        got_notes = ds.contract.period_statuses
        assert (got_notes is None) == (notes is None), ds.id
        if got_notes is not None and notes is not None:
            assert got_notes.raw_sha256 == str(notes["rawSha256"]).lower(), ds.id
            assert dict(got_notes.by_period) == {str(k): str(v) for k, v in notes["byPeriod"].items()}, ds.id


def test_a_marked_row_keeps_the_publisher_s_mark_and_an_unmarked_one_is_never_called_final() -> None:
    sql = period_status_sql(_contract(provisionalFlag="mark"))
    assert sql is not None
    got = _cells(sql, " FROM (VALUES ('(provisional)'), (NULL), ('  '), ('it''s new')) t(mark)")
    assert got == [
        'provisional: the publisher marks this row "(provisional)"',
        UNMARKED_STATUS,
        UNMARKED_STATUS,
        'provisional: the publisher marks this row "it\'s new"',
    ]
    assert UNMARKED_STATUS.startswith("not marked provisional:")
    assert "doesn't say an unmarked row is final" in UNMARKED_STATUS


def test_the_intermediate_model_carries_the_status_column_with_a_not_null_test() -> None:
    """The status is a column of each declaring source's intermediate model (dbt), not worked out in a tool."""
    for ds in [*tg.stored(_registry()), *tg.live_only(_registry())]:
        cols = {name: sql for name, _t, sql, _d in tg.derived_columns(ds.contract)}
        declared = ds.contract.provisional_column or ds.contract.dataset_status or ds.contract.period_statuses
        assert (PERIOD_STATUS in cols) == bool(declared), ds.id
        if declared:
            assert cols[PERIOD_STATUS] == period_status_sql(ds.contract), ds.id
            model = yaml.safe_load(tg.intermediate_yml(ds))["models"][0]
            (col,) = [c for c in model["columns"] if c["name"] == PERIOD_STATUS]
            assert col["data_tests"] == ["not_null"], ds.id


def test_notes_period_statuses_apply_only_when_the_file_hash_matches() -> None:
    """A later file cannot inherit a status recorded for an earlier one (#594)."""
    ds = _registry().get("ahead_ehe_indicators")
    sql = period_status_sql(ds.contract)
    assert sql is not None and "document_sha256" in sql
    notes = ds.contract.period_statuses
    assert notes is not None
    sha = notes.raw_sha256
    got = [
        r[0]
        for r in duckdb.connect()
        .execute(
            f"SELECT {sql} FROM (VALUES (2023, '{sha}'), (2025, '{sha}'), (2026, '{sha}'), "
            f"(2026, '{'0' * 64}'), (2025, '{'0' * 64}')) r(year, document_sha256), "
            "(SELECT 'Diagnoses' AS indicator, TIMESTAMP '2026-12-11' AS document_retrieved_at)"
        )
        .fetchall()
    ]
    assert got[0] == NO_PERIOD_STATUS
    assert got[1].startswith("provisional:") and "2025" in got[1] and not got[1].startswith(PART_YEAR)
    assert got[2].lower().startswith(PART_YEAR)
    # A later file may still hold a part of 2026: it is never taken for a whole year without the notes saying so.
    assert got[3] == PERIOD_END_UNSTATED
    assert got[4] == STALE_PERIOD_NOTES
    assert "https://" not in "".join(got)


@pytest.mark.parametrize(
    ("indicator", "year", "fetched", "status"),
    [
        ("Diagnoses", 2026, "TIMESTAMP '2027-12-31 23:00:00'", PERIOD_END_UNSTATED),
        ("Diagnoses", 2026, "TIMESTAMP '2028-01-01'", STALE_PERIOD_NOTES),
        ("Diagnoses", 2026, "NULL", PERIOD_END_UNSTATED),
        ("Linkage to care", 2026, "TIMESTAMP '2028-01-01'", STALE_PERIOD_NOTES),
        # PrEP reporting is paused at June 2023: time alone never makes that year whole.
        ("PrEP coverage", 2023, "TIMESTAMP '2030-01-01'", PERIOD_END_UNSTATED),
    ],
)
def test_a_later_file_holds_a_whole_year_once_the_publishers_own_time_has_passed(
    indicator: str, year: int, fetched: str, status: str
) -> None:
    sql = period_status_sql(_registry().get("ahead_ehe_indicators").contract)
    rows = (
        f" FROM (SELECT '{indicator}' AS indicator, {year} AS year, '{'0' * 64}' AS document_sha256, "
        f"{fetched} AS document_retrieved_at)"
    )
    assert _cells(str(sql), rows) == [status]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"byValue": ["Diagnoses"]}, "each entry is a mapping"),
        ({"byValue": {"column": "indicator"}}, "byValue is a list"),
        ({"byValue": [{"column": "indicator", "value": "PrEP Coverage", "byPeriod": {"2023": "x"}}]}, "enum"),
        ({"byValue": [{"column": "nothing", "value": "x", "byPeriod": {"2023": "x"}}]}, "names a column"),
        ({"byPeriod": {"2026 ": "provisional"}}, "four-digit year"),
        ({"byPeriod": {"2026-Q1": "provisional"}}, "four-digit year"),
        ({"completeAfterMonths": "12"}, "whole number of months"),
    ],
)
def test_a_period_status_that_would_never_be_read_is_refused(change: dict[str, Any], said: str) -> None:
    ds = _registry().get("ahead_ehe_indicators")
    doc = copy.deepcopy(dict(ds.contract.raw))
    _ids(doc)["periodStatuses"].update(change)
    with pytest.raises(RegistryError, match=said) as e:
        parse_contract(doc, expected_id=ds.id)
    assert ds.id in str(e.value)


def test_a_status_for_one_value_of_a_column_is_read_before_the_years_own() -> None:
    """AHEAD's PrEP coverage stops in June 2023 and linkage in March 2026, not where its diagnoses do."""
    ds = _registry().get("ahead_ehe_indicators")
    sql, notes = period_status_sql(ds.contract), ds.contract.period_statuses
    assert sql is not None and notes is not None
    rows = [("Diagnoses", 2023), ("PrEP coverage", 2023), ("Linkage to care", 2026), ("Diagnoses", 2026)]
    values = ", ".join(f"('{i}', {y}, '{notes.raw_sha256}')" for i, y in rows)
    got = [
        str(r[0])
        for r in duckdb.connect()
        .execute(
            f"SELECT {sql} FROM (VALUES {values}) t(indicator, year, document_sha256), "
            "(SELECT TIMESTAMP '2026-12-11' AS document_retrieved_at)"
        )
        .fetchall()
    ]
    assert got[0] == NO_PERIOD_STATUS
    assert got[1].startswith(f"{PART_YEAR} June 2023")
    assert got[2].startswith(f"{PART_YEAR} March 2026")
    assert got[3].startswith(f"{PART_YEAR} June 2026")


@pytest.mark.parametrize(
    ("status", "year", "fetched", "part"),
    [
        ("", 2026, "2026-12-01T00:00:00+00:00", True),
        ("", 2025, "2026-01-02T00:00:00+00:00", False),
        ("provisional: may change", 2026, "2026-12-01", True),
        ("", None, "2026-12-01", False),
        ("", 2026, "", False),
    ],
)
def test_a_year_that_had_not_ended_when_fetched_is_a_part_year(
    status: str, year: int | None, fetched: str, part: bool
) -> None:
    got = year_not_over(status, year, fetched)
    assert got.startswith(YEAR_NOT_OVER) is part
    assert got.endswith(status)


def test_a_part_years_own_words_are_kept_when_it_had_not_ended() -> None:
    said = f"{PART_YEAR} June 2026"
    assert year_not_over(said, 2026, "2026-12-01") == said


def test_a_dataset_wide_statement_is_quoted_on_every_row_without_its_url() -> None:
    """The source stays in the contract and provenance: a reply gives a URL only when asked (hard rule 17)."""
    sql = period_status_sql(_contract(datasetStatus=STATEMENT))
    assert sql is not None
    assert _cells(sql) == ['provisional: the publisher says of the whole dataset "All data are provisional."']
    assert "https://" not in _cells(sql)[0]


def test_a_total_says_how_many_of_its_rows_the_publisher_marks_provisional() -> None:
    """A sum metric's group adds several rows: its status counts the marked ones, never dropped (code review #3)."""
    sql = summed_period_status_sql(_contract(provisionalFlag="mark"))
    assert sql is not None
    rows = " FROM (VALUES (1, '(provisional)'), (1, NULL), (1, '(provisional)'), (2, NULL)) t(g, mark) GROUP BY g"
    got = [r[0] for r in duckdb.connect().execute(f"SELECT {sql}{rows} ORDER BY g").fetchall()]
    assert got == ['provisional: the publisher marks 2 of the 3 rows in this total provisional: "(provisional)"',
                   UNMARKED_STATUS]  # fmt: skip
    wide = summed_period_status_sql(_contract(datasetStatus=STATEMENT))
    assert wide is not None
    assert _cells(wide, " FROM (VALUES (1), (2)) t(x)") == _cells(
        str(period_status_sql(_contract(datasetStatus=STATEMENT)))
    )
    assert summed_period_status_sql(_contract()) is None


def test_no_declaration_means_no_status_column() -> None:
    assert period_status_sql(_contract()) is None
    assert PERIOD_STATUS not in {name for name, *_ in tg.derived_columns(_contract())}


@pytest.mark.parametrize(
    ("ids", "said"),
    [
        ({"provisionalFlag": "nope"}, "must name a VARCHAR column"),
        ({"provisionalFlag": "pct"}, "must name a VARCHAR column"),
        ({"datasetStatus": {**STATEMENT, "statement": ""}}, "quoted"),
        ({"datasetStatus": {**STATEMENT, "status": "final"}}, "status (provisional or may be revised)"),
        ({"datasetStatus": {**STATEMENT, "source": "http://example.gov/a"}}, "https source"),
        ({"datasetStatus": "provisional"}, "must be a mapping"),
        ({"provisionalFlag": "mark", "datasetStatus": STATEMENT}, "declare one of them"),
        ({"datasetStatus": {**STATEMENT, "statement": "{{ env_var('HDR_SECRET') }}"}}, "no brace"),
        ({"datasetStatus": {**STATEMENT, "statement": "All data {# x #} are provisional."}}, "no brace"),
        ({"datasetStatus": {**STATEMENT, "statement": "All data\x07 are provisional."}}, "control character"),
        ({"datasetStatus": {**STATEMENT, "source": "https://"}}, "https source"),
    ],
)
def test_a_declaration_the_server_cannot_read_fails_at_load(ids: dict[str, Any], said: str) -> None:
    with pytest.raises(RegistryError) as e:
        _contract(**ids)
    assert said in str(e.value)


def test_id_dimensions_must_be_a_mapping() -> None:
    doc = copy.deepcopy(DOC)
    doc["schema"][0]["customProperties"][1]["value"] = ["provisional"]
    with pytest.raises(RegistryError, match="idDimensions value must be a mapping"):
        parse_contract(yaml.safe_load(yaml.safe_dump(doc)), expected_id="toy")


def test_a_flag_named_by_its_publisher_field_reads_that_column() -> None:
    doc = copy.deepcopy(DOC)
    doc["schema"][0]["properties"][2]["customProperties"].append({"property": "sourceField", "value": "Mark"})
    doc["schema"][0]["customProperties"][1]["value"]["provisionalFlag"] = "Mark"
    assert parse_contract(doc, expected_id="toy").provisional_column == "mark"


def _with_marked_year() -> dict[str, Any]:
    doc = copy.deepcopy(DOC)
    doc["schema"][0]["properties"].append(
        {
            "name": "year",
            "physicalType": "VARCHAR",
            "logicalType": "string",
            "description": "The year as written.",
            "customProperties": [
                {"property": "role", "value": "dimension"},
                {"property": "sourceField", "value": "Year"},
                {"property": "periodMarks", "value": {"*": "2024 data are provisional."}},
            ],
        }
    )
    doc["schema"][0]["customProperties"][1]["value"].update(period="Year")
    return doc


def test_a_mark_written_in_the_period_is_read_from_its_period_marks_not_as_a_column_of_its_own() -> None:
    """'2024*': the period column's periodMarks quote what the mark means, so no second status is generated."""
    doc = _with_marked_year()
    doc["schema"][0]["customProperties"][1]["value"].update(provisionalFlag="Year")
    contract = parse_contract(doc, expected_id="toy")
    assert contract.provisional_column is None
    assert period_status_sql(contract) is None


def test_a_dataset_wide_status_beside_period_marks_fails_at_load() -> None:
    """Every reader takes period_status before period_mark, so the publisher's own '2024*' footnote would be lost
    (code review #5): the contract declares one of them."""
    doc = _with_marked_year()
    doc["schema"][0]["customProperties"][1]["value"].update(datasetStatus=STATEMENT)
    with pytest.raises(RegistryError, match="periodMarks"):
        parse_contract(doc, expected_id="toy")


@pytest.mark.parametrize(
    ("reads", "why"),
    [
        # A running total's status comes from the week it is read at: it adds a dataset-wide statement, but doesn't
        # read a per-row provisional column.
        (lambda m: m.aggregation == "cumulative_latest", "running total"),
        # dbt review of #1030, finding 4: a newest-release read fills a missing period with an empty row that would
        # carry no status, against the column's not_null test.
        (lambda m: m.newest_release is not None, "newest release"),
    ],
)
def test_a_declared_status_the_source_s_metrics_cannot_read_fails_at_load(reads: Any, why: str) -> None:
    """A declared status that a metric's answers would leave unread is refused rather than dropped."""
    ds = next(d for d in _registry().datasets.values() if any(reads(m) for m in d.semantic.metrics))
    declared = (
        dataclasses.replace(ds.contract, provisional_column="provisional_mark")
        if why == "running total"
        else dataclasses.replace(
            ds.contract, dataset_status=_contract(datasetStatus=STATEMENT).dataset_status
        )
    )
    with pytest.raises(RegistryError, match=why):
        _check_period_status_readable(ds.id, declared, ds.semantic)
    _check_period_status_readable(ds.id, ds.contract, ds.semantic)


def test_the_server_starts_without_dbt_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """dbt-duckdb is not a server dependency: the read path imports the status SQL from period_status.py, never from
    the dbt generator (code review #1). With dbt blocked, the server's modules still import afresh."""
    for name in [m for m in sys.modules if m == "dbt" or m.startswith(("dbt.", "health_data_registry"))]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "dbt", None)
    for name in (
        "health_data_registry.server",
        "health_data_registry.query",
        "health_data_registry.analysis",
    ):
        importlib.import_module(name)
    assert "health_data_registry.dbt_raw" not in sys.modules


def test_a_flag_that_is_one_column_s_name_and_another_s_publisher_field_fails_at_load() -> None:
    """Sharp-edges review of #1030, finding 3: a name that could mean two columns is never settled silently."""
    doc = copy.deepcopy(DOC)
    doc["schema"][0]["properties"][0]["customProperties"].append({"property": "sourceField", "value": "mark"})
    doc["schema"][0]["customProperties"][1]["value"]["provisionalFlag"] = "mark"
    with pytest.raises(RegistryError, match="never settled silently"):
        parse_contract(doc, expected_id="toy")


@pytest.mark.parametrize(
    ("mark", "status", "row"),
    [
        ("incomplete: through week 30", "provisional: the publisher marks this row \"(provisional)\"",
         "incomplete: through week 30; provisional: the publisher marks this row \"(provisional)\""),
        ("", "provisional: x", "provisional: x"),
        ("2024*", None, "2024*"),
        (None, None, ""),
    ],
)  # fmt: skip
def test_a_period_mark_is_read_first_and_never_hidden_by_the_status(mark: Any, status: Any, row: str) -> None:
    """Code review of #1030: a part-year note leads, so the analysis tools still read the period as not whole."""
    from health_data_registry.period_status import row_status

    assert row_status(mark, status) == row


def test_a_year_added_up_from_weeks_keeps_how_final_its_rows_are() -> None:
    """Merging main (#1030): analysis adds a daily or weekly series up by year, and the year keeps its rows' status."""
    from health_data_registry.analysis import _summed_status

    at = {"period_status": 0}
    marked = 'provisional: the publisher marks this row "(provisional)"'
    assert _summed_status([[marked], [marked]], at) == marked
    assert _summed_status([[marked], [UNMARKED_STATUS], [UNMARKED_STATUS]], at) == (
        "provisional: the publisher marks 1 of the 3 rows in this total provisional"
    )
    assert _summed_status([[None]], at) is None
    assert _summed_status([["x"]], {}) is None


@pytest.mark.parametrize(
    "source",
    [
        "cdc_fluview_ilinet",
        "cdc_respnet",
        "cdc_nrevss_positivity",
        "cdc_nssp_lab_positivity",
        "nchs_covid_deaths_week_state",
        "nchs_covid_deaths_age_state",
    ],
)
def test_a_publishers_statement_for_its_whole_table_is_declared(source: str) -> None:
    contract = _registry().get(source).contract
    status = contract.dataset_status
    assert status is not None and status.statement in str(period_status_sql(contract))


def test_a_status_the_publisher_never_called_provisional_is_not_called_that() -> None:
    said = str(period_status_sql(_registry().get("cdc_nssp_lab_positivity").contract))
    assert said.startswith("'may be revised:")


@pytest.mark.parametrize(
    ("source", "starts"),
    [("cdc_nssp_lab_positivity", "may be revised"), ("cdc_nors_outbreaks", "may be revised")],
)
def test_a_figure_the_publisher_may_revise_is_flagged_so(source: str, starts: str) -> None:
    ds = _registry().get(source)
    status = str(period_status_sql(ds.contract)).strip("'")
    assert analysis._change_flag(status, ds).startswith(starts)
    assert analysis._change_flag("", ds) == ""


def test_hhs_hospital_figures_carry_hhs_own_words() -> None:
    status = _registry().get("hhs_hospital_capacity_facility").contract.dataset_status
    assert status is not None and status.statement.startswith(
        "This data is preliminary and subject to change"
    )


def test_no_answer_sends_a_physician_to_a_contracts_open_questions() -> None:
    bases = [ds.contract.geography_basis or "" for ds in _registry().datasets.values()]
    assert not any("openQuestions" in b or "pen question" in b for b in bases)


def test_the_longest_declared_mark_wins_in_python_and_sql() -> None:
    """A season printed with a footnote mark ('2023–24***') reads as its season whatever order the marks are
    declared in: '*' declared first used to leave '2023–24**', which is no period."""
    marks = {"*": "one", "**": "two", "***": "three", "*†": "star dagger"}
    doc = _with_marked_year()
    doc["schema"][0]["properties"][-1]["customProperties"][-1]["value"] = marks
    column = parse_contract(doc, expected_id="toy").column("year")
    cases = {"2023–24" + mark: (mark, why) for mark, why in marks.items()}
    for printed, (mark, why) in cases.items():
        assert column.period_mark(printed) == (mark, why)
        assert period(column.period_value(printed), "season").year == 2023.5
    assert column.period_mark("2023–24") is None
    rows = ", ".join(f"('{printed}')" for printed in [*cases, "2023–24"])
    got = (
        duckdb.connect()
        .execute(f"SELECT {period_mark_sql(column, 's')} FROM (VALUES {rows}) t(s)")
        .fetchall()
    )
    assert [r[0] for r in got] == [
        *(f"'{mark}' = {why} (the publisher's footnote)" for mark, why in cases.values()),
        None,
    ]
