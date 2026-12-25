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
from tests.adapters.helpers import HOST, Site, entry, xlsx_bytes, zip_bytes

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
        _records(
            {
                **{k: v for k, v in BLOCK.items() if k != "section_rows"},
                "label_column": {"column": 9, "field": "x"},
            }
        )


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


def _pivoted_year_pairs(args: dict[str, Any], columns: str) -> list[tuple[Any, ...]]:
    """One printed characteristic row through wide_to_long, as the two year-pair tests read it."""
    step = wtl.staging(wtl.Args.model_validate(args), "raw", FIELDS)
    con = duckdb.connect()
    con.execute("CREATE TABLE raw (" + ", ".join(f'"{c}" VARCHAR' for c in FIELDS) + ")")
    con.execute("INSERT INTO raw VALUES ('Male ', 'Sex', '25', '15.3', '29', '—')")
    return sorted(con.execute(f"SELECT {columns} FROM {step.sql}").fetchall())  # noqa: S608 - the step's own SQL


def test_key_first_reads_the_year_printed_above_each_pair_of_columns() -> None:
    step = wtl.staging(wtl.Args.model_validate(ARGS), "raw", FIELDS)
    assert step.fields == ("characteristic", "section", "year", "cases", "rate")
    got = _pivoted_year_pairs(ARGS, "*")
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


# ------------------------------------------------------------------------------------------- fix round (#793)


def test_a_heading_with_figures_in_its_row_is_refused_not_loaded_under_the_heading_above() -> None:
    stray = [*BODY[:7], [_s("Region"), _s("c"), SP, SP, SP], *BODY[8:]]
    with pytest.raises(LayoutError, match="a heading the catalog describes, but has figures"):
        _records(book=_book(stray))


def test_each_heading_row_read_is_recorded_with_the_files_provenance() -> None:
    got = list(pages(entry("https_file", BLOCK), Site({URL: BOOK})))
    assert got[0].provenance["heading_rows"] == "4,7,8,11"  # Sex, Transmission category, Male (≥ 13), Region
    plain = {k: v for k, v in BLOCK.items() if k != "section_rows"}
    assert "heading_rows" not in next(iter(pages(entry("https_file", plain), Site({URL: BOOK})))).provenance


def test_heading_rows_are_recorded_for_each_zip_member() -> None:
    """Several members of one zip: with one shared header, the heading rows are one list, each named by its member;
    with member_field, each member's own heading rows are numbered as its other provenance is."""
    short = _book([*BODY[:3], *BODY[7:]])  # Sex, then Region: heading rows 4 and 7
    content = zip_bytes({"a.xlsx": BOOK, "b.xlsx": short})
    block = {**BLOCK, "zip_members": ["a.xlsx", "b.xlsx"]}
    one = list(pages(entry("https_file", block), Site({URL: content})))
    assert one[0].provenance["heading_rows"] == "a.xlsx:4,a.xlsx:7,a.xlsx:8,a.xlsx:11,b.xlsx:4,b.xlsx:7"
    each = list(pages(entry("https_file", {**block, "member_field": "data_file"}), Site({URL: content})))
    assert each[0].provenance["heading_rows_1"] == "4,7,8,11"
    assert each[0].provenance["heading_rows_2"] == "4,7"
    assert "heading_rows" not in each[0].provenance
    assert {r["data_file"] for r in each[0].records} == {"a.xlsx", "b.xlsx"}
    # max_rows counts the members together, each read with the rows the earlier ones left
    with pytest.raises(LayoutError, match="more than 10 rows together"):
        list(
            pages(
                entry("https_file", {**block, "member_field": "data_file", "max_rows": 10}),
                Site({URL: content}),
            )
        )


def test_a_label_printed_above_the_label_columns_header_row_is_refused() -> None:
    above = xlsx_bytes(
        [
            [_s("Title")],
            [_s("Characteristic"), _s("2023"), None],
            [None, _s("No."), _s("Rate")],
            [_s("Sex"), SP, SP],
            [_s("Male"), _n("1"), _n("2")],
            [_s("Note.")],
        ],
        sheet="Table 1a",
        merged=["B2:C2"],
    )
    with pytest.raises(LayoutError, match="labelled 'Characteristic' above its header row"):
        _records(book=above)


