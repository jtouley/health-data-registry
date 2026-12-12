"""https_file section rows and label_column, and wide_to_long's key_first, on tiny hand-written workbooks laid out
as CDC's HIV surveillance characteristic tables are (no publisher's file): headings in column A with spaces in every
other cell, a second level of headings inside one section, an unlabelled row-label column and years over pairs of
'No.' and 'Rate' columns."""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry.adapters import LayoutError, method_digest, pages, publisher_fields
from health_data_registry.adapters.extensions import ExtensionRefused
from health_data_registry.adapters.extensions import wide_to_long as wtl
from tests.adapters.helpers import HOST, Site, entry, xlsx_bytes

URL = f"https://{HOST}/toy/data"
SP = ("str", " ", 0)  # the publisher's heading rows hold a space in every figure cell


def _s(text: str) -> tuple[str, str, int]:
    return ("str", text, 0)


def _n(text: str) -> tuple[str, str, int]:
    return ("n", text, 0)


def _book(body: list[list[Any]]) -> bytes:
    return xlsx_bytes(
        [
            [_s("Table 1a. Toy diagnoses, by characteristic")],
            [None, _s("2023"), None, _s("2024"), None],
            [None, _s("No."), _s("Rate"), _s("No."), _s("Rate")],
            *body,
            [_s("Note. Toy footnote.")],
        ],
        sheet="Table 1a",
        merged=["A1:E1", "B2:C2", "D2:E2"],
    )


BODY = [
    [_s("Sex"), SP, SP, SP, SP],
    [_s("Male "), _n("25"), _n("15.3"), _n("29"), _n("17.8")],
    [_s("Female "), _n("5"), _n("3.3"), _n("6"), _n("3.9")],
    [_s("Transmission category"), SP, SP, SP, SP],
    [_s("Male (≥ 13 yrs)"), SP, SP, SP, SP],
    [_s("     Injection drug use"), _n("11"), _s("—"), _n("13"), _s("—")],
    [_s("     Subtotal"), _n("25"), _n("18.2"), _n("29"), _n("21.2")],
    [_s("Region"), SP, SP, SP, SP],
    [_s("South"), _n("15"), _n("12.3"), _n("18"), _n("14.7")],
    [_s("Total"), _n("30"), _n("9.2"), _n("35"), _n("10.8")],
]
BOOK = _book(BODY)
SECTIONS = [
    {"field": "section", "pattern": "Sex|Transmission category|Region"},
    {"field": "subsection", "pattern": r"(Male|Female|Child) \(.*\)"},
]
BLOCK: dict[str, Any] = {
    "format": "xlsx",
    "sheet": "Table 1a",
    "header_row": 3,
    "header_rows_above": 1,
    "skip_footer_rows": 1,
    "label_column": {"field": "characteristic"},
    "section_rows": SECTIONS,
}


def _records(block: dict[str, Any] = BLOCK, book: bytes = BOOK) -> list[dict[str, Any]]:
    return [r for p in pages(entry("https_file", block), Site({URL: book})) for r in p.records]


def test_headings_label_the_rows_under_them_and_are_not_records() -> None:
    got = [(r["characteristic"], r["section"], r["subsection"]) for r in _records()]
    assert got == [
        ("Male ", "Sex", None),
        ("Female ", "Sex", None),
        ("     Injection drug use", "Transmission category", "Male (≥ 13 yrs)"),
        ("     Subtotal", "Transmission category", "Male (≥ 13 yrs)"),
        ("South", "Region", None),  # an outer heading clears the inner one
        (
            "Total",
            "Region",
            None,
        ),  # printed after the last section, so it carries it: the contract names totals
    ]


def test_every_value_is_kept_as_stored_under_the_two_row_header() -> None:
    first, _female, idu = _records()[:3]
    assert first["2023 | No."] == "25" and first["2024 | Rate"] == "17.8"
    assert idu["2023 | Rate"] == "—"  # the publisher's own mark, never read as a heading or a number


def test_publisher_fields_name_the_headings_and_the_label_column() -> None:
    fields = publisher_fields(entry("https_file", BLOCK), Site({URL: BOOK}))
    assert {"characteristic", "section", "subsection", "2024 | No."} <= fields


@pytest.mark.parametrize(
    ("body", "match"),
    [
        # a heading no level describes: a renamed section, or a row whose figures are all blank
        ([[_s("Gender"), SP, SP, SP, SP], *BODY[1:]], "matches no heading level"),
        ([*BODY[:2], [_s("Female "), None, SP, None, None], *BODY[3:]], "matches no heading level"),
        ([[_s("Male "), _n("25"), _n("15.3"), _n("29"), _n("17.8")], *BODY], "before the first heading"),
        ([BODY[4], *BODY], "before any heading of the level above"),
    ],
)
def test_a_changed_layout_is_refused_never_guessed(body: list[list[Any]], match: str) -> None:
    with pytest.raises(LayoutError, match=match):
        _records(book=_book(body))


def test_a_heading_two_levels_match_is_refused() -> None:
    block = {**BLOCK, "section_rows": [SECTIONS[0], {"field": "subsection", "pattern": "Sex|Male.*"}]}
    with pytest.raises(LayoutError, match="more than one heading level"):
        _records(block)


def test_without_section_rows_a_heading_is_an_ordinary_record() -> None:
    block = {k: v for k, v in BLOCK.items() if k != "section_rows"}
    got = _records(block)
    assert got[0]["characteristic"] == "Sex" and got[0]["2023 | No."] == " "
    assert "section" not in got[0]


