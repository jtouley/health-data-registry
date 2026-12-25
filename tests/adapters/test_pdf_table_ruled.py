"""pdf_table: ruled tables (every cell a drawn box) and reports reached through declared item pages.

Tiny hand-written PDFs and pages only (hard rule 5): the layout is CDC's NNDSS annual tables', every value made up.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.adapters import GuardTable, LayoutError, pages, publisher_fields
from health_data_registry.adapters.pdf_table import Document, _notes_provenance
from health_data_registry.adapters.pdf_tables import (
    MAX_PARSE_S,
    MAX_PDF_PAGES,
    GridCell,
    PageGeometry,
    PdfLayoutError,
    TableSpec,
    UnplacedGrid,
    _cell_text,
    _grid,
    _read_pdf,
    parse_ruled,
    read_pdf,
)
from health_data_registry.source_config import PdfTableConfig, compile_pattern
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
        ({item(1): landing(pdf(2))}, SCOPE, "not under the page itself"),  # another record's report
    ],
    ids=[
        "no report",
        "two reports",
        "report out of scope",
        "item page out of scope",
        "another record's report",
    ],
)
def test_an_item_page_that_does_not_name_one_report_is_refused(
    site: dict[str, bytes], source: dict[str, Any], match: str
) -> None:
    with pytest.raises(LayoutError, match=match):
        _read({"item_pages": [item(1)]}, site, **source)


def test_an_item_page_declared_twice_once_normalised_is_refused_before_any_fetch() -> None:
    site = Site({item(1): landing(pdf(1)), pdf(1): PDF})
    with pytest.raises(LayoutError, match="declared twice"):
        list(pages(entry("pdf_table", {**BLOCK, "item_pages": [item(1), item(1) + "#again"]}, **SCOPE), site))
    assert site.calls == []


def test_two_item_pages_naming_the_same_report_are_refused() -> None:
    page_a, page_b = f"https://{HOST}/a", f"https://{HOST}/a/b"
    report = f"https://{HOST}/a/b/r.pdf"
    block = {**BLOCK, "index_link_pattern": r"/a/b/r\.pdf", "item_pages": [page_a, page_b]}
    site = Site({page_a: landing(report), page_b: landing(report), report: PDF})
    with pytest.raises(LayoutError, match="both name the report"):
        list(pages(entry("pdf_table", block, scope_paths=[r"/a", r"/a/b", r"/a/b/r\.pdf"]), site))
    assert site.calls.count(report) <= 1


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
    legend = _page(("Legend", "Meaning"), ("—", "no cases"))  # the table's width, but no printed values
    rows = parse_ruled([notes, _page(("Area", "A"), ("x", "1")), legend], SPEC)
    assert [(r.label, r.cells[0].raw) for r in rows] == [("x", "1")]


def test_a_continuation_without_the_header_is_refused_not_dropped() -> None:
    with pytest.raises(PdfLayoutError, match="not its header"):
        parse_ruled([_page(("Area", "A"), ("x", "1")), _page(("y", "2"), ("z", "—"))], SPEC)


def _unplaced(first: tuple[str | None, ...]) -> PageGeometry:
    return PageGeometry(
        number=2, width=612.0, words=(), rules=(), grids=(UnplacedGrid(first, len(first), "odd"),)
    )


def test_a_table_whose_cells_cannot_be_placed_is_refused_only_when_it_is_the_table() -> None:
    table = _page(("Area", "A"), ("x", "1"))
    assert len(parse_ruled([_unplaced(("Footnotes",)), table], SPEC)) == 1  # a frame beside the table
    with pytest.raises(PdfLayoutError, match="page 2: odd"):
        parse_ruled([_unplaced(("Area", "A"))], SPEC)  # headed by the label header
    with pytest.raises(PdfLayoutError, match="page 2: odd"):
        parse_ruled([table, _unplaced(("y", "2"))], SPEC)  # the table's own columns, continued


def test_a_page_drawing_more_than_a_ruled_table_is_refused_before_its_tables_are_found() -> None:
    with pytest.raises(PdfLayoutError, match="lines and boxes, more than a ruled table"):
        read_pdf(PDF, ruled=True, max_ruled_objects=3)
    assert read_pdf(PDF, ruled=True)[0].grids


def test_only_a_line_break_the_box_made_is_joined() -> None:
    assert _cell_text("Undetermined ehrlichiosis/\nanaplasmosis") == "Undetermined ehrlichiosis/anaplasmosis"
    assert _cell_text("Shiga toxin-\nproducing") == "Shiga toxin-producing"
    assert _cell_text("a/ b and c- d") == "a/ b and c- d"  # spaces printed inside a line are kept
    assert _cell_text("Q fever,\nTotal") == "Q fever, Total"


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
        ({**BLOCK, "item_pages": [item(1)], "live": {"order_by": "year_in_filename"}}, "declared order"),
        ({**BLOCK, "reconcile": {"total_rows": "New England"}}, "section_rows"),
        ({**BLOCK, "table": {**TABLE_SPEC, "header_separator": "\n"}}, "printable"),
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
    with pytest.raises(PdfLayoutError, match="every slot is a merged cell"):
        _grid(_Table([rows[0], [None, None, None], rows[2]], texts))


@pytest.mark.parametrize(
    "options",
    [{}, {"ruled": True}, {"char_spacing": True}, {"skip_white_text": True}],
    ids=["words", "ruled", "char-spacing", "skip-white"],
)
def test_a_well_formed_report_never_reaches_the_catch_all_refusal(options: dict[str, bool]) -> None:
    # read_pdf turns whatever is raised into "the PDF could not be read". Its parse, run without that catch, must
    # raise nothing on a good file, so a bug in this module's own loop shows here as itself, not as a refusal.
    direct = _read_pdf(PDF, time.monotonic() + MAX_PARSE_S, time.monotonic, MAX_PDF_PAGES, **options)
    assert direct and direct[0].words
    assert read_pdf(PDF, **options) == direct


NOTES = ("—: No reported cases. N: Not reportable. U: Unavailable.", "Total* sums every row above.",
         "Notes: 1. Made-up note one.", "Total syphilis is a made-up second note.")  # fmt: skip


def _notes(below: tuple[str, ...], **declared: Any) -> list[dict[str, str]]:
    """Each report page's manifest record for two reports, the second printing nothing under its table."""
    site = {item(1): landing(pdf(1)), pdf(1): render_ruled(Ruled(TABLE.rows, below=below)),
            item(2): landing(pdf(2)), pdf(2): PDF}  # fmt: skip
    got = _read({"item_pages": [item(1), item(2)], **declared}, site)
    return [p.provenance for p in got if p.records]


