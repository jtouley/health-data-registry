"""https_file's ``sheets`` and label_columns' day_number dates, over tiny hand-written workbooks (hard rule 5)."""

from __future__ import annotations

from typing import Any

import duckdb
import pytest
from pydantic import ValidationError

from health_data_registry.adapters import LayoutError, pages
from health_data_registry.adapters.extensions import label_columns as lc
from tests.adapters.helpers import HOST, Site, entry, published, zip_bytes

URL = f"https://{HOST}/toy/data"
HEAD = ["County", "Doses"]


def workbook(sheets: dict[str, list[list[Any]]]) -> bytes:
    """A minimal workbook of several sheets, every cell text."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    members, listed, rels = {}, "", ""
    for n, (name, rows) in enumerate(sheets.items(), 1):
        body = "".join(
            f'<row r="{r}">'
            + "".join(
                f'<c r="{chr(65 + i)}{r}" t="inlineStr"><is><t>{v}</t></is></c>' for i, v in enumerate(row)
            )
            + "</row>"
            for r, row in enumerate(rows, 1)
        )
        members[f"xl/worksheets/sheet{n}.xml"] = (
            f'<worksheet xmlns="{main}"><sheetData>{body}</sheetData></worksheet>'
        )
        listed += f'<sheet name="{name}" sheetId="{n}" r:id="rId{n}"/>'
        rels += f'<Relationship Id="rId{n}" Type="worksheet" Target="worksheets/sheet{n}.xml"/>'
    members["xl/workbook.xml"] = (
        f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>{listed}</sheets></workbook>'
    )
    members["xl/_rels/workbook.xml.rels"] = (
        f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}</Relationships>'
    )
    return zip_bytes({k: v.encode() for k, v in members.items()})


def read(sheets: dict[str, list[list[Any]]], named: list[str]) -> list[dict[str, str]]:
    e = entry("https_file", {"format": "xlsx", "sheets": named, "sheet_field": "sheet_name"})
    (page,) = pages(e, Site({URL: workbook(sheets)}))
    return published(page)


def test_sheets_read_as_one_table_each_row_naming_its_sheet() -> None:
    got = read({"A": [HEAD, ["Toy", 1]], "B": [HEAD, ["Other", 2]], "C": [HEAD, ["Not read", 3]]}, ["A", "B"])
    assert [(r["County"], r["sheet_name"]) for r in got] == [("Toy", "A"), ("Other", "B")]


def test_a_sheet_with_another_header_is_refused() -> None:
    with pytest.raises(LayoutError, match="differs from the first sheet"):
        read({"A": [HEAD, ["Toy", 1]], "B": [["County", "Shots"], ["Toy", 1]]}, ["A", "B"])


@pytest.mark.parametrize(
    "block",
    [
        {"format": "xlsx", "sheets": ["A", "B"]},
        {"format": "xlsx", "sheet": "A", "sheets": ["A", "B"], "sheet_field": "s"},
        {"format": "xlsx", "sheets": ["A", "A"], "sheet_field": "s"},
        {"format": "xlsx", "sheets": ["A"], "sheet_field": "s"},
        {"format": "csv", "sheets": ["A", "B"], "sheet_field": "s"},
    ],
    ids=["no field", "with sheet", "twice", "one", "csv"],
)
def test_the_config_is_checked(block: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        entry("https_file", block)


def test_a_day_number_is_read_as_its_date_and_anything_else_is_left_empty() -> None:
    con = duckdb.connect()
    con.execute("CREATE TABLE r (d VARCHAR)")
    con.executemany("INSERT INTO r VALUES (?)", [["45479"], [None], ["soon"], ["1"], ["45479.5"]])
    args = lc.Args.model_validate(
        {
            "columns": {
                "week_ending": [{"when": {"d": "(.*)"}, "from": "d", "then": r"\1", "day_number": True}]
            }
        }
    )
    step = lc.staging(args, "r", ["d"])
    got = con.execute(f"SELECT week_ending FROM {step.sql}").fetchall()
    assert [r[0] for r in got] == ["2024-07-06", None, None, None, None]


def test_a_linked_workbook_is_found_by_its_link_text_and_read_over_its_sheets() -> None:
    block = {
        "format": "xlsx",
        "sheets": ["A", "B"],
        "sheet_field": "sheet_name",
        "linked": {"link_text_pattern": r"(Season 2001-02)", "field": "season_file"},
    }
    page = f'<a href="https://{HOST}/toy/x.xlsx?rev=1">Season 2001-02</a>'.encode()
    site = Site(
        {
            URL: page,
            f"https://{HOST}/toy/x.xlsx?rev=1": workbook(
                {"A": [HEAD, ["Toy", 1]], "B": [HEAD, ["Other", 2]]}
            ),
        }
    )
    got = [r for p in pages(entry("https_file", block), site) for r in published(p)]
    assert [(r["County"], r["sheet_name"], r["season_file"]) for r in got] == [
        ("Toy", "A", "Season 2001-02"),
        ("Other", "B", "Season 2001-02"),
    ]
