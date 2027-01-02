"""What a fetched file holds (#1293): its tables, columns, row counts, periods, places, blanks and flags, and
whether the row guard reads any table as one row per person (hard rule 4).

The file is read with the repo's own readers (xlsx, pdf_tables, html), by what its bytes are, never by its name.
Nothing is typed, cleaned or changed: values are counted and listed as sent. A file with no table that can be read
can't be checked, so it is never drafted.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import pdfplumber

from health_data_registry import discovery
from health_data_registry.adapters import LayoutError, row_guard, xlsx
from health_data_registry.adapters.archive import ZIP_MAGIC, Caps, SafeZip
from health_data_registry.adapters.html import Element, PageTooLarge, parse_html, select
from health_data_registry.adapters.pdf_tables import MAX_PDF_PAGES, UnplacedGrid, read_pdf

logger = logging.getLogger(__name__)
MAX_TABLES: Final = 10
HEADER_SEARCH: Final = 20  # leading rows looked at for the header, and checked as one
MAX_ROWS: Final = 200_000
SHOWN_VALUES: Final = 50
_CAPS: Final = Caps(max_uncompressed_bytes=200_000_000, max_ratio=200, max_members=2_000)
_NUMBER: Final = re.compile(r"-?(0|[1-9]\d{0,2}(,\d{3})+|[1-9]\d*)(\.\d+)?")
_PERIOD: Final = re.compile(r"(^|_)(year|date|week|month|quarter|season|period|mmwr)($|_|s)")
_PLACE: Final = re.compile(
    r"(^|_)(state|county|city|jurisdiction|region|country|location|place|area|district|fips|geography)($|_|s)"
)


@dataclass(frozen=True)
class Table:
    name: str
    columns: list[str]
    rows: list[list[str]]
    header_row: int = 1
    grid: Sequence[Sequence[str]] = ()  # every row as read, title and preamble rows included

    def records(self) -> list[dict[str, str]]:
        return [dict(zip(self.columns, r, strict=True)) for r in self.rows]


@dataclass
class Read:
    """What was read of a file, and whether that was all of it: anything skipped or cut short can't be checked."""

    tables: list[Table] = field(default_factory=list)
    whole: bool = True
    count: int = 0  # the tables the file holds, read or not

    def add(self, name: str, grid: Sequence[Sequence[str]]) -> None:
        if len(grid) > MAX_ROWS:
            self.whole = False
            grid = grid[:MAX_ROWS]
        if (table := _table(name, grid)) is not None:
            self.tables.append(table)


@dataclass(frozen=True)
class Profile:
    format: str  # csv, tsv, xlsx, pdf, html, json or unread
    tables: list[dict[str, Any]] = field(default_factory=list)
    person_level: str = "not checked"  # yes, no, or not checked (not all of it could be read)
    note: str = ""


def _filled(row: Sequence[str]) -> int:
    return sum(bool(c.strip()) for c in row)


def _header(grid: Sequence[Sequence[str]]) -> int | None:
    """The header row: the first with as many filled cells as the rows commonly have, so a title or a preamble
    above the table isn't taken for it; else the first with two."""
    counts = Counter(n for row in grid[:HEADER_SEARCH] if (n := _filled(row)) >= 2)
    if not counts:
        return None
    common = max(counts, key=lambda n: (counts[n], n))
    return next(i for i, row in enumerate(grid) if _filled(row) >= common)


def _named(row: Sequence[str]) -> list[str]:
    """Column names from a row: blank and repeated labels are numbered, so every column has one."""
    columns: list[str] = []
    for n, label in enumerate(row, 1):
        label = label if label.strip() else f"column {n}"
        columns.append(f"{label} ({n})" if label in columns else label)
    return columns


def _body(grid: Sequence[Sequence[str]], start: int, width: int) -> list[list[str]]:
    body = (list(r[:width]) + [""] * (width - len(r)) for r in grid[start:])
    return [r for r in body if any(c.strip() for c in r)]


def _table(name: str, grid: Sequence[Sequence[str]]) -> Table | None:
    i = _header(grid)
    if i is None:
        return None
    columns = _named(grid[i])
    return Table(name, columns, _body(grid, i + 1, len(columns)), i + 1, grid)


