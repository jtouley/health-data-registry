"""pdf_table ``cells: lines``: reports that print one measure to a line under period columns, with nothing drawn.

One tiny hand-written PDF, every place, group and figure made up (hard rule 5).
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.adapters import LayoutError
from health_data_registry.adapters.pdf_table import read_document
from health_data_registry.adapters.pdf_tables import PdfLayoutError, _not_white
from health_data_registry.source_config import PdfTableConfig
from tests.adapters.pdf_fixture import render_words

TITLE = "New Toyland cases 2021 - 2023: Places"
LINES: dict[str, Any] = {
    "title": r"New .+ cases \d{4} - \d{4}: .+",
    "measure_header": "Measure",
    "column_pattern": r"\d{4}",
    "measures": "count|pop|rate|TL ?%",
    "first_measure": "count",
    "strata_heading": "Count by housing",
    "strata": "housed|unhoused",
}
ENDS = (250.0, 300.0, 350.0)
Word = tuple[float, float, str]


def config(**lines: Any) -> PdfTableConfig:
    return PdfTableConfig.model_validate(
        {
            "index_link_pattern": r"/r\.pdf",
            "layout": "long",
            "table": {"cells": "lines", "lines": {**LINES, **lines}},
        }
    )


def block(y: float, label: Any, lines: list[tuple[str, tuple[str, ...]]]) -> tuple[list[Word], list[Word]]:
    """A block of lines 10 points apart: its label's words (x, line, text) at the left, one measure to a line."""
    words = [(x, y + 10 * n, t) for x, n, t in label]
    words += [(150.0, y + 10 * i, m) for i, (m, _v) in enumerate(lines)]
    ends = [(e, y + 10 * i, v) for i, (_m, vs) in enumerate(lines) for e, v in zip(ENDS, vs, strict=True)]
    return words, ends


def report(
    *blocks: tuple[list[Word], list[Word]],
    words: tuple[Word, ...] = (),
    header: tuple[Word, ...] = ((150, 60, "Measure"), (400, 60, "Trend")),
    raw: tuple[str, ...] = (),
) -> bytes:
    top: list[Word] = [(72, 40, TITLE), (72, 60, "Region"), *header]
    top_ends = [(e, 60.0, y) for e, y in zip(ENDS, ("2021", "2022", "2023"), strict=True)]
    return render_words(
        [*top, *words, *(w for b in blocks for w in b[0])],
        ends=[*top_ends, *(w for b in blocks for w in b[1])],
        raw=raw,
    )


def read(pdf: bytes, **lines: Any) -> list[dict[str, str | None]]:
    return read_document(config(**lines), pdf).records


THREE = [
    ("count", ("1,204", "9", "14")),
    ("pop", ("90,000", "91,000", "92,000")),
    ("rate", ("1.3", "0.1", "0.2")),
]


def test_each_printed_value_is_a_row_with_the_words_that_name_it() -> None:
    rows = read(
        report(
            block(80, [(72, 0, "Toyland1")], THREE),
            block(140, [(72, 0, "Old"), (72, 1, "Harbour")], THREE),
            block(
                180, [(90, 0, "Docks")], [("count", ("1", "2", "3")), ("TL %", ("0.1%", "22.2%", "21.4%"))]
            ),
            words=(
                (400, 90, "-1.5% (-2.0%, -1.0%)"),
                (72, 120, "Harbours, by age"),
                (72, 260, "1Toyland is made up."),
            ),
        )
    )
    assert len(rows) == 3 * 3 + 3 * 3 + 2 * 3
    assert rows[0] == {
        "table_title": TITLE, "section": None, "parent_label": None, "row_label": "Toyland1", "measure": "count",
        "row_note": "-1.5% (-2.0%, -1.0%)", "page_notes": "1Toyland is made up.", "page_number": "1",
        "row_number": "1", "column_header": "2021", "cell_text": "1,204",
    }  # fmt: skip
    last = rows[-1]
    # A label set in belongs to the one above it, a wrapped label is read whole, and a percent keeps its sign.
    assert (last["section"], last["parent_label"], last["row_label"]) == (
        "Harbours, by age",
        "Old Harbour",
        "Docks",
    )
    assert (last["measure"], last["column_header"], last["cell_text"]) == ("TL %", "2023", "21.4%")
    assert [r["row_number"] for r in rows[::3]] == [str(n) for n in range(1, 9)]
    assert all(r["row_note"] is None for r in rows[9:])