def test_section_rows_read_headings_from_column_1_so_label_column_is_column_1() -> None:
    with pytest.raises(ValueError, match="label_column is column 1"):
        entry("https_file", {**BLOCK, "label_column": {"column": 2, "field": "characteristic"}})


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"stubs": [" | Rate", " Rate"]}, "ends with the stub ' Rate'"),
        ({"key_first": False, "stubs": ["Rate", "Rate | "]}, "begins with the stub 'Rate'"),
    ],
)
def test_stubs_that_could_read_one_column_twice_are_refused(change: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        wtl.Args.model_validate({**ARGS, **change})


def test_heading_fields_need_a_contract_column_and_never_take_a_staging_fields_name() -> None:
    import dataclasses
    from pathlib import Path

    from health_data_registry.registry import CatalogEntry, RegistryError, _check_load_metadata, load_registry

    ds = load_registry(Path(__file__).resolve().parents[2]).get("cdc_hiv_surveillance_report")
    raw = ds.entry.model_dump(mode="json", exclude_none=True)
    raw["source"]["https_file"]["section_rows"] = [{"field": "section", "pattern": "Sex"}]
    sectioned = CatalogEntry.model_validate(raw)
    with pytest.raises(RegistryError, match="adds section to every row"):
        _check_load_metadata(sectioned, ds.contract)
    area = next(c for c in ds.contract.columns if c.source_field == "Area of residence")
    typed = dataclasses.replace(
        ds.contract,
        columns=(*ds.contract.columns, dataclasses.replace(area, name="section", source_field="section")),
    )
    _check_load_metadata(sectioned, typed)  # declared and typed: accepted
    raw["extensions"] = [
        {
            "name": "wide_to_long",
            "hook": "staging",
            "args": {"keep": ["Area of residence"], "stubs": [" | No."], "key_field": "section",
                     "key_pattern": ".+", "expected_keys": ["Diagnosis, 2024a | Total"], "key_first": True},
        }
    ]  # fmt: skip
    raw["source"]["extensions"] = raw.pop("extensions")
    with pytest.raises(
        RegistryError, match="section, a field the catalog adds to every row, is also a field"
    ):
        _check_load_metadata(CatalogEntry.model_validate(raw), typed)


# ------------------------------------------------------------------------------------------- wide_to_long key_part

PART = {**ARGS, "key_part": {"field": "year_no", "pattern": "([0-9]{4}).*"}}


def test_key_part_gives_each_year_its_digits_and_keeps_the_key_as_printed() -> None:
    step = wtl.staging(wtl.Args.model_validate(PART), "raw", FIELDS)
    assert step.fields == ("characteristic", "section", "year", "cases", "rate", "year_no")
    got = _pivoted_year_pairs(PART, "year, year_no")
    assert got == [("2020 (COVID-19 pandemic)a", "2020"), ("2021", "2021")]


@pytest.mark.parametrize(
    ("part", "match"),
    [
        ({"field": "year_no", "pattern": "([0-9]{2})"}, "doesn't read a part from the key"),
        ({"field": "year_no", "pattern": "[0-9]{4}.*"}, "exactly 1 group"),
        ({"field": "cases", "pattern": "([0-9]{4}).*"}, "each need their own name"),
    ],
)
def test_key_part_is_checked_when_the_catalog_loads(part: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        wtl.Args.model_validate({**ARGS, "key_part": part})


def test_key_part_never_takes_the_name_of_a_column_the_file_has() -> None:
    with pytest.raises(ExtensionRefused, match="already has a column 'year_no'"):
        wtl.staging(wtl.Args.model_validate(PART), "raw", [*FIELDS, "year_no"])


def test_key_field_never_takes_the_name_of_a_column_the_file_has() -> None:
    with pytest.raises(ExtensionRefused, match="already has a column 'year', the name key_field"):
        wtl.staging(wtl.Args.model_validate(ARGS), "raw", [*FIELDS, "year"])
