"""pdf_table with ``cells: titled``: tables found by their captions where nothing is drawn (adapters/pdf_titled.py).

Every word position and figure below is made up (hard rule 5); the captions and headers are shaped like CDC's Medical
Monitoring Project reports.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from health_data_registry.adapters.pdf_tables import PageGeometry, PdfLayoutError, Word
from health_data_registry.adapters.pdf_titled import Outcome, TitledSpec, parse_titled
from health_data_registry.source_config import PdfTableSpec, compile_pattern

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
        "blocks": ((Outcome("Unstable housing"),),),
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


def test_a_table_runs_on_past_a_repeated_caption_header_and_page_furniture() -> None:
    first = [*head(), *said("Gender", 100), *said("Male", 112), *figures(112, "1", "1.0", "0.5–1.5")]
    second = [
        *said("Table 9. Made-up outcome", 8),
        *said("2/29/24, 12:44 PM Tables", 18),
        word("No.d", COUNT_X - 24, 36),
        word("%e", ESTIMATE_X - 12, 36),
        word("CIf", INTERVAL_X - 18, 36),
        *said("Total", 56),
        *figures(56, "1", "1.0", "0.5–1.5"),
    ]
    rows = parse_titled(
        [page(first), page(second, 2)],
        spec(pages=(1, 2), furniture=compile_pattern(r"\d+/\d+/\d+, .*|Table [0-9]+\. .*"), rows=2),
    )
    assert [(r.label, r.page) for r in rows] == [("Male", 1), ("Total", 2)]


def test_words_left_of_the_captions_margin_are_not_the_tables() -> None:
    words = [*head(), *body(), word("Surveillance", 5.0, 112)]
    assert parse_titled([page(words)], spec())[0].label == "Cisgender meng"


def test_rows_with_no_section_heading_start_at_the_declared_row_and_end_at_the_declared_one() -> None:
    words = [
        *head(caption="Table 9. Made-up outcome, 2019"),
        *said("2015 2016", 90, COUNT_X - 20),
        *said("2018", 112),
        *figures(112, "1", "1.0", "0.5–1.5"),
        *said("2019", 124),
        *figures(124, "2", "2.0", "1.5–2.5"),
        *said("Notes about the table", 140),
    ]
    rows = parse_titled([page(words)], spec(first_row="2018", last_row="2019", rows=2))
    assert [(r.section, r.label, r.unplaced) for r in rows] == [("", "2018", []), ("", "2019", [])]
    with pytest.raises(PdfLayoutError, match="no '2017' row"):
        parse_titled([page(words)], spec(first_row="2017", last_row="2019", rows=2))


def test_a_heading_with_numbers_is_a_heading_and_a_heading_over_headings_is_kept_on_its_rows() -> None:
    words = [
        *head(),
        *said("Reasons for waiting", 100),
        *said("Money problems, past", 112),
        word("12", COUNT_X - 12, 112),
        word("months", COUNT_X + 8, 112),
        *said("Yes", 124),
        *figures(124, "1", "1.0", "0.5–1.5"),
        *said("Total", 136),
        *figures(136, "1", "1.0", "0.5–1.5"),
    ]
    given = spec(
        headings=compile_pattern("Money problems, past 12 months"),
        groups=compile_pattern("Reasons for waiting"),
        rows=2,
    )
    first, total = parse_titled([page(words)], given)
    assert (first.group, first.section, first.label, first.cells, first.unplaced) == (
        "Reasons for waiting",
        "Money problems, past 12 months",
        "Yes",
        ["1", "1.0", "0.5–1.5"],
        [],
    )
    assert total.group == ""


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"table": "Table 10"}, "captions starting Table 10"),
        ({"title": "Another outcome"}, "is not titled"),
        ({"blocks": ((Outcome("Unstable housing"), Outcome("Unstable housing")),)}, "2 declared outcomes"),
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


RIGHT_TWO = (220.0, 270.0, 330.0, 420.0, 470.0, 530.0)


def two_outcomes(left: str, right: str) -> list[Word]:
    words = said("Table 9. Made-up outcome in the past 12 months", 40)
    for name, x in ((left, 196.0), (right, 396.0)):
        words += [*said(name, 60, x), word("No.d", x, 75), word("%e", x + 62, 75), word("CIf", x + 116, 75)]
    cells = ("1", "1.0", "0.5–1.5", "2", "2.0", "1.5–2.5")
    words += [
        *said("Gender", 100),
        *said("Total", 112),
        *[at_right(c, r, 112) for c, r in zip(cells, RIGHT_TWO, strict=True)],
    ]
    return words


def test_each_outcome_is_named_over_its_own_columns() -> None:
    words = two_outcomes("Employment", "Housing")
    right = spec(blocks=((Outcome("Employment"), Outcome("Housing")),), rows=1)
    (row,) = parse_titled([page(words)], right)
    assert (row.cells, row.misheaded) == (["1", "1.0", "0.5–1.5", "2", "2.0", "1.5–2.5"], None)
    assert row.headed[0].startswith("Employment") and row.headed[1].startswith("Housing")


@pytest.mark.parametrize(
    "outcomes",
    [
        (Outcome("Housing"), Outcome("Employment")),  # swapped
        (Outcome("Employment"), Outcome("Unemployment")),  # a heading the report doesn't print
        (Outcome("Employment", estimate="median"), Outcome("Housing")),  # not the column it declares
    ],
)
def test_columns_not_headed_as_declared_mark_the_whole_table(outcomes: tuple[Outcome, ...]) -> None:
    words = two_outcomes("Employment", "Housing")
    (row,) = parse_titled([page(words)], spec(blocks=(outcomes,), rows=1))
    assert str(row.misheaded).startswith("table not placed")
    assert row.cells == ["1", "1.0", "0.5–1.5", "2", "2.0", "1.5–2.5"]  # kept, never dropped


def test_a_shorter_name_is_not_read_under_the_longer_header() -> None:
    words = two_outcomes("HIV stigma past", "HIV stigma")
    short_first = ((Outcome("HIV stigma"), Outcome("HIV stigma past")),)
    (row,) = parse_titled([page(words)], spec(blocks=short_first, rows=1))
    assert "are headed 'HIV stigma past'" in str(row.misheaded)


def test_a_wrapped_number_that_the_caption_also_holds_is_joined_not_dropped() -> None:
    words = [
        *head(caption="Table 9. Made-up outcome in the past 12 months"),
        *said("Gender", 100),
        *said("Male", 112),
        *figures(112, "1", "9.9", "8.8–"),
        *figures(121, None, None, "12"),
        *said("Total", 136),
        *figures(136, "1", "9.9", "8.8–12.4"),
    ]
    first, _total = parse_titled([page(words)], spec(rows=2))
    assert first.cells == ["1", "9.9", "8.8–12"]


def test_a_withheld_short_dash_does_not_swallow_the_next_row() -> None:
    words = [
        *head(),
        *said("Gender", 100),
        *said("Male", 112),
        *figures(112, "–", "–", "–"),
        *said("Female", 124),
        *figures(124, "2", "2.0", "1.5–2.5"),
        *said("Total", 136),
        *figures(136, "2", "2.0", "1.5–2.5"),
    ]
    assert [r.label for r in parse_titled([page(words)], spec(rows=3))] == ["Male", "Female", "Total"]


def test_a_table_found_by_its_caption_takes_no_other_tables_settings() -> None:
    outcome = {"name": "Housing", "estimate": "percent", "interval": "95% CI"}
    table = {"report": "https://example.invalid/r", "pages": [1], "table": "Table 9", "title": "T", "rows": 1}
    titled = {"headings": "Gender", "tables": [{**table, "blocks": [[outcome]]}]}
    assert PdfTableSpec(cells="titled", titled=titled).titled is not None
    with pytest.raises(ValueError, match="takes no trailing_total"):
        PdfTableSpec(cells="titled", titled=titled, trailing_total="Total")
    with pytest.raises(ValueError, match="estimate"):
        PdfTableSpec(
            cells="titled", titled={**titled, "tables": [{**table, "blocks": [[{"name": "Housing"}]]}]}
        )
