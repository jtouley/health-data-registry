"""Rebuild a report table that prints one measure to a line, with neither cell borders nor one row per place.

Some reports print each place or group as a block of lines, one statistic to a line (``count``, ``pop``, ``rate``),
its values under the header's period columns, the block's name wrapped over the lines at the left, and a note at the
right. Nothing is drawn between the cells, so the table is read from where its words sit:

1. The header line holds the declared measure header and the period columns; each value belongs to the column whose
   right edge it ends at (the values are right-aligned). A later table on the same page without a header of its own
   is under the last header printed. A report that prints no word over its measure column declares no measure header:
   the header line is then the column headers themselves.
2. A block starts at the declared first measure. The words left of the measure column, from the block's first line to
   its last, are its label, however many lines they wrap over; a label set further in than the ones above it belongs
   to the last label printed at the margin (its parent). A block with no words beside it takes the line printed just
   above it as its label, and a line the catalog declares (label_below) finishes the label of the block above.
3. A line of words between blocks is the heading of the blocks under it, on its page.
4. The words right of the last column are the block's note. A note wrapped over lines that don't line up with the
   values can cover several blocks, and is then given to each.
5. The words under the last block of a page are its footnotes, kept with every row of the page, so a footnote mark
   printed in a label can be read.

Every text is kept as printed. A digit the PDF writes apart from its number ("1" "4" for 14) is joined to it only
when both sit in one column with no space between them. A line that doesn't fill every column, or holds a value that
is not a number, a percent or a declared mark, is refused: a value is never moved to another column. So is a page that prints values without a title or header the
catalog declares: none of its figures is left out unsaid.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from health_data_registry.adapters.pdf_tables import PageGeometry, PdfLayoutError, Word

_VALUE = re.compile(r"-?\d[\d,]*(?:\.\d+)?%?|-?\.\d+%?")
_MARK = re.compile(r"\d")  # a footnote mark the PDF writes on a line of its own
_TOLERANCE = 3.0  # points a word may sit past a column's or block's edge and still belong to it
_INDENT = 6.0  # points a sub-group's label is set in, at least
_TOUCHING = 1.5  # points between two parts of one number, at most: less than a space
_WRAPPED = 1.4  # line heights between the lines of one wrapped note, at most
_ALIGNED = 2.0  # points between a note's line and a value line printed level with it, at most


@dataclass(frozen=True)
class LineSpec:
    """The declared facts of the layout (source_config.PdfLines), as compiled patterns; each matches a whole text."""

    title: re.Pattern[str]
    measure_header: str | None
    column: re.Pattern[str]
    measures: re.Pattern[str]
    first_measure: str
    strata_heading: re.Pattern[str] | None = None
    strata: re.Pattern[str] | None = None
    marks: frozenset[str] = frozenset()
    label_below: re.Pattern[str] | None = None


@dataclass(frozen=True)
class LineRow:
    """One printed line of values, with what its block, heading, table and page print about it."""

    page: int
    title: str
    heading: str
    parent: str
    label: str
    measure: str
    note: str
    footnotes: str
    cells: tuple[tuple[str, str], ...]  # (column header, value as printed), in the printed order


@dataclass
class _Values:
    top: float
    bottom: float
    measure: str
    cells: tuple[tuple[str, str], ...]


@dataclass
class _Block:
    heading: str
    title: str
    values: list[_Values]
    label: list[Word] = field(default_factory=list)
    parent: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def top(self) -> float:
        return self.values[0].top

    @property
    def bottom(self) -> float:
        return self.values[-1].bottom

    @property
    def name(self) -> str:
        return " ".join(w.text for w in self.label)

    @property
    def indent(self) -> float:
        return min(w.x0 for w in self.label)

    def away(self, y: float) -> float:
        """How far a height on the page is from the block: 0 inside it."""
        return max(self.top - y, y - self.bottom, 0.0)


@dataclass(frozen=True)
class _Header:
    left: float  # where the measure column starts
    columns: tuple[Word, ...]

    @property
    def values_from(self) -> float:
        """Where the first column's values may start: as far left of it as the columns are apart."""
        return self.columns[0].x1 - (self.columns[1].x1 - self.columns[0].x1) + _TOLERANCE

    @property
    def right(self) -> float:
        return self.columns[-1].x1 + _TOLERANCE


def _text(words: Sequence[Word]) -> str:
    return " ".join(w.text for w in words)


