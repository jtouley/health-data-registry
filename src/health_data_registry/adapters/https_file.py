"""https_file adapter type: one file over HTTPS, csv or xlsx, alone or as one named member of a zip.

The raw store keeps the downloaded file itself (the zip, not the extracted member); the manifest records the
member read and its own sha256. Records are keyed by the header row's labels (``header_row``, or a ``locate``
extension such as header_row_finder), every value as stored: CSV text as written, and for xlsx the cell's stored
value with its number format beside it under ``<label> (number format)``, never the display string (xlsx.py).
Footer rows the config names (``skip_footer_rows``) are left out, and the number left out is recorded with the
file's provenance (``skipped_footer_rows``); nothing else is dropped, renamed or computed. Every column the file has
is handed on, not only the ones the contract reads (hard rule 15).
Every row carries its document's provenance (``document_url``, ``document_sha256``, ``document_retrieved_at``).

A source whose download answers only a POST declares its request in the config (``request``, ADR 0021). The core
sends every declared body to the source's own ``api_url`` in declared order; this reader never holds or picks one,
and reads each answer as its own file and page, with its own provenance (the method, the body's index and sha256).

A source whose file's link changes with each release names a ``resolve`` extension (metastore_url): the catalog's
``api_url`` is then the dataset's metadata, fetched and kept as a page of its own, and the file read is the link the
extension returns from it. That link, and every redirect from it, must be on the entry's own hosts and match one of
its ``scope_paths`` whole (paths under ``api_url`` or ``landing_url`` don't count for it), checked before each
request; the getter follows no redirect for such a source, so each hop comes back here. A resolve extension without
``scope_paths``, or beside a declared request, is refused when the catalog loads. The manifest names the metadata the
link came from (``resolved_from`` and its sha256), after the file itself.

Refused rather than guessed: a file whose sha256 is not the pinned ``expected_sha256``, an empty or repeated
header label, a CSV line with the wrong number of values, a merged cell in an xlsx header row, more rows than
``max_rows``, and anything archive.py or xlsx.py refuses.
"""

from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Iterator
from urllib.parse import unquote, urlsplit

from health_data_registry.access import ScopeRefused, normalise, redact_url
from health_data_registry.adapters import (
    DOCUMENT_FIELDS,
    Fetcher,
    LayoutError,
    Page,
    Read,
    Scoped,
    with_document,
)
from health_data_registry.adapters.archive import Caps, read_member
from health_data_registry.adapters.extensions import resolved
from health_data_registry.adapters.xlsx import merged_in_row, read_sheet
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import CatalogEntry
from health_data_registry.source_config import HttpsFileConfig, match_whole
from health_data_registry.store import RawFetch

FORMAT_SUFFIX = " (number format)"


def _caps(cfg: HttpsFileConfig) -> Caps:
    return Caps(cfg.max_uncompressed_bytes, cfg.max_ratio, cfg.max_members)


def _file_bytes(entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes) -> tuple[bytes, dict[str, str]]:
    if cfg.zip_member is None:
        return content, {}
    data = read_member(content, cfg.zip_member, _caps(cfg), container=cfg.format == "xlsx")
    return data, {"zip_member": cfg.zip_member, "member_sha256": hashlib.sha256(data).hexdigest()}


