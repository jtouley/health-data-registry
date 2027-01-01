"""Read report tables found by their caption, where nothing is drawn between the cells.

CDC's Medical Monitoring Project reports print tables with no cell borders: a caption ("Table 22b. ..."), headers
over several lines, then one row per group with, for each outcome, an unweighted count, a weighted estimate and its
interval. The catalog declares each table by report, page and number, with the outcomes its columns hold, and the
page is read from where its words sit:

1. Words are grouped into lines by their baseline, since a raised footnote letter lifts a word's top. Words left of
   the caption's margin (a report's running side heading) are not read.
2. The caption starts with the declared table number and holds the declared title. The header band below it holds
   one "No." column per declared outcome and every word of the outcome's declared name.
3. A table is one or more header blocks; each block's data starts at its first declared section heading (or its
   declared first row, where nothing heads the rows) and ends at its last row ("Total", unless declared). A table may run over several declared pages, read as one.
4. A value belongs to the column its center is nearest, among the columns the values themselves fall in. A row that
   leaves a cell blank keeps it blank.
5. A line of words with no values is a section heading when it matches one, and otherwise the start of a label that
   wrapped. A line of values with no label finishes an interval broken after its dash, or is the values of a label
   printed just above it. A line the catalog declares (label_below) finishes the label of the row above.
6. A word that is not a value, two values in one column, a row with no label or heading and a label with no values
   are kept on their row as unplaced, never dropped or guessed. A column not headed as declared marks every row of
   its table, so none of its figures is served under an outcome.

Every text is kept as printed, footnote letters included. A wrapped interval is joined; nothing else is changed.
A table that isn't found, is found twice, or whose "No." columns, value columns, "Total" row or row count aren't
as declared is refused by name; the saved report stays.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from health_data_registry.adapters.pdf_tables import PageGeometry, PdfLayoutError, Word

_VALUE = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\*?|[—–]|\d+(?:\.\d+)?–(?:\d+(?:\.\d+)?)?\*?")
_WORDS = re.compile(r"[A-Za-z]{4}")
_CAPTION_END = re.compile(r"(?<![0-9])(?:19|20)[0-9][0-9](?: \(cont\))?$")
_COUNT_HEADER = "No."
_BASELINE = 2.5  # points: words whose bottoms differ by less share a line
_SHORT = 0.75  # of a line's height: what a raised footnote letter is at most
_MARGIN = 8.0  # points a word may start left of the caption's margin and still be the table's
_LABEL_GAP = 15.0  # points: values start no further left of the first "No." header than this
_COLUMN_GAP = 20.0  # points between the centers of two value columns, more than
_LABEL_INDENT = 30.0  # points a header line starts right of the caption's margin, at least
_CELLS = 3  # per outcome: count, estimate, interval


@dataclass(frozen=True)
class Outcome:
    """One outcome's three columns: its name as the header prints it, and what its second and third columns hold."""

    name: str
    estimate: str = "percent"
    interval: str = "95% CI"
    estimate_header: str | None = (
        None  # what the estimate column's header prints, where not what its kind would
    )


# What the header above an outcome's columns must print for each declared kind of column.
_HEADS = {"percent": "%", "median": "edian", "95% CI": "CI", "Interquartile range": "Interquartile"}


@dataclass(frozen=True)
class TitledSpec:
    """One declared table: the pages it runs over, its number as printed ("Table 22b"), words of its title, the
    outcomes each of its header blocks holds from left to right, the section headings its rows sit under, and the
    lines of page furniture (a print's date line and address) that are not part of it."""

    pages: tuple[int, ...]
    table: str
    title: str
    blocks: tuple[tuple[Outcome, ...], ...]
    rows: int  # how many rows the table prints, its blocks together
    headings: re.Pattern[str]
    furniture: re.Pattern[str] | None = None
    label_below: re.Pattern[str] | None = None  # a line that finishes the label of the row above it
    first_row: str | None = (
        None  # where no section heading heads the rows: what the first row's label starts with
    )
    groups: re.Pattern[str] | None = (
        None  # headings over headings: each lasts to the next one or the last row
    )
    last_row: str = "Total"  # the label of the row that ends each block, as printed