def test_a_strata_line_names_its_heading() -> None:
    lines = [*THREE, ("", ("7", "8", "9"))]
    words, ends = block(80, [(72, 0, "Toyland")], lines)
    words = [w for w in words if w[2]]
    moved = [(x, y + 10 if y >= 110 else y, t) for x, y, t in ends]
    rows = read(report((words, moved), words=((90, 110, "Count by housing"), (100, 120, "unhoused"))))
    assert [(r["measure"], r["cell_text"]) for r in rows[-3:]] == [
        ("Count by housing: unhoused", v) for v in ("7", "8", "9")
    ]


@pytest.mark.parametrize(
    ("lines", "why"),
    [
        ([("count", ("1", "2", "x9"))], "don't fill the table's 3 columns"),
        ([("count", ("1", "2", "3")), ("deaths", ("1", "2", "3"))], "not a declared measure"),
        (
            [("count", ("1", "2", "3")), ("pop", ("1", "2", "3")), ("pop", ("1", "2", "3"))],
            "prints 'pop' twice",
        ),
        ([("pop", ("1", "2", "3"))], "before the table's first 'count' line"),
        # A line that names a measure is one of values, however few of them can be read.
        ([("count", ("1", "2", "3")), ("rate", ("NA", "NA", "NA"))], "don't fill the table's 3 columns"),
        ([("count", ("1", "2", "3")), ("rate", ("9", "", ""))], "don't fill the table's 3 columns"),
        ([("count", ("NA", "NA", "NA"))], "don't fill the table's 3 columns"),
    ],
)
def test_a_line_that_doesnt_fit_the_layout_is_refused(lines: Any, why: str) -> None:
    with pytest.raises(PdfLayoutError, match=why):
        read(report(block(80, [(72, 0, "Toyland")], lines)))


def test_a_block_with_no_label_is_refused() -> None:
    with pytest.raises(PdfLayoutError, match="has no label"):
        read(report(block(80, [], THREE)))


def test_a_page_whose_title_or_header_changed_is_refused_not_left_out() -> None:
    page = report(block(80, [(72, 0, "Toyland")], THREE))
    with pytest.raises(PdfLayoutError, match="page 1: .* before a title the catalog declares"):
        read(page, title="New .+ diagnoses .*")
    with pytest.raises(PdfLayoutError, match="page 1: .* before the table's header"):
        read(page, measure_header="Statistic")


def test_a_report_without_the_declared_table_is_refused() -> None:
    with pytest.raises(LayoutError, match="its layout changed"):
        read(report(words=((72, 80, "This year the figures are drawn as charts."),)))


@pytest.mark.parametrize(
    "change",
    [
        {"layout": "wide"},
        {"table": {"cells": "lines"}},
        {"table": {"cells": "ruled", "lines": LINES}},
        {"table": {"cells": "lines", "lines": LINES, "label_header": "Region"}},
        {"table": {"cells": "lines", "lines": {**LINES, "first_measure": "deaths"}}},
        {"table": {"cells": "lines", "lines": {**LINES, "strata": None}}},
        {"reconcile": {"total_rows": "Total"}},
    ],
)
def test_the_catalog_refuses_settings_that_dont_go_together(change: dict[str, Any]) -> None:
    good = {"index_link_pattern": r"/r\.pdf", "layout": "long", "table": {"cells": "lines", "lines": LINES}}
    assert PdfTableConfig.model_validate(good).added_fields() == ["page_number", "row_number"]
    with pytest.raises(ValidationError):
        PdfTableConfig.model_validate({**good, **change})


# ------------------------------------------------------------------- what a report with no 'Measure' word needs

BARE = {"measure_header": None, "measures": "count|rate", "strata_heading": None, "strata": None}
TWO = [("count", ("1036", "1213", "1234")), ("rate", ("1.0", "1.2", "1.3"))]


def bare(
    *blocks: tuple[list[Word], list[Word]], words: tuple[Word, ...] = (), raw: tuple[str, ...] = ()
) -> bytes:
    """A report with no word over its measure column: its header is the period columns alone."""
    return report(*blocks, words=words, header=(), raw=raw)


