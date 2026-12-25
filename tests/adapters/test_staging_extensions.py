"""Named extensions (header_row_finder, wide_to_long, column_groups, mmwr_week_ending, codebook_decode), the extension
registry, and staging
extensions in the one shared projection: the lake, the live read and the generated dbt staging model give the same
rows.

Every extension test here runs with sockets disabled (``no_sockets``), so an impure extension fails.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import duckdb
import pytest
from pydantic import ValidationError

from health_data_registry.adapters.extensions import (
    EXTENSIONS,
    Extension,
    ExtensionLayoutRefused,
    ExtensionRefused,
    StagingStep,
    check_uses,
    register,
    resolved,
)
from health_data_registry.adapters.extensions import codebook_decode as cbd
from health_data_registry.adapters.extensions import column_groups as cg
from health_data_registry.adapters.extensions import header_row_finder as hrf
from health_data_registry.adapters.extensions import mmwr_week_ending as mwe
from health_data_registry.adapters.extensions import wide_to_long as wtl
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.registry import Contract, Dataset, load_registry
from health_data_registry.source_config import ExtensionUse, Strict
from health_data_registry.staging import ContractLayoutRefused, raw_fields, stage_entry, staged_source
from tests.adapters.staging_extensions_helpers import row_level_staging_is_refused
from tests.conftest import CATALOG, CONTRACT, SEMANTIC, write_registry

pytestmark = pytest.mark.usefixtures("no_sockets")


# ------------------------------------------------------------------------------------------- header_row_finder

GRID = [["Report on cases", ""], ["", "note"], ["County", "N"], ["Wayne", "4"]]


@pytest.mark.parametrize(
    ("args", "grid", "row", "match"),
    [
        ({"first_cell": "County"}, GRID, 2, None),
        ({"first_cell": " County "}, [["", "County"], ["x"]], 0, None),
        ({"first_cell": "County", "max_scan": 2}, GRID, None, "first 2"),
        ({"first_cell": "Year"}, GRID, None, "no row"),
        ({"first_cell": "County"}, [["County"], ["County"]], None, "rows 1, 2"),
    ],
)
def test_header_row_finder(
    args: dict[str, Any], grid: list[list[str]], row: int | None, match: str | None
) -> None:
    a = hrf.Args.model_validate(args)
    if row is None:
        with pytest.raises(ExtensionRefused, match=match):
            hrf.locate(a, grid)
    else:
        assert hrf.locate(a, grid).header_row == row


# ------------------------------------------------------------------------------------------- wide_to_long

ARGS = {"keep": ["STATE"], "stubs": ["POP"], "key_field": "YEAR", "expected_keys": ["2023", "2024"]}


def _run(sql: str, rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    con = duckdb.connect()
    cols = list(rows[0])
    con.execute("CREATE TABLE raw (" + ", ".join(f'"{c}" VARCHAR' for c in cols) + ")")
    con.executemany(
        f"INSERT INTO raw VALUES ({', '.join('?' for _ in cols)})", [[r[c] for c in cols] for r in rows]
    )
    return sorted(con.execute(f"SELECT * FROM {sql}").fetchall(), key=str)


@pytest.mark.parametrize(
    ("args", "fields", "match"),
    [
        (ARGS, ["STATE", "POP2023"], "no longer has the columns POP2024"),
        (ARGS, ["STATE", "POP2023", "POP2024", "POP2025"], "POP2025"),
        (ARGS, ["COUNTY", "POP2023", "POP2024"], "STATE"),
    ],
)
def test_wide_to_long_refuses_a_layout_it_would_misread(
    args: dict[str, Any], fields: list[str], match: str
) -> None:
    with pytest.raises(ExtensionRefused, match=match):
        wtl.staging(wtl.Args.model_validate(args), "raw", fields)


def test_wide_to_long_copies_every_value_and_keeps_nulls() -> None:
    step = wtl.staging(wtl.Args.model_validate(ARGS), "raw", ["STATE", "POP2023", "POP2024", "NOTE"])
    assert step.rows_per_row == 2 and step.fields == ("STATE", "NOTE", "YEAR", "POP")
    rows = [{"STATE": "26", "POP2023": "1,000", "POP2024": None, "NOTE": "x"}]
    assert _run(step.sql, rows) == sorted([("26", "x", "2023", "1,000"), ("26", "x", "2024", None)], key=str)


def test_wide_to_long_several_stubs() -> None:
    args = wtl.Args.model_validate({**ARGS, "stubs": ["POP", "BIRTHS"]})
    step = wtl.staging(args, "raw", ["STATE", "POP2023", "BIRTHS2023", "POP2024", "BIRTHS2024"])
    rows = [{"STATE": "26", "POP2023": "10", "BIRTHS2023": "1", "POP2024": "11", "BIRTHS2024": "2"}]
    assert _run(step.sql, rows) == [("26", "2023", "10", "1"), ("26", "2024", "11", "2")]


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ({**ARGS, "expected_keys": []}, "at least 1"),
        ({**ARGS, "expected_keys": ["2023", "2023"]}, "once"),
        ({**ARGS, "expected_keys": ["23"]}, "key_pattern"),
        ({**ARGS, "key_field": "STATE"}, "overwrite"),
        ({**ARGS, "key_pattern": "(\\d)\\1"}, "linear time"),
        ({**ARGS, "extra": True}, "Extra inputs"),
    ],
)
def test_wide_to_long_arguments(args: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        wtl.Args.model_validate(args)


# ------------------------------------------------------------------------------------------- column_groups

CG = {
    "keep": ["Year"],
    "key_field": "Group",
    "value_names": ["No.", "Rate"],
    "groups": {"Total": ["Total", None], "A": ["A | No.", "A | Rate"], "Unknown": ["Unknown | No.", None]},
    "covers": ".* \\| (No\\.|Rate)",
}
CG_FIELDS = ["Year", "Total", "A | No.", "A | Rate", "Unknown | No."]


def test_column_groups_makes_one_row_per_group_and_leaves_an_unprinted_value_empty() -> None:
    step = cg.staging(cg.Args.model_validate(CG), "raw", [*CG_FIELDS, "document_url"])
    assert step.rows_per_row == 3 and step.key_fields == ("Group",)
    assert step.fields == ("Year", "document_url", "Group", "No.", "Rate")
    rows = [
        {
            "Year": "2024",
            "Total": "1,010",
            "A | No.": "1,000",
            "A | Rate": "--",
            "Unknown | No.": "10",
            "document_url": "u",
        }
    ]
    # Every value as printed ('1,010', '--'); no rate where the table prints no rate column, never a zero.
    assert _run(step.sql, rows) == sorted(
        [("2024", "u", "Total", "1,010", None), ("2024", "u", "A", "1,000", "--"),
         ("2024", "u", "Unknown", "10", None)], key=str,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        (CG_FIELDS[:-1], "no longer has the columns Unknown \\| No."),
        ([*CG_FIELDS, "B | No."], "B \\| No., which no declared group reads"),
        # Outside covers, but no group or kept column names it: it would sit on every group's row as its own.
        ([*CG_FIELDS, "A | (%)"], "A \\| \\(%\\), which neither keep nor a group names"),
        (
            [*CG_FIELDS, "Total cases, U.S.-born"],
            "Total cases, U.S.-born, which neither keep nor a group names",
        ),
        ([*CG_FIELDS, "table_row"], None),  # metadata the adapter adds: copied onto every row
    ],
)
def test_column_groups_refuses_a_layout_it_would_misread(fields: list[str], match: str | None) -> None:
    args = cg.Args.model_validate(CG)
    if match is None:
        assert "table_row" in cg.staging(args, "raw", fields).fields
        return
    with pytest.raises(ExtensionLayoutRefused, match=match):
        cg.staging(args, "raw", fields)


@pytest.mark.parametrize("name", ["key_field", "value_names"])
def test_column_groups_refuses_a_name_that_a_copied_column_already_has(name: str) -> None:
    change = (
        {"key_field": "document_url"} if name == "key_field" else {"value_names": ["document_url", "Rate"]}
    )
    args = cg.Args.model_validate({**CG, **change})
    with pytest.raises(ExtensionLayoutRefused, match="document_url would name both"):
        cg.staging(args, "raw", [*CG_FIELDS, "document_url"])


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"groups": {"A": ["A | No."]}}, "names 1 columns for 2 value names"),
        ({"groups": {"A": [None, None]}}, "names no printed column"),
        ({"groups": {"": ["x", None]}}, "non-empty key"),
        ({"groups": {"A": ["A | No.", "A | Rate"], "B": ["A | No.", None]}}, "one group and one value name"),
        ({"groups": {"A": ["Year", None]}}, "kept column"),
        ({"value_names": ["No.", "No."]}, "each given once"),
        ({"key_field": "Year"}, "own name"),
        ({"value_names": ["Year", "Rate"]}, "own name"),
        ({"covers": "(\\d)\\1"}, "linear time"),
        ({"extra": True}, "Extra inputs"),
    ],
)
def test_column_groups_arguments(change: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        cg.Args.model_validate({**CG, **change})


def test_column_groups_reads_and_explains_only_the_declared_columns() -> None:
    args = cg.Args.model_validate(CG)
    assert cg.input_fields(args) == CG_FIELDS
    assert cg.explain_input(args, "A | Rate") == (
        "Rate",
        "the Rate of Group = A, made into one row per Group in staging",
    )
    assert cg.explain_input(args, "Year") is None
    assert cg.explain_input(args, "document_url") is None


# ------------------------------------------------------------------------------------------- mmwr_week_ending

MWE = {"year_field": "YEAR", "week_field": "WEEK", "into": "week_end"}


def test_mmwr_week_ending_gives_the_saturday_of_every_mmwr_week() -> None:
    from datetime import date

    from health_data_registry import stats

    step = mwe.staging(mwe.Args.model_validate(MWE), "raw", ["YEAR", "WEEK", "N"])
    assert (
        step.rows_per_row == 1 and step.fields == ("YEAR", "WEEK", "N", "week_end") and step.key_fields == ()
    )
    rows = [{"YEAR": str(y), "WEEK": str(w), "N": "1"} for y in range(1995, 2031) for w in range(1, 54)]
    got = _run(step.sql, rows)
    dated = [(y, w, d) for y, w, _n, d in got if d is not None]
    # 36 years of 52 weeks, and week 53 of the six 53-week years among them (1997, 2003, 2008, 2014, 2020, 2025)
    assert len(dated) == 36 * 52 + 6
    for y, w, d in dated:
        day = date.fromisoformat(d)
        assert day.weekday() == 5 and stats.mmwr_week(day) == (int(y), int(w)), (y, w, d)
    assert ("2026", "1", "1", "2026-01-10") in got and ("2020", "53", "1", "2021-01-02") in got


@pytest.mark.parametrize(
    ("year", "week"),
    [("2021", "53"), ("2026", "0"), ("2026", "54"), ("26", "1"), ("2026.0", "1"), ("X", "1"), ("2026", "X"),
     ("2026", ""), ("2026", "-1"), (None, "1"), ("0000", "1"), ("0999", "1"), ("2026", "000"),
     ("2026", "99999999999")],
)  # fmt: skip
def test_mmwr_week_ending_never_guesses_a_week_the_year_does_not_have(year: str | None, week: str) -> None:
    step = mwe.staging(mwe.Args.model_validate(MWE), "raw", ["YEAR", "WEEK"])
    assert _run(step.sql, [{"YEAR": year, "WEEK": week}]) == [(year, week, None)]


def test_mmwr_week_ending_keeps_the_published_values_and_trims_edge_spaces() -> None:
    step = mwe.staging(mwe.Args.model_validate(MWE), "raw", ["YEAR", "WEEK"])
    assert _run(step.sql, [{"YEAR": " 2026 ", "WEEK": " 46"}]) == [(" 2026 ", " 46", "2026-11-21")]


def test_mmwr_week_ending_reads_a_zero_padded_week() -> None:
    step = mwe.staging(mwe.Args.model_validate(MWE), "raw", ["YEAR", "WEEK"])
    rows = [{"YEAR": "2026", "WEEK": "01"}, {"YEAR": "2020", "WEEK": "053"}, {"YEAR": "1000", "WEEK": "1"}]
    assert sorted((y, w, d) for y, w, d in _run(step.sql, rows)) == [
        ("1000", "1", "1000-01-04"),
        ("2020", "053", "2021-01-02"),
        ("2026", "01", "2026-01-10"),
    ]


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        (["YEAR", "WEEK", "week_end"], "already has a field named week_end, which this step would add; give"),
        (
            ["YEAR", "WEEK", "_mmwr_week_ending_year"],
            "a field named _mmwr_week_ending_year, which this step uses",
        ),
        (
            ["YEAR", "WEEK", "_mmwr_week_ending_year", "_mmwr_week_ending_week"],
            "fields named _mmwr_week_ending_week",
        ),
        (["MMWR_YEAR", "WEEK"], "no longer has the column YEAR; the publisher may have renamed it"),
        (["N"], "no longer has the columns YEAR, WEEK"),
    ],
)
def test_mmwr_week_ending_refuses_a_file_it_would_misread(fields: list[str], match: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match=match):
        mwe.staging(mwe.Args.model_validate(MWE), "raw", fields)


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ({**MWE, "into": "YEAR"}, "three different"),
        ({**MWE, "week_field": "YEAR"}, "three different"),
        ({**MWE, "into": 'a"b'}, "pattern"),
        ({**MWE, "into": ""}, "pattern"),
        ({**MWE, "extra": 1}, "Extra inputs"),
        ({"year_field": "YEAR", "week_field": "WEEK"}, "into"),
    ],
)
def test_mmwr_week_ending_arguments(args: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        mwe.Args.model_validate(args)


def test_mmwr_week_ending_reads_and_explains_only_its_two_fields() -> None:
    a = mwe.Args.model_validate(MWE)
    assert mwe.input_fields(a) == ["YEAR", "WEEK"]
    assert mwe.explain_input(a, "N") is None
    into, words = mwe.explain_input(a, "YEAR") or ("", "")
    assert into == "week_end" and "read with WEEK for the Saturday" in words and "week_end" not in words
    assert "read with YEAR" in (mwe.explain_input(a, "WEEK") or ("", ""))[1]


# ------------------------------------------------------------------------------------------- codebook_decode

CBD = {"kind_field": "kind", "data_kind": "data", "codebook_kind": "book", "code_field": "id", "type_field": "vtid",
       "label_field": "name", "as_of_field": "at", "publisher": "CDC",
       "decode": [{"field": "p0", "type": "1", "into": "indicator"}, {"field": "p1", "type": "5", "into": "race"}],
       "names": {"p2": "cases"}}  # fmt: skip
CBD_FIELDS = ["kind", "p0", "p1", "p2", "id", "vtid", "name", "at", "_snapshot_id"]


def _decoded(rows: list[tuple[Any, ...]], args: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    con = duckdb.connect()
    con.execute("CREATE TABLE raw (" + ", ".join(f'"{f}" VARCHAR' for f in CBD_FIELDS) + ")")
    for r in rows:
        con.execute(f"INSERT INTO raw VALUES ({', '.join('?' * len(CBD_FIELDS))})", list(r))
    step = cbd.staging(cbd.Args.model_validate(args or CBD), "raw", CBD_FIELDS)
    cur = con.execute(" ".join(["SELECT * FROM", step.sql, "ORDER BY cases"]))
    cols = [d[0] for d in cur.description]
    assert cols == list(step.fields)
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def _book(code: str, label: str, vtype: str) -> tuple[Any, ...]:
    return ("book", None, None, None, code, vtype, label, "2026-12-12T09:00:00+00:00", "s1")


BOOK_ROWS = [
    _book("206", "Chlamydia", "1"),
    _book("554", "Black/African American", "5"),
    _book("545", "2023", "2"),
]


def test_codebook_decode_labels_each_code_by_its_own_type_and_stages_only_data_rows() -> None:
    rows = _decoded([
        ("data", "206", "554", "10", None, None, None, "2026-12-12T10:00:00+00:00", "s1"),
        ("data", "206", "545", "20", None, None, None, "x", "s1"),  # a year's id where a race belongs
        ("data", "999", None, "30", None, None, None, "x", "s1"),
        *BOOK_ROWS,
    ])  # fmt: skip
    assert [(r["p0"], r["indicator"], r["p1"], r["race"], r["cases"]) for r in rows] == [
        ("206", "Chlamydia", "554", "Black/African American", "10"),
        ("206", "Chlamydia", "545", "not in CDC's codebook of 2026-12-12: code 545", "20"),
        ("999", "not in CDC's codebook of 2026-12-12: code 999", None, None, "30"),
    ]
    assert all(r["kind"] == "data" and r["_snapshot_id"] == "s1" for r in rows)  # every data field as sent
    assert not {"id", "vtid", "name", "p2"} & set(rows[0])


def test_codebook_decode_declares_its_data_rows_and_one_row_out_per_row_in() -> None:
    step = cbd.staging(cbd.Args.model_validate(CBD), "raw", CBD_FIELDS)
    assert (step.rows_per_row, step.raw_rows_where) == (1, "\"kind\" = 'data'")
    assert step.fields == ("kind", "p0", "p1", "cases", "at", "_snapshot_id", "indicator", "race")


def test_codebook_decode_with_a_code_listed_twice_repeats_rows_for_the_core_to_refuse() -> None:
    rows = _decoded([("data", "206", "554", "10", None, None, None, "x", "s1"), *BOOK_ROWS,
                     _book("206", "Chlamydia (again)", "1")])  # fmt: skip
    assert len(rows) == 2  # one data row became two: stage_entry's count against raw_rows_where refuses it


def test_codebook_decode_keeps_a_listed_codes_empty_label_as_sent() -> None:
    """A code the codebook lists with no label is in the codebook: its label stays empty, never 'not in'."""
    rows = _decoded([("data", "206", "554", "10", None, None, None, "x", "s1"), _book("206", None, "1"),
                     *BOOK_ROWS[1:]])  # fmt: skip
    assert (rows[0]["indicator"], rows[0]["race"]) == (None, "Black/African American")


def test_codebook_decode_with_no_codebook_record_refuses_the_load() -> None:
    """Coded data rows with no codebook record at all (a wrong codebook_kind, or a changed answer) would label every
    code unknown: the step refuses instead (#1072 review)."""
    with pytest.raises(duckdb.InvalidInputException, match="no CDC codebook records"):
        _decoded([("data", "206", None, "10", None, None, None, "x", "s1")])


def test_codebook_decode_with_an_undated_codebook_says_no_date() -> None:
    rows = _decoded([("data", "999", None, "10", None, None, None, "x", "s1"),
                     ("book", None, None, None, "206", "1", "Chlamydia", None, "s1")])  # fmt: skip
    assert rows[0]["indicator"] == "not in CDC's codebook of no date: code 999"


@pytest.mark.parametrize("empty", ["", "  "])
def test_codebook_decode_leaves_an_empty_codes_label_empty(empty: str) -> None:
    """An empty code is no code: its label stays empty, never 'not in the codebook' (#1072 review)."""
    rows = _decoded([("data", empty, "554", "10", None, None, None, "x", "s1"), *BOOK_ROWS])
    assert (rows[0]["indicator"], rows[0]["race"]) == (None, "Black/African American")


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        (["kind", "p0", "p1", "p2", "id", "vtid", "at"], "no longer has the field name"),
        ([*CBD_FIELDS, "race"], "already has a field named race"),
        ([*CBD_FIELDS, "cases"], "already has a field named cases"),
        ([*CBD_FIELDS, "_codebook_decode_as_of"], "uses while it works"),
    ],
)
def test_codebook_decode_refuses_a_load_it_would_misread(fields: list[str], match: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match=match):
        cbd.staging(cbd.Args.model_validate(CBD), "raw", fields)


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"codebook_kind": "data"}, "two different record kinds"),
        ({"type_field": "id"}, "three different fields"),
        ({"decode": [{"field": "p0", "type": "1", "into": "x"}, {"field": "p0", "type": "2", "into": "y"}]},
         "appears once"),
        ({"names": {"p2": "indicator"}}, "appears once"),
        ({"decode": [{"field": "p0", "type": "1", "into": "kind"}]}, "kind can't be a code or label field"),
        ({"names": {"p2": "name"}}, "name can't be a code or label field"),
        ({"names": {"p2": "at"}}, "at can't be a code or label field"),
        ({"decode": [{"field": "p0", "type": "1", "into": "document_url"}]}, "document_url can't be a code"),
        ({"publisher": "CDC's"}, "should match pattern"),
        ({"decode": []}, "at least 1"),
    ],
)  # fmt: skip
def test_codebook_decode_arguments(over: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        cbd.Args.model_validate({**CBD, **over})


def test_codebook_decode_reads_and_explains_its_fields() -> None:
    a = cbd.Args.model_validate(CBD)
    assert cbd.input_fields(a) == ["kind", "id", "vtid", "name", "at", "p0", "p1", "p2"]
    assert cbd.explain_input(a, "p1") == (
        "race", "a code of variable type 5, kept as sent and decoded by the CDC codebook records in the same load"
    )  # fmt: skip
    assert cbd.explain_input(a, "p2") == ("cases", "position p2, named cases and kept as sent")
    assert cbd.explain_input(a, "at") is None


# ------------------------------------------------------------------------------------------- the registry


@pytest.mark.parametrize(
    ("kind", "uses", "match"),
    [
        ("https_file", [{"name": "no_such_thing", "hook": "locate"}], "no extension is named"),
        ("https_file", [{"name": "header_row_finder", "hook": "staging"}], "runs at hook locate"),
        (
            "socrata",
            [{"name": "header_row_finder", "hook": "locate", "args": {"first_cell": "x"}}],
            "does not run",
        ),
        ("https_file", [{"name": "header_row_finder", "hook": "locate", "args": {}}], "first_cell"),
        (
            "https_file",
            [{"name": "header_row_finder", "hook": "locate", "args": {"first_cell": "x"}}] * 2,
            "twice",
        ),
        ("tableau", [{"name": "wide_to_long", "hook": "staging", "args": ARGS}], "does not run"),
    ],
)
def test_a_catalog_entry_choosing_extensions_badly_is_refused(
    kind: str, uses: list[dict[str, Any]], match: str
) -> None:
    with pytest.raises((ExtensionRefused, ValidationError), match=match):
        check_uses(kind, [ExtensionUse.model_validate(u) for u in uses])


def test_register_refuses_a_second_name_and_an_undeclared_staging_step() -> None:
    with pytest.raises(ValueError, match="twice"):
        register(EXTENSIONS["wide_to_long"])
    with pytest.raises(ValueError, match="raw fields"):
        register(Extension("probe_x", "staging", Strict, lambda *a: None, "x"))


def test_resolved_keeps_catalog_order_and_hook() -> None:
    uses = [ExtensionUse(name="wide_to_long", hook="staging", args=ARGS),
            ExtensionUse(name="header_row_finder", hook="locate", args={"first_cell": "x"})]  # fmt: skip
    assert [e.name for e, _a in resolved(uses, "staging")] == ["wide_to_long"]
    assert [e.name for e, _a in resolved(uses, "locate")] == ["header_row_finder"]


# ------------------------------------------------------------------------------------------- shared projection

WIDE_CATALOG = CATALOG.replace(
    """source:
  portal: socrata
  host: data.cdc.gov
  dataset: toy0-toy0
  landing_url: https://data.cdc.gov/d/toy0-toy0
  api_url: https://data.cdc.gov/resource/toy0-toy0.json
""",
    """source:
  type: https_csv
  host: data.cdc.gov
  dataset: toy0-toy0
  landing_url: https://data.cdc.gov/d/toy0-toy0
  api_url: https://data.cdc.gov/resource/toy0-toy0.csv
  extensions:
    - name: wide_to_long
      hook: staging
      args: {keep: [states, label], stubs: [m1], key_field: year, expected_keys: ["2023", "2024"]}
""",
)
WIDE = [
    {"states": "MICHIGAN", "label": "Legionellosis", "m12023": "300", "m12024": "310", "m2": "3.0"},
    {"states": "OHIO", "label": "Legionellosis", "m12023": "400", "m12024": "N", "m2": "3.4"},
    {"states": "US RESIDENTS", "label": "Legionellosis", "m12023": "9000", "m12024": "9100", "m2": "2.7"},
]


# The unpivot makes one row per year, so the contract declares the grain it makes (registry checks it).
WIDE_CONTRACT = (
    CONTRACT.replace(
        "        description: MMWR year of report.\n",
        "        description: MMWR year of report.\n        primaryKey: true\n        primaryKeyPosition: 2\n",
    )
    .replace(
        "        description: The state where the case lived, or US RESIDENTS for the national total.\n",
        "        description: The state where the case lived, or US RESIDENTS for the national total.\n"
        "        primaryKey: true\n        primaryKeyPosition: 1\n",
    )
    .replace(
        "        description: Notifiable condition.\n",
        "        description: Notifiable condition.\n        primaryKey: true\n        primaryKeyPosition: 3\n",
    )
)


@pytest.fixture
def wide(tmp_path: Path) -> Dataset:
    root = write_registry(tmp_path / "wide", catalog=WIDE_CATALOG, contract=WIDE_CONTRACT)
    return load_registry(root).get("toy_cases")


def test_a_contract_key_without_the_unpivots_key_field_is_refused(tmp_path: Path) -> None:
    from health_data_registry.registry import RegistryError

    with pytest.raises(RegistryError, match="primary key includes the column reading year"):
        load_registry(write_registry(tmp_path / "nokey", catalog=WIDE_CATALOG))


def test_reshape_and_a_staging_extension_together_are_refused() -> None:
    from tests.adapters.helpers import entry

    with pytest.raises(ValidationError, match="reshapes its file once"):
        entry("https_csv", None, reshape={"wide_to_long": {"keep": ["STATE"], "stubs": ["POP"], "key_field": "YEAR"}},
              extensions=[{"name": "wide_to_long", "hook": "staging", "args": ARGS}])  # fmt: skip


def test_an_html_table_row_field_the_contract_does_not_read_is_refused(tmp_path: Path) -> None:
    from health_data_registry.registry import RegistryError

    doc = CATALOG.replace(
        "  portal: socrata\n",
        '  type: html_table\n  html_table: {shape: table, table_selector: "table", row_field: table_row}\n',
    )
    with pytest.raises(RegistryError, match="document_retrieved_at, table_row to every row"):
        load_registry(write_registry(tmp_path / "rows", catalog=doc))


def test_a_document_type_whose_contract_drops_its_metadata_is_refused(tmp_path: Path) -> None:
    from health_data_registry.registry import RegistryError

    doc = CATALOG.replace("  portal: socrata\n", "  type: https_file\n  https_file: {format: csv}\n")
    with pytest.raises(RegistryError, match="adds document_url, document_sha256, document_retrieved_at"):
        load_registry(write_registry(tmp_path / "doc", catalog=doc))


def test_an_extra_year_in_the_file_stops_the_load_end_to_end(wide: Dataset, tmp_path: Path) -> None:
    """The adapter hands on every column (hard rule 15), so a year the codebook doesn't list reaches the layout
    check of a real load and is refused, never dropped."""
    from health_data_registry.store import build_snapshot, write_ndjson
    from tests.conftest import raw_fetch

    lake = tmp_path / "lake"
    lake.mkdir()
    nd = tmp_path / "wide.ndjson"
    write_ndjson(nd, [{**r, "m12025": "1"} for r in WIDE])
    with pytest.raises(ContractLayoutRefused, match="m12025"):
        build_snapshot(lake, wide, [raw_fetch("https://data.cdc.gov/resource/toy0-toy0.csv", WIDE)], [nd])


def _typed(con: duckdb.DuckDBPyConnection, table: str) -> list[tuple[Any, ...]]:
    return sorted(con.execute(f'SELECT * FROM "{table}"').fetchall(), key=str)


def test_raw_fields_are_what_the_extension_reads(wide: Dataset) -> None:
    contract_fields = sorted({c.source_field for c in wide.contract.columns})
    assert raw_fields(wide.entry, contract_fields) == ["label", "m12023", "m12024", "m2", "states"]


def test_lake_live_and_dbt_give_the_same_rows(wide: Dataset, tmp_path: Path) -> None:
    from health_data_registry.live import load_live
    from health_data_registry.store import build_snapshot, write_ndjson
    from health_data_registry.transform_gen import PROVENANCE, staging_sql
    from tests.conftest import raw_fetch

    # the lake
    lake = tmp_path / "lake"
    lake.mkdir()
    nd = tmp_path / "wide.ndjson"
    write_ndjson(nd, WIDE)
    m = build_snapshot(lake, wide, [raw_fetch("https://data.cdc.gov/resource/toy0-toy0.csv", WIDE)], [nd])
    assert m.row_count == 6
    con = duckdb.connect(str(next(lake.rglob("data.duckdb"))), read_only=True)
    lake_rows = _typed(con, "toy_cases")
    con.close()
    # the live read (in memory)
    mem = duckdb.connect()
    load_live(mem, wide, [dict(r) for r in WIDE])
    live_rows = _typed(mem, "toy_cases")
    # the generated dbt staging model, its source() replaced by the same raw records
    raw = duckdb.connect()
    cols = [*WIDE[0], *PROVENANCE]
    raw.execute("CREATE TABLE raw_toy (" + ", ".join(f'"{c}" VARCHAR' for c in cols) + ")")
    raw.executemany(f"INSERT INTO raw_toy VALUES ({', '.join('?' for _ in cols)})",
                    [[*r.values(), *("x" for _ in PROVENANCE)] for r in WIDE])  # fmt: skip
    sql = staging_sql(wide).replace("{{ source('raw', 'toy_cases') }}", "raw_toy")
    names = [c.name for c in wide.contract.columns]
    dbt_rows = sorted(
        raw.execute(f"SELECT {', '.join(chr(34) + n + chr(34) for n in names)} FROM ({sql})").fetchall(),
        key=str,
    )
    assert lake_rows == live_rows == dbt_rows
    assert ("OHIO", 2024, "Legionellosis", None, 3.4) in lake_rows  # "N" is the contract's missing code


def test_staging_extension_cardinality_is_checked(wide: Dataset, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = Extension(
        "wide_to_long", "staging", wtl.Args,
        lambda args, rel, fields: StagingStep(f"(SELECT * FROM {wtl.staging(args, rel, fields).sql} LIMIT 1)",
                                              wtl.staging(args, rel, fields).fields, 2),
        "drops rows", input_fields=wtl.input_fields,
    )  # fmt: skip
    monkeypatch.setitem(EXTENSIONS, "wide_to_long", bad)
    con = duckdb.connect()
    cols = list(WIDE[0])
    con.execute("CREATE TABLE raw (" + ", ".join(f'"{c}" VARCHAR' for c in cols) + ")")
    con.executemany(
        f"INSERT INTO raw VALUES ({', '.join('?' for _ in cols)})", [list(r.values()) for r in WIDE]
    )
    with pytest.raises(ContractLayoutRefused, match="made 1 rows from 3, not the 6"):
        stage_entry(con, wide.entry, wide.contract, "raw", table="t", present=set(cols))
    assert con.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = 't'").fetchone() == (0,)


def test_a_layout_the_extension_refuses_stops_the_load(wide: Dataset) -> None:
    con = duckdb.connect()
    con.execute('CREATE TABLE raw ("states" VARCHAR, "label" VARCHAR, "m12023" VARCHAR, "m2" VARCHAR)')
    with pytest.raises(ContractLayoutRefused, match="m12024"):
        stage_entry(
            con, wide.entry, wide.contract, "raw", table="t", present={"states", "label", "m12023", "m2"}
        )


@pytest.mark.parametrize("name", ["wide_to_long", "mmwr_week_ending", "column_groups", "codebook_decode"])
def test_row_level_staging_output_is_refused(name: str) -> None:
    row_level_staging_is_refused(name)


def test_no_staging_extensions_means_the_projection_is_unchanged(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "plain")).get("toy_cases")
    assert staged_source(ds.entry, "raw", {"a"}) == ("raw", {"a"}, 1)
    assert raw_fields(ds.entry, ["b", "a"]) == ["b", "a"]


def test_contract_semantic_unchanged_by_fixture() -> None:
    assert "sourceField, value: m1" in CONTRACT and "case_count" in SEMANTIC and json.dumps(WIDE)


def test_the_guard_on_what_a_step_makes_runs_on_a_partial_load_too() -> None:
    from tests.adapters.helpers import entry

    args = {"keep": ["Age", "Sex"], "stubs": ["Onset "], "key_field": "Year", "expected_keys": ["2024"]}
    e = entry(
        "https_file",
        {"format": "csv"},
        extensions=[{"name": "wide_to_long", "hook": "staging", "args": args}],
    )
    with pytest.raises(RowLevelRefused):  # present=None: a --max-rows sample, whose fields aren't checked
        stage_entry(duckdb.connect(), e, cast(Contract, None), "raw", table="t", present=None)


def test_a_second_staging_extension_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        EXTENSIONS, "probe_stage",
        Extension("probe_stage", "staging", Strict, lambda a, r, f: StagingStep(r, tuple(f), 1), "x",
                  input_fields=lambda a: []),
    )  # fmt: skip
    uses = [
        ExtensionUse(name="wide_to_long", hook="staging", args=ARGS),
        ExtensionUse(name="probe_stage", hook="staging"),
    ]
    with pytest.raises(ExtensionRefused, match="one staging extension at most"):
        check_uses("https_csv", uses)