@dataclass
class TitledRow:
    page: int
    block: int
    section: str
    label: str
    cells: list[str | None]
    unplaced: list[str] = field(default_factory=list)  # what of the row couldn't be placed, as printed or why
    headed: tuple[str, ...] = ()  # each outcome's header words as printed over its columns
    misheaded: str | None = None  # why the table's columns can't be told apart by their headings
    group: str = ""  # the declared group heading the row's heading sits under


Line = tuple[int, list[Word]]  # (page number, its words)


@dataclass
class _Block:
    """The rows under one header block, up to and including its "Total" row."""

    spec: TitledSpec
    block: int
    columns: tuple[float, ...]
    edge: Callable[[Word], float]  # the side of a value its column is told by
    label_right: float
    header: frozenset[str]  # its header lines, which a table that runs on to another page may print again
    first_page: int  # the page its header is on
    section: str = ""
    pending: str = ""
    totalled: bool = False
    group: str = ""
    rows: list[TitledRow] = field(default_factory=list)

    def refuse(self, why: str) -> PdfLayoutError:
        return PdfLayoutError(f"{self.spec.table} (page {self.spec.pages[0]}): {why}")

    def read(self, page: int, line: Sequence[Word]) -> bool:
        """Read one line; False when it isn't this block's (the block has its total, and this isn't more of it)."""
        if not self.totalled and page > self.first_page and self._repeated_header(line):
            return True
        label, values = self._split(line)
        if not values:
            if self.totalled:
                return False
            self._label_only(page, label)
            return True
        cells, unplaced = self._cells(values)
        if not unplaced and self._continues(label, cells):
            return True
        if self.totalled:
            return False
        self._row(page, label, cells, unplaced)
        return True

    def _split(self, line: Sequence[Word]) -> tuple[str, list[Word]]:
        label = " ".join(w.text for w in line if w.x0 < self.label_right)
        values = [w for w in line if w.x0 >= self.label_right]
        # a heading that runs on under the value columns, whatever numbers its words hold ("past 12 months")
        if self.spec.headings.fullmatch(_text(line)) or (
            label and not any(_VALUE.fullmatch(w.text) for w in values)
        ):
            return _text(line), []
        return label, values

    def _row(self, page: int, label: str, cells: list[str | None], unplaced: list[str]) -> None:
        """Keep one printed row, saying what of it couldn't be placed; nothing is dropped or guessed."""
        label = f"{self.pending} {label}".strip()
        if not label and self.rows and all(c is None for c in cells):
            self.rows[-1].unplaced += unplaced  # words alone among the columns, under the row above
            return
        if not label:
            unplaced = [*unplaced, "no label beside these values"]
        if not self.section and self.spec.first_row is None:
            unplaced = [*unplaced, "no section heading above this row"]
        self.pending = ""
        self.totalled = label == self.spec.last_row
        group = "" if self.totalled else self.group
        self.rows.append(TitledRow(page, self.block, self.section, label, cells, unplaced, group=group))

    def _repeated_header(self, line: Sequence[Word]) -> bool:
        """Is this one of the header's lines again, whole, where a table runs on to another page."""
        return _squeezed(_text(line)) in self.header

    def _label_only(self, page: int, label: str) -> None:
        if (
            not self.pending
            and self.rows
            and self.spec.label_below
            and self.spec.label_below.fullmatch(label)
        ):
            self.rows[-1].label = f"{self.rows[-1].label} {label}"
            return
        text = f"{self.pending} {label}".strip()
        if self.spec.groups is not None and self.spec.groups.fullmatch(text):
            self.group, self.section, self.pending = text, "", ""
            return
        if self.spec.headings.fullmatch(text):
            self.section, self.pending = text, ""
        elif self.spec.headings.fullmatch(label):
            empty: list[str | None] = [None] * len(self.columns)
            self._row(page, "", empty, ["no values beside this label"])
            self.section = label
        else:
            self.pending = text

    def _cells(self, values: Sequence[Word]) -> tuple[list[str | None], list[str]]:
        """Each column's value, and the words no column can take: not a value, or two in one column."""
        found: list[list[str]] = [[] for _ in self.columns]
        unplaced: list[str] = []
        for w in values:
            if not _VALUE.fullmatch(w.text):
                unplaced.append(w.text)
                continue
            k = min(range(len(self.columns)), key=lambda i: abs(self.columns[i] - self.edge(w)))
            found[k].append(w.text)
        unplaced += [text for column in found if len(column) > 1 for text in column]
        return [column[0] if len(column) == 1 else None for column in found], unplaced

    def _continues(self, label: str, cells: Sequence[str | None]) -> bool:
        """Join the second line of intervals broken after their dash, and of the label beside them, to the row
        above."""
        if self.pending or not self.rows:
            return False
        above = self.rows[-1].cells
        broken = [(k, c) for k, c in enumerate(cells) if c is not None]
        # a lone dash is a withheld value, not a broken interval
        if not all(len(above[k] or "") > 1 and (above[k] or "").endswith("–") for k, _ in broken):
            return False
        for k, c in broken:
            above[k] = f"{above[k]}{c}"
        self.rows[-1].label = f"{self.rows[-1].label} {label}".strip()
        return True