def test_the_label_column_must_still_be_unlabelled() -> None:
    labelled = xlsx_bytes(
        [
            [_s("Title")],
            [None, _s("2023"), None],
            [_s("Group"), _s("No."), _s("Rate")],
            [_s("Sex"), SP, SP],
            [_s("Male"), _n("1"), _n("2")],
            [_s("Note.")],
        ],
        sheet="Table 1a",
        merged=["B2:C2"],
    )
    with pytest.raises(LayoutError, match="column 1 is labelled 'Group'"):
        _records(book=labelled)
    one_row = {**BLOCK, "header_rows_above": 0, "label_column": {"field": "rate"}}
    with pytest.raises(LayoutError, match="already a column"):  # 'rate' beside 'Rate' collides in DuckDB
        _records(
            one_row,
            xlsx_bytes([[_s("T")], [None], [None, _s("No."), _s("Rate")], [_s("Sex")]], sheet="Table 1a"),
        )
    with pytest.raises(LayoutError, match="no labelled column after column 9"):
        _records({**BLOCK, "label_column": {"column": 9, "field": "x"}})


def test_an_unlabelled_column_without_label_column_is_still_refused() -> None:
    with pytest.raises(LayoutError, match="empty label"):
        _records({k: v for k, v in BLOCK.items() if k != "label_column"})


@pytest.mark.parametrize(
    ("block", "match"),
    [
        ({"section_rows": [SECTIONS[0], {"field": "section", "pattern": "x"}]}, "twice"),
        ({"label_column": {"field": "section"}}, "twice"),
        ({"row_field": "subsection"}, "twice"),
        ({"section_rows": [{"field": "document_url", "pattern": "x"}]}, "adapter itself adds"),
        ({"label_column": {"field": "failed_checks"}}, "adapter itself adds"),
        ({"section_rows": [{"field": "s", "pattern": "(a)\\1"}]}, "linear time"),
        ({"section_rows": [{"field": f"s{i}", "pattern": "x"} for i in range(4)]}, "at most 3"),
    ],
)
def test_the_config_is_checked_when_the_catalog_loads(block: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        entry("https_file", {**BLOCK, **block})


def test_json_takes_neither_setting() -> None:
    json_block = {"format": "json", "json_records": {"arrays": ["rows"], "array_field": "table"}}
    for extra in ({"section_rows": SECTIONS}, {"label_column": {"field": "x"}}):
        with pytest.raises(ValueError, match="csv and xlsx only"):
            entry("https_file", {**json_block, **extra})


def test_a_source_without_the_new_settings_keeps_its_method_digest() -> None:
    plain = {"format": "xlsx", "sheet": "Table 1a"}
    explicit = {**plain, "section_rows": [], "label_column": None}
    assert method_digest(entry("https_file", plain)) == method_digest(entry("https_file", explicit))
    assert method_digest(entry("https_file", plain)) != method_digest(entry("https_file", BLOCK))


# ------------------------------------------------------------------------------------------- wide_to_long key_first

ARGS = {
    "keep": ["characteristic", "section"],
    "stubs": [" | No.", " | Rate"],
    "value_names": ["cases", "rate"],
    "key_field": "year",
    "key_pattern": r"20\d\d( \(COVID-19 pandemic\)a)?",
    "expected_keys": ["2020 (COVID-19 pandemic)a", "2021"],
    "key_first": True,
}
FIELDS = ["characteristic", "section", "2020 (COVID-19 pandemic)a | No.", "2020 (COVID-19 pandemic)a | Rate"]
FIELDS += ["2021 | No.", "2021 | Rate"]


def test_key_first_reads_the_year_printed_above_each_pair_of_columns() -> None:
    step = wtl.staging(wtl.Args.model_validate(ARGS), "raw", FIELDS)
    assert step.fields == ("characteristic", "section", "year", "cases", "rate")
    con = duckdb.connect()
    con.execute("CREATE TABLE raw (" + ", ".join(f'"{c}" VARCHAR' for c in FIELDS) + ")")
    con.execute("INSERT INTO raw VALUES ('Male ', 'Sex', '25', '15.3', '29', '—')")
    got = sorted(con.execute(f"SELECT * FROM {step.sql}").fetchall())  # noqa: S608 - the step's own SQL
    assert got == [
        (
            "Male ",
            "Sex",
            "2020 (COVID-19 pandemic)a",
            "25",
            "15.3",
        ),  # the key as printed, footnote letter kept
        ("Male ", "Sex", "2021", "29", "—"),
    ]
    assert wtl.input_fields(wtl.Args.model_validate(ARGS)) == FIELDS
    assert wtl.explain_input(wtl.Args.model_validate(ARGS), "2021 | Rate") is not None
    assert wtl.explain_input(wtl.Args.model_validate(ARGS), "characteristic") is None


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        (FIELDS[:-1], "no longer has the columns 2021 | Rate"),
        ([*FIELDS, "2022 | No."], "2022 | No."),  # a year the layout doesn't list
    ],
)
def test_key_first_refuses_a_layout_it_would_misread(fields: list[str], match: str) -> None:
    with pytest.raises(ExtensionRefused, match=match):
        wtl.staging(wtl.Args.model_validate(ARGS), "raw", fields)


def test_key_first_needs_text_after_the_key() -> None:
    with pytest.raises(ValueError, match="none is empty"):
        wtl.Args.model_validate({**ARGS, "stubs": ["", " | Rate"]})


def test_without_key_first_the_stub_comes_first_as_before() -> None:
    args = wtl.Args.model_validate({k: v for k, v in ARGS.items() if k != "key_first"})
    assert args.column(" | No.", "2021") == " | No.2021"