def _lines(words: Sequence[Word]) -> list[list[Word]]:
    """The page's words by printed line, each left to right. A word ending in a raised footnote mark is taller than
    its line, so the words of a line are those that share its foot, not its top."""
    by_foot: dict[float, list[Word]] = {}
    foot = float("-inf")
    for w in sorted(words, key=lambda w: w.bottom):
        if w.bottom - foot > _ALIGNED:
            foot = w.bottom
        by_foot.setdefault(foot, []).append(w)
    return [sorted(line, key=lambda w: w.x0) for line in by_foot.values()]


def _middle(w: Word) -> float:
    return (w.top + w.bottom) / 2


def _columns(words: Sequence[Word], spec: LineSpec) -> list[Word]:
    """The column headers the words start with."""
    cols: list[Word] = []
    for w in words:
        if not spec.column.fullmatch(w.text):
            break
        cols.append(w)
    return cols


def _header(line: Sequence[Word], spec: LineSpec, page: Sequence[Word]) -> _Header | None:
    """The table header a line is, or None. A table that names its measure column does so on the header line. One
    that doesn't is headed by its column headers alone, and its measure column starts where the page's measure
    words do, left of the first column."""
    if spec.measure_header is None:
        if any(spec.measures.fullmatch(w.text) for w in line):
            return None  # a line of values, whose four-digit counts can read like column headers
        at = next((i for i, w in enumerate(line) if spec.column.fullmatch(w.text)), None)
        if at is None:
            return None
        cols = _columns(line[at:], spec)
    else:
        at = next((i for i, w in enumerate(line) if w.text == spec.measure_header), None)
        if at is None:
            return None
        cols = _columns(line[at + 1 :], spec)
    if len(cols) < 2:
        return None
    if len({c.text for c in cols}) != len(cols):
        raise PdfLayoutError("the table's header prints a column twice")
    if spec.measure_header is not None:
        return _Header(line[at].x0 - _TOLERANCE, tuple(cols))
    head = _Header(0.0, tuple(cols))
    starts = [w.x0 for w in page if w.x1 <= head.values_from and spec.measures.fullmatch(w.text)]
    # a header over a table with no measure word left of it isn't one of these tables (a chart's years, say)
    return _Header(min(starts) - _TOLERANCE, tuple(cols)) if starts else None


def _cell(parts: Sequence[Word], name: str, spec: LineSpec, where: str) -> str:
    """The one value printed under a column, its parts joined."""
    if not parts:
        raise PdfLayoutError(f"{where} has no value under {name}")
    if any(b.x0 - a.x1 > _TOUCHING for a, b in zip(parts, parts[1:], strict=False)):
        raise PdfLayoutError(f"{where} has two values under {name}")
    text = "".join(p.text for p in parts)
    if not _VALUE.fullmatch(text) and text not in spec.marks:
        raise PdfLayoutError(f"{where} prints {text!r} under {name}, which is not a value")
    return text


def _cells(
    line: Sequence[Word], head: _Header, spec: LineSpec, named: bool, where: str
) -> tuple[tuple[str, str], ...]:
    """The line's values by column, or () for a line that holds none (its words are a heading's or a note's). A line
    that is ``named`` (a declared measure stands in its measure column) must fill every column."""
    inside = [w for w in line if w.x1 > head.values_from and w.x1 <= head.right and w.x0 >= head.left]
    ok = [w for w in inside if _VALUE.fullmatch(w.text) or w.text in spec.marks]
    if len(ok) < len(head.columns) or len(ok) != len(inside):
        # Words of a sentence fall in the columns too; a line of values starts with a measure or is at least half
        # values.
        if named or len(ok) * 2 >= len(head.columns):
            raise PdfLayoutError(
                f"{where} has values that don't fill the table's {len(head.columns)} columns"
            )
        return ()
    by: dict[str, list[Word]] = {c.text: [] for c in head.columns}
    for w in inside:
        col = next(c for c in head.columns if w.x1 <= c.x1 + _TOLERANCE)
        by[col.text].append(w)
    return tuple((name, _cell(parts, name, spec, where)) for name, parts in by.items())


