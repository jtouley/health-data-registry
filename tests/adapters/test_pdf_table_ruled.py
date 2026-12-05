"""pdf_table: ruled tables (every cell a drawn box) and reports reached through declared item pages.

Tiny hand-written PDFs and pages only (hard rule 5): the layout is CDC's NNDSS annual tables', every value made up.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.adapters import LayoutError, pages, publisher_fields
from health_data_registry.adapters.pdf_tables import (
    MAX_RULED_EDGES,
    GridCell,
    PageGeometry,
    PdfLayoutError,
    TableSpec,
    _grid,
    _join_text,
    _ruled_grids,
    parse_ruled,
)
from health_data_registry.adapters.reconcile import Row, failed_checks
from health_data_registry.source_config import Reconcile, compile_pattern
from tests.adapters.helpers import HOST, Site, entry, published
from tests.adapters.pdf_fixture import Ruled, render_ruled

HEADER = (("Reporting Area",), ("Shiga toxin-", "producing"), ("Q fever,", "Total†"))
TABLE = Ruled(
    (
        HEADER,
        (("New England",), ("9",), ("—",)),
        (("Maine",), ("7",), ("N",)),
        (("Vermont",), ("2",), ("U",)),
        (("Non-U.S. Residents",), ("—",), ("—",)),
        (("Total",), ("1,209",), ("—",)),
    )
)
PDF = render_ruled(TABLE)
TABLE_SPEC = {
    "cells": "ruled",
    "group_header": None,
    "label_header": "Reporting Area",
    "suppression_marks": ["—", "N", "U"],
}
BLOCK = {"index_link_pattern": r"/view/cdc/\d+/cdc_\d+_DS1\.pdf", "layout": "long", "table": TABLE_SPEC}
SCOPE: dict[str, Any] = {"scope_paths": [r"/view/cdc/\d+", r"/view/cdc/\d+/cdc_\d+_DS1\.pdf"]}


def item(n: int) -> str:
    return f"https://{HOST}/view/cdc/{n}"


def pdf(n: int) -> str:
    return f"{item(n)}/cdc_{n}_DS1.pdf"


def landing(*hrefs: str) -> bytes:
    return (
        "<html><body>" + "".join(f'<a href="{h}">Download</a>' for h in hrefs) + "</body></html>"
    ).encode()


def _read(block: dict[str, Any], site: dict[str, bytes], **source: Any) -> list[Any]:
    return list(pages(entry("pdf_table", {**BLOCK, **block}, **{**SCOPE, **source}), Site(site)))


def test_reports_are_read_through_their_declared_item_pages() -> None:
    site = Site({item(1): landing("/view/cdc/1/cdc_1_DS1.pdf", "/other"), pdf(1): PDF,
                 item(2): landing(pdf(2)), pdf(2): PDF})  # fmt: skip
    got = list(pages(entry("pdf_table", {**BLOCK, "item_pages": [item(1), item(2)]}, **SCOPE), site))
    # each item page is kept for provenance with no records, before its report; the index page is never read
    assert site.calls == [item(1), pdf(1), item(2), pdf(2)] or site.calls == [
        item(1),
        item(2),
        pdf(1),
        pdf(2),
    ]
    assert [p.fetch.url for p in got if not p.records] == [item(1), item(2)]
    assert [len(p.records) for p in got if p.records] == [10, 10]


def test_a_ruled_table_reads_wrapped_headers_as_one_and_keeps_every_mark_as_printed() -> None:
    got = published(_read({"item_pages": [item(1)]}, {item(1): landing(pdf(1)), pdf(1): PDF})[1])
    assert got[:6] == [
        {"Reporting Area": "New England", "column_header": "Shiga toxin-producing", "cell_text": "9"},
        {"Reporting Area": "New England", "column_header": "Q fever, Total†", "cell_text": "—"},
        {"Reporting Area": "Maine", "column_header": "Shiga toxin-producing", "cell_text": "7"},
        {"Reporting Area": "Maine", "column_header": "Q fever, Total†", "cell_text": "N"},
        {"Reporting Area": "Vermont", "column_header": "Shiga toxin-producing", "cell_text": "2"},
        {"Reporting Area": "Vermont", "column_header": "Q fever, Total†", "cell_text": "U"},
    ]
    assert got[-2]["cell_text"] == "1,209"  # thousands separators kept: staging reads the number


def test_a_ruled_table_continued_on_the_next_page_is_one_table() -> None:
    two = render_ruled(Ruled(TABLE.rows[:3]), Ruled((HEADER, *TABLE.rows[3:])))
    got = published(_read({"item_pages": [item(1)]}, {item(1): landing(pdf(1)), pdf(1): two})[1])
    assert [r["Reporting Area"] for r in got[::2]] == [
        "New England",
        "Maine",
        "Vermont",
        "Non-U.S. Residents",
        "Total",
    ]


def test_publisher_fields_come_from_the_first_item_pages_report() -> None:
    e = entry("pdf_table", {**BLOCK, "item_pages": [item(1)]}, **SCOPE)
    site = Site({item(1): landing(pdf(1)), pdf(1): PDF})
    assert {"Reporting Area", "column_header", "cell_text"} <= publisher_fields(e, site)


@pytest.mark.parametrize(
    ("site", "source", "match"),
    [
        ({item(1): landing()}, SCOPE, "links 0 reports"),
        ({item(1): landing(pdf(1), pdf(2))}, SCOPE, "links 2 reports"),
        (
            {item(1): landing(pdf(1))},
            {"scope_paths": [r"/view/cdc/\d+"]},
            "links 0 reports",
        ),  # report out of scope
        ({}, {"scope_paths": []}, "outside this source's pages"),  # the item page itself, never fetched
    ],
    ids=["no report", "two reports", "report out of scope", "item page out of scope"],
)
def test_an_item_page_that_does_not_name_one_report_is_refused(
    site: dict[str, bytes], source: dict[str, Any], match: str
) -> None:
    with pytest.raises(LayoutError, match=match):
        _read({"item_pages": [item(1)]}, site, **source)


def test_a_region_subtotal_is_reconciled_against_the_rows_under_it_as_metadata() -> None:
    region = Ruled(
        (
            HEADER,
            (("New England",), ("10",), ("3",)),
            (("Maine",), ("7",), ("1",)),
            (("Vermont",), ("2",), ("2",)),
            (("Pacific",), ("4",), ("—",)),
            (("Alaska",), ("4",), ("—",)),
        )
    )
    block = {
        "item_pages": [item(1)],
        "layout": "wide",
        "table": {**TABLE_SPEC, "section_rows": "New England|Pacific"},
        "reconcile": {"total_rows": "New England|Pacific", "max_failed_rows": 1},
    }
    got = published(_read(block, {item(1): landing(pdf(1)), pdf(1): render_ruled(region)})[1])
    checks = {r["Reporting Area"]: r["failed_checks"] for r in got}
    assert checks == {
        "New England": '["New England: Shiga toxin-producing is 10, but the 2 rows it totals sum to 9"]',
        "Maine": "[]",
        "Vermont": "[]",
        "Pacific": "[]",  # a '—' in the sum: its true sum is unknown, so the check is skipped
        "Alaska": "[]",
    }
    assert got[0]["Shiga toxin-producing"] == "10"  # printed values are never changed


def _page(*rows: tuple[str | GridCell | None, ...]) -> PageGeometry:
    """One page holding one ruled table; a text is a cell of its own, a GridCell a slot of a merged cell."""
    grid = tuple(
        tuple(c if isinstance(c, GridCell) else GridCell(c, (r, k)) for k, c in enumerate(row))
        for r, row in enumerate(rows)
    )
    return PageGeometry(number=1, width=612.0, words=(), rules=(), grids=(grid,))


SPEC = TableSpec(group_header=None, label_header="Area", suppression_marks=frozenset({"—"}))


@pytest.mark.parametrize(
    ("pages_", "match"),
    [
        ([_page(("Area", "A"), ("x", None))], "merged or missing cell"),
        ([_page(("Area", "A"), ("", "1"))], "no label"),
        ([_page(("Area", "A"), ("x", "one"))], "not a printed value"),
        ([_page(("Area", "A"), ("x", ""))], "no value in column"),
        ([_page(("Area", ""), ("x", "1"))], "empty cell"),
        ([_page(("Area",), ("x",))], "no value column"),
        ([_page(("Area", "A"), ("x", "1")), _page(("Area", "B"), ("y", "2"))], "header differs"),
    ],
    ids=["merged", "no label", "word", "blank", "empty header", "no columns", "header changed"],
)
def test_a_ruled_table_that_cannot_be_read_cell_by_cell_is_refused(
    pages_: list[PageGeometry], match: str
) -> None:
    with pytest.raises(PdfLayoutError, match=match):
        parse_ruled(pages_, SPEC)


def test_grids_not_headed_by_the_label_header_are_not_the_table() -> None:
    notes = _page(("Notes",), ("anything",))
    rows = parse_ruled([notes, _page(("Area", "A"), ("x", "1"))], SPEC)
    assert [(r.label, r.cells[0].raw) for r in rows] == [("x", "1")]


def test_sections_group_rows_only_when_declared() -> None:
    spec = TableSpec(group_header=None, label_header="Area", section_rows=compile_pattern("R1|R2"))
    rows = parse_ruled(
        [_page(("Area", "A"), ("top", "1"), ("R1", "2"), ("a", "3"), ("R2", "4"), ("b", "5"))], spec
    )
    assert [(r.label, r.group) for r in rows] == [
        ("top", ""),
        ("R1", "R1"),
        ("a", "R1"),
        ("R2", "R2"),
        ("b", "R2"),
    ]
    assert [r.group for r in parse_ruled([_page(("Area", "A"), ("R1", "1"))], SPEC)] == [""]


@pytest.mark.parametrize(
    ("block", "match"),
    [
        ({"table": {"group_header": None}}, "group column"),
        ({"table": {"section_rows": "x"}}, "group column"),
        ({"table": {**TABLE_SPEC, "trailing_total": "Total"}}, "inside its grid"),
        ({**BLOCK, "item_pages": ["http://x.gov/view/cdc/1"]}, "https"),
        ({**BLOCK, "item_pages": [item(1), item(1)]}, "declared twice"),
        ({**BLOCK, "item_pages": [item(1), item(2)], "max_documents": 1}, "more than max_documents"),
        ({**BLOCK, "item_pages": [item(1)], "live": {"order_by": "year_in_filename"}}, "can't reorder"),
        ({**BLOCK, "reconcile": {"total_rows": "New England"}}, "declare section_rows"),
        ({**BLOCK, "table": {**TABLE_SPEC, "header_separator": ",\n"}}, "printable"),
    ],
)
def test_config_is_checked_when_the_catalog_loads(block: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        entry("pdf_table", {"index_link_pattern": r"/x\.pdf", **block})


ARBO, CHIK, EEE = (
    GridCell("Arboviral\ndiseases", (0, 1)),
    GridCell("Chikungunya", (1, 1)),
    GridCell("EEE", (1, 2)),
)
CORNER = GridCell("Area", (0, 0))
LEVELS = _page(
    (CORNER, ARBO, ARBO, ARBO),
    (CORNER, CHIK, EEE, EEE),
    (CORNER, CHIK, "Neuro-\ninvasive", "Non-neuroinvasive"),
    ("Maine", "1", "—", "2"),
)


def test_a_header_of_several_levels_gives_each_column_its_stacked_cells_joined() -> None:
    rows = parse_ruled([LEVELS], SPEC, header_separator=", ")
    assert [(c.column, c.raw) for c in rows[0].cells] == [
        ("Arboviral diseases, Chikungunya", "1"),  # a cell spanning two header rows is read once
        ("Arboviral diseases, EEE, Neuro-invasive", "—"),
        ("Arboviral diseases, EEE, Non-neuroinvasive", "2"),
    ]
    with pytest.raises(PdfLayoutError, match="no header_separator"):
        parse_ruled([LEVELS], SPEC)


class _Row:
    def __init__(self, cells: list[tuple[float, float, float, float] | None]) -> None:
        self.cells = cells


class _Table:
    """The two things _grid reads from a pdfplumber table: each row's cell boxes and the cells' texts."""

    def __init__(
        self, rows: list[list[tuple[float, float, float, float] | None]], texts: list[list[str | None]]
    ):
        self.rows = [_Row(r) for r in rows]
        self.texts = texts

    def extract(self) -> list[list[str | None]]:
        return self.texts


def test_each_empty_slot_names_the_drawn_cell_over_it() -> None:
    # "Area" spans two header rows; "Arbo" spans two columns; the data row has a cell in every column.
    Box = tuple[float, float, float, float] | None
    rows: list[list[Box]] = [
        [(0, 0, 10, 20), (10, 0, 30, 10), None],
        [None, (10, 10, 20, 20), (20, 10, 30, 20)],
        [(0, 20, 10, 30), (10, 20, 20, 30), (20, 20, 30, 30)],
    ]
    texts: list[list[str | None]] = [["Area", "Arbo", None], [None, "A", "B"], ["Maine", "1", "2"]]
    grid = _grid(_Table(rows, texts))
    assert [[(c.text, c.origin) for c in row] for row in grid] == [
        [("Area", (0, 0)), ("Arbo", (0, 1)), ("Arbo", (0, 1))],
        [("Area", (0, 0)), ("A", (1, 1)), ("B", (1, 2))],
        [("Maine", (2, 0)), ("1", (2, 1)), ("2", (2, 2))],
    ]
    with pytest.raises(PdfLayoutError, match="last row has a merged cell"):
        last: list[Box] = [(0, 20, 10, 30), (10, 20, 30, 30), None]
        _grid(_Table([*rows[:2], last], texts))


# ---------------------------------------------------------------------------------------------------------
# Fix round of PR 374: duplicate reports, a table continued without its header, bounded ruled parsing


@pytest.mark.parametrize(
    ("declared", "site", "match"),
    [
        ([item(1), item(1) + "#top"], {item(1): landing(pdf(1)), pdf(1): PDF}, "declared twice"),
        ([item(1), item(1).replace("/view/", "/view/./")], {item(1): landing(pdf(1))}, "declared twice"),
        (
            [item(1), item(2)],
            {item(1): landing(pdf(1)), item(2): landing(pdf(1)), pdf(1): PDF},
            "both name the report",
        ),
    ],
    ids=["same page, fragment", "same page, dot segment", "two pages, one report"],
)
def test_a_report_two_item_pages_lead_to_is_refused_not_read_twice(
    declared: list[str], site: dict[str, bytes], match: str
) -> None:
    with pytest.raises(LayoutError, match=match):
        _read({"item_pages": declared}, site)


def test_a_drawn_table_as_wide_as_the_table_but_without_its_header_is_refused() -> None:
    continued = _page(("Pacific", "4"), ("Alaska", "4"))
    with pytest.raises(PdfLayoutError, match="continue without its header"):
        parse_ruled([_page(("Area", "A"), ("x", "1")), continued], SPEC)
    # a narrower box after the table (a legend) is still passed over
    legend = _page(("— No reported cases",))
    assert [r.label for r in parse_ruled([_page(("Area", "A"), ("x", "1")), legend], SPEC)] == ["x"]


def _unplaced(number: int) -> PageGeometry:
    return PageGeometry(number=number, width=612.0, words=(), rules=(), unplaced=("a merged row",))


def test_a_drawn_table_that_cannot_be_placed_matters_only_where_it_may_be_the_table() -> None:
    table = _page(("Area", "A"), ("x", "1"))
    # before the table starts (a legend box on a cover page): passed over
    assert [r.label for r in parse_ruled([_unplaced(1), table], SPEC)] == ["x"]
    # after it starts: it may be the table continuing, so the report is refused
    with pytest.raises(PdfLayoutError, match="may continue the table"):
        parse_ruled([table, _unplaced(2)], SPEC)
    # no table at all: the refusal says why the drawn tables were passed over
    with pytest.raises(PdfLayoutError, match="couldn't be placed: page 1: a merged row"):
        parse_ruled([_unplaced(1)], SPEC)


def test_a_row_with_no_cell_of_its_own_or_too_many_cells_is_a_layout_refusal() -> None:
    Box = tuple[float, float, float, float] | None
    rows: list[list[Box]] = [
        [(0, 0, 10, 20), (10, 0, 20, 20)],
        [None, None],
        [(0, 20, 10, 30), (10, 20, 20, 30)],
    ]
    with pytest.raises(PdfLayoutError, match="row 2 has no cell of its own"):
        _grid(_Table(rows, [["Area", "A"], [None, None], ["x", "1"]]))
    box: Box = (0, 0, 1, 1)
    many: list[list[Box]] = [[box] * 50 for _ in range(41)]
    with pytest.raises(PdfLayoutError, match="more than 2,000 cells"):
        _grid(_Table(many, [[None] * 50 for _ in range(41)]))


class _RuledPage:
    def __init__(self, edges: int, tables: list[_Table]) -> None:
        self.edges = [None] * edges
        self.tables = tables

    def find_tables(self) -> list[_Table]:
        return self.tables


def test_a_ruled_page_is_bounded_before_and_while_it_is_read() -> None:
    def ok() -> float:
        return 0.0

    with pytest.raises(PdfLayoutError, match="lines and box sides"):
        _ruled_grids(_RuledPage(MAX_RULED_EDGES + 1, []), 1, 1.0, ok)
    late = iter([0.0, 2.0])
    good = _Table([[(0, 0, 10, 10), (10, 0, 20, 10)]], [["Area", "A"]])
    with pytest.raises(PdfLayoutError, match="took too long"):
        _ruled_grids(_RuledPage(4, [good, good]), 1, 1.0, lambda: next(late))
    merged = _Table([[(0, 0, 20, 10), None]], [["Legend", None]])
    grids, unplaced = _ruled_grids(_RuledPage(4, [good, merged]), 1, 1.0, ok)
    assert len(grids) == 1
    assert unplaced == ("a ruled table's last row has a merged cell, so its columns can't be placed",)


def test_a_line_broken_after_a_slash_keeps_its_space() -> None:
    assert (
        _join_text("Undetermined\nehrlichiosis/\nanaplasmosis") == "Undetermined ehrlichiosis/ anaplasmosis"
    )
    assert _join_text("Shiga toxin-\nproducing") == "Shiga toxin-producing"


def test_a_section_heading_is_named_by_its_label_and_a_printed_group_still_names_its_rows() -> None:
    rule = Reconcile(total_rows="Total", columns=["A"], max_failed_rows=5)
    printed = [Row("Total", "Total", {"A": 3.0}), Row("Total", "x", {"A": 1.0})]
    assert failed_checks(rule, printed, ["A"])[0] == [
        "Total Total: A is 3, but the 1 rows it totals sum to 1"
    ]
    sections = [
        Row("Total", "Total", {"A": 3.0}, group_printed=False),
        Row("Total", "x", {"A": 1.0}, group_printed=False),
    ]
    assert failed_checks(rule, sections, ["A"])[0] == ["Total: A is 3, but the 1 rows it totals sum to 1"]