def test_a_layout_refusal_from_an_extension_is_a_layout_error() -> None:
    from health_data_registry.adapters import LayoutError

    with pytest.raises(LayoutError):
        hrf.locate(hrf.Args.model_validate({"first_cell": "Year"}), GRID)


def test_the_generated_docs_say_what_staging_extensions_do(wide: Dataset) -> None:
    """The raw source describes each wide column by the value it holds and the column it lands in; the staging
    model names its extensions, the rows they make and the grain they add; the SQL header says so too."""
    import yaml

    from health_data_registry.registry import Registry
    from health_data_registry.transform_gen import ADDED_DOCS, raw_sources, staging_sql, staging_yml

    table = yaml.safe_load(raw_sources(cast(Registry, [wide])))["sources"][0]["tables"][0]
    docs = {c["name"]: c["description"] for c in table["columns"]}
    assert "the value of m1 for year = 2023" in docs["m12023"] and "into cases" in docs["m12023"]
    assert "staging reshapes it (wide_to_long)" in table["description"]
    model = yaml.safe_load(staging_yml(wide))["models"][0]
    assert model["meta"]["staging_extensions"] == [
        {"name": "wide_to_long", "hook": "staging", "rows_per_row": 2, "adds_to_grain": ["year"]}
    ]
    assert "one row per raw row and year" in model["description"]
    assert {c["name"]: c.get("meta", {}).get("made_by") for c in model["columns"]}["year"] == "wide_to_long"
    assert "-- Staging steps: wide_to_long (one raw row makes 2 rows" in staging_sql(wide)
    assert all(not d.startswith("Publisher field") for d in ADDED_DOCS.values())