def _grid(
    entry: CatalogEntry, cfg: HttpsFileConfig, data: bytes
) -> tuple[list[list[str | None]], list[list[str]], list[str]]:
    """Cell values, number formats (xlsx; empty for csv) and merged ranges (xlsx)."""
    if cfg.format == "csv":
        try:
            text = data.decode(cfg.encoding)
        except UnicodeDecodeError as e:
            raise LayoutError(f"{entry.id}: the file is not {cfg.encoding} text") from e
        rows: list[list[str | None]] = []
        for row in csv.reader(io.StringIO(text, newline="")):
            rows.append(list(row))
            if len(rows) > cfg.max_rows + cfg.header_row + cfg.skip_footer_rows:
                raise LayoutError(f"{entry.id}: the file has more than {cfg.max_rows:,} rows")
        return rows, [], []
    if cfg.sheet is None:  # the config model requires a sheet for xlsx
        raise ValueError(f"{entry.id}: an xlsx file needs a sheet")
    cells, merged = read_sheet(
        data, cfg.sheet, _caps(cfg), max_rows=cfg.max_rows + cfg.header_row + cfg.skip_footer_rows
    )
    return [[c.value for c in r] for r in cells], [[c.number_format for c in r] for r in cells], merged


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
    """The header labels, the records and the provenance of one downloaded file."""
    data, provenance = _file_bytes(entry, cfg, content)
    grid, formats, merged = _grid(entry, cfg, data)
    h = _header_index(entry, cfg, grid)
    if h >= len(grid):
        raise LayoutError(f"{entry.id}: the file has no row {h + 1} to read its header from")
    if merged_in_row(merged, h):
        raise LayoutError(
            f"{entry.id}: the header row has merged cells ({', '.join(merged_in_row(merged, h))})"
        )
    header = [(c or "").strip() for c in grid[h]]
    while header and not header[-1]:
        header.pop()  # trailing empty cells after the last label
    if not header or any(not label for label in header):
        raise LayoutError(f"{entry.id}: the header row has an empty label")
    if len(set(header)) != len(header):
        raise LayoutError(f"{entry.id}: the header row repeats a label")
    end = len(grid) - cfg.skip_footer_rows
    if cfg.skip_footer_rows:
        provenance = {
            **provenance,
            "skipped_footer_rows": str(min(cfg.skip_footer_rows, max(0, len(grid) - h - 1))),
        }
    body = range(h + 1, end)
    if len(body) > cfg.max_rows:
        raise LayoutError(f"{entry.id}: the file has more than {cfg.max_rows:,} rows")
    records: list[dict[str, str | None]] = []
    for i in body:
        row = grid[i]
        if cfg.format == "csv" and len(row) != len(grid[h]):
            raise LayoutError(f"{entry.id}: line {i + 1} does not have one value per column")
        if any(v not in (None, "") for v in row[len(header) :]):
            raise LayoutError(f"{entry.id}: row {i + 1} has a value past the last labelled column")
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
    return header, records, provenance


MAX_HOPS = (
    3  # redirects followed for a resolving source's metadata or file, each a request checked on its own
)


def _resolver_scope(entry: CatalogEntry, url: str) -> bool:
    """Is ``url`` on the entry's own hosts with a path one of its ``scope_paths`` matches whole? Stricter than
    access.in_scope, which also allows any path under ``api_url`` or ``landing_url``: a link publisher metadata names
    is held to the declared paths alone."""
    try:
        parts = urlsplit(normalise(url))
    except ScopeRefused:
        return False
    path = unquote(parts.path)
    return parts.hostname in entry.source.hosts and any(
        match_whole(p, path) for p in entry.source.scope_paths
    )


def _following(entry: CatalogEntry, get: Fetcher, url: str, *, strict: bool) -> RawFetch:
    """``url`` for a resolving source, whose getter follows no redirect: each hop is checked here before it is
    asked for, against the whole scope (the metadata) or ``scope_paths`` alone (``strict``, the resolved file)."""
    for _hop in range(MAX_HOPS + 1):
        if strict and not _resolver_scope(entry, url):
            raise ScopeRefused(
                f"{redact_url(url)} is outside what the catalog entry {entry.id} may read (its own hosts and "
                "declared paths), so it was not fetched"
            )
        try:
            return get(url)
        except FetchRefused as e:
            if e.code != "too_many_redirects" or e.location is None:
                raise
            url = e.location
    raise LayoutError(f"{entry.id}: the publisher redirected more than {MAX_HOPS} times")


def _resolved_file(read_entry: CatalogEntry, get: Fetcher) -> tuple[RawFetch, Page] | None:
    """The file a ``resolve`` extension (the catalog allows one) names in the metadata fetched at ``api_url``, and
    that metadata as a page of its own (no records); None when the source names no resolve extension.

    ``get`` is the source's scoped getter (adapters.scoped); the resolved link is also held to ``scope_paths`` alone,
    hop by hop, when it is fetched (``_following``).
    """
    found = resolved(read_entry.source.extensions, "resolve")
    if not found:
        return None
    ext, args = found[0]
    index = _following(read_entry, get, read_entry.source.api_url, strict=False)
    link = ext.run(args, index.content, index.url)
    if not isinstance(link, str):
        raise LayoutError(f"{read_entry.id}: extension {ext.name} gave no link to read")
    return _following(read_entry, get, link, strict=True), Page(fetch=index, records=[])


