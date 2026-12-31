"""One CSV file over HTTPS (e.g. the Census Bureau's keyless population estimate files on www2.census.gov).

No paging: the file is fetched once and its raw bytes are kept. Records are keyed by the file's own column
names, with every value kept as the published text, in the file's own layout: a wide file
(POPESTIMATE2020 ... POPESTIMATE2025) is pivoted in staging (the wide_to_long extension), never here.
"""

from __future__ import annotations

import csv
import io
import itertools
import json
from collections.abc import Iterator
from typing import Any, TextIO

from health_data_registry.adapters import Fetcher, Page, set_aside
from health_data_registry.registry import CatalogEntry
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


def records(entry: CatalogEntry, content: bytes) -> list[dict[str, Any]]:
    return [dict(r) for r in read_rows(entry, content)[1]]


def pages(
    entry: CatalogEntry, fetcher: Fetcher, *, max_rows: int | None = None, fields: list[str] | None = None
) -> Iterator[Page]:
    raw = fetcher(entry.source.api_url)
    chunks = _chunks(entry, raw)
    # A source that staging reshapes gets every column: its raw records hold the file as sent, and the pivot's own
    # check then sees a year column the layout doesn't list and refuses it.
    if entry.source.extensions:
        fields = None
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
            yield [dict(r) for r in chunk if r is not None], tuple(rejected)
            rejected.clear()
            if size is None or len(chunk) < size:
                return


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    """The field names the file serves today, for the contract drift check."""
    header, _rows = read_rows(entry, fetcher(entry.source.api_url).content)
    return set(header)
