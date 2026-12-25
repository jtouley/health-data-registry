"""One CSV file over HTTPS (e.g. the Census Bureau's keyless population estimate files on www2.census.gov).

No paging: the file is fetched once and its raw bytes are kept. Records are keyed by the file's own column
names, with every value kept as the published text. When the catalog entry declares `reshape.wide_to_long`,
a wide file (POPESTIMATE2020 ... POPESTIMATE2025) becomes one record per row and key (year): a structural
pivot of named columns that copies each value unchanged and computes nothing.
"""

from __future__ import annotations

import csv
import io
import itertools
import json
import re
from collections.abc import Iterator
from typing import Any, TextIO

from health_data_registry.adapters import Fetcher, Page, set_aside
from health_data_registry.registry import CatalogEntry, WideToLong
from health_data_registry.store import RawFetch

# Rows per page when a large file is parsed from disk.
CHUNK_ROWS = 50_000
_Chunk = tuple[list[dict[str, Any]], tuple[dict[str, str], ...]]


def _unreadable(entry: CatalogEntry, e: csv.Error) -> ValueError:
    """The csv module's own refusal (csv.Error is not a ValueError), as this module's. Its field limit is left as
    it is; the file was saved as sent before being read."""
    return ValueError(
        f"{entry.id}: the file couldn't be read as CSV ({e}), often a quote that is never closed. Open the saved "
        "file to see what the publisher sent."
    )


def _lines(entry: CatalogEntry, reader: csv.DictReader[str]) -> Iterator[dict[Any, Any]]:
    try:
        yield from reader
    except csv.Error as e:
        raise _unreadable(entry, e) from e


def _open(
    entry: CatalogEntry, text: TextIO, rejected: list[dict[str, str]]
) -> tuple[list[str], Iterator[dict[str, str] | None]]:
    reader = csv.DictReader(text)
    try:
        header = list(reader.fieldnames or [])
    except csv.Error as e:
        raise _unreadable(entry, e) from e
    if not header:
        raise ValueError(f"{entry.id}: the file has no header row")
    if len(set(header)) != len(header):
        raise ValueError(f"{entry.id}: the file repeats a column name")

    def rows() -> Iterator[dict[str, str] | None]:  # None: a line set aside, so a chunk counts lines
        for i, r in enumerate(_lines(entry, reader), start=2):
            if None in r or any(v is None for v in r.values()):
                # Where it is and why, never its values: a line with no column per value can't be read by the
                # person-level guard, and the saved file holds it as sent. The other lines are read.
                text_as_sent = json.dumps([*(v for k, v in r.items() if k is not None and v is not None),
                                           *(r.get(None) or [])])  # fmt: skip
                rejected.append(set_aside(text_as_sent, f"line {i} does not have one value per column"))
                yield None
                continue
            yield r

    return header, rows()


def read_rows(entry: CatalogEntry, content: bytes) -> tuple[list[str], list[dict[str, str]]]:
    """The header and the rows of the file, decoded with the encoding the catalog names."""
    rejected: list[dict[str, str]] = []
    header, rows = _open(entry, io.StringIO(content.decode(entry.source.encoding), newline=""), rejected)
    read = [r for r in rows if r is not None]
    if rejected:  # a strict read (drift checks, tests); a load keeps such lines aside instead (pages)
        raise ValueError(f"{entry.id}: {rejected[0]['reason']}")
    return header, read