def _measure(
    line: Sequence[Word], head: _Header, spec: LineSpec, strata: str
) -> tuple[str, list[Word]] | None:
    """The declared measure a line prints in the measure column, and the words left of it (part of the block's
    label); None when it prints none."""
    before = [w for w in line if w.x1 <= head.values_from or w.x0 < head.left]
    named = [w for w in before if w.x0 >= head.left]
    if spec.measures.fullmatch(_text(named)):
        return _text(named), [w for w in before if w.x0 < head.left]
    if strata and spec.strata is not None and spec.strata.fullmatch(_text(before)):
        return f"{strata}: {_text(before)}", []
    return None


def _prints_values(line: Sequence[Word], spec: LineSpec) -> bool:
    """Whether a line outside any known table prints the first measure with two or more values after it."""
    texts = [w.text for w in line]
    first = spec.first_measure.split()
    for i in range(len(texts) - len(first) - 1):
        after = texts[i + len(first) :][:2]
        if texts[i : i + len(first)] == first and all(_VALUE.fullmatch(t) or t in spec.marks for t in after):
            return True
    return False


def _give_notes(blocks: Sequence[_Block], written: Sequence[Sequence[Word]]) -> None:
    """Each block's note: the lines level with it, and a wrapped note's whole text where it runs over several."""
    if not blocks:
        return
    feet = [v.bottom for b in blocks for v in b.values]
    runs: list[tuple[list[Sequence[Word]], set[int]]] = []
    before: tuple[float, bool, int] | None = None
    for line in sorted(written, key=lambda ws: ws[0].bottom):
        foot, height = line[0].bottom, line[0].bottom - line[0].top
        level = any(abs(foot - f) <= _ALIGNED for f in feet)
        at = min(range(len(blocks)), key=lambda i: blocks[i].away(_middle(line[0])))
        if before is not None and (
            at == before[2] or (not (level and before[1]) and foot - before[0] <= _WRAPPED * height)
        ):
            runs[-1][0].append(line)
            runs[-1][1].add(at)
        else:
            runs.append(([line], {at}))
        before = (foot, level, at)
    for text, over in runs:
        for i in over:
            blocks[i].notes.append(" ".join(_text(line) for line in text))