def _delimited(text: str, delimiter: str) -> list[list[str]]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    return [row for _, row in zip(range(MAX_ROWS + 1), reader, strict=False)]


def _text(content: bytes) -> tuple[str, str]:
    """The text and the encoding that read it."""
    try:
        return content.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        return content.decode("latin-1"), "latin-1"


def _xlsx(content: bytes, read: Read) -> None:
    sheets = xlsx.visible_sheets(content, _CAPS)
    every = SafeZip(content, _CAPS, what="the workbook", container=True).read("xl/workbook.xml")
    read.count = len(re.findall(rb"<(?:\w+:)?sheet\s", every))
    read.whole = len(sheets) == read.count and len(sheets) <= MAX_TABLES
    for sheet in sheets[:MAX_TABLES]:
        grid, _, _ = xlsx.read_sheet(content, sheet, _CAPS, max_rows=MAX_ROWS)
        read.add(sheet, [[c.value or "" for c in row] for row in grid])


def _pdf(content: bytes, read: Read) -> None:
    """Ruled tables only, and what is printed outside them isn't a table to check: a PDF is never whole, so it
    is flagged when a table shows a person and otherwise left unchecked."""
    read.whole = False
    for page in read_pdf(content, ruled=True):
        for n, grid in enumerate(page.grids, 1):
            if not isinstance(grid, UnplacedGrid):
                read.add(f"page {page.number}, table {n}", [[c.text or "" for c in row] for row in grid])


def _html(content: bytes, read: Read) -> None:
    tables = select(parse_html(content), "table")
    read.count = len(tables)
    read.whole = len(tables) <= MAX_TABLES
    for n, table in enumerate(tables[:MAX_TABLES], 1):
        cells = [
            [c for c in row.children if isinstance(c, Element) and c.tag in ("td", "th")]
            for row in table.iter()
            if row.tag == "tr"
        ]
        read.add(f"table {n}", [[c.text() for c in row] for row in cells])


def _json(text: str, read: Read) -> None:
    doc = json.loads(text)
    if not isinstance(doc, list) or not all(isinstance(r, Mapping) for r in doc):
        return
    columns = list(dict.fromkeys(k for r in doc[:MAX_ROWS] for k in r))
    rows = [["" if r.get(k) is None else str(r.get(k)) for k in columns] for r in doc[:MAX_ROWS]]
    read.whole = len(doc) <= MAX_ROWS
    read.tables.append(Table("records", columns, rows, grid=[columns, *rows]))


def read_tables(content: bytes) -> tuple[str, str, Read]:
    """(format, text encoding, what was read) by what the bytes are; format "unread" when nothing reads them."""
    head = content[:512].lstrip().lower()
    encoding, read = "", Read()
    try:
        if content.startswith(b"%PDF"):
            fmt = "pdf"
            _pdf(content, read)
        elif content.startswith(ZIP_MAGIC):
            fmt = "xlsx"
            _xlsx(content, read)
        elif head.startswith(b"<"):
            fmt = "html"
            _html(content, read)
        else:
            text, encoding = _text(content)
            if head.startswith((b"[", b"{")):
                fmt = "json"
                _json(text, read)
            elif "\x00" in text:
                return "unread", "", Read(whole=False)
            else:
                line = text.split("\n", 1)[0]
                fmt = "tsv" if line.count("\t") > line.count(",") else "csv"
                read.add(fmt, _delimited(text, "\t" if fmt == "tsv" else ","))
                read.count = 1
    except (
        LayoutError,
        PageTooLarge,
        csv.Error,
        ValueError,
        TypeError,
        LookupError,
        RecursionError,
        MemoryError,
    ):
        return "unread", "", Read(whole=False)
    return fmt, encoding, read


def column_type(values: Sequence[str]) -> str:
    """integer, decimal or text, by every filled value as written; a leading zero is a code, so text."""
    filled = [v.strip() for v in values if v.strip()]
    if not filled or not all(_NUMBER.fullmatch(v) for v in filled):
        return "text"
    return "decimal" if any("." in v for v in filled) else "integer"


def markers(values: Sequence[str]) -> dict[str, int]:
    """In a column that is mostly numbers, what else it holds ("*", "<5"): the publisher's own flags."""
    filled = [v.strip() for v in values if v.strip()]
    other = Counter(v for v in filled if not _NUMBER.fullmatch(v))
    return dict(other) if other and 2 * sum(other.values()) < len(filled) else {}


