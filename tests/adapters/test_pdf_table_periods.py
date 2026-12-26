"""pdf_table with ``cells: periods``: rows under a header line of periods (adapters/pdf_periods.py).

Every word position and figure below is made up (hard rule 5).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from health_data_registry.adapters import LayoutError, pages, publisher_fields
from health_data_registry.adapters.pdf_periods import PeriodSpec, parse_periods
from health_data_registry.adapters.pdf_table import records_of
from health_data_registry.adapters.pdf_tables import PageGeometry, PdfLayoutError, Word
from health_data_registry.source_config import PdfTableConfig, PdfTableSpec, compile_pattern
from tests.adapters.helpers import HOST, Site, entry
from tests.adapters.pdf_fixture import render_words

LABEL_X = 50.0
COLUMNS_X = (300.0, 340.0, 380.0)
YEARS = ("2001", "2002", "2003")


def said(text: str, bottom: float, x0: float = LABEL_X) -> list[Word]:
    out, x = [], x0
    for part in text.split():
        out.append(Word(text=part, x0=x, x1=x + 6.0 * len(part), top=bottom - 9.0, bottom=bottom))
        x += 6.0 * len(part) + 3.0
    return out


def under(bottom: float, *cells: str | None) -> list[Word]:
    return [
        Word(text=c, x0=x - 3.0 * len(c), x1=x + 3.0 * len(c), top=bottom - 9.0, bottom=bottom)
        for c, x in zip(cells, COLUMNS_X, strict=False)
        if c is not None
    ]


def header(bottom: float, label: str = "") -> list[Word]:
    return [*said(label, bottom), *under(bottom, *YEARS)]


def row(bottom: float, label: str, *cells: str | None) -> list[Word]:
    return [*said(label, bottom), *under(bottom, *cells)]


def page(*lines: list[Word], number: int = 1) -> PageGeometry:
    return PageGeometry(number=number, width=612.0, words=tuple(w for ln in lines for w in ln), rules=())


def spec(**over: object) -> PeriodSpec:
    given: dict[str, object] = {"columns": YEARS, "notes_start": compile_pattern(r"\*.*"), **over}
    return PeriodSpec(**given)  # type: ignore[arg-type]


def test_each_row_is_read_under_the_header_that_heads_it() -> None:
    got = parse_periods(
        [
            page(
                said("Made-up report", 20),
                header(40, "Enteric"),
                row(52, "Alpha fever", "1", "2,345", "0"),
                header(70, "Other"),
                row(82, "Beta pox 2", "7", "8", "9"),
                said("*Counts are made up", 110),
                said("and so is this", 122),
            )
        ],
        spec(),
    )
    assert [(r.section, r.label, [v for _c, v in r.cells]) for r in got] == [
        ("Enteric", "Alpha fever", ["1", "2,345", "0"]),
        ("Other", "Beta pox 2", ["7", "8", "9"]),
    ]
    assert {r.notes for r in got} == {"*Counts are made up\nand so is this"}


def test_a_declared_mark_is_kept_and_a_blank_only_where_allowed() -> None:
    lines = [header(40), row(52, "Alpha", "N/A", None, "3")]
    with pytest.raises(PdfLayoutError, match="under every column"):
        parse_periods([page(*lines)], spec(marks=frozenset({"N/A"})))
    (got,) = parse_periods([page(*lines)], spec(marks=frozenset({"N/A"}), allow_blank=True))
    assert got.cells == (("2001", "N/A"), ("2002", None), ("2003", "3"))


def test_headings_a_wrapped_label_and_a_group_left_of_the_label_column() -> None:
    got = parse_periods(
        [
            page(
                said("Made-up Year-End Totals", 20),
                said("Group", 30, 10.0),
                said("Condition", 30, 60.0),
                header(40),
                [*said("Gamma", 52, 10.0), *said("Delta itis", 52, 60.0), *under(52, "1", "2", "3")],
                said("(made up)", 64, 60.0),
            )
        ],
        spec(
            headings=compile_pattern(".*Year-End Totals"),
            label_below=compile_pattern(r"\(made up\)"),
            group_before="Condition",
        ),
    )
    (only,) = got
    assert (only.title, only.group, only.label) == (
        "Made-up Year-End Totals",
        "Gamma",
        "Delta itis (made up)",
    )


@pytest.mark.parametrize(
    ("lines", "why"),
    [
        ([header(40), said("A line nobody declared", 52)], "is not a row"),
        ([header(40), row(52, "", "1", "2", "3")], "no label"),
        ([header(40), said("*note", 52), row(64, "Alpha", "1", "2", "3")], "among the notes"),
    ],
)
def test_a_line_that_cant_be_read_refuses_the_report(lines: list[list[Word]], why: str) -> None:
    with pytest.raises(PdfLayoutError, match=why):
        parse_periods([page(*lines)], spec())


def test_rows_on_a_later_page_without_a_header_are_refused() -> None:
    first = page(header(40), row(52, "Alpha", "1", "2", "3"))
    second = page(row(40, "Beta", "4", "5", "6"), number=2)
    with pytest.raises(PdfLayoutError, match="no header over it"):
        parse_periods([first, second], spec())


def test_the_catalog_says_the_columns_and_one_way_to_the_report() -> None:
    table = {"cells": "periods", "periods": {"columns": list(YEARS)}}
    ok = PdfTableConfig(reports=["https://example.invalid/r.pdf"], layout="long", table=table)
    assert ok.added_fields() == ["page_number", "row_number"]
    for bad in (
        {"layout": "long", "table": table},
        {
            "reports": ["https://example.invalid/r.pdf"],
            "index_link_pattern": "x",
            "layout": "long",
            "table": table,
        },
        {"reports": ["http://example.invalid/r.pdf"], "layout": "long", "table": table},
        {"reports": ["https://example.invalid/r.pdf"], "table": table},
    ):
        with pytest.raises(ValidationError):
            PdfTableConfig.model_validate(bad)
    with pytest.raises(ValidationError, match="takes no"):
        PdfTableSpec.model_validate({**table, "header_separator": "|"})


def test_a_declared_report_is_read_as_it_is_with_no_index_page() -> None:
    url = f"https://{HOST}/files/reports/made-up.pdf"
    header = [(50.0, 80.0, "Enteric"), (300.0, 80.0, "2001"), (340.0, 80.0, "2002"), (50.0, 100.0, "Alpha")]
    printed = render_words([*header, (300.0, 100.0, "1,234"), (340.0, 100.0, "5")], ends=[])
    block = {
        "reports": [url],
        "layout": "long",
        "table": {"cells": "periods", "periods": {"columns": ["2001", "2002"]}},
    }
    e = entry("pdf_table", block, scope_paths=[r"/files/reports/.*"])
    site = Site({url: printed})
    (got,) = list(pages(e, site))
    assert site.calls == [url]
    assert [(r["row_label"], r["column_header"], r["cell_text"]) for r in got.records] == [
        ("Alpha", "2001", "1,234"),
        ("Alpha", "2002", "5"),
    ]
    assert "parent_label" not in got.records[0]  # nothing printed, so no field
    assert "row_label" in publisher_fields(e, Site({url: printed}))
    with pytest.raises(LayoutError, match="outside"):
        list(pages(entry("pdf_table", {**block, "reports": [f"https://{HOST}/elsewhere.pdf"]}), Site({})))


def test_a_report_without_the_declared_columns_is_refused() -> None:
    printed = render_words([(50.0, 80.0, "Another report")], ends=[])
    cfg = PdfTableConfig.model_validate(
        {
            "reports": ["https://example.invalid/r.pdf"],
            "layout": "long",
            "table": {"cells": "periods", "periods": {"columns": ["2001", "2002"]}},
        }
    )
    with pytest.raises(LayoutError, match="no table headed"):
        records_of(cfg, printed)