class _Page:
    """One page read a line at a time: its blocks, and the lines of words between and around them."""

    def __init__(self, page: PageGeometry, spec: LineSpec) -> None:
        self.number, self.spec = page.number, spec
        self.head: _Header | None = None
        self.title = ""
        self.strata = ""
        self.blocks: list[_Block] = []
        self.loose: list[
            tuple[int, list[Word]]
        ] = []  # (how many blocks were above it, a line with no values)
        self.notes: dict[str, list[Sequence[Word]]] = {}
        self.words = page.words
        for line in _lines(page.words):
            self._line(line)

    def _line(self, line: list[Word]) -> None:
        text = _text(line)
        if self.spec.title.fullmatch(text):
            self.title = text
        elif (found := _header(line, self.spec, self.words)) is not None:
            self.head = found
        elif self.head is not None and self.title:
            self._under(self.head, line, f"page {self.number}: the line {text[:60]!r}")
        elif _prints_values(line, self.spec):
            missing = "a title the catalog declares" if self.head is not None else "the table's header"
            raise PdfLayoutError(f"page {self.number}: the line {text[:60]!r} prints values before {missing}")

    def _under(self, head: _Header, line: list[Word], where: str) -> None:
        """A line under a header: values, words, or a note at the right."""
        rest = [w for w in line if w.x0 <= head.right]
        named = _measure(rest, head, self.spec, self.strata)
        cells = _cells(rest, head, self.spec, named is not None, where)
        if cells:
            if named is None:
                before = _text([w for w in rest if w.x1 <= head.values_from or w.x0 < head.left])
                raise PdfLayoutError(f"{where} prints {before!r}, which is not a declared measure")
            self._values(rest, named, cells, where)
        elif rest and not self._words(head, rest):
            self.loose.append((len(self.blocks), line))  # a sentence across the page, its end not a note
            return
        if noted := [w for w in line if w.x0 > head.right]:
            self.notes.setdefault(self.title, []).append(noted)

    def _words(self, head: _Header, rest: list[Word]) -> bool:
        """Keep a line with no values that stays left of the measure column (False when it doesn't)."""
        strata = self.spec.strata_heading
        if strata is not None and strata.fullmatch(_text(rest)):
            self.strata = _text(rest)
            return True
        if all(w.x1 <= head.left + _TOLERANCE for w in rest):
            self.loose.append((len(self.blocks), rest))
            return True
        return False

    def _values(
        self, rest: list[Word], named: tuple[str, list[Word]], cells: tuple[tuple[str, str], ...], where: str
    ) -> None:
        first = self.spec.first_measure
        measure, left = named
        row = _Values(rest[-1].top, rest[-1].bottom, measure, cells)
        if measure == first:
            self.blocks.append(_Block("", self.title, [row]))
            self.strata = ""
        elif not self.blocks or self.blocks[-1].title != self.title:
            raise PdfLayoutError(f"{where} comes before the table's first {first!r} line")
        elif measure in [v.measure for v in self.blocks[-1].values]:
            raise PdfLayoutError(f"{where} prints {measure!r} twice in one block")
        else:
            self.blocks[-1].values.append(row)
        self.blocks[-1].label += left

    def _sort_words(self) -> tuple[dict[int, str], str]:
        """The lines of words, each where it belongs: a block's own wrapped label, the heading above a block (by the
        block's place on the page), or the page's footnotes."""
        left = self.head.left + _TOLERANCE if self.head is not None else 0.0
        footnotes: list[str] = []
        headings: dict[int, list[str]] = {}
        mark = ""
        for above, line in self._labels_above(left):
            y, text = _middle(line[0]), _text(line)
            below = self.spec.label_below
            if above and below is not None and below.fullmatch(text) and all(w.x1 <= left for w in line):
                self.blocks[above - 1].label += line  # the rest of the label of the block over it
                continue
            near = min(self.blocks, key=lambda b: b.away(y))
            # A block's own wrapped words sit left of the measure column; a heading runs on, or sits clear of it.
            if near.away(y) <= _TOLERANCE and all(w.x1 <= left for w in line):
                near.label += line
            elif above == len(self.blocks):
                footnotes.append(text)
            elif _MARK.fullmatch(text):
                mark = text
            else:
                headings.setdefault(above, []).append(f"{text} {mark}".strip())
                mark = ""
        return {at: " ".join(words) for at, words in headings.items()}, " ".join(footnotes)

    def _labels_above(self, left: float) -> list[tuple[int, list[Word]]]:
        """The lines of words still to place. A label can be printed on a line of its own just above its block's
        first line of values; where a block has no other words to be its label, that line is given to it here."""
        rest = list(self.loose)
        beside = [(line, min(self.blocks, key=lambda b: b.away(_middle(line[0])))) for _, line in self.loose]
        named = [
            b
            for line, b in beside
            if b.away(_middle(line[0])) <= _TOLERANCE and all(w.x1 <= left for w in line)
        ]
        below = self.spec.label_below
        for at, line in self.loose:
            if at >= len(self.blocks) or not all(w.x1 <= left for w in line):
                continue
            if at and below is not None and below.fullmatch(_text(line)):
                continue  # the rest of the label of the block over it, never this one's
            b = self.blocks[at]
            if not b.label and b not in named and 0 <= b.top - max(w.bottom for w in line) <= _TOLERANCE:
                b.label += line
                rest.remove((at, line))
        return rest

    def _name_blocks(self, headings: dict[int, str]) -> None:
        """Each block's heading, its label in reading order, and the label it is set in under."""
        heading, margin = "", None
        for i, b in enumerate(self.blocks):
            if i in headings or (i and self.blocks[i - 1].title != b.title):
                heading, margin = headings.get(i, ""), None
            b.heading = heading
            b.label = [w for line in _lines(b.label) for w in line]
            if not b.label:
                raise PdfLayoutError(
                    f"page {self.number}: a {self.spec.first_measure!r} line under {heading!r} has no label"
                )
            if margin is None or b.indent < margin.indent + _INDENT:
                margin = b
            else:
                b.parent = margin.name

    def rows(self) -> list[LineRow]:
        if not self.blocks:
            return []
        headings, footnotes = self._sort_words()
        self._name_blocks(headings)
        for title, noted in self.notes.items():
            _give_notes([b for b in self.blocks if b.title == title], noted)
        return [
            LineRow(self.number, b.title, b.heading, b.parent, b.name, v.measure, " ".join(b.notes), footnotes, v.cells)
            for b in self.blocks
            for v in b.values
        ]  # fmt: skip


def parse_lines(pages: Sequence[PageGeometry], spec: LineSpec) -> list[LineRow]:
    """Every line of values in the report, in its printed order; [] when no page has such a table."""
    return [r for p in pages for r in _Page(p, spec).rows()]