def test_the_drift_check_reads_the_columns_a_pivot_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         capsys: Any) -> None:  # fmt: skip
    """The publisher serves m12023 and m12024, never the m1 and year the pivot makes: no drift, until a year goes."""
    from health_data_registry import adapters, cli

    reg = load_registry(write_registry(tmp_path / "wide", catalog=WIDE_CATALOG, contract=WIDE_CONTRACT))
    served = set(WIDE[0])
    monkeypatch.setattr(cli, "_fetcher", lambda registry, log=None: None)
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: served)
    assert cli.check_contracts(reg) == 0
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: served - {"m12024"})
    assert cli.check_contracts(reg) == 1
    assert "DRIFT toy_cases: publisher no longer serves m12024" in capsys.readouterr().err


def test_an_html_table_row_field_named_like_the_unpivots_key_field_is_refused(tmp_path: Path) -> None:
    from health_data_registry.registry import RegistryError

    repo = Path(__file__).resolve().parents[2]
    ds = "cdc_tb_reporting_areas"
    write_registry(
        tmp_path / "clash",
        catalog=(repo / "catalog" / f"{ds}.yaml")
        .read_text()
        .replace('key_field: "Year"', 'key_field: "table_row"'),
        contract=(repo / "contracts" / f"{ds}.odcs.yaml").read_text(),
        semantic=(repo / "semantic" / f"{ds}.yaml").read_text(),
    )
    for d, name in (("catalog", "{}.yaml"), ("contracts", "{}.odcs.yaml"), ("semantic", "{}.yaml")):
        (tmp_path / "clash" / d / name.format("toy_cases")).rename(tmp_path / "clash" / d / name.format(ds))
    with pytest.raises(
        RegistryError,
        match="table_row, a field the catalog adds to every row, is also a field staging extension",
    ):
        load_registry(tmp_path / "clash")


