"""The golden questions' second reading: a figure taken straight from the publisher's own file or API.

Independent of the adapters, the lake and staging on purpose, so a mistake of ours can't confirm itself: the parsing
here (JSON, CSV, a plain xlsx sheet, a file inside a zip) is its own. Only the transport is shared
(health_data_registry.fetch: HTTPS, public addresses, a size cap). A question may name only hosts its source's
catalog entry names. One request at a time, at the registry's own pace for a host; a file two cells name is
fetched once.

A `check` is a cell, a rate or a ratio:

    {"url", "format": "json"|"csv"|"xlsx", "match": {column: value}, "column",
     "member"?, "sheet"?, "header_row"?, "source_id"?}
    {"rate": {"count": <cell>, "population": <cell>, "per": 100000}}
    {"ratio": [<rate or cell>, <rate or cell>]}

`member` is the path of one file inside a zip at `url`; `format` is then that file's. `sheet` is the xlsx sheet's
name, or the name of the array inside a JSON object (without it the JSON is a list). `header_row` is the line that
names the columns, 1 the first (a CSV counts records, not text lines); 0, for xlsx only, means no usable line,
and the columns are named by their spreadsheet letters (A, B, ...). `source_id` names another
catalogued source whose hosts the cell is fetched from (a rate's population comes from Census). In each file
exactly one row must match, compared as text.
"""

from __future__ import annotations

import codecs
import csv
import io
import json
import re
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

from defusedxml import ElementTree

from health_data_registry.crawl import MIN_INTERVAL_S
from health_data_registry.fetch import FetchRefused, fetch
from health_data_registry.registry import Dataset, Registry

FORMATS = frozenset({"json", "csv", "xlsx"})
CELL_KEYS = frozenset({"url", "format", "match", "column"})
# Which optional key belongs to which formats.
CELL_OPTIONS = {
    "member": FORMATS,
    "source_id": FORMATS,
    "sheet": frozenset({"json", "xlsx"}),
    "header_row": frozenset({"csv", "xlsx"}),
}
# The most a file inside a zip (a member, or an xlsx part) may inflate to: the fetcher's own cap on a body.
MAX_PART_BYTES = 50_000_000
# How long one run may spend fetching. The workflow's job allows more, so a slow publisher ends in a summary and
# stored figures, never in a killed job.
BUDGET_S = 900.0
THOUSANDS = re.compile(r"-?\d{1,3}(,\d{3})+(\.\d+)?")
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

Get = Callable[[str, frozenset[str], float], bytes]
Row = Mapping[str, Any]


class BadCheck(ValueError):
    """A `check` that isn't written as the module docstring says."""


class Unreadable(Exception):
    """The publisher's figure could not be read; the message says why."""


def number(value: Any) -> Decimal | None:
    """`value` as an exact finite number, or None (a blank, a flag, a word, a true or false)."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    text = str(value).strip()
    if THOUSANDS.fullmatch(text):
        text = text.replace(",", "")
    try:
        got = Decimal(text)
    except InvalidOperation:
        return None
    return got if got.is_finite() else None


def source_hosts(ds: Dataset) -> frozenset[str]:
    """The hosts the source's catalog entry names: where it is fetched from and its landing page."""
    src = ds.entry.source
    named = (urlsplit(str(u)).hostname for u in (src.api_url, src.landing_url) if u)
    return frozenset((src.host, *(h.lower() for h in named if h)))


def cell_source(cell: Mapping[str, Any], own: Dataset, registry: Registry) -> Dataset:
    """The source whose hosts a cell is fetched from: the one it names, else the question's own."""
    if "source_id" not in cell:
        return own
    ds = next((d for d in registry if d.id == cell["source_id"]), None)
    if ds is None or not ds.entry.licence.redistribution:
        raise BadCheck(f"a cell's source_id {cell['source_id']} is not a catalogued open-licence source.")
    return ds


# ------------------------------------------------------------------------------------------------ the spec


def _cell_keys(cell: Any) -> None:
    if not isinstance(cell, dict):
        raise BadCheck("a cell must be an object.")
    names = set(cell)
    if unknown := sorted(names - CELL_KEYS - set(CELL_OPTIONS)):
        raise BadCheck(f"unknown key {', '.join(unknown)} in a cell.")
    if missing := sorted(CELL_KEYS - names):
        raise BadCheck(f"missing key {', '.join(missing)} in a cell.")
    if cell["format"] not in FORMATS:
        raise BadCheck(f"format must be one of {', '.join(sorted(FORMATS))}.")
    for key, formats in CELL_OPTIONS.items():
        if key in cell and cell["format"] not in formats:
            raise BadCheck(f"{key} does not apply to {cell['format']}.")
    lowest = 0 if cell["format"] == "xlsx" else 1
    header = cell.get("header_row", 1)
    if not (type(header) is int and header >= lowest):
        raise BadCheck(f"header_row must be a whole number, {lowest} or more, for {cell['format']}.")