def _downloads(
    read_entry: CatalogEntry, cfg: HttpsFileConfig, get: Fetcher
) -> Iterator[tuple[bytes, Page, Page | None]]:
    """Each file the source serves: one GET of its api_url, the one file a resolve extension names (with the
    metadata page it was read from), or one answer per declared request body."""
    if cfg.request is None:
        found = _resolved_file(read_entry, get)
        if found is not None:
            raw, index = found
            yield (*_checked(read_entry, cfg, raw), index)
            return
        yield (*_checked(read_entry, cfg, get(read_entry.source.api_url)), None)
        return
    if not isinstance(get, Scoped):
        raise LayoutError(f"{read_entry.id}: its declared request is sent only through the scoped getter")
    for raw in get.declared():  # one fetch per declared body, in declared order (ADR 0021)
        yield (*_checked(read_entry, cfg, raw), None)


def _checked(read_entry: CatalogEntry, cfg: HttpsFileConfig, raw: RawFetch) -> tuple[bytes, Page]:
    if cfg.expected_sha256 is not None and raw.sha256 != cfg.expected_sha256:
        raise LayoutError(
            f"{read_entry.id}: the publisher's file changed (sha256 {raw.sha256[:12]}..., not the pinned "
            f"{cfg.expected_sha256[:12]}...); a maintainer reviews it before it is read"
        )
    return raw.content, Page(fetch=raw, records=[])


def _answers(
    entry: CatalogEntry, cfg: HttpsFileConfig, get: Fetcher
) -> Iterator[tuple[list[str], list[dict[str, str | None]], dict[str, str], Page, Page | None]]:
    """Each file read, refusing what several declared answers (ADR 0021) can't be together: a header unlike the
    first answer's (a column one answer lacks would load as empty for its rows), two answers with the same bytes and
    rows (the same rows twice), or more rows in all than ``max_rows``."""
    first: list[str] | None = None
    seen: dict[str, int] = {}
    total = 0
    for content, page, index in _downloads(entry, cfg, get):
        header, recs, provenance = read_records(entry, cfg, content)
        if index is not None:
            # The metadata the link was read from, named in the provenance; its own page follows the file's.
            provenance = {
                **provenance,
                "resolved_from": redact_url(index.fetch.url),
                "resolved_from_sha256": index.fetch.sha256,
            }
        n = page.fetch.request_index
        which = f"the answer to request body {n + 1}" if n is not None else "the file"
        if first is None:
            first = header
        elif header != first:
            raise LayoutError(
                f"{entry.id}: {which} has the header {header!r}, not the first answer's {first!r}; every declared "
                "body is read as one layout"
            )
        if recs and page.fetch.sha256 in seen:
            raise LayoutError(
                f"{entry.id}: {which} is byte for byte the answer to request body {seen[page.fetch.sha256] + 1}, so "
                "its rows would load twice; the publisher may have ignored the request"
            )
        if n is not None:
            seen[page.fetch.sha256] = n
        total += len(recs)
        if total > cfg.max_rows:
            raise LayoutError(f"{entry.id}: the declared answers hold more than {cfg.max_rows:,} rows in all")
        yield header, recs, provenance, page, index


def pages(read: Read) -> Iterator[Page]:
    cfg: HttpsFileConfig = read.config
    left = read.max_rows
    for _header, recs, provenance, page, index in _answers(read.entry, cfg, read.get):
        if left is not None:
            recs = recs[: max(0, left)]
            left -= len(recs)
        # The file first, so provenance lists the document the rows came from ahead of the metadata that named it.
        yield Page(fetch=page.fetch, records=with_document(recs, page.fetch), provenance=provenance)
        if index is not None:
            yield index  # raw bytes kept, no records
        if left is not None and left <= 0:
            return


def publisher_fields(entry: CatalogEntry, get: Fetcher) -> set[str]:
    cfg = entry.source.config()
    if not isinstance(cfg, HttpsFileConfig):  # registered for https_file only
        raise TypeError(f"{entry.id}: read as {entry.source.kind}, not https_file")
    # Every declared answer is read, so a body whose layout differs from the first's is refused here too (ADR 0021).
    headers = [header for header, _recs, _prov, _page, _index in _answers(entry, cfg, get)]
    header = headers[0]
    formats = {h + FORMAT_SUFFIX for h in header} if cfg.format == "xlsx" else set()
    return set(header) | formats | set(DOCUMENT_FIELDS)
