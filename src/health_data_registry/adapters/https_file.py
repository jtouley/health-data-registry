"""https_file adapter type: one file over HTTPS, csv or xlsx, alone, as one named member of a zip, or as several
named members of one zip that share one header (``zip_members``), read in the order named as one table.

The raw store keeps the downloaded file itself (the zip, not the extracted member); the manifest records the
member or members read and each one's own sha256. Records are keyed by the header row's labels (``header_row``, or
a ``locate`` extension such as header_row_finder), every value as stored: CSV text as written, and for xlsx the cell's stored
value with its number format beside it under ``<label> (number format)``, never the display string (xlsx.py).
Footer rows the config names (``skip_footer_rows``) are left out, and the number left out is recorded with the
file's provenance (``skipped_footer_rows``); nothing else is dropped, renamed or computed. Every column the file has
is handed on, not only the ones the contract reads (hard rule 15).
Every row carries its document's provenance (``document_url``, ``document_sha256``, ``document_retrieved_at``).

Refused rather than guessed: a file whose sha256 is not the pinned ``expected_sha256``, an empty or repeated
header label, a ``zip_members`` member whose header differs from the first's, a CSV line with the wrong number of
values, a merged cell in an xlsx header row, more rows than ``max_rows`` (all members together), and anything archive.py or xlsx.py refuses.
"""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import io
import json
from collections.abc import Iterator

from health_data_registry.adapters import DOCUMENT_FIELDS, Fetcher, LayoutError, Page, Read, with_document
from health_data_registry.adapters.archive import Caps, read_member, read_members
from health_data_registry.adapters.extensions import resolved
from health_data_registry.adapters.xlsx import merged_in_row, read_sheet
from health_data_registry.registry import CatalogEntry
from health_data_registry.source_config import HttpsFileConfig

FORMAT_SUFFIX = " (number format)"


def _caps(cfg: HttpsFileConfig) -> Caps:
    return Caps(cfg.max_uncompressed_bytes, cfg.max_ratio, cfg.max_members)


def _file_bytes(
    entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes
) -> tuple[list[tuple[str | None, bytes]], dict[str, str]]:
    """The file or files read, each with its zip member's path (None for a file read alone), and their provenance."""
    if cfg.zip_members is not None:
        datas = read_members(content, cfg.zip_members, _caps(cfg), container=cfg.format == "xlsx")
        return list(zip(cfg.zip_members, datas, strict=True)), {
            "zip_members": json.dumps(cfg.zip_members),
            # Its own key: member_sha256 is always one 64-hex digest (zip_member), never a JSON map.
            "member_sha256s": json.dumps(
                {m: hashlib.sha256(d).hexdigest() for m, d in zip(cfg.zip_members, datas, strict=True)}
            ),
        }
    if cfg.zip_member is None:
        return [(None, content)], {}
    data = read_member(content, cfg.zip_member, _caps(cfg), container=cfg.format == "xlsx")
    return [(cfg.zip_member, data)], {
        "zip_member": cfg.zip_member,
        "member_sha256": hashlib.sha256(data).hexdigest(),
    }


def _grid(
    where: str, cfg: HttpsFileConfig, data: bytes, caps: Caps
) -> tuple[list[list[str | None]], list[list[str]], list[str], int]:
    """Cell values, number formats (xlsx; empty for csv), merged ranges (xlsx) and the bytes inflated from an xlsx
    file's own container (0 for csv), read within ``caps``."""
    if cfg.format == "csv":
        try:
            text = data.decode(cfg.encoding)
        except UnicodeDecodeError as e:
            raise LayoutError(f"{where}: the file is not {cfg.encoding} text") from e
        rows: list[list[str | None]] = []
        for row in csv.reader(io.StringIO(text, newline="")):
            rows.append(list(row))
            if len(rows) > cfg.max_rows + cfg.header_row + cfg.skip_footer_rows:
                raise LayoutError(f"{where}: the file has more than {cfg.max_rows:,} rows")
        return rows, [], [], 0
    if cfg.sheet is None:  # the config model requires a sheet for xlsx
        raise ValueError(f"{where}: an xlsx file needs a sheet")
    cells, merged, inflated = read_sheet(
        data, cfg.sheet, caps, max_rows=cfg.max_rows + cfg.header_row + cfg.skip_footer_rows
    )
    return (
        [[c.value for c in r] for r in cells],
        [[c.number_format for c in r] for r in cells],
        merged,
        inflated,
    )


def _header_index(entry: CatalogEntry, cfg: HttpsFileConfig, grid: list[list[str | None]]) -> int:
    """The 0-based header row: ``header_row``, or the one ``locate`` extension's (the catalog allows one)."""
    found = resolved(entry.source.extensions, "locate")
    if not found:
        return cfg.header_row - 1
    ext, args = found[0]
    h = ext.run(args, [[c or "" for c in row] for row in grid]).header_row
    if not isinstance(h, int) or isinstance(h, bool) or not 0 <= h < len(grid):
        raise LayoutError(f"{entry.id}: extension {ext.name} named row {h!r}, which the file doesn't have")
    return h