def test_person_level_fields_a_step_makes_are_flagged_on_a_stored_load(
    wide: Dataset, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.adapters import row_guard
    from health_data_registry.quality import PersonLevelFlagged
    from health_data_registry.store import Manifest, build_snapshot, latest_snapshot, write_ndjson
    from tests.conftest import raw_fetch

    def made_fields_read_as_persons(name: str, *_a: object) -> None:
        if name.endswith("(staged)"):
            raise RowLevelRefused(f"{name}: one row per person")

    monkeypatch.setattr(row_guard, "check_grain", made_fields_read_as_persons)
    nd = tmp_path / "wide.ndjson"
    write_ndjson(nd, WIDE)
    lake = tmp_path / "lake"
    lake.mkdir()
    fetched = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.csv", WIDE)
    with pytest.raises(PersonLevelFlagged):
        build_snapshot(lake, wide, [fetched], [nd])
    (manifest,) = [Manifest.read(p) for p in lake.rglob("manifest.json")]
    assert "one row per person" in manifest.person_level and manifest.row_count == 6
    assert latest_snapshot(lake, wide.id) is None


@pytest.mark.parametrize(("extra", "flagged"), [("patient_id", True), ("site_group", False)])
def test_a_load_through_a_staging_step_carries_the_row_guards_finding(
    tmp_path: Path, extra: str, flagged: bool
) -> None:
    from health_data_registry.quality import PersonLevelFlagged
    from health_data_registry.store import Manifest, build_snapshot, latest_snapshot, write_ndjson
    from tests.conftest import raw_fetch

    catalog = WIDE_CATALOG.replace("keep: [states, label]", f"keep: [states, label, {extra}]")
    ds = load_registry(write_registry(tmp_path / "reg", catalog=catalog, contract=WIDE_CONTRACT)).get(
        "toy_cases"
    )
    rows = [{**r, extra: "made-up"} for r in WIDE]
    page, lake = tmp_path / "wide.ndjson", tmp_path / "lake"
    write_ndjson(page, rows)
    lake.mkdir()
    fetch = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.csv", rows)
    if flagged:
        with pytest.raises(PersonLevelFlagged):
            build_snapshot(lake, ds, [fetch], [page])
        (kept,) = lake.glob("datasets/toy_cases/*/*/manifest.json")
        assert extra in Manifest.read(kept).person_level and latest_snapshot(lake, "toy_cases") is None
        con = duckdb.connect()
        con.execute("CREATE TABLE raw AS SELECT * FROM read_json(?)", [str(page)])
        with pytest.raises(RowLevelRefused):  # asked for by a read, not a load: refused, never only noted
            stage_entry(con, ds.entry, ds.contract, "raw", table="t")
    else:
        assert build_snapshot(lake, ds, [fetch], [page]).person_level == ""
        assert latest_snapshot(lake, "toy_cases") is not None
