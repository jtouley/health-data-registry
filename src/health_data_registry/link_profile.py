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

    def records(self) -> list[dict[str, str]]:
        return [dict(zip(self.columns, r, strict=True)) for r in self.rows]


@dataclass(frozen=True)
class Profile:
    format: str  # csv, tsv, xlsx, pdf, html, json or unread
    tables: list[dict[str, Any]] = field(default_factory=list)
    person_level: str = "not checked"  # yes, no, or not checked (no table could be read)
    note: str = ""


def _table(name: str, grid: Sequence[Sequence[str]]) -> Table | None:
    """A grid as a table: the header is the first row with two or more filled cells; blank and repeated labels are
    numbered, so every column has a name."""
    i = next((n for n, row in enumerate(grid) if sum(bool(c.strip()) for c in row) >= 2), None)
    if i is None:
        return None
    columns: list[str] = []
    for n, label in enumerate(grid[i], 1):
        label = label if label.strip() else f"column {n}"
        columns.append(f"{label} ({n})" if label in columns else label)
    width = len(columns)
    body = [list(r[:width]) + [""] * (width - len(r)) for r in grid[i + 1 : i + 1 + MAX_ROWS]]
    return Table(name, columns, [r for r in body if any(c.strip() for c in r)], i + 1)


def _delimited(text: str, delimiter: str) -> list[list[str]]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    return [row for _, row in zip(range(MAX_ROWS + 20), reader, strict=False)]


def _text(content: bytes) -> tuple[str, str]:
    """The text and the encoding that read it."""
    try:
        return content.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        return content.decode("latin-1"), "latin-1"


def _xlsx(content: bytes) -> list[Table | None]:
    out = []
    for sheet in xlsx.visible_sheets(content, _CAPS)[:MAX_TABLES]:
        grid, _, _ = xlsx.read_sheet(content, sheet, _CAPS, max_rows=MAX_ROWS)
        out.append(_table(sheet, [[c.value or "" for c in row] for row in grid]))
    return out


def _pdf(content: bytes) -> list[Table | None]:
    out = []
    for page in read_pdf(content, ruled=True):
        for n, grid in enumerate(page.grids, 1):
            if not isinstance(grid, UnplacedGrid):
                cells = [[c.text or "" for c in row] for row in grid]
                out.append(_table(f"page {page.number}, table {n}", cells))
    return out


def _html(content: bytes) -> list[Table | None]:
    out = []
    for n, table in enumerate(select(parse_html(content), "table")[:MAX_TABLES], 1):
        cells = [
            [c for c in row.children if isinstance(c, Element) and c.tag in ("td", "th")]
            for row in table.iter()
            if row.tag == "tr"
        ]
        grid = [[c.text() for c in row] for row in cells]
        out.append(_table(f"table {n}", grid))
    return out


def _json(text: str) -> list[Table | None]:
    doc = json.loads(text)
    if not isinstance(doc, list) or not all(isinstance(r, Mapping) for r in doc):
        return []
    columns = list(dict.fromkeys(k for r in doc[:MAX_ROWS] for k in r))
    rows = [["" if r.get(k) is None else str(r.get(k)) for k in columns] for r in doc[:MAX_ROWS]]
    return [Table("records", columns, rows)]


def read_tables(content: bytes) -> tuple[str, str, list[Table]]:
    """(format, text encoding, tables) by what the bytes are; format "unread" when nothing here reads them."""
    head = content[:512].lstrip().lower()
    encoding = ""
    try:
        if content.startswith(b"%PDF"):
            fmt, found = "pdf", _pdf(content)
        elif content.startswith(ZIP_MAGIC):
            fmt, found = "xlsx", _xlsx(content)
        elif head.startswith(b"<"):
            fmt, found = "html", _html(content)
        else:
            text, encoding = _text(content)
            if head.startswith((b"[", b"{")):
                fmt, found = "json", _json(text)
            elif "\x00" in text:
                return "unread", "", []
            else:
                line = text.split("\n", 1)[0]
                fmt = "tsv" if line.count("\t") > line.count(",") else "csv"
                found = [_table(fmt, _delimited(text, "\t" if fmt == "tsv" else ","))]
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
        return "unread", "", []
    return fmt, encoding, [t for t in found if t is not None]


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
    try:
        row_guard.check_grain(table.name, table.columns, table.records())
    except row_guard.RowLevelRefused:
        return True
    return False


def profile(content: bytes, words: str) -> tuple[Profile, str, list[Table]]:
    """The file's profile, its text encoding and its tables. ``words`` is the link's own wording, checked with the
    column names for discovery's person-level terms. A person-level table keeps its column names only."""
    fmt, encoding, tables = read_tables(content)
    if not tables:
        return Profile(fmt, note="no table could be read, so it can't be checked"), encoding, []
    named = " ".join([words, *(c for t in tables for c in t.columns)]).lower()
    person = any(term in named for term in discovery.PERSON_LEVEL_TERMS) or any(_person(t) for t in tables)
    if person:
        columns = [{"name": t.name, "columns": t.columns, "rows": len(t.rows)} for t in tables]
        return Profile(fmt, columns, "yes", "possibly one row per person: not drafted"), encoding, tables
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