def read_records(
    entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes
) -> tuple[list[str], list[dict[str, str | None]], dict[str, str]]:
    """The header labels, the records and the provenance of one downloaded file (all its named members, in order)."""
    files, provenance = _file_bytes(entry, cfg, content)
    header: list[str] = []
    records: list[dict[str, str | None]] = []
    skipped = 0
    # One inflate budget for every xlsx container read, so naming more members never multiplies the cap.
    budget = cfg.max_uncompressed_bytes
    for member, data in files:
        where = entry.id if member is None else f"{entry.id} ({member})"
        caps = dataclasses.replace(_caps(cfg), max_uncompressed_bytes=budget)
        got, recs, skip, inflated = _table(where, entry, cfg, data, caps)
        budget -= inflated
        if header and got != header:
            raise LayoutError(
                f"{where}: the header row differs from the first member's ({', '.join(header)})"
            )
        header = got
        skipped += skip
        records.extend(recs)
        if len(records) > cfg.max_rows:
            raise LayoutError(
                f"{entry.id}: the files named in zip_members have more than {cfg.max_rows:,} rows together"
            )
    if cfg.skip_footer_rows:
        provenance = {**provenance, "skipped_footer_rows": str(skipped)}
    return header, records, provenance


def _table(
    where: str, entry: CatalogEntry, cfg: HttpsFileConfig, data: bytes, caps: Caps
) -> tuple[list[str], list[dict[str, str | None]], int, int]:
    """One file's header labels, records, the number of footer rows left out, and the bytes its xlsx container
    inflated."""
    grid, formats, merged, inflated = _grid(where, cfg, data, caps)
    h = _header_index(entry, cfg, grid)
    if h >= len(grid):
        raise LayoutError(f"{where}: the file has no row {h + 1} to read its header from")
    if merged_in_row(merged, h):
        raise LayoutError(f"{where}: the header row has merged cells ({', '.join(merged_in_row(merged, h))})")
    header = [(c or "").strip() for c in grid[h]]
    while header and not header[-1]:
        header.pop()  # trailing empty cells after the last label
    if not header or any(not label for label in header):
        raise LayoutError(f"{where}: the header row has an empty label")
    if len(set(header)) != len(header):
        raise LayoutError(f"{where}: the header row repeats a label")
    end = len(grid) - cfg.skip_footer_rows
    skipped = min(cfg.skip_footer_rows, max(0, len(grid) - h - 1))
    body = range(h + 1, end)
    if len(body) > cfg.max_rows:
        raise LayoutError(f"{where}: the file has more than {cfg.max_rows:,} rows")
    records: list[dict[str, str | None]] = []
    for i in body:
        row = grid[i]
        if cfg.format == "csv" and len(row) != len(grid[h]):
            raise LayoutError(f"{where}: line {i + 1} does not have one value per column")
        if any(v not in (None, "") for v in row[len(header) :]):
            raise LayoutError(f"{where}: row {i + 1} has a value past the last labelled column")
        rec = {label: row[j] if j < len(row) else None for j, label in enumerate(header)}
        if cfg.format == "xlsx":
            fmts = formats[i]
            rec.update(
                {
                    label + FORMAT_SUFFIX: fmts[j] if j < len(fmts) else "General"
                    for j, label in enumerate(header)
                }
            )
        records.append(rec)
    return header, records, skipped, inflated


def _download(read_entry: CatalogEntry, cfg: HttpsFileConfig, get: Fetcher) -> tuple[bytes, Page]:
    raw = get(read_entry.source.api_url)
    if cfg.expected_sha256 is not None and raw.sha256 != cfg.expected_sha256:
        raise LayoutError(
            f"{read_entry.id}: the publisher's file changed (sha256 {raw.sha256[:12]}..., not the pinned "
            f"{cfg.expected_sha256[:12]}...); a maintainer reviews it before it is read"
        )
    return raw.content, Page(fetch=raw, records=[])


def pages(read: Read) -> Iterator[Page]:
    cfg: HttpsFileConfig = read.config
    content, page = _download(read.entry, cfg, read.get)
    header, recs, provenance = read_records(read.entry, cfg, content)
    if read.max_rows is not None:
        recs = recs[: max(0, read.max_rows)]
    yield Page(fetch=page.fetch, records=with_document(recs, page.fetch), provenance=provenance)


def publisher_fields(entry: CatalogEntry, get: Fetcher) -> set[str]:
    cfg = entry.source.config()
    if not isinstance(cfg, HttpsFileConfig):  # registered for https_file only
        raise TypeError(f"{entry.id}: read as {entry.source.kind}, not https_file")
    content, _page = _download(entry, cfg, get)
    header, _recs, _prov = read_records(entry, cfg, content)
    formats = {h + FORMAT_SUFFIX for h in header} if cfg.format == "xlsx" else set()
    return set(header) | formats | set(DOCUMENT_FIELDS)
