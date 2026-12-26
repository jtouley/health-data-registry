"""Read a report table whose columns are periods, headed by one line of text that is printed again for each block.

Local health departments print a year-by-year table as blocks ("Enteric Disease 2021 2022 ...", then a line to a
disease). Where a grid is drawn at all it differs from block to block, so the table is read from where its words
sit, by what the catalog declares:

1. A header line ends with exactly the declared column words. The words before them name the block. The columns sit
   where those words sit, until the next header line.
2. A row is a line that ends in printed values, each under one column. The words before them are its label, and
   any left of the word heading the label column (``group_before``) are its group. A row that doesn't fill every
   column is refused unless the catalog allows blanks, and then the empty columns are kept empty.
3. A line matching ``headings`` titles the next block. A line matching ``label_below`` finishes the label of the row
   above. A line matching ``notes_start`` begins notes, which run to the next header line or the end of the page and
   are kept with every row of the page.
4. Any other line under a header is refused, and so is a line that fills every column where no header heads it, or
   inside notes: no row is left out unsaid and no line is guessed at.

Every text is kept as printed. Words above the first header of a page are otherwise not read.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from health_data_registry.adapters.pdf_tables import PageGeometry, PdfLayoutError, Word, lines

_NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")


@dataclass(frozen=True)
class PeriodSpec:
    """The declared facts of the layout (source_config.PdfPeriods); each pattern matches a whole line."""

    columns: tuple[str, ...]
    marks: frozenset[str] = frozenset()
    allow_blank: bool = False
    headings: re.Pattern[str] | None = None
    label_below: re.Pattern[str] | None = None
    notes_start: re.Pattern[str] | None = None
    group_before: str | None = None


@dataclass(frozen=True)
class PeriodRow:
    """One printed row, with what its block and page print about it."""

    page: int
    title: str
    section: str
    group: str
    label: str
    notes: str
    cells: tuple[tuple[str, str | None], ...]  # (column header, value as printed; None where blank)


@dataclass(frozen=True)
class _Columns:
    centers: tuple[float, ...]
    left: float  # values start right of here
    half: float  # a value sits no further than this from its column's centre


def _text(words: Sequence[Word]) -> str:
    return " ".join(w.text for w in words)


def _is_header(line: Sequence[Word], spec: PeriodSpec) -> bool:
    n = len(spec.columns)
    return len(line) >= n and tuple(w.text for w in line[-n:]) == spec.columns


def _columns(line: Sequence[Word], spec: PeriodSpec) -> _Columns:
    centers = tuple(w.xc for w in line[-len(spec.columns) :])
    gap = min(b - a for a, b in zip(centers, centers[1:], strict=False))
    return _Columns(centers, centers[0] - gap / 2, gap / 2 + 1)


def _split(line: Sequence[Word], spec: PeriodSpec, cols: _Columns) -> tuple[list[Word], list[Word]]:
    """(the words before the line's trailing values, the values)."""
    head = list(line)
    values: list[Word] = []
    while (
        head
        and head[-1].xc >= cols.left
        and (head[-1].text in spec.marks or _NUMBER.fullmatch(head[-1].text))
    ):
        values.insert(0, head.pop())
    if any(w.xc >= cols.left for w in head):
        return list(line), []  # words stand among the columns: not a row of values
    return head, values


def _cells(
    values: Sequence[Word], spec: PeriodSpec, cols: _Columns, page: int, label: str
) -> tuple[tuple[str, str | None], ...]:
    found: dict[int, str] = {}
    for w in values:
        i = min(range(len(cols.centers)), key=lambda i: abs(cols.centers[i] - w.xc))
        if i in found or abs(cols.centers[i] - w.xc) > cols.half:
            raise PdfLayoutError(f"page {page}: a value of the row {label!r} is under no one column")
        found[i] = w.text
    if len(found) != len(spec.columns) and not spec.allow_blank:
        raise PdfLayoutError(f"page {page}: the row {label!r} doesn't print a value under every column")
    return tuple((c, found.get(i)) for i, c in enumerate(spec.columns))


class _Page:
    """One page read line by line."""

    def __init__(self, number: int, spec: PeriodSpec, label_left: float | None) -> None:
        self.number, self.spec, self.label_left = number, spec, label_left
        self.cols: _Columns | None = None
        self.section = self.title = self.heading = ""
        self.in_notes = False
        self.notes: list[str] = []
        self.rows: list[PeriodRow] = []

    def _fills_every_column(self, line: Sequence[Word], cols: _Columns) -> bool:
        return len(_split(line, self.spec, cols)[1]) >= len(self.spec.columns)

    def _matches(self, pattern: re.Pattern[str] | None, text: str) -> bool:
        return pattern is not None and pattern.fullmatch(text) is not None

    def read(self, line: list[Word], last: _Columns | None) -> None:
        text = _text(line)
        if _is_header(line, self.spec):
            self.cols = _columns(line, self.spec)
            head = line[: -len(self.spec.columns)]
            if (
                self.label_left is not None
            ):  # words left of the label column are a group's, not the block's name
                self.notes += [w.text for w in head if w.x0 < self.label_left - 2]
                head = [w for w in head if w.x0 >= self.label_left - 2]
            self.section = _text(head)
            self.title, self.heading, self.in_notes = self.heading, "", False
        elif self.in_notes:
            assert self.cols is not None  # noqa: S101 - notes start only under a header
            if self._fills_every_column(line, self.cols):
                raise PdfLayoutError(f"page {self.number}: a row of values sits among the notes: {text!r}")
            self.notes.append(text)
        elif self._matches(self.spec.headings, text):
            self.heading = text
        elif self.cols is None:
            if last is not None and self._fills_every_column(line, last):
                raise PdfLayoutError(f"page {self.number}: a row of values has no header over it: {text!r}")
        else:
            self._under_header(line, text, self.cols)

    def _under_header(self, line: list[Word], text: str, cols: _Columns) -> None:
        if self._matches(self.spec.notes_start, text):
            self.in_notes = True
            self.notes.append(text)
            return
        head, values = _split(line, self.spec, cols)
        group: list[Word] = []
        if self.label_left is not None:
            group = [w for w in head if w.x0 < self.label_left - 2]
            head = head[len(group) :]
        label = _text(head)
        if values:
            if not label:
                raise PdfLayoutError(f"page {self.number}: a row of values has no label: {text!r}")
            cells = _cells(values, self.spec, cols, self.number, label)
            self.rows.append(PeriodRow(self.number, self.title, self.section, _text(group), label, "", cells))
        elif self._matches(self.spec.label_below, text) and self.rows:
            self.rows[-1] = replace(self.rows[-1], label=f"{self.rows[-1].label} {text}")
        elif group and not head:
            self.notes.append(text)  # a group's name alone on its line
        else:
            raise PdfLayoutError(
                f"page {self.number}: a line under the table's header is not a row, a heading or a declared "
                f"note: {text!r}"
            )


def _label_left(page: PageGeometry, word: str | None) -> float | None:
    if word is None:
        return None
    found = [w.x0 for w in page.words if w.text == word]
    if not found:
        raise PdfLayoutError(f"page {page.number}: no word {word!r} heads the label column")
    return min(found)


def parse_periods(pages: Sequence[PageGeometry], spec: PeriodSpec) -> list[PeriodRow]:
    """Every row under a header line, across the document's pages, in order."""
    out: list[PeriodRow] = []
    last: _Columns | None = None
    for page in pages:
        if not page.words:
            continue
        headed = any(_is_header(line, spec) for line in lines(page.words))
        reading = _Page(page.number, spec, _label_left(page, spec.group_before) if headed else None)
        for line in lines(page.words):
            reading.read(line, last)
        last = reading.cols or last
        notes = "\n".join(reading.notes)
        out += [replace(r, notes=notes) for r in reading.rows]
    return out
