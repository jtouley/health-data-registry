"""Rebuild report tables from a text PDF's word positions and cell borders.

Local health departments publish case counts as PDF tables exported from Word. The text layer is good,
but wrapped disease names and merged "disease group" cells defeat line-by-line text parsing. This module
works from geometry instead:

1. Value columns are found from where the numeric tokens sit (numbers, or the publisher's suppression mark).
2. Each column's header is the header words stacked above it.
3. Row cells are the bands between the table's horizontal borders, so a wrapped name stays with its row.
4. Group cells are the bands between borders that also cross the group column, so a merged group cell
   applies to every row inside it.

Nothing here changes a value. A token is returned as printed, with its parsed number or a suppression flag,
and anything the geometry cannot settle raises `LayoutError` instead of guessing.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from health_data_registry.adapters import LayoutError

# A printed value: an integer with optional thousands commas, a decimal, or a suppression mark.
_YEAR = re.compile(r"^(?:19|20)\d\d$")
_NUMBER = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
# Words seen only in a table's header band, never in a data row: the spec's header_words (a generic default; a
# source adds its own in its catalog config), the words of its two label headers, and any parenthesised word.
_PARENTHESISED = re.compile(r"^(?:\(.*|.*\))$")
_LINE_TOLERANCE = 2.0  # points: words whose tops differ by less than this share a line
_MAX_BORDER = 2.0  # points: a filled box thinner than this is a border, not a shaded cell
_RULE_MERGE = 2.5  # points: borders closer than this are one border (Word draws thick borders as two edges)
# Limits on an untrusted PDF (it comes from a publisher's website and is parsed in the server's process): a
# disease report is a few pages and well under a megabyte, so anything far past these is refused unread.
MAX_PDF_BYTES = 10_000_000
MAX_PDF_PAGES = 30
MAX_PARSE_S = 30.0  # checked before each page, so one page can run past it but no document runs on
# A ruled page's table finder intersects every drawn edge with every other one, so a page drawing more lines, boxes
# and curves than this is refused before the finder runs (a CDC Table 2 page draws about a thousand).
MAX_RULED_OBJECTS = 10_000


class PdfLayoutError(LayoutError):
    """The page's geometry doesn't match a table this parser understands; nothing is guessed."""


@dataclass(frozen=True)
class Word:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def yc(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass(frozen=True)
class Rule:
    """A horizontal border segment."""

    y: float
    x0: float
    x1: float


@dataclass(frozen=True)
class GridCell:
    """One slot of a ruled table's grid: the text of the drawn cell covering it, and that cell's own slot (a merged
    cell covers several slots, all naming the slot it starts in)."""

    text: str | None
    origin: tuple[int, int]


Grid = tuple[tuple[GridCell, ...], ...]  # one drawn table, row by row


@dataclass(frozen=True)
class UnplacedGrid:
    """A drawn table whose cells can't be placed slot by slot (a merged cell where its columns are placed, a slot
    no one cell covers). Kept with its first row's texts and width, so parse_ruled refuses it only when it is the
    table being read (headed by the label header, or a continuation with the table's own columns), never when it
    is a legend box or a footnote frame beside it."""

    first_row: tuple[str | None, ...]
    width: int
    reason: str


@dataclass(frozen=True)
class PageGeometry:
    number: int
    width: float
    words: tuple[Word, ...]
    rules: tuple[Rule, ...]
    grids: tuple[
        Grid | UnplacedGrid, ...
    ] = ()  # the page's ruled tables, read only when asked (read_pdf(ruled=True))


@dataclass(frozen=True)
class Column:
    left: float
    right: float
    center: float
    header: str


@dataclass(frozen=True)
class TableSpec:
    """Where a table's label columns are and what marks a suppressed cell."""

    group_header: str | None = "Group"  # None: a ruled table with no group column
    label_header: str = "Disease"
    suppression_marks: frozenset[str] = frozenset({"*"})
    # A grand-total row printed just below the table's last border (no border of its own) is accepted only
    # when its label matches this; any other row outside the borders is an error.
    trailing_total: Any = None  # a compiled pattern with .search (RE2 for a catalogued one)
    # Reports that print every cell (0 for none, "*" for suppressed) make a blank cell a misread.
    allow_blank: bool = False
    # Words seen only in the header band, lower case (a source adds its own, e.g. "q1", in its catalog config).
    header_words: frozenset[str] = frozenset({"total", "totals", "average", "group", "ytd"})
    # A ruled table with no group column: a row whose label this matches (fullmatch) heads the rows under it.
    section_rows: Any = None  # a compiled pattern with .fullmatch (RE2 for a catalogued one)
    # A ruled table only: a further cell kept as printed, with no number (a compiled pattern with .fullmatch).
    noted_value: Any = None


def _is_header_word(text: str, spec: TableSpec) -> bool:
    t = text.strip().lower()
    labels = {w.lower() for h in (spec.group_header, spec.label_header) if h for w in h.split()}
    return t in spec.header_words or t in labels or bool(_PARENTHESISED.match(t))


@dataclass(frozen=True)
class Cell:
    column: str
    raw: str | None
    value: float | None
    suppressed: bool


@dataclass(frozen=True)
class TableRow:
    page: int
    group: str
    label: str
    cells: tuple[Cell, ...]
    trailing_total: bool = False  # the grand-total line below the table, outside its borders


@dataclass
class _Header:
    group_center: float
    label_center: float
    label_left: float
    columns: list[Column] = field(default_factory=list)
    data_top: float = 0.0  # top of the first data row under this header
    band_bottom: float = 0.0  # bottom of the header's lowest word


def is_value_token(text: str, spec: TableSpec) -> bool:
    return text in spec.suppression_marks or bool(_NUMBER.match(text))


def parse_value(text: str, spec: TableSpec) -> tuple[float | None, bool]:
    """(value, suppressed) for one printed token. Raises on anything that isn't a value."""
    if text in spec.suppression_marks:
        return None, True
    if not _NUMBER.match(text):
        raise PdfLayoutError(f"not a printed value: {text!r}")
    return float(text.replace(",", "")), False


def lines(words: Iterable[Word]) -> list[list[Word]]:
    """Words grouped into visual lines, top to bottom, each line left to right."""
    out: list[list[Word]] = []
    for w in sorted(words, key=lambda w: (w.top, w.x0)):
        if out and abs(out[-1][0].top - w.top) < _LINE_TOLERANCE:
            out[-1].append(w)
        else:
            out.append([w])
    return [sorted(line, key=lambda w: w.x0) for line in out]


def merge_rules(rules: Iterable[Rule]) -> list[Rule]:
    """One rule per border: segments at (nearly) the same height that touch or overlap are joined."""
    merged: list[Rule] = []
    for r in sorted(rules, key=lambda r: (r.y, r.x0)):
        for i, m in enumerate(merged):
            if abs(m.y - r.y) < _RULE_MERGE and r.x0 <= m.x1 + 1 and r.x1 >= m.x0 - 1:
                merged[i] = Rule(y=min(m.y, r.y), x0=min(m.x0, r.x0), x1=max(m.x1, r.x1))
                break
        else:
            merged.append(r)
    return sorted(merged, key=lambda r: r.y)


def _find_header(page: PageGeometry, spec: TableSpec) -> tuple[_Header, float] | None:
    """The table header on this page, and the y below which data rows start, or None if absent."""
    groups = [w for w in page.words if w.text == spec.group_header]
    for g in groups:
        near = [w for w in page.words if abs(w.yc - g.yc) < 20 and w.text == spec.label_header]
        # The label column's header is the "Disease" word right of the group cell, not the one stacked
        # above or beside "Group" inside the group header itself.
        candidates = [w for w in near if w.x0 > g.x1 + 2]
        if candidates:
            label = min(candidates, key=lambda w: w.x0)
            group_words = [w for w in near if w.x1 <= label.x0 - 2] + [g]
            group_center = (min(w.x0 for w in group_words) + max(w.x1 for w in group_words)) / 2
            return _Header(group_center=group_center, label_center=label.xc, label_left=label.x0), g.top
    return None


def _cluster(centers: Sequence[float], gap: float) -> list[list[float]]:
    out: list[list[float]] = []
    for c in sorted(centers):
        if out and c - out[-1][-1] <= gap:
            out[-1].append(c)
        else:
            out.append([c])
    return out


def _value_lines(page: PageGeometry, spec: TableSpec, below: float, label_right: float) -> list[list[Word]]:
    rows = []
    for line in lines(w for w in page.words if w.top > below):
        values = [w for w in line if w.x0 > label_right and is_value_token(w.text, spec)]
        if len(values) < 2:
            continue
        # A header line has header words among its numbers ("Q1 2024 Q2 2024", "2024 Total"); a data row's
        # words all come before its first value, even "(Genital)" in "Chlamydia (Genital)".
        if any(w.x0 > values[0].x0 and _is_header_word(w.text, spec) for w in line):
            continue
        rows.append(line)
    return rows


def _columns(page: PageGeometry, spec: TableSpec, header: _Header, header_top: float) -> None:
    candidate = _value_lines(page, spec, header_top, header.label_center)
    tokens = [
        w for line in candidate for w in line if w.x0 > header.label_center and is_value_token(w.text, spec)
    ]
    if not tokens:
        raise PdfLayoutError(f"page {page.number}: a table header but no value columns under it")
    widths = sorted(w.x1 - w.x0 for w in tokens)
    gap = max(8.0, widths[len(widths) // 2])
    # A column has a value in most rows; a stray number elsewhere doesn't make a column.
    clusters = [c for c in _cluster([w.xc for w in tokens], gap) if len(c) >= max(1, len(candidate) // 4)]
    if len(clusters) < 2:
        raise PdfLayoutError(f"page {page.number}: fewer than two value columns")
    centers = [sum(c) / len(c) for c in clusters]
    bounds = [(a + b) / 2 for a, b in zip(centers, centers[1:], strict=False)]
    lefts = [centers[0] - (centers[1] - centers[0]) / 2, *bounds]
    rights = [*bounds, page.width]
    # Header lines can hold numbers too (the years under "YTD"); data rows fill most columns.
    full = [line for line in candidate if _count_in(line, spec, lefts[0]) >= math.ceil(len(centers) / 2)]
    if not full:
        raise PdfLayoutError(f"page {page.number}: no row fills most of the value columns")
    first_data_top = min(line[0].top for line in full)
    # The header band starts at the table's top border: the nearest border above the header that runs
    # across the value columns. Without one, only the header's own line and the line above it count.
    above = [
        r.y
        for r in merge_rules(page.rules)
        if r.y < header_top - 1 and r.x1 >= centers[-1] and r.x0 <= header.label_left
    ]
    band_top = max(above) if above else header_top - 15
    header_words = [
        w for w in page.words if band_top <= w.top < first_data_top - 1 and w.x0 > header.label_left
    ]
    columns = []
    for left, right, center in zip(lefts, rights, centers, strict=True):
        words = [w for w in header_words if left <= w.xc < right]
        text = " ".join(w.text for line in lines(words) for w in line)
        if not text:
            raise PdfLayoutError(f"page {page.number}: value column at x={center:.0f} has no header")
        columns.append(Column(left=left, right=right, center=center, header=text))
    header.columns = columns
    header.data_top = first_data_top
    used = [w for w in header_words if lefts[0] <= w.xc]
    header.band_bottom = max((w.bottom for w in used), default=header_top)


def _count_in(line: Sequence[Word], spec: TableSpec, left: float, *, years_are_header: bool = True) -> int:
    """Values right of `left` on a line. In the header band (`years_are_header`), a line of bare years with no
    label of its own is a header ("2024  2025"), so it counts 0; a data row of year-like counts (Chlamydia 2010
    2045) has its disease label on the line and counts in full."""
    values = [w for w in line if w.x0 > left and is_value_token(w.text, spec)]
    labelled = any(w.x1 <= left and not _is_header_word(w.text, spec) for w in line)
    if years_are_header and not labelled and values and all(_YEAR.match(w.text) for w in values):
        return 0
    return len(values)


def _bands(ys: Sequence[float]) -> list[tuple[float, float]]:
    return list(zip(ys, ys[1:], strict=False))


def _band_of(y: float, bands: Sequence[tuple[float, float]]) -> int | None:
    for i, (top, bottom) in enumerate(bands):
        if top <= y < bottom:
            return i
    return None


def parse_page(
    page: PageGeometry, spec: TableSpec, carried: _Header | None
) -> tuple[list[TableRow], _Header | None]:
    """Rows of the disease table on one page. `carried` is the previous page's header, for pages whose
    table continues without repeating it. Returns the rows and the header to carry to the next page."""
    found = _find_header(page, spec)
    if found is not None:
        header, header_top = found
        _columns(page, spec, header, header_top)
        below = header.data_top - 1
        virtual_top = header.band_bottom + 0.5
    elif carried is not None:
        header, below, virtual_top = carried, 0.0, 0.0
    else:
        return [], None

    value_lines = _value_lines(page, spec, below, header.columns[0].left)
    need = math.ceil(len(header.columns) / 2)
    # Below the header band every line of values is data, even one whose counts all look like years.
    first = header.columns[0].left
    value_lines = [
        line for line in value_lines if _count_in(line, spec, first, years_are_header=False) >= need
    ]
    if not value_lines:
        return [], header

    first_left = header.columns[0].left
    last_right = header.columns[-1].center
    top = min(line[0].top for line in value_lines) - 30
    bottom = max(line[0].bottom for line in value_lines) + 30
    rules = [r for r in merge_rules(page.rules) if top <= r.y <= bottom]
    row_rules = sorted({round(r.y, 1) for r in rules if r.x0 <= header.label_left and r.x1 >= last_right})
    # Some pages draw no border between the header row and the first data row (the header's shading is its
    # only edge): the header's bottom, or the page top on a continuation page, closes that first cell.
    if row_rules and min(line[0].top for line in value_lines) < row_rules[0]:
        row_rules.insert(0, virtual_top)
    if len(row_rules) < 2:
        raise PdfLayoutError(f"page {page.number}: no cell borders around the table rows; layout changed")
    # The table's left edge is the leftmost border that runs to the value columns; borders starting there
    # also cross the group column, so they are the edges of (possibly merged) group cells.
    table_left = min(r.x0 for r in rules if r.x1 >= last_right)
    group_rules = sorted({round(r.y, 1) for r in rules if r.x0 <= table_left + 3 and r.x1 >= last_right})
    if group_rules and row_rules[0] < group_rules[0]:
        group_rules.insert(0, row_rules[0])
    row_bands = _bands(row_rules)
    group_bands = _bands(group_rules) if len(group_rules) >= 2 else row_bands

    boundary = (header.group_center + header.label_center) / 2
    label_words = [
        w for w in page.words if w.x1 <= first_left + 1 and max(top, row_rules[0]) <= w.top <= bottom
    ]
    group_text: dict[int, list[Word]] = {}
    label_text: dict[int, list[Word]] = {}
    for w in label_words:
        if w.xc < boundary:
            gi = _band_of(w.yc, group_bands)
            if gi is not None:
                group_text.setdefault(gi, []).append(w)
        else:
            ri = _band_of(w.yc, row_bands)
            if ri is not None:
                label_text.setdefault(ri, []).append(w)

    rows: list[TableRow] = []
    seen_bands: set[int] = set()
    for line in value_lines:
        y = sum(w.yc for w in line) / len(line)
        if rows and rows[-1].trailing_total:
            # The grand total closes the table: a row of values below it is outside the table, and its label
            # window would reach back over the total's own label, so it would pass as a second total.
            raise PdfLayoutError(
                f"page {page.number}: a row of values at y={y:.0f} sits below the grand total"
            )
        ri = _band_of(y, row_bands)
        if ri is None and spec.trailing_total is not None and y > row_rules[-1]:
            # Label lines sit symmetrically around the value line; take those between the last border and
            # the mirror image of that gap below the line.
            reach = y + (y - row_rules[-1])
            words = [w for w in page.words if w.x1 <= first_left + 1 and row_rules[-1] < w.yc < reach]
            label = _join(words)
            if spec.trailing_total.search(label):
                cells = _cells(line, header.columns, spec)
                rows.append(
                    TableRow(page=page.number, group="", label=label, cells=cells, trailing_total=True)
                )
                continue
        if ri is None:
            raise PdfLayoutError(
                f"page {page.number}: a row of values at y={y:.0f} sits outside the table borders"
            )
        if ri in seen_bands:
            raise PdfLayoutError(f"page {page.number}: two rows of values in one cell band at y={y:.0f}")
        seen_bands.add(ri)
        gi = _band_of(y, group_bands)
        group = _join(group_text.get(gi, [])) if gi is not None else ""
        label = _join(label_text.get(ri, []))
        if not label:
            raise PdfLayoutError(f"page {page.number}: a row of values at y={y:.0f} has no label")
        rows.append(
            TableRow(page=page.number, group=group, label=label, cells=_cells(line, header.columns, spec))
        )
    _no_label_left(page.number, rows, seen_bands, label_text, spec)
    return rows, header


def _no_label_left(
    page: int,
    rows: Sequence[TableRow],
    seen_bands: set[int],
    label_text: Mapping[int, list[Word]],
    spec: TableSpec,
) -> None:
    """Every labelled cell between the first and last data row must have produced a row: a label left over means a
    row of values was skipped, and a dropped row is a wrong total. Beside a lone grand total there is no such range,
    so any label but the header's own is one."""
    if not rows:
        return
    first, last = (min(seen_bands), max(seen_bands)) if seen_bands else (0, max(label_text, default=0))
    for ri, words in sorted(label_text.items()):
        if not seen_bands:
            words = [w for w in words if not _is_header_word(w.text, spec)]
        if words and first <= ri <= last and ri not in seen_bands:
            raise PdfLayoutError(f"page {page}: row {_join(words)!r} has a label but no values were read")


def _join(words: Sequence[Word]) -> str:
    text = " ".join(w.text for line in lines(words) for w in line)
    # A compound broken across lines after its hyphen ("Shiga toxin-" / "producing") is one word again.
    text = re.sub(r"(\w-) (?=[a-z])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _cells(line: Sequence[Word], columns: Sequence[Column], spec: TableSpec) -> tuple[Cell, ...]:
    by_column: dict[int, Word] = {}
    for w in line:
        if not is_value_token(w.text, spec) or w.x0 <= columns[0].left:
            continue
        i = min(range(len(columns)), key=lambda i: abs(columns[i].center - w.xc))
        if i in by_column:
            raise PdfLayoutError(
                f"two values in column {columns[i].header!r}: {by_column[i].text!r}, {w.text!r}"
            )
        by_column[i] = w
    cells = []
    for i, col in enumerate(columns):
        found = by_column.get(i)
        if found is None:
            if not spec.allow_blank:
                raise PdfLayoutError(f"no value read in column {col.header!r} at y={line[0].top:.0f}")
            cells.append(Cell(column=col.header, raw=None, value=None, suppressed=False))
        else:
            value, suppressed = parse_value(found.text, spec)
            cells.append(Cell(column=col.header, raw=found.text, value=value, suppressed=suppressed))
    return tuple(cells)


def parse_tables(pages: Sequence[PageGeometry], spec: TableSpec | None = None) -> list[TableRow]:
    """Every disease-table row across the document's pages, in order."""
    spec = spec or TableSpec()
    rows: list[TableRow] = []
    carried: _Header | None = None
    for page in pages:
        page_rows, carried = parse_page(page, spec, carried)
        if page_rows and rows and rows[-1].trailing_total:
            raise PdfLayoutError(
                f"page {page_rows[0].page}: rows of values continue after the grand total on page {rows[-1].page}"
            )
        if rows:
            # A merged group cell split by a page break prints its label on one page only (whether or not
            # the header repeats); the rows at the top of the next page belong to the group the previous
            # page ended in.
            previous = rows[-1].group
            for i, row in enumerate(page_rows):
                if row.group or row.trailing_total:
                    break
                page_rows[i] = replace(row, group=previous)
        for row in page_rows:
            if not row.group and not row.trailing_total:
                raise PdfLayoutError(f"page {row.page}: row {row.label!r} has no group cell")
        rows.extend(page_rows)
    return rows


def _cell_text(text: str | None) -> str | None:
    """A ruled cell's text as one line: the lines its box wraps it over, joined with a space, except at a line
    break right after a hyphen or slash before a lower-case word ("Shiga toxin-" / "producing", "ehrlichiosis/" /
    "anaplasmosis"), where the box broke one printed word. Only the box's own line breaks are joined: a space the
    publisher printed inside a line is kept as printed (hard rule 15)."""
    if text is None:
        return None
    text = re.sub(r"(\w[-/])[ \t]*\n\s*(?=[a-z])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _header_columns(grid: Grid, lead: int, depth: int, separator: str | None, page: int) -> list[str]:
    """Each value column's header: the cells stacked above it in the header band, top down, each merged cell once,
    joined with ``separator`` (refused when the header has more than one level and no separator is declared)."""
    columns = []
    for c in range(lead, len(grid[0])):
        parts: list[str] = []
        seen: set[tuple[int, int]] = set()
        for r in range(depth):
            slot = grid[r][c]
            if slot.origin in seen:
                continue
            seen.add(slot.origin)
            text = _cell_text(slot.text)
            if text:
                parts.append(text)
        if not parts:
            raise PdfLayoutError(f"page {page}: the table's header has an empty cell")
        if len(parts) > 1 and separator is None:
            raise PdfLayoutError(
                f"page {page}: the header of column {' / '.join(parts)!r} has several levels, and the catalog "
                "declares no header_separator to join them"
            )
        columns.append((separator or "").join(parts))
    return columns


def _ruled_cell(column: str, text: str, spec: TableSpec, label: str, page: int) -> Cell:
    """One data cell of a ruled table: blank only where the spec allows it, a declared noted value kept as printed
    with no number, and otherwise a printed value or nothing is guessed."""
    if not text:
        if not spec.allow_blank:
            raise PdfLayoutError(f"page {page}: no value in column {column!r} for {label!r}")
        return Cell(column=column, raw=None, value=None, suppressed=False)
    if spec.noted_value is not None and spec.noted_value.fullmatch(text):
        return Cell(column=column, raw=text, value=None, suppressed=False)
    if not is_value_token(text, spec):
        raise PdfLayoutError(f"page {page}: {text!r} in column {column!r} is not a printed value")
    value, suppressed = parse_value(text, spec)
    return Cell(column=column, raw=text, value=value, suppressed=suppressed)


def parse_ruled(
    pages: Sequence[PageGeometry], spec: TableSpec | None = None, *, header_separator: str | None = None
) -> list[TableRow]:
    """Every row of a ruled table (each cell a drawn box), across the document's pages, in order.

    A table is the drawn grid whose first row starts with the label header (and the group header before it, when
    the spec has one). Its header band is the rows the label header's own cell covers: a header of several levels
    (a condition over its subtypes) gives each value column the cells stacked above it, joined with
    ``header_separator``. The header repeats on each page the table continues on, and must read the same there.
    Every other row is data, each slot its own cell: a label, and one printed value per column, a number or one of
    the spec's marks (blank only when the spec allows it). With no group column, a row's group, used only to
    reconcile its section's subtotal, is the label of the nearest row above it that ``section_rows`` matches.
    Anything else (a merged data cell, a missing label, a word where a value should be) is refused, never guessed.

    A drawn table not headed by the label header is skipped (a legend box, a footnote frame), except that once
    the table has started, one with the table's own number of columns and a row of printed values is refused: it
    reads as the table continued without its header, and skipping it would drop its rows. A table whose cells
    can't be placed (UnplacedGrid) is refused when it is headed by the label header or is such a continuation."""
    spec = spec or TableSpec()
    lead = [h for h in (spec.group_header, spec.label_header) if h]
    label_at = len(lead) - 1
    header: list[str] | None = None
    rows: list[TableRow] = []
    section = ""
    for page in pages:
        for grid in page.grids:
            width = None if header is None else len(lead) + len(header)
            if isinstance(grid, UnplacedGrid):
                if [_cell_text(t) for t in grid.first_row[: len(lead)]] == lead or grid.width == width:
                    raise PdfLayoutError(f"page {page.number}: {grid.reason}")
                continue
            if not grid or [_cell_text(c.text) for c in grid[0][: len(lead)]] != lead:
                if width is not None and grid and len(grid[0]) == width and _has_value_row(grid, lead, spec):
                    raise PdfLayoutError(
                        f"page {page.number}: a drawn table has the table's {width} columns and printed values but "
                        "not its header, so its rows can't be read as the table continued; the layout changed"
                    )
                continue
            corner = grid[0][label_at].origin
            depth = next((r for r, row in enumerate(grid) if row[label_at].origin != corner), len(grid))
            columns = _header_columns(grid, len(lead), depth, header_separator, page.number)
            if not columns:
                raise PdfLayoutError(f"page {page.number}: the table has no value column")
            if header is not None and columns != header:
                raise PdfLayoutError(
                    f"page {page.number}: the table's header differs from the one before it, so the table changed"
                )
            header = columns
            for r in range(depth, len(grid)):
                raw = grid[r]
                if any(c.origin != (r, k) or c.text is None for k, c in enumerate(raw)):
                    raise PdfLayoutError(
                        f"page {page.number}: a row of the table has a merged or missing cell"
                    )
                texts = [str(_cell_text(c.text)) for c in raw]
                label = texts[label_at]
                if not label:
                    raise PdfLayoutError(f"page {page.number}: a row of values has no label")
                if spec.group_header is None and spec.section_rows is not None:
                    if spec.section_rows.fullmatch(label):
                        section = label
                    group = section
                else:
                    group = texts[0] if spec.group_header else ""
                out = [
                    _ruled_cell(col, text, spec, label, page.number)
                    for col, text in zip(columns, texts[len(lead) :], strict=True)
                ]
                rows.append(TableRow(page=page.number, group=group, label=label, cells=tuple(out)))
    return rows


def _has_value_row(grid: Grid, lead: Sequence[str], spec: TableSpec) -> bool:
    """Whether a row of the grid prints a value (a number, one of the spec's marks or a declared noted value) in
    every value column."""

    def printed(text: str) -> bool:
        return is_value_token(text, spec) or bool(spec.noted_value and spec.noted_value.fullmatch(text))

    return any(all(printed(str(_cell_text(c.text))) for c in row[len(lead) :]) for row in grid)


def _grid(table: Any) -> Grid:
    """A pdfplumber table as a grid of slots, each naming the drawn cell that covers it (pdfplumber gives a merged
    cell's text in the slot it starts in and None in the others). A slot's position is its column's centre on the
    table's last row, where every column has a cell of its own, and the middle of its row's band, from that row's
    top to the next row's top."""
    texts = table.extract()
    t_rows = [list(r.cells) for r in table.rows]
    if not t_rows or any(c is None for c in t_rows[-1]):
        raise PdfLayoutError("a ruled table's last row has a merged cell, so its columns can't be placed")
    if any(all(c is None for c in row) for row in t_rows):
        raise PdfLayoutError(
            "a ruled table has a row whose every slot is a merged cell, so its rows can't be placed"
        )
    tops = [min(c[1] for c in row if c is not None) for row in t_rows]
    bottom = max(c[3] for c in t_rows[-1] if c is not None)
    cells = [((r, c), box) for r, row in enumerate(t_rows) for c, box in enumerate(row) if box is not None]
    out = []
    for r, row in enumerate(t_rows):
        y = (tops[r] + (tops[r + 1] if r + 1 < len(tops) else bottom)) / 2
        slots = []
        for c, box in enumerate(row):
            if box is not None:
                slots.append(GridCell(texts[r][c], (r, c)))
                continue
            last = t_rows[-1][c]
            x = (last[0] + last[2]) / 2
            cover = [o for o, b in cells if b[0] <= x <= b[2] and b[1] <= y <= b[3]]
            if len(cover) != 1:
                raise PdfLayoutError(
                    f"a ruled table's slot at row {r + 1}, column {c + 1} has no one cell over it"
                )
            slots.append(GridCell(texts[cover[0][0]][cover[0][1]], cover[0]))
        out.append(tuple(slots))
    return tuple(out)


def read_pdf(
    content: bytes,
    *,
    clock: Callable[[], float] = time.monotonic,
    max_parse_s: float = MAX_PARSE_S,
    max_bytes: int = MAX_PDF_BYTES,
    max_pages: int = MAX_PDF_PAGES,
    ruled: bool = False,
    max_ruled_objects: int = MAX_RULED_OBJECTS,
    char_spacing: bool = False,
    skip_white_text: bool = False,
    only_pages: frozenset[int] | None = None,
) -> list[PageGeometry]:
    """Word boxes and horizontal borders for every page (the only function that touches pdfplumber).

    With ``ruled``, each page's drawn tables are read as grids of cell texts too (parse_ruled). A page drawing
    more than ``max_ruled_objects`` lines, boxes and curves is then refused before its tables are looked for, and
    the time limit is checked again after the page's tables are found and after each is placed.

    With ``char_spacing``, a PDF's character spacing is added after every glyph, as the PDF format says. The PDF
    library drops it after the last glyph of each string, so a row written as one run of strings, each spaced out
    to its column, comes out packed into one number.

    With ``skip_white_text``, characters painted white are not read: for a report that hides text that way (a
    second copy of a label, left over in the spreadsheet it was made from). Only for a report with no white text on
    a dark background, which would be read by a person.

    With ``only_pages``, only those pages (from 1) are read, for a long report whose tables are declared by page;
    a declared page the PDF doesn't have is refused.

    The PDF is untrusted: one past MAX_PDF_BYTES or MAX_PDF_PAGES, or still parsing after `max_parse_s`, is
    refused, and anything the PDF library raises becomes a LayoutError, never a bare third-party exception.
    """
    if len(content) > max_bytes:
        raise PdfLayoutError(f"the PDF is {len(content):,} bytes, more than a report ({max_bytes:,})")
    try:
        return _read_pdf(
            content,
            clock() + max_parse_s,
            clock,
            max_pages,
            ruled,
            max_ruled_objects,
            char_spacing,
            skip_white_text,
            only_pages=only_pages,
        )
    except PdfLayoutError:
        raise
    except Exception as e:  # noqa: BLE001 - a broken or hostile PDF is a refusal, whatever the library raised
        raise PdfLayoutError(f"the PDF could not be read ({type(e).__name__})") from e


def _wanted_pages(pages: Sequence[Any], only: frozenset[int] | None) -> list[tuple[int, Any]]:
    """(page number from 1, page) of each page to read; a declared page the PDF doesn't have is refused."""
    if only is not None and (missing := sorted(p for p in only if p > len(pages))):
        raise PdfLayoutError(f"the PDF has no page {missing[0]}; it has {len(pages)}")
    return [(i, page) for i, page in enumerate(pages, start=1) if only is None or i in only]


def _read_pdf(
    content: bytes,
    deadline: float,
    clock: Callable[[], float],
    max_pages: int,
    ruled: bool = False,
    max_ruled_objects: int = MAX_RULED_OBJECTS,
    char_spacing: bool = False,
    skip_white_text: bool = False,
    *,
    only_pages: frozenset[int] | None = None,
) -> list[PageGeometry]:
    import io

    import pdfplumber

    out = []
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        if len(pdf.pages) > max_pages:
            raise PdfLayoutError(f"the PDF has {len(pdf.pages)} pages, more than a report ({max_pages})")
        for i, page in _wanted_pages(pdf.pages, only_pages):
            if clock() > deadline:
                raise PdfLayoutError(f"the PDF took too long to read (stopped before page {i})")
            if char_spacing:
                _space_every_glyph(pdf, page)
            seen = page.filter(_not_white) if skip_white_text else page
            words = tuple(
                Word(
                    text=str(w["text"]),
                    x0=float(w["x0"]),
                    x1=float(w["x1"]),
                    top=float(w["top"]),
                    bottom=float(w["bottom"]),
                )
                for w in seen.extract_words(keep_blank_chars=False, use_text_flow=False)
            )
            # Borders are thin bars or drawn lines. The edges of filled boxes (Word shades the cell behind a
            # merged label) are not borders, and counting them splits merged cells.
            bars = [r for r in page.rects if float(r["height"]) <= _MAX_BORDER and float(r["width"]) > 3]
            drawn = [ln for ln in page.lines if abs(float(ln["top"]) - float(ln["bottom"])) <= _MAX_BORDER]
            rules = tuple(
                Rule(y=float(e["top"]), x0=float(e["x0"]), x1=float(e["x1"])) for e in [*bars, *drawn]
            )
            grids = _ruled_grids(page, i, deadline, clock, max_ruled_objects) if ruled else ()
            out.append(PageGeometry(number=i, width=float(page.width), words=words, rules=rules, grids=grids))
    return out


_WHITE_SPACES = frozenset({"DeviceGray", "CalGray", "DeviceRGB", "CalRGB", "DeviceCMYK", "ICCBased"})


def _not_white(item: Any) -> bool:
    """Whether an object on the page is anything but a character painted white. The numbers mean white only in a
    grey, RGB, CMYK or ICC colour space: in a spot colour (Separation) 1 is full ink, and in an Indexed one it is
    a palette entry, so those characters are kept."""
    if item.get("object_type") != "char" or item.get("ncs") not in _WHITE_SPACES:
        return True
    colour = tuple(item.get("non_stroking_color") or ())
    return colour not in ((1,), (1, 1, 1), (0, 0, 0, 0))


def _space_every_glyph(pdf: Any, page: Any) -> None:
    """Lay the page out with the character spacing after every glyph (read_pdf's ``char_spacing``), in place of
    the layout pdfplumber would build itself. pdfminer adds it between the glyphs of one text operator only, so
    text placed after that operator starts that much too far left."""
    from pdfminer.pdfinterp import PDFPageInterpreter
    from pdfplumber.page import PDFPageAggregatorWithMarkedContent

    class _Spaced(PDFPageAggregatorWithMarkedContent):
        def render_string_horizontal(
            self,
            seq: Any,
            matrix: Any,
            pos: Any,
            font: Any,
            fontsize: float,
            scaling: float,
            charspace: float,
            wordspace: float,
            rise: float,
            dxscale: float,
            ncs: Any,
            graphicstate: Any,
        ) -> Any:
            x, y = super().render_string_horizontal(
                seq,
                matrix,
                pos,
                font,
                fontsize,
                scaling,
                charspace,
                wordspace,
                rise,
                dxscale,
                ncs,
                graphicstate,
            )
            printed = any(isinstance(obj, bytes) and obj for obj in seq)
            return (x + charspace if printed else x), y

    device = _Spaced(pdf.rsrcmgr, pageno=page.page_number, laparams=pdf.laparams)
    PDFPageInterpreter(pdf.rsrcmgr, device).process_page(page.page_obj)
    page._layout = device.get_result()


def _ruled_grids(
    page: Any, number: int, deadline: float, clock: Callable[[], float], max_objects: int
) -> tuple[Grid | UnplacedGrid, ...]:
    """A page's drawn tables as grids: pdfplumber's line strategy reads the grid their boxes make. The page's
    drawing is bounded before the finder runs, and the time limit is checked after it and after each table."""
    drawn = len(page.lines) + len(page.rects) + len(page.curves)
    if drawn > max_objects:
        raise PdfLayoutError(
            f"page {number} draws {drawn:,} lines and boxes, more than a ruled table ({max_objects:,})"
        )
    tables = page.find_tables()
    out: list[Grid | UnplacedGrid] = []
    for t in tables:
        if clock() > deadline:
            raise PdfLayoutError(f"the PDF took too long to read (stopped on page {number})")
        try:
            out.append(_grid(t))
        except PdfLayoutError as e:
            texts = t.extract()
            first = tuple(texts[0]) if texts else ()
            out.append(UnplacedGrid(first_row=first, width=len(first), reason=str(e)))
    if clock() > deadline:
        raise PdfLayoutError(f"the PDF took too long to read (stopped on page {number})")
    return tuple(out)