def baseline_lines(words: Sequence[Word]) -> list[list[Word]]:
    out: list[list[Word]] = []
    for w in sorted(words, key=lambda w: (w.bottom, w.x0)):
        if out and w.bottom - out[-1][-1].bottom <= _BASELINE:
            out[-1].append(w)
        else:
            out.append([w])
    return [sorted(line, key=lambda w: w.x0) for line in _raised(out)]


def _raised(found: Sequence[list[Word]]) -> list[list[Word]]:
    """Give a footnote letter a print set on a line of its own to the line it is raised over: a line whose words are
    all much shorter than the next one's and lie within its height."""
    out: list[list[Word]] = []
    above: list[Word] = []
    for line in found:
        if above:
            typical = sorted(line, key=_height)[len(line) // 2]  # not a side heading set on end
            if all(_raised_over(w, typical) for w in above):
                line = [*above, *line]
            else:
                out.append(above)
        above = line
    return [*out, above] if above else out


def _height(w: Word) -> float:
    return w.bottom - w.top


def _raised_over(mark: Word, word: Word) -> bool:
    """Is ``mark`` a small raised letter beside ``word``: much shorter, starting level with it and ending inside it."""
    return (
        _height(mark) < _SHORT * _height(word)
        and mark.top >= word.top - _BASELINE
        and mark.bottom > word.top + _BASELINE
    )


def _squeezed(text: str) -> str:
    return "".join(text.split())


def _clusters(positions: Sequence[float]) -> tuple[float, ...]:
    groups: list[list[float]] = []
    for c in sorted(positions):
        if groups and c - groups[-1][-1] <= _COLUMN_GAP:
            groups[-1].append(c)
        else:
            groups.append([c])
    return tuple(sum(g) / len(g) for g in groups)


def _columns(
    spec: TitledSpec, values: Sequence[Word], expected: int
) -> tuple[tuple[float, ...], Callable[[Word], float]]:
    """Where the value columns are: by the values' right edges or their centers, whichever the table sets them by.
    Neither giving the declared number of columns is a changed layout."""
    found = []
    for edge in (_right, _center):
        columns = _clusters([edge(w) for w in values])
        if len(columns) == expected:
            return columns, edge
        found.append(len(columns))
    raise PdfLayoutError(
        f"{spec.table} (page {spec.pages[0]}): the values fall in {found[0]} columns by their right edges and "
        f"{found[1]} by their centers, not {expected}"
    )


def _right(w: Word) -> float:
    return w.x1


def _center(w: Word) -> float:
    return w.xc


def _text(line: Sequence[Word]) -> str:
    return " ".join(w.text for w in line)


def _stream(pages: Sequence[PageGeometry], spec: TitledSpec) -> list[Line]:
    """The declared pages' lines from the table's caption on, without furniture and without words left of the
    caption's margin."""
    by_number = {p.number: p for p in pages}
    lines = [(n, line) for n in spec.pages for line in baseline_lines(by_number[n].words)]
    starts = [
        i for i, (n, line) in enumerate(lines) if n == spec.pages[0] and f"{spec.table}. " in _text(line)
    ]
    if len(starts) != 1:
        raise PdfLayoutError(
            f"page {spec.pages[0]} has {len(starts)} captions starting {spec.table}., not one"
        )
    caption = lines[starts[0]][1]
    margin = next(w.x0 for w in caption if w.text == spec.table.split()[0]) - _MARGIN
    out = []
    for i, (n, line) in enumerate(lines[starts[0] :]):
        # The first caption starts the table. A later page repeats it, and that repeated line is dropped as furniture.
        if i and spec.furniture and spec.furniture.fullmatch(_text(line)):
            continue
        if kept := [w for w in line if w.x0 >= margin]:
            out.append((n, kept))
    return out


def _counts(spec: TitledSpec, outcomes: Sequence[Outcome], band: Sequence[Line]) -> list[Word]:
    """The header band's "No." headers, one for each declared outcome, left to right."""
    counts = sorted(
        (w for _, line in band for w in line if w.text.startswith(_COUNT_HEADER)), key=lambda w: w.x0
    )
    if len(counts) != len(outcomes):
        raise PdfLayoutError(
            f"{spec.table} (page {spec.pages[0]}): {len(counts)} {_COUNT_HEADER!r} columns, {len(outcomes)} "
            "declared outcomes"
        )
    return counts


def _spans(counts: Sequence[Word], columns: Sequence[float], header: Sequence[Word]) -> list[list[str]]:
    """The header words over each outcome's three columns: from between the columns before it and its own "No."
    header to the same place before the next."""
    edges = [0.0, *((columns[_CELLS * k - 1] + counts[k].x0) / 2 for k in range(1, len(counts)))]
    edges.append(float("inf"))
    return [[w.text for w in header if left <= w.xc < right] for left, right in pairwise(edges)]


def _says(words: Sequence[str], parts: Sequence[str]) -> bool:
    return all(any(part in w for w in words) for part in parts)


def _misheading(spec: TitledSpec, outcomes: Sequence[Outcome], spans: Sequence[list[str]]) -> str | None:
    """Why a block's columns aren't headed as declared, or None: each declared outcome named over its own columns,
    with the kinds of column it declares, and no longer declared name printed there."""
    for outcome, words in zip(outcomes, spans, strict=True):
        kind = outcome.estimate_header or _HEADS[outcome.estimate]
        needed = [*outcome.name.split(), kind, _HEADS[outcome.interval]]
        if missing := [part for part in needed if not _says(words, [part])]:
            return (
                f"table not placed: {missing[0]!r} of the declared outcome {outcome.name!r} is not in the header "
                "over its columns"
            )
        own = set(outcome.name.split())
        for other in outcomes:
            extra = set(other.name.split()) - own
            if extra and own < set(other.name.split()) and _says(words, sorted(extra)):
                return f"table not placed: the columns declared {outcome.name!r} are headed {other.name!r}"
    return None


def _headings(band: Sequence[Line], caption_x: float) -> list[list[Word]]:
    """A header band's lines of column headings: those below the caption, which ends with its year, and set in
    from the caption's own margin."""
    # a caption's last line has words; a header line of years alone doesn't
    ended = [
        i
        for i, (_, line) in enumerate(band)
        if _CAPTION_END.search(_text(line)) and _WORDS.search(_text(line))
    ]
    below = band[ended[-1] + 1 :] if ended else band
    return [line for _, line in below if line[0].x0 > caption_x + _LABEL_INDENT]


def _first_line(spec: TitledSpec, lines: Sequence[Line], start: int) -> int:
    """The line a block's rows start on: its first section heading, or its declared first row."""

    def starts(text: str) -> bool:
        if spec.first_row is None:
            heads = (spec.headings, spec.groups)
            return any(p is not None and p.fullmatch(text) for p in heads)
        return text == spec.first_row or text.startswith(f"{spec.first_row} ")

    found = next((i for i in range(start, len(lines)) if starts(_text(lines[i][1]))), None)
    if found is None:
        what = "declared section heading" if spec.first_row is None else f"{spec.first_row!r} row"
        raise PdfLayoutError(f"{spec.table} (page {spec.pages[0]}): no {what} starts the rows")
    return found


def _last_row(spec: TitledSpec, lines: Sequence[Line], start: int, label_right: float) -> int:
    """Where a block's last row is: the block's columns come from its own values, that row's among them."""
    for i in range(start, len(lines)):
        if " ".join(w.text for w in lines[i][1] if w.x0 < label_right) == spec.last_row:
            return i
    raise PdfLayoutError(f"{spec.table} (page {spec.pages[0]}): no {spec.last_row!r} row ends the rows")


def _read_block(
    spec: TitledSpec, lines: Sequence[Line], number: int, at: int
) -> tuple[list[TitledRow], str | None, int]:
    """One header block and the rows under it: its rows, why its headings don't match, and where it ends."""
    outcomes = spec.blocks[number]
    first = _first_line(spec, lines, at)
    band = lines[at:first]
    if number == 0 and _squeezed(spec.title) not in _squeezed(" ".join(_text(line) for _, line in band)):
        raise PdfLayoutError(f"page {spec.pages[0]}: {spec.table} is not titled {spec.title!r}")
    counts = _counts(spec, outcomes, band)
    label_right = counts[0].x0 - _LABEL_GAP
    end = _last_row(spec, lines, first, label_right)
    values = [
        w
        for _, line in lines[first : end + 1]
        # a section heading that runs on into the columns ("past 12 months") holds no values
        if not spec.headings.fullmatch(_text(line))
        for w in line
        if w.x0 >= label_right and _VALUE.fullmatch(w.text)
    ]
    columns, edge = _columns(spec, values, _CELLS * len(outcomes))
    # the header's own lines: the caption starts at the labels' margin and reads across the columns
    headings = _headings(band, lines[0][1][0].x0)
    spans = _spans(counts, columns, [w for line in headings for w in line])
    printed = frozenset(_squeezed(_text(line)) for line in headings)
    block = _Block(spec, number, columns, edge, label_right, printed, lines[first - 1][0])
    at = first
    while at < len(lines) and block.read(*lines[at]):
        at += 1
    if not block.totalled:
        raise block.refuse(f"the rows stop before the {spec.last_row!r} row")
    for row in block.rows:
        row.headed = tuple(" ".join(words) for words in spans)
    return block.rows, _misheading(spec, outcomes, spans), at


def parse_titled(pages: Sequence[PageGeometry], spec: TitledSpec) -> list[TitledRow]:
    lines = _stream(pages, spec)
    rows: list[TitledRow] = []
    misheaded: str | None = None
    at = 0
    for number in range(len(spec.blocks)):
        found, why, at = _read_block(spec, lines, number, at)
        rows += found
        misheaded = misheaded or why
    if len(rows) != spec.rows:
        raise PdfLayoutError(
            f"{spec.table} (page {spec.pages[0]}): {len(rows)} rows read, the catalog declares {spec.rows}"
        )
    for row in rows:
        row.misheaded = misheaded  # one column out of place marks the whole table
    return rows