def said(rows: list[dict[str, str | None]]) -> list[tuple[str | None, ...]]:
    return [(r["row_label"], r["measure"], r["column_header"], r["cell_text"]) for r in rows]


def test_a_header_with_no_word_over_the_measures_is_not_confused_with_four_digit_counts() -> None:
    got = said(
        read(bare(block(80, [(72, 0, "Toyland")], TWO), block(140, [(72, 0, "Elsewhere")], TWO)), **BARE)
    )
    assert got[:3] == [
        ("Toyland", "count", y, v) for y, v in zip(("2021", "2022", "2023"), TWO[0][1], strict=True)
    ]
    assert len(got) == 12


def test_a_label_printed_just_above_its_block_is_that_block_s() -> None:
    got = read(bare(block(80, [], TWO), words=((72, 71, "Above"),)), **BARE)
    assert {r["row_label"] for r in got} == {"Above"}


def test_a_line_declared_to_finish_the_label_above_is_not_the_next_block_s() -> None:
    page = bare(
        block(80, [(72, 0, "Toyland")], [("count", ("1", "2", "3"))]),
        block(110, [(72, 0, "Elsewhere")], [("count", ("4", "5", "6"))]),
        words=((72, 92, "(all ages)"),),
    )
    got = read(page, **BARE, label_below=r"\(.*\)")
    assert {r["row_label"] for r in got} == {"Toyland (all ages)", "Elsewhere"}


def test_the_line_that_finishes_a_label_never_names_the_block_under_it() -> None:
    page = bare(
        block(80, [(72, 0, "Toyland")], [("count", ("1", "2", "3"))]),
        block(100, [], [("count", ("4", "5", "6"))]),
        words=((72, 91, "(all ages)"),),
    )
    with pytest.raises(PdfLayoutError, match="has no label"):
        read(page, **BARE, label_below=r"\(.*\)")
    assert {r["row_label"] for r in read(page, **BARE)} == {"Toyland", "(all ages)"}


def test_white_text_is_left_out_only_where_the_catalog_says_so() -> None:
    hidden = "q 1 g BT /F1 8 Tf 110 704 Td (hidden) Tj ET Q"  # on the block's first line, beside its label
    page = bare(block(80, [(72, 0, "Toyland")], TWO), raw=(hidden,))
    assert {r["row_label"] for r in read(page, **BARE, skip_white_text=True)} == {"Toyland"}
    assert {r["row_label"] for r in read(page, **BARE)} == {"Toyland hidden"}


def test_character_spacing_keeps_two_strings_apart_as_the_page_prints_them() -> None:
    """pdfminer leaves the spacing out after the last glyph of each string, so two numbers placed by it run together."""
    spaced = "BT /F1 8 Tf 45.55 Tc 245.55 704 Td (5) Tj (6) Tj (7) Tj ET"  # one digit to a column
    words, _ = block(80, [(72, 0, "Toyland")], [("count", ("", "", ""))])
    page = bare((words, []), raw=(spaced,))
    got = said(read(page, **BARE, char_spacing=True))
    assert [v for *_, v in got] == ["5", "6", "7"]


@pytest.mark.parametrize(
    ("space", "colour", "kept"),
    [
        ("DeviceGray", (1,), False),
        ("DeviceRGB", (1, 1, 1), False),
        ("DeviceCMYK", (0, 0, 0, 0), False),
        ("ICCBased", (1,), False),
        ("DeviceGray", (0,), True),
        ("Separation", (1,), True),  # full ink of a spot colour, never white
        ("Indexed", (1,), True),  # a palette entry
    ],
)
def test_white_text_is_only_left_out_where_the_numbers_mean_white(
    space: str, colour: tuple[int, ...], kept: bool
) -> None:
    assert _not_white({"object_type": "char", "ncs": space, "non_stroking_color": colour}) is kept


def test_the_measure_header_is_said_even_when_there_is_none() -> None:
    with pytest.raises(ValidationError, match="measure_header"):
        PdfTableConfig.model_validate(
            {
                "index_link_pattern": r"/r\.pdf",
                "layout": "long",
                "table": {
                    "cells": "lines",
                    "lines": {k: v for k, v in LINES.items() if k != "measure_header"},
                },
            }
        )