def _cell_spec(cell: Any, own: Dataset, registry: Registry) -> None:
    _cell_keys(cell)
    if not (isinstance(cell["match"], dict) and cell["match"] and isinstance(cell["column"], str)):
        raise BadCheck("a cell needs a match of at least one column, and a column.")
    hosts = source_hosts(cell_source(cell, own, registry))
    url = cell["url"]
    parts = urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme != "https" or any(c.isspace() for c in url):
        raise BadCheck("a check url must be an https address.")
    if (parts.hostname or "") not in hosts:
        raise BadCheck(f"the host of {url} is not one the source's catalog entry names.")


def _part_spec(spec: Any, own: Dataset, registry: Registry) -> None:
    if not (isinstance(spec, dict) and set(spec) == {"rate"}):
        _cell_spec(spec, own, registry)
        return
    rate = spec["rate"]
    if not (isinstance(rate, dict) and set(rate) == {"count", "population", "per"}):
        raise BadCheck("a rate needs count, population and per, and nothing else.")
    if not (type(rate["per"]) in (int, float) and rate["per"] > 0):
        raise BadCheck("per must be a number above 0.")
    _cell_spec(rate["count"], own, registry)
    _cell_spec(rate["population"], own, registry)


def validate(spec: Any, own: Dataset, registry: Registry) -> bool:
    """Refuse a `check` not written as above (BadCheck); True when it computes a figure (a rate or a ratio)."""
    if isinstance(spec, dict) and set(spec) == {"ratio"}:
        parts = spec["ratio"]
        if not (isinstance(parts, list) and len(parts) == 2):
            raise BadCheck("a ratio takes two parts.")
        for part in parts:
            _part_spec(part, own, registry)
        return True
    _part_spec(spec, own, registry)
    return "rate" in spec


# ------------------------------------------------------------------------------------------------ parsing


def _inflated(zf: zipfile.ZipFile, path: str) -> bytes:
    """One file of a zip, read into memory and never past the cap; nothing is written out by its name."""
    if path not in zf.namelist():
        raise Unreadable(f"the publisher's zip has no file {path}.")
    with zf.open(path) as fh:
        data = fh.read(MAX_PART_BYTES + 1)
    if len(data) > MAX_PART_BYTES:
        raise Unreadable(f"{path} in the publisher's zip is too big to read.")
    return data


def _member(body: bytes, path: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(body)) as zf:
        return _inflated(zf, path)


def _json_rows(body: bytes, array: str | None) -> list[Row]:
    doc = json.loads(body)
    if array is not None:
        doc = doc.get(array) if isinstance(doc, dict) else None
    if not (isinstance(doc, list) and all(isinstance(r, dict) for r in doc)):
        raise Unreadable("the publisher's JSON is not a list of rows.")
    return doc


def _column_name(index: int) -> str:
    """The spreadsheet letter of a column: 0 is A, 26 is AA."""
    n, name = index + 1, ""
    while n:
        n, rest = divmod(n - 1, 26)
        name = chr(ord("A") + rest) + name
    return name


def _table_rows(grid: Sequence[Sequence[str]], header_row: int) -> list[Row]:
    """The rows under the header line (1 is the first), each by column name; 0: every row, by column letter."""
    if header_row > len(grid):
        raise Unreadable(f"the publisher's file has no header line {header_row}.")
    if header_row == 0:
        return [{_column_name(i): v for i, v in enumerate(row)} for row in grid]
    header = [h.strip() for h in grid[header_row - 1]]
    return [dict(zip(header, row, strict=False)) for row in grid[header_row:]]


def _csv_grid(body: bytes) -> list[list[str]]:
    body = body.removeprefix(codecs.BOM_UTF8)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("latin-1")  # some Census files
    return list(csv.reader(io.StringIO(text, newline="")))


def _xml(zf: zipfile.ZipFile, part: str) -> Any:
    return ElementTree.fromstring(_inflated(zf, part), forbid_dtd=True)


def _sheet_part(zf: zipfile.ZipFile, name: str | None) -> str:
    sheets = list(_xml(zf, "xl/workbook.xml").iter(f"{NS}sheet"))
    wanted = next((s for s in sheets if name is None or s.get("name") == name), None)
    if wanted is None:
        raise Unreadable(f"the publisher's workbook has no sheet {name}.")
    rels = {r.get("Id"): str(r.get("Target")) for r in _xml(zf, "xl/_rels/workbook.xml.rels")}
    target = rels[wanted.get(REL_ID)].lstrip("/")
    return target if target.startswith("xl/") else f"xl/{target}"


def _column_index(ref: str) -> int:
    n = 0
    for letter in ref.rstrip("0123456789"):
        n = n * 26 + ord(letter) - ord("A") + 1
    return n - 1


def _cell_text(cell: Any, shared: Sequence[str]) -> str:
    if cell.get("t") == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{NS}t"))
    value = str(cell.findtext(f"{NS}v") or "")
    if not value:
        return value
    if cell.get("t") == "s":
        return shared[int(value)]
    return _plain_number(value) if cell.get("t") in (None, "n") else value


def _plain_number(stored: str) -> str:
    """A numeric cell as a person reads it: the file may store 2022 as 2022.0, or 12.3 as 12.300000000000001."""
    real = float(stored)
    return str(int(real)) if real.is_integer() else repr(real)


