"""pdf_table with ``cells: titled``: tables found by their captions where nothing is drawn (adapters/pdf_titled.py).

Every word position and figure below is made up (hard rule 5); the captions and headers are shaped like CDC's Medical
Monitoring Project reports.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from health_data_registry.adapters.pdf_tables import PageGeometry, PdfLayoutError, Word
from health_data_registry.adapters.pdf_titled import TitledSpec, parse_titled
from health_data_registry.source_config import compile_pattern

HEADINGS = compile_pattern("Gender|Priority populations[a-z]?")
LABEL_X = 50.0
COUNT_X, ESTIMATE_X, INTERVAL_X = 220.0, 270.0, 330.0  # each column's right edge


def word(text: str, x0: float, bottom: float, height: float = 9.0) -> Word:
    return Word(text=text, x0=x0, x1=x0 + 6.0 * len(text), top=bottom - height, bottom=bottom)


def at_right(text: str, right: float, bottom: float) -> Word:
    return Word(text=text, x0=right - 6.0 * len(text), x1=right, top=bottom - 9.0, bottom=bottom)


def said(text: str, bottom: float, x0: float = LABEL_X) -> list[Word]:
    out, x = [], x0
    for part in text.split():
        out.append(word(part, x, bottom))
        x += 6.0 * len(part) + 3.0
    return out


def figures(bottom: float, *cells: str | None) -> list[Word]:
    rights = (COUNT_X, ESTIMATE_X, INTERVAL_X)
    return [at_right(c, r, bottom) for c, r in zip(cells, rights, strict=False) if c is not None]


def head(bottom: float = 40.0, caption: str = "Table 9. Made-up outcome") -> list[Word]:
    return [
        *said(caption, bottom),
        *said("Unstable housing", bottom + 20, COUNT_X - 20),
        word("No.d", COUNT_X - 24, bottom + 35),
        word("%e", ESTIMATE_X - 12, bottom + 35),
        word("CIf", INTERVAL_X - 18, bottom + 35),
    ]


def page(words: Sequence[Word], number: int = 1) -> PageGeometry:
    return PageGeometry(number=number, width=612.0, words=tuple(words), rules=())


def spec(**over: object) -> TitledSpec:
    given: dict[str, object] = {
        "pages": (1,),
        "table": "Table 9",
        "title": "Made-up outcome",
        "blocks": (("Unstable housing",),),
        "rows": 4,
        "headings": HEADINGS,
        **over,
    }
    return TitledSpec(**given)  # type: ignore[arg-type]


def body() -> list[Word]:
    return [
        *said("Gender", 100),
        *said("Cisgender meng", 112),
        *figures(112, "1,111", "11.1", "10.0–12.2"),
        *said("Transgender personsg", 124),
        *figures(124, "33", "33.3*", "22.2–"),
        *figures(133, None, None, "44.4"),
        *said("Asian", 148),
        *figures(148, "—", "—", "—"),
        *said("Total", 160),
        *figures(160, "1,144", "12.0", "11.0–13.0"),
        *said("Abbreviations: CI, confidence interval.", 180),
    ]


def test_rows_are_read_as_printed_and_a_wrapped_interval_is_joined() -> None:
    rows = parse_titled([page([*head(), *body()])], spec())
    assert [(r.section, r.label, r.cells) for r in rows] == [
        ("Gender", "Cisgender meng", ["1,111", "11.1", "10.0–12.2"]),
        ("Gender", "Transgender personsg", ["33", "33.3*", "22.2–44.4"]),
        ("Gender", "Asian", ["—", "—", "—"]),
        ("Gender", "Total", ["1,144", "12.0", "11.0–13.0"]),
    ]


def test_a_raised_footnote_letter_and_a_label_finished_below_stay_with_their_row() -> None:
    words = [
        *head(),
        *said("Gender", 100),
        *said("Transgender", 112),
        word("h", LABEL_X + 70, 108, height=5.0),
        *figures(112, "5", "5.0", "1.0–9.0"),
        *said("Native Hawaiian/other Pacific", 124),
        *figures(124, "0", None, None),
        *said("Islander", 134),
        *said("Total", 148),
        *figures(148, "5", "5.0", "1.0–9.0"),
    ]
    rows = parse_titled([page(words)], spec(label_below=compile_pattern("Islander"), rows=3))
    assert [r.label for r in rows] == ["Transgender h", "Native Hawaiian/other Pacific Islander", "Total"]
    assert rows[1].cells == ["0", None, None]


def test_a_table_runs_on_to_the_next_page_past_its_repeated_header_and_page_furniture() -> None:
    first = [*head(), *said("Gender", 100), *said("Male", 112), *figures(112, "1", "1.0", "0.5–1.5")]
    second = [
        *said("2/29/24, 12:44 PM Tables", 10),
        word("No.d", COUNT_X - 24, 30),
        word("%e", ESTIMATE_X - 12, 30),
        word("CIf", INTERVAL_X - 18, 30),
        *said("Total", 50),
        *figures(50, "1", "1.0", "0.5–1.5"),
    ]
    rows = parse_titled(
        [page(first), page(second, 2)],
        spec(pages=(1, 2), furniture=compile_pattern(r"\d+/\d+/\d+, .*"), rows=2),
    )
    assert [(r.label, r.page) for r in rows] == [("Male", 1), ("Total", 2)]


def test_words_left_of_the_captions_margin_are_not_the_tables() -> None:
    words = [*head(), *body(), word("Surveillance", 5.0, 112)]
    assert parse_titled([page(words)], spec())[0].label == "Cisgender meng"


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"table": "Table 10"}, "captions starting Table 10"),
        ({"title": "Another outcome"}, "is not titled"),
        ({"blocks": (("Unemployment",),)}, "is not in the table's header"),
        ({"blocks": (("Unstable housing", "Unstable housing"),)}, "2 declared outcomes"),
        ({"headings": compile_pattern("Race")}, "no declared section heading"),
        ({"rows": 5}, "Table 9 .page 1.: 4 rows read, the catalog declares 5"),
    ],
)
def test_a_table_that_is_not_as_declared_is_refused(over: dict[str, object], why: str) -> None:
    with pytest.raises(PdfLayoutError, match=why):
        parse_titled([page([*head(), *body()])], spec(**over))


def test_a_table_with_no_total_row_is_refused() -> None:
    words = [*head(), *said("Gender", 100), *said("Male", 112), *figures(112, "1", "1.0", "0.5–1.5")]
    with pytest.raises(PdfLayoutError, match="no 'Total' row"):
        parse_titled([page(words)], spec())


def test_what_cannot_be_placed_is_kept_on_its_row_and_said() -> None:
    words = [
        *head(),
        *said("Gender", 100),
        *said("Male", 112),
        *figures(112, "1", "about", "0.5–1.5"),
        at_right("7", COUNT_X - 8, 112),
        *said("Female", 124),
        *figures(124, "2", "2.0", "1.5–2.5"),
        word("see", INTERVAL_X - 20, 133),
        *said("Asian", 145),
        *said("Priority populations", 157),
        *said("Total", 169),
        *figures(169, "3", "3.0", "2.0–4.0"),
    ]
    male, female, asian, total = parse_titled([page(words)], spec())
    assert male.cells == [None, None, "0.5–1.5"]
    assert sorted(male.unplaced) == ["1", "7", "about"]
    assert (female.cells, female.unplaced) == (["2", "2.0", "1.5–2.5"], ["see"])
    assert (asian.label, asian.cells, asian.unplaced) == (
        "Asian",
        [None] * 3,
        ["no values beside this label"],
    )
    assert (total.section, total.unplaced) == ("Priority populations", [])


def test_values_with_no_label_or_heading_are_kept_and_said() -> None:
    words = [
        *head(),
        *said("Gender", 100),
        *figures(112, "1", "1.0", "0.5–1.5"),
        *said("Total", 124),
        *figures(124, "1", "1.0", "0.5–1.5"),
    ]
    first, _total = parse_titled([page(words)], spec(rows=2))
    assert (first.label, first.unplaced) == ("", ["no label beside these values"])