def _words(label: str) -> str:
    return "_".join(re.split(r"[^a-z0-9]+", label.lower()))


def describe(table: Table) -> dict[str, Any]:
    """One table's profile."""
    out: dict[str, Any] = {
        "name": table.name, "columns": table.columns, "rows": len(table.rows), "types": {}, "blanks": {},
        "periods": {}, "places": {}, "flags": {},
    }  # fmt: skip
    for i, label in enumerate(table.columns):
        values = [r[i] for r in table.rows]
        filled = sorted({v.strip() for v in values if v.strip()})
        out["blanks"][label] = sum(not v.strip() for v in values)
        out["types"][label] = column_type(values)
        if flags := markers(values):
            out["flags"][label] = flags
        if filled and _PERIOD.search(_words(label)):
            out["periods"][label] = [filled[0], filled[-1]]
        elif filled and _PLACE.search(_words(label)):
            out["places"][label] = filled[:SHOWN_VALUES]
    return out


def _person(table: Table) -> bool:
    """Whether the row guard reads the table as one row per person under its header, or under any leading row
    taken as the header instead: a title above a case list must not hide it."""
    candidates = [i for i, row in enumerate(table.grid[:HEADER_SEARCH]) if _filled(row) >= 2]
    tries = [(table.columns, table.records())]
    for i in candidates:
        columns = _named(table.grid[i])
        below = _body(table.grid, i + 1, len(columns))
        tries.append((columns, [dict(zip(columns, r, strict=True)) for r in below]))
    for columns, rows in tries:
        try:
            row_guard.check_grain(table.name, columns, rows)
        except row_guard.RowLevelRefused:
            return True
    return False


def profile(content: bytes, words: str) -> tuple[Profile, str, list[Table]]:
    """The file's profile, its text encoding and its tables. ``words`` is the link's own wording, checked with the
    leading rows for discovery's person-level terms. A person-level table keeps its column names only. "no" is
    said only of a file read whole."""
    fmt, encoding, read = read_tables(content)
    tables = read.tables
    if not tables:
        return Profile(fmt, note="no table could be read, so it can't be checked"), encoding, []
    lead = (c for t in tables for row in t.grid[:HEADER_SEARCH] for c in row)
    named = " ".join([words, *lead, *(c for t in tables for c in t.columns)]).lower()
    columns_only = [{"name": t.name, "columns": t.columns, "rows": len(t.rows)} for t in tables]
    if any(term in named for term in discovery.PERSON_LEVEL_TERMS) or any(_person(t) for t in tables):
        return Profile(fmt, columns_only, "yes", "possibly one row per person: not drafted"), encoding, tables
    if not read.whole:
        why = "not all of the file could be read, so it can't be checked"
        return Profile(fmt, columns_only, "not checked", why), encoding, tables
    return Profile(fmt, [describe(t) for t in tables], "no"), encoding, tables


_WRITTEN: Final = re.compile(r"""https?://[^\s"'<>)\]]+""")


def file_links(content: bytes, tables: Sequence[Table]) -> list[str]:
    """The addresses inside a pulled file: a PDF's and a workbook's hyperlinks, and addresses written in cells."""
    found = [m for t in tables for row in t.rows for cell in row for m in _WRITTEN.findall(cell)]
    try:
        if content.startswith(b"%PDF"):
            with pdfplumber.open(io.BytesIO(content)) as pdf:
                pages = pdf.pages[:MAX_PDF_PAGES]
                found += [str(h.get("uri") or "") for page in pages for h in page.hyperlinks]
        elif content.startswith(ZIP_MAGIC):
            zipped = SafeZip(content, _CAPS, what="the workbook", container=True)
            for n in range(1, MAX_TABLES + 1):
                part = f"xl/worksheets/_rels/sheet{n}.xml.rels"
                if zipped.has(part):
                    found += _WRITTEN.findall(zipped.read(part).decode("utf-8", "replace"))
    except Exception as e:
        logger.info("a file's hyperlinks couldn't be read (%s)", type(e).__name__)
    return [u for u in dict.fromkeys(found) if u.startswith("http") and "schemas.openxmlformats.org" not in u]