def _keys(spec: WideToLong, header: list[str]) -> list[str]:
    """The keys (e.g. years) for which every stub has a column, in file order; refuses a ragged layout."""
    found: dict[str, set[str]] = {stub: set() for stub in spec.stubs}
    order: list[str] = []
    for col in header:
        for stub in spec.stubs:
            m = re.fullmatch(re.escape(stub) + f"({spec.key_pattern})", col)
            if m:
                found[stub].add(m.group(1))
                if m.group(1) not in order:
                    order.append(m.group(1))
    first = found[spec.stubs[0]]
    if not first:
        raise ValueError(f"no columns named {spec.stubs[0]}<key> in the file")
    if any(v != first for v in found.values()):
        raise ValueError("the stubs do not have the same keys, so the file can't be pivoted row for row")
    if spec.expected_keys and set(order) != set(spec.expected_keys):
        raise ValueError(
            f"the file has {spec.stubs[0]} columns for {', '.join(order)}, but its layout lists exactly "
            f"{', '.join(spec.expected_keys)}; a renamed, missing or extra column is not pivoted"
        )
    return order


def wide_to_long(spec: WideToLong, header: list[str], rows: list[dict[str, str]]) -> list[dict[str, str]]:
    missing = [c for c in spec.keep if c not in header]
    if missing:
        raise ValueError(f"the file no longer has the columns {', '.join(missing)}")
    if spec.key_field in header or spec.key_field in spec.stubs:
        raise ValueError(f"key_field {spec.key_field!r} would overwrite a column of the file")
    keys = _keys(spec, header)
    out: list[dict[str, str]] = []
    for r in rows:
        for k in keys:
            rec = {c: r[c] for c in spec.keep}
            rec[spec.key_field] = k
            for stub in spec.stubs:
                rec[stub] = r[f"{stub}{k}"]
            out.append(rec)
    return out


def records(entry: CatalogEntry, content: bytes) -> list[dict[str, Any]]:
    return _reshaped(entry, *read_rows(entry, content))


def _reshaped(entry: CatalogEntry, header: list[str], rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    if entry.source.reshape is None:
        return [dict(r) for r in rows]
    return [dict(r) for r in wide_to_long(entry.source.reshape.wide_to_long, header, rows)]


def pages(
    entry: CatalogEntry, fetcher: Fetcher, *, max_rows: int | None = None, fields: list[str] | None = None
) -> Iterator[Page]:
    raw = fetcher(entry.source.api_url)
    chunks = _chunks(entry, raw)
    if max_rows is not None:
        chunks = _first(chunks, max(0, max_rows))
    for recs, rejected in chunks:
        if fields:
            # Only the fields the contract reads are handed on; the raw bytes keep everything.
            keep = set(fields)
            recs = [{k: v for k, v in r.items() if k in keep} for r in recs]
        yield Page(fetch=raw, records=recs, rejected=rejected)


def _first(chunks: Iterator[_Chunk], left: int) -> Iterator[_Chunk]:
    """The chunks' first ``left`` records, one page at least."""
    for recs, rejected in chunks:
        yield recs[:left], rejected
        left -= len(recs[:left])
        if left <= 0:
            return


def _chunks(entry: CatalogEntry, raw: RawFetch) -> Iterator[_Chunk]:
    """The file's records and rejected lines: all at once, or CHUNK_ROWS rows at a time when it was left on disk."""
    path = raw.path
    opened = (
        io.StringIO(raw.content.decode(entry.source.encoding), newline="")
        if path is None
        else path.open(encoding=entry.source.encoding, newline="")
    )
    with opened as text:
        rejected: list[dict[str, str]] = []
        header, rows = _open(entry, text, rejected)
        size = None if path is None else CHUNK_ROWS
        while True:
            chunk = list(itertools.islice(rows, size))
            yield _reshaped(entry, header, [r for r in chunk if r is not None]), tuple(rejected)
            rejected.clear()
            if size is None or len(chunk) < size:
                return


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    """The field names the file serves today (after the declared pivot), for the contract drift check."""
    header, _rows = read_rows(entry, fetcher(entry.source.api_url).content)
    if entry.source.reshape is None:
        return set(header)
    spec = entry.source.reshape.wide_to_long
    _keys(spec, header)  # refuses when the year columns are gone or ragged
    return {c for c in spec.keep if c in header} | {spec.key_field, *spec.stubs}