def _xlsx_grid(body: bytes, sheet: str | None) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(body)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            items = _xml(zf, "xl/sharedStrings.xml").iter(f"{NS}si")
            shared = ["".join(t.text or "" for t in si.iter(f"{NS}t")) for si in items]
        grid: list[list[str]] = []
        for row in _xml(zf, _sheet_part(zf, sheet)).iter(f"{NS}row"):
            at = int(row.get("r", len(grid) + 1))
            grid += [[] for _ in range(at - len(grid))]
            cells = {_column_index(c.get("r")): _cell_text(c, shared) for c in row.iter(f"{NS}c")}
            grid[at - 1] = [cells.get(i, "") for i in range(max(cells, default=-1) + 1)]
    return grid


def rows_of(body: bytes, cell: Mapping[str, Any]) -> list[Row]:
    if "member" in cell:
        body = _member(body, cell["member"])
    if cell["format"] == "json":
        return _json_rows(body, cell.get("sheet"))
    grid = _csv_grid(body) if cell["format"] == "csv" else _xlsx_grid(body, cell.get("sheet"))
    return _table_rows(grid, int(cell.get("header_row", 1)))


def _matches(row: Row, wanted: Mapping[str, Any]) -> bool:
    return all(k in row and str(row[k]).strip() == str(v).strip() for k, v in wanted.items())


def pick(rows: Sequence[Row], cell: Mapping[str, Any]) -> Decimal:
    found = [r for r in rows if _matches(r, cell["match"])]
    if len(found) != 1:
        raise Unreadable(f"{len(found)} rows of the publisher's file match, not 1.")
    raw = found[0].get(cell["column"])
    got = number(raw)
    if got is None:
        said = "no such column or a blank" if raw is None else repr(str(raw)[:80])
        raise Unreadable(f"the publisher's column {cell['column']} holds no number ({said}).")
    return got


# ------------------------------------------------------------------------------------------------ reading


def _get(url: str, hosts: frozenset[str], max_seconds: float) -> bytes:
    return fetch(url, allowed_hosts=hosts, timeout=max_seconds).content


class Publisher:
    """Reads checks, one request at a time, waiting out a host's pace and keeping each file it read."""

    def __init__(
        self,
        registry: Registry,
        get: Get = _get,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_seconds: float = 120.0,
        budget_s: float = BUDGET_S,
    ) -> None:
        self._registry, self._get = registry, get
        self._sleep, self._clock, self._max_seconds = sleep, clock, max_seconds
        self._stop_at = clock() + budget_s
        self._asked: dict[str, float] = {}
        self._files: dict[str, bytes] = {}
        self._failed: dict[str, str] = {}  # why, by address, and by host for one that timed out

    def _file(self, url: str, ds: Dataset) -> bytes:
        """The file at `url`. A failed address, or a host that timed out, is not asked again."""
        host = str(urlsplit(url).hostname)
        if url in self._files:
            return self._files[url]
        if why := self._failed.get(url) or self._failed.get(host):
            raise Unreadable(why)
        self._wait(host, ds)
        try:
            self._files[url] = self._get(url, source_hosts(ds), self._max_seconds)
        except FetchRefused as e:
            why = f"the publisher's file was not fetched: {e.message}"
            self._failed[host if e.code == "timeout" else url] = why
            raise Unreadable(why) from None
        finally:
            self._asked[host] = self._clock()
        return self._files[url]

    def _wait(self, host: str, ds: Dataset) -> None:
        """Wait out the host's pace, unless this run's time for publishers is spent."""
        pace = max(MIN_INTERVAL_S, ds.entry.source.min_interval_s or 0.0)
        pause = max(0.0, self._asked[host] + pace - self._clock()) if host in self._asked else 0.0
        if self._clock() + pause >= self._stop_at:
            raise Unreadable("this run's time for reading publishers was spent; run record again.")
        if pause:
            self._sleep(pause)

    def _cell(self, cell: Mapping[str, Any], own: Dataset) -> Decimal:
        body = self._file(cell["url"], cell_source(cell, own, self._registry))
        try:
            return pick(rows_of(body, cell), cell)
        except Unreadable:
            raise
        except Exception as e:  # a damaged or unexpected file, whatever the parser calls it
            raise Unreadable(f"the publisher's file could not be parsed ({type(e).__name__}).") from None

    def read(self, spec: Mapping[str, Any], own: Dataset) -> Decimal:
        """The figure a validated `check` names."""
        if "ratio" in spec:
            top, bottom = (self.read(part, own) for part in spec["ratio"])
            return _divide(top, bottom)
        if "rate" in spec:
            rate = spec["rate"]
            count, population = self._cell(rate["count"], own), self._cell(rate["population"], own)
            return _divide(count, population) * Decimal(str(rate["per"]))
        return self._cell(spec, own)


def _divide(top: Decimal, bottom: Decimal) -> Decimal:
    if bottom == 0:
        raise Unreadable("the publisher's figure to divide by is 0.")
    return top / bottom