def test_the_notes_printed_under_a_table_are_kept_word_for_word() -> None:
    first, second = _notes(NOTES, printed_notes={})
    assert first["printed_notes_status_1"] == "found"
    assert first["printed_notes_1"] == "\n".join(NOTES)  # a note that starts like the last row is kept
    assert len(first["printed_notes_document_sha256_1"]) == 64
    # Nothing under the second table: its last page is kept, and said to be that.
    assert second["printed_notes_status_2"] == "notes not located: last page kept"
    assert "Reporting Area" in second["printed_notes_2"] and "1,209" in second["printed_notes_2"]


def test_notes_longer_than_the_bound_are_cut_and_said_to_be_cut() -> None:
    first, _second = _notes(NOTES, printed_notes={"max_chars": 20})
    assert first["printed_notes_status_1"] == "cut at max_chars"
    assert first["printed_notes_1"] == NOTES[0][:20]


def test_a_last_row_that_is_not_on_a_line_keeps_the_last_page() -> None:
    # A wrapped last label: no line starts with the whole of it, so the notes can't be located.
    rows = (*TABLE.rows[:-1], (("Grand", "Total"), ("1,209",), ("—",)))
    report = Ruled(rows, below=NOTES)
    site = {item(1): landing(pdf(1)), pdf(1): render_ruled(report)}
    [said] = [p.provenance for p in _read({"item_pages": [item(1)], "printed_notes": {}}, site) if p.records]
    assert said["printed_notes_status_1"] == "notes not located: last page kept"
    assert said["printed_notes_1"].endswith("\n".join(NOTES))
    [short] = [
        p.provenance
        for p in _read({"item_pages": [item(1)], "printed_notes": {"max_chars": 60}}, site)
        if p.records
    ]
    assert short["printed_notes_status_1"] == "notes not located: end of last page kept"
    assert short["printed_notes_1"] == said["printed_notes_1"][-60:]  # the foot of the page, where notes are


def test_a_document_with_no_text_is_not_found() -> None:
    cfg = entry("pdf_table", {**BLOCK, "printed_notes": {}}, **SCOPE).source.config()
    assert isinstance(cfg, PdfTableConfig)
    empty = Document(records=[], table=GuardTable("report", [], []), notes="", notes_located=False)
    assert _notes_provenance(cfg, empty, 1, "a" * 64, live=False) == {
        "printed_notes_status_1": "not found",
        "printed_notes_document_sha256_1": "a" * 64,
    }


def test_a_source_that_does_not_ask_reads_as_before() -> None:
    assert _notes(NOTES) == [{}, {}]
    plain = entry("pdf_table", BLOCK, **SCOPE).source.config()
    assert "printed_notes" not in plain.model_dump(mode="json")  # so its method digest is unchanged
