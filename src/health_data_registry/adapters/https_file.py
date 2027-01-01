"""https_file adapter type: one file over HTTPS, csv or xlsx, alone, as one named member of a zip, or as several
named members of one zip that share one header (``zip_members``), read in the order named as one table; or a JSON
document whose named top-level arrays hold the records, alone or one document per year (``query_years``).

The raw store keeps the downloaded file itself (the zip, not the extracted member); the manifest records the
member or members read and each one's own sha256. Records are keyed by the header row's labels (``header_row``, or
a ``locate`` extension such as header_row_finder), every value as stored: CSV text as written, and for xlsx the cell's stored
value with its number format beside it under ``<label> (number format)``, never the display string (xlsx.py).
A header printed over several rows reads as one label per column (``header_rows_above``: the cells above the
header row joined to it, a merged cell's text in every column it spans, and a column with no header-row cell
refused); ``join_header_line_breaks`` reads a line break inside a label as a space. Footer rows the config names (``skip_footer_rows``) are left out, and the number left out is recorded
with the file's provenance (``skipped_footer_rows``); ``footer_first_row`` checks that the first one left out is
the row the publisher's footer starts with. Two opt-in metadata fields: ``row_field``, each record's
1-based row number (a csv's record number as parsed), and ``printed_fields``, a value the file prints above its
header (a title's year), read by a catalogued one-group pattern or refused. A file whose rows are grouped under
headings ('Sex', then 'Male' and 'Female') declares them in ``section_rows``, up to three levels: a heading row (text
in the first column, blanks or spaces in every other labelled column) is not a record, and each record below it
carries its text, as stored, under that level's field, up to the next heading of that level or an outer one. Its
text must match exactly one level's pattern, so a row whose figures are all blank reads as a heading and is refused
rather than loaded or dropped (the patterns list the headings literally, never a catch-all), and a row reading as a
heading but with figures beside it is refused rather than loaded under the heading above it. Each heading row read
is recorded with the file's provenance (``heading_rows``). A heading is kept on every row below it, a total row printed after the last section
included, so the contract, not the adapter, says which rows are totals. A column the file prints with no label (its
row labels) is kept under the name ``label_column`` gives it; a label printed there refuses the file. Nothing else
is dropped, renamed or computed. Every column the file has is handed on, not only the ones the contract reads (hard rule 15).
Every row carries its document's provenance (``document_url``, ``document_sha256``, ``document_retrieved_at``).

With ``member_field`` beside ``zip_members``, each member is instead read with its own header, in declared
order, as one table: each record carries the member's path under ``member_field`` (metadata declared in the
catalog and the contract), a column one member lacks is absent from its rows, and the manifest records each
member's path and sha256 (and its footer and heading rows), numbered from 1.

A JSON document's records are the objects of the arrays the config names (``json_records.arrays``), keyed by the
publisher's own field names, every number as the exact text the document holds (never re-read through a float),
``true``/``false`` as that text and ``null`` as empty. The adapter adds two kinds of metadata to each record, both
declared in the catalog: the name of the array it came from (``array_field``) and the top-level values the document
prints once for all its arrays (``document_fields``, such as the year a summary is for). With ``query_years``, each
year is its own request and raw fetch, and a document that states a different year than the one asked
(``echo_field``) is refused.

A source whose download answers only a POST declares its request in the config (``request``, ADR 0021). The core
sends every declared body to the source's own ``api_url`` in declared order; this reader never holds or picks one,
and reads each answer as its own file and page, with its own provenance (the method, the body's index and sha256).
An answer with no rows is named in the manifest too: ``empty_answer_body_<n>`` (the body's number, from 1) holds
that answer's sha256.

A source whose file's link changes with each release names a ``resolve`` extension (metastore_url): the catalog's
``api_url`` is then the dataset's metadata, fetched and kept as a page of its own, and the file read is the link the
extension returns from it. That link, and every redirect from it, must be on the entry's own hosts and match one of
its ``scope_paths`` whole (paths under ``api_url`` or ``landing_url`` don't count for it), checked before each
request; the getter follows no redirect for such a source, so each hop comes back here. A resolve extension without
``scope_paths``, or beside a declared request, is refused when the catalog loads. The manifest names the metadata the
link came from (``resolved_from`` and its sha256), after the file itself.

Two settings serve a publisher of report workbooks. ``linked`` reads the files a page links by their link text,
one per place, listing any that can't be read and loading the rest. ``cells`` reads a report sheet that isn't a
table as one record per filled cell, so no layout is assumed at load.

Refused rather than guessed: a file whose sha256 is not the pinned ``expected_sha256``, an empty or repeated
header label, a ``zip_members`` member whose header differs from the first's (without ``member_field``) or
spells a label as an earlier member's does but in another case (with it), a CSV line with the wrong number of
values, a merged cell in an xlsx header row, more rows than ``max_rows`` (all members together), and anything
archive.py or xlsx.py refuses; for JSON, a document that is not UTF-8 JSON, larger than
``max_document_bytes`` or too deeply nested, a repeated or blank key at any level (``json.loads`` would keep only
the last value of a repeated key), a named array or document field that is missing, empty or of the wrong kind, a
record holding an object or a list, a publisher field named like one the adapter adds, and more than ``max_rows``
records across all of a source's documents together.
"""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import io
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from health_data_registry.access import ScopeRefused, in_scope, normalise, redact_url
from health_data_registry.adapters import (
    DOCUMENT_FIELDS,
    Fetcher,
    GuardTable,
    LayoutError,
    Page,
    Read,
    Scoped,
    parse_page,
    resolve_file,
    set_aside,
    with_document,
)
from health_data_registry.adapters.archive import Caps, read_member, read_members
from health_data_registry.adapters.extensions import resolved
from health_data_registry.adapters.html import Element
from health_data_registry.adapters.row_guard import is_identifier
from health_data_registry.adapters.xlsx import (
    SheetTooLong,
    merged_in_row,
    merged_origins,
    only_sheet,
    read_sheet,
    visible_sheets,
)
from health_data_registry.registry import CatalogEntry
from health_data_registry.source_config import (
    CELL_FIELDS,
    FORMAT_SUFFIX,
    HttpsFileConfig,
    JsonRecords,
    LabelColumn,
    LinkedFiles,
    match_whole,
)
from health_data_registry.store import RawFetch


def _caps(cfg: HttpsFileConfig) -> Caps:
    return Caps(cfg.max_uncompressed_bytes, cfg.max_ratio, cfg.max_members)


def _file_bytes(
    entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes
) -> tuple[list[tuple[str | None, bytes]], dict[str, str]]:
    """The file or files read, each with its zip member's path (None for a file read alone), and their provenance.
    Every member of ``zip_members`` is read through one archive (archive.read_members), so its caps count them
    together. With ``member_field``, read_records numbers each member's provenance itself."""
    if cfg.zip_members is not None:
        datas = read_members(content, cfg.zip_members, _caps(cfg), container=cfg.format == "xlsx")
        files: list[tuple[str | None, bytes]] = list(zip(cfg.zip_members, datas, strict=True))
        if cfg.member_field is not None:
            return files, {}
        return files, {
            "zip_members": json.dumps(cfg.zip_members),
            # Its own key: member_sha256 is one 64-hex digest a read (zip_member), never a JSON map; where several
            # declared answers differ, the manifest lists each one (adapters.merge_provenance).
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


class _TooManyRows(LayoutError):
    """A file holds more body rows than the reader was allowed (``max_rows``, or what is left of it)."""


def _csv_rows(where: str, cfg: HttpsFileConfig, text: str, limit: int) -> list[list[str | None]]:
    rows: list[list[str | None]] = []
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=cfg.delimiter):
            rows.append(list(row))
            if len(rows) > limit + cfg.header_row + cfg.skip_footer_rows:
                raise _TooManyRows(f"{where}: the file has more than {limit:,} rows")
    except csv.Error as e:  # a value past the csv module's size limit, as an unclosed quote makes one
        raise LayoutError(
            f"{where}: line {len(rows) + 1} can't be read as csv (a value may be too long, or a quote left open), "
            "so nothing was read; a maintainer checks the publisher's file"
        ) from e
    return rows


def _grid(
    where: str, cfg: HttpsFileConfig, data: bytes, caps: Caps, limit: int
) -> tuple[list[list[str | None]], list[list[str]], list[str], int]:
    """Cell values, number formats (xlsx; empty for csv), merged ranges (xlsx) and the bytes inflated from an xlsx
    file's own container (0 for csv), read within ``caps`` and with at most ``limit`` rows below the header (refused
    past that)."""
    if cfg.format == "csv":
        try:
            text = data.decode(cfg.encoding)
        except UnicodeDecodeError as e:
            raise LayoutError(f"{where}: the file is not {cfg.encoding} text") from e
        return _csv_rows(where, cfg, text, limit), [], [], 0
    if cfg.sheet is None:  # the config model requires a sheet for xlsx
        raise ValueError(f"{where}: an xlsx file needs a sheet")
    try:
        cells, merged, inflated = read_sheet(
            data, cfg.sheet, caps, max_rows=limit + cfg.header_row + cfg.skip_footer_rows
        )
    except SheetTooLong as e:
        raise _TooManyRows(f"{where}: {e}") from e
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


def _one_line(run: re.Match[str]) -> str:
    """One run of white space in a header label: one space when it holds a line break, else as it is."""
    return " " if "\n" in run[0] or "\r" in run[0] else run[0]


def _labels(
    entry: CatalogEntry, cfg: HttpsFileConfig, grid: list[list[str | None]], merged: list[str], h: int
) -> list[str]:
    """Each column's label: its header-row cell, or with ``header_rows_above``, its cells in those rows and the header
    row, top to bottom, each trimmed, the empty ones left out, joined by ``header_separator``. A merged cell above the
    header row gives its text to every column it spans, once, in the merged range's own first row; a range that
    starts above those rows gives none. The header row itself never has a merged cell (refused above), and a column
    whose header-row cell is empty is refused, so each label ends in the column's own cell."""
    top = h - cfg.header_rows_above
    if top < 0:
        raise LayoutError(f"{entry.id}: the file has no {cfg.header_rows_above} rows above its header row")
    width = max((len(grid[r]) for r in range(top, h + 1)), default=0)
    origins = merged_origins(merged, range(top, h), width)

    def cell(r: int, j: int) -> str:
        r0, c0 = origins.get((r, j), (r, j))
        if r0 != r:  # a lower row of a merged range, or a range begun above the rows the config names
            return ""
        row = grid[r]
        text = (row[c0] or "").strip() if c0 < len(row) else ""
        return re.sub(r"\s+", _one_line, text) if cfg.join_header_line_breaks else text

    labels = []
    for j in range(width):
        parts = [cell(r, j) for r in range(top, h + 1)]
        labels.append(cfg.header_separator.join(p for p in parts if p) if parts[-1] else "")
    return labels


def _printed(entry: CatalogEntry, grid: list[list[str | None]], h: int, row: int, pattern: str) -> str:
    """The one group of ``pattern`` matched whole against the first non-empty cell of 1-based ``row``, above the
    header; refused when the row is not above the header, is empty, or does not match."""
    if not 1 <= row <= h:
        raise LayoutError(f"{entry.id}: printed row {row} is not above the header row")
    text = next(((c or "").strip() for c in grid[row - 1] if (c or "").strip()), "")
    found = match_whole(pattern, text)
    if found is None:
        raise LayoutError(f"{entry.id}: row {row} does not read as its catalogued pattern ({text[:80]!r})")
    return str(found.group(1))


def _check_footer(where: str, cfg: HttpsFileConfig, grid: list[list[str | None]], h: int) -> None:
    """The first row ``skip_footer_rows`` leaves out reads as ``footer_first_row`` says (its first non-empty cell's
    text, '' for a blank row); any other row there, or a file too short to hold the footer, is a changed layout."""
    if cfg.footer_first_row is None:
        return
    end = len(grid) - cfg.skip_footer_rows
    if end <= h:
        raise LayoutError(f"{where}: the file is too short to hold its {cfg.skip_footer_rows} footer rows")
    text = next(((c or "").strip() for c in grid[end] if (c or "").strip()), "")
    if match_whole(cfg.footer_first_row, text) is None:
        raise LayoutError(
            f"{where}: row {end + 1}, the first of the {cfg.skip_footer_rows} footer rows left out, reads "
            f"{text[:80]!r}, not as the catalog describes it; the footer may have changed length, so nothing was "
            "read; a maintainer checks the file's last rows"
        )


def _label_column(
    entry: CatalogEntry,
    cfg: HttpsFileConfig,
    spec: LabelColumn,
    header: list[str],
    grid: list[list[str | None]],
    h: int,
) -> list[str]:
    """The header with the catalog's name for the column the file prints no label over; a label there now, in the
    header row or any row above it the config reads, or no such column, is refused as a changed layout."""
    j = spec.column - 1
    if j >= len(header):
        raise LayoutError(f"{entry.id}: the file has no labelled column after column {spec.column}")
    above = [
        text
        for r in range(h - cfg.header_rows_above, h)
        if j < len(grid[r]) and (text := (grid[r][j] or "").strip())
    ]
    if above:
        raise LayoutError(
            f"{entry.id}: column {spec.column} is labelled {above[0][:80]!r} above its header row, not unlabelled "
            "as the catalog reads it"
        )
    if header[j]:
        raise LayoutError(
            f"{entry.id}: column {spec.column} is labelled {header[j][:80]!r}, not unlabelled as the catalog reads it"
        )
    if spec.field.casefold() in {label.casefold() for label in header}:
        # DuckDB reads names ignoring case, so the name would collide with the file's own label in dbt.
        raise LayoutError(f"{entry.id}: label_column's name {spec.field!r} is already a column of the file")
    return [*header[:j], spec.field, *header[j + 1 :]]


def _heading_text(row: list[str | None], width: int) -> str | None:
    """A heading row's text: its first cell's text as stored, when that cell holds text and every other labelled
    cell is empty or spaces only; None for any other row."""
    first = row[0] if row else None
    if first is None or not first.strip():
        return None
    if any(v is not None and v.strip() for v in row[1:width]):
        return None
    return first


def _level(entry: CatalogEntry, cfg: HttpsFileConfig, text: str, i: int) -> int:
    """The one level whose pattern matches the heading whole; none or two refused."""
    hits = [k for k, lv in enumerate(cfg.section_rows) if match_whole(lv.pattern, text) is not None]
    if len(hits) != 1:
        which = "no heading level" if not hits else "more than one heading level"
        raise LayoutError(
            f"{entry.id}: row {i + 1} reads as a heading, {text[:80]!r}, and matches {which} the catalog describes"
        )
    return hits[0]


def read_records(
    entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes
) -> tuple[list[str], list[dict[str, str | None]], dict[str, str]]:
    """The header labels, the records and the provenance of one downloaded file (all its named members, in order).

    Without ``member_field``, every member of ``zip_members`` has the first one's header. With it, each member has its
    own header, the labels unioned in first-seen order, and every record carries its member's path under
    ``member_field``; the provenance numbers each member from 1 (its path, its own sha256, the footer rows left out
    of it and its heading rows). Either way ``max_rows`` caps the members together: each member is read with the rows the earlier ones
    left, so no read passes the cap, and one inflate budget covers every xlsx container read."""
    files, provenance = _file_bytes(entry, cfg, content)
    field = cfg.member_field
    header: list[str] = []
    records: list[dict[str, str | None]] = []
    skipped = 0
    heading_rows: list[str] = []  # each heading row read, recorded with the file's provenance (section_rows)
    # One inflate budget for every xlsx container read, so naming more members never multiplies the cap.
    budget = cfg.max_uncompressed_bytes
    for i, (member, data) in enumerate(files, start=1):
        where = entry.id if member is None else f"{entry.id} ({member})"
        caps = dataclasses.replace(_caps(cfg), max_uncompressed_bytes=budget)
        try:
            got, recs, skip, inflated, rows = _table(
                where, entry, cfg, data, caps, cfg.max_rows - len(records)
            )
        except _TooManyRows as e:
            if cfg.zip_members is None:
                raise
            raise LayoutError(
                f"{entry.id}: the files named in zip_members have more than {cfg.max_rows:,} rows together"
            ) from e
        budget -= inflated
        skipped += skip
        if field is None:
            heading_rows.extend(rows if member is None else [f"{member}:{r}" for r in rows])
            if header and got != header:
                raise LayoutError(
                    f"{where}: the header row differs from the first member's ({', '.join(header)})"
                )
            header = got
            records.extend(recs)
            continue
        # DuckDB reads names ignoring case: 'Cases' in one member and 'cases' in another would be one column in dbt.
        seen = {label.casefold(): label for label in header}
        clash = sorted(label for label in got if seen.get(label.casefold(), label) != label)
        if clash:
            raise LayoutError(
                f"{where}: the zip member spells {', '.join(map(repr, clash))} unlike an earlier member, "
                "and the two would read as one column"
            )
        header += [label for label in got if label not in header]
        records += [{**r, field: member} for r in recs]
        provenance[f"zip_member_{i}"] = str(member)
        provenance[f"member_sha256_{i}"] = hashlib.sha256(data).hexdigest()
        if cfg.skip_footer_rows:
            provenance[f"skipped_footer_rows_{i}"] = str(skip)
        if cfg.section_rows:  # this member's own heading rows, numbered as its other provenance is
            provenance[f"heading_rows_{i}"] = ",".join(rows)
    if cfg.skip_footer_rows and field is None:
        provenance = {**provenance, "skipped_footer_rows": str(skipped)}
    if cfg.section_rows and field is None:
        provenance = {**provenance, "heading_rows": ",".join(heading_rows)}
    return header, records, provenance


def _read_sheets(
    entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes
) -> tuple[list[str], list[dict[str, str | None]], dict[str, str]]:
    """Every sheet of ``sheets`` as one table, in the order named, each record naming its sheet. They share one
    header or the file is refused, and ``max_rows`` and the inflate budget cap them together."""
    header: list[str] = []
    records: list[dict[str, str | None]] = []
    budget = cfg.max_uncompressed_bytes
    for sheet in cfg.sheets or []:
        where = f"{entry.id} ({sheet})"
        one = cfg.model_copy(update={"sheet": sheet})
        caps = dataclasses.replace(_caps(cfg), max_uncompressed_bytes=budget)
        got, recs, _skip, inflated, _rows_read = _table(
            where, entry, one, content, caps, cfg.max_rows - len(records)
        )
        budget -= inflated
        if header and got != header:
            raise LayoutError(f"{where}: the header row differs from the first sheet's ({', '.join(header)})")
        header = got
        records += [{**r, str(cfg.sheet_field): sheet} for r in recs]
    return header, records, {"sheets": json.dumps(cfg.sheets)}


def _header_labels(
    where: str,
    entry: CatalogEntry,
    cfg: HttpsFileConfig,
    grid: list[list[str | None]],
    merged: list[str],
    h: int,
) -> list[str]:
    """The header row's labels, read from row ``h`` with the catalog's label column applied; refused when the row
    has merged cells, a label is empty or repeated, or an added field's name is already one of its columns."""
    if h >= len(grid):
        raise LayoutError(f"{where}: the file has no row {h + 1} to read its header from")
    if merged_in_row(merged, h):
        raise LayoutError(f"{where}: the header row has merged cells ({', '.join(merged_in_row(merged, h))})")
    header = _labels(entry, cfg, grid, merged, h)
    while header and not header[-1]:
        header.pop()  # trailing empty cells after the last label
    if cfg.label_column is not None:
        header = _label_column(entry, cfg, cfg.label_column, header, grid, h)
    if not header or any(not label for label in header):
        raise LayoutError(f"{where}: the header row has an empty label")
    if len(set(header)) != len(header):
        raise LayoutError(f"{where}: the header row repeats a label")
    # DuckDB reads names ignoring case, so 'Sheet_Row' in the file and an added 'sheet_row' would collide in dbt.
    taken = {label.casefold() for label in (*header, *DOCUMENT_FIELDS)}
    clashes = [name for name in cfg.added_fields() if name.casefold() in taken]
    if clashes:
        raise LayoutError(f"{where}: the added field {clashes[0]!r} is already a column of the file")
    return header


def _check_row(
    where: str, cfg: HttpsFileConfig, row: list[str | None], i: int, header: list[str], width: int
) -> None:
    if cfg.format == "csv" and len(row) != width:
        raise LayoutError(f"{where}: line {i + 1} does not have one value per column")
    if "".join(filter(None, row[len(header) :])).strip():  # white space alone is no value
        raise LayoutError(f"{where}: row {i + 1} has a value past the last labelled column")


def _heading_row(
    where: str,
    entry: CatalogEntry,
    cfg: HttpsFileConfig,
    i: int,
    row: list[str | None],
    width: int,
    heading: list[str | None],
) -> bool:
    """Whether row ``i`` is a heading the catalog describes; if so, it sets its level's heading and clears the inner ones."""
    text = _heading_text(row, width) if cfg.section_rows else None
    if text is None:
        return False
    k = _level(entry, cfg, text, i)
    if k and heading[k - 1] is None:
        raise LayoutError(
            f"{where}: row {i + 1}, heading {text[:80]!r}, comes before any heading of the level above it"
        )
    heading[k:] = [text] + [None] * (len(cfg.section_rows) - k - 1)  # an outer heading clears the inner ones
    return True


def _check_figures(where: str, cfg: HttpsFileConfig, i: int, row: list[str | None]) -> None:
    # A heading's text with something in its figure cells: its shape changed, so the rows under it would
    # keep the heading above it.
    first = (row or [None])[0]
    if (
        cfg.section_rows
        and first is not None
        and any(match_whole(lv.pattern, first) for lv in cfg.section_rows)
    ):
        raise LayoutError(
            f"{where}: row {i + 1} reads {first[:80]!r}, a heading the catalog describes, but has figures"
        )


def _record(
    where: str,
    cfg: HttpsFileConfig,
    header: list[str],
    i: int,
    row: list[str | None],
    heading: list[str | None],
    printed: dict[str, str],
    formats: list[list[str]],
) -> dict[str, str | None]:
    """One data row as a record: its labelled cells, the metadata the adapter adds, and its heading texts."""
    rec: dict[str, str | None] = dict(
        zip(header, row + [None] * len(header), strict=False)
    )  # short rows pad with None
    if cfg.row_field is not None:
        rec[cfg.row_field] = str(i + 1)  # metadata the adapter adds: the row (csv: record), 1-based
    if cfg.section_rows and heading[0] is None:
        raise LayoutError(f"{where}: row {i + 1} comes before the first heading the catalog describes")
    rec.update({lv.field: text for lv, text in zip(cfg.section_rows, heading, strict=True)})
    rec.update(printed)
    if cfg.format == "xlsx":  # each label's number format; General where the row has none
        fmts = formats[i] + ["General"] * len(header)
        rec.update({label + FORMAT_SUFFIX: fmt for label, fmt in zip(header, fmts, strict=False)})
    return rec


def _rows(
    where: str,
    entry: CatalogEntry,
    cfg: HttpsFileConfig,
    grid: list[list[str | None]],
    formats: list[list[str]],
    h: int,
    header: list[str],
    printed: dict[str, str],
    body: range,
) -> tuple[list[dict[str, str | None]], list[str]]:
    """The records of the body rows, and the 1-based rows read as headings (section_rows)."""
    records: list[dict[str, str | None]] = []
    heading: list[str | None] = [None] * len(cfg.section_rows)  # the heading above this row at each level
    heading_rows: list[str] = []  # each heading row read, 1-based, recorded with the file's provenance
    width = len(grid[h])
    for i in body:
        if cfg.skip_blank_rows and not any((c or "").strip() for c in grid[i]):
            continue
        row = grid[i]
        _check_row(where, cfg, row, i, header, width)
        if _heading_row(where, entry, cfg, i, row, len(header), heading):
            heading_rows.append(str(i + 1))
            continue
        _check_figures(where, cfg, i, row)
        records.append(_record(where, cfg, header, i, row, heading, printed, formats))
    return records, heading_rows


def _cells(
    where: str, cfg: HttpsFileConfig, data: bytes, caps: Caps, limit: int
) -> tuple[list[str], list[dict[str, str | None]], int, int, list[str]]:
    """A report sheet as one record per filled cell, in reading order: where it is, the stored value, its number
    format and, on the first cell of a merged range, the range. Nothing about the sheet's layout is assumed."""
    if cfg.every_sheet:
        sheets = visible_sheets(data, caps)
    else:
        sheets = [cfg.sheet if cfg.sheet is not None else only_sheet(data, caps)]
    if len(sheets) > cfg.max_sheets:
        raise LayoutError(f"{where}: the workbook has more than {cfg.max_sheets} sheets")
    records: list[dict[str, str | None]] = []
    inflated = 0
    for sheet in sheets:
        left = dataclasses.replace(caps, max_uncompressed_bytes=caps.max_uncompressed_bytes - inflated)
        found, grown = _sheet_cells(where, sheet, data, left, limit)
        records += found
        inflated += grown
        if len(records) > limit:
            raise _TooManyRows(f"{where}: the file has more than {limit:,} filled cells")
    if not records:
        raise LayoutError(f"{where}: {', '.join(repr(s) for s in sheets)} has no filled cell")
    _add_file_fields(where, cfg, records)
    return [*CELL_FIELDS, *(f.field for f in cfg.file_fields)], records, 0, inflated, []


def _add_file_fields(where: str, cfg: HttpsFileConfig, records: list[dict[str, str | None]]) -> None:
    """Add to every record the value each file_fields entry finds in the file's cells."""
    for spec in cfg.file_fields:
        found = {m.group(1) for r in records if (m := match_whole(spec.pattern, str(r["value"])))}
        if len(found) > 1:
            raise LayoutError(f"{where}: the file prints two different values for {spec.field}")
        value = next(iter(found), None)
        for record in records:
            record[spec.field] = value


def _sheet_cells(
    where: str, sheet: str, data: bytes, caps: Caps, limit: int
) -> tuple[list[dict[str, str | None]], int]:
    """One sheet's filled cells, and the bytes it inflated."""
    try:
        cells, merged, inflated = read_sheet(data, sheet, caps, max_rows=limit)
    except SheetTooLong as e:
        raise _TooManyRows(f"{where}: {e}") from e
    spans = {ref.split(":")[0]: ref for ref in merged}
    records: list[dict[str, str | None]] = []
    for r, row in enumerate(cells, start=1):
        for c, cell in enumerate(row, start=1):
            if cell.value is None or cell.value == "":
                continue
            column = _column_letters(c)
            values = (sheet, str(r), column, cell.value, cell.number_format, spans.get(f"{column}{r}"))
            records.append(dict(zip(CELL_FIELDS, values, strict=True)))
    return records, inflated


def _column_letters(n: int) -> str:
    """A 1-based column number as a spreadsheet writes it: 1 is A, 27 is AA."""
    out = ""
    while n:
        n, k = divmod(n - 1, 26)
        out = chr(ord("A") + k) + out
    return out


def _table(
    where: str, entry: CatalogEntry, cfg: HttpsFileConfig, data: bytes, caps: Caps, limit: int
) -> tuple[list[str], list[dict[str, str | None]], int, int, list[str]]:
    """One file's header labels, records (at most ``limit``, refused past that), the number of footer rows left out,
    the bytes its xlsx container inflated, and the 1-based rows read as headings (section_rows)."""
    if cfg.cells:
        return _cells(where, cfg, data, caps, limit)
    grid, formats, merged, inflated = _grid(where, cfg, data, caps, limit)
    h = _header_index(entry, cfg, grid)
    header = _header_labels(where, entry, cfg, grid, merged, h)
    printed = {p.field: _printed(entry, grid, h, p.row, p.pattern) for p in cfg.printed_fields}
    _check_footer(where, cfg, grid, h)
    end = len(grid) - cfg.skip_footer_rows
    skipped = min(cfg.skip_footer_rows, max(0, len(grid) - h - 1))
    body = range(h + 1, end)
    if len(body) > limit:
        raise _TooManyRows(f"{where}: the file has more than {limit:,} rows")
    records, heading_rows = _rows(where, entry, cfg, grid, formats, h, header, printed, body)
    return header, records, skipped, inflated, heading_rows


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _json_text(value: Any) -> str | None:
    """A JSON scalar as the text the document holds: numbers are already their own text (parse hooks), true and
    false their JSON words, null empty."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class _RepeatedKey(ValueError):
    """A JSON object with a repeated or blank key: refused, never read as its last value."""


def _distinct_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        twice = sorted({k for k in keys if keys.count(k) > 1})
        raise _RepeatedKey(f"the key {', '.join(map(repr, twice))} appears more than once in one object")
    if any(not k.strip() for k in keys):
        raise _RepeatedKey("an object has an empty or blank key")
    return dict(pairs)


def _json_document(entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes) -> dict[str, Any]:
    if len(content) > cfg.max_document_bytes:
        raise LayoutError(f"{entry.id}: the document is larger than {cfg.max_document_bytes:,} bytes")
    try:
        doc = json.loads(
            content.decode("utf-8"),
            parse_float=str,
            parse_int=str,
            parse_constant=_refuse_constant,
            object_pairs_hook=_distinct_keys,
        )
    except _RepeatedKey as e:
        raise LayoutError(f"{entry.id}: {e}; which value the publisher meant can't be told") from e
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise LayoutError(f"{entry.id}: the document is not UTF-8 JSON that can be read") from e
    if not isinstance(doc, dict):
        raise LayoutError(f"{entry.id}: the document is not a JSON object with named arrays")
    return doc


def json_records(
    entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes, *, year: int | None = None
) -> list[dict[str, str | None]]:
    """The records of one JSON document: every object of each named array, with the array's name and the
    document's own top-level values added; ``year`` is the year asked for, checked against the echo field."""
    spec: JsonRecords | None = cfg.json_records
    if spec is None:  # the config model requires it for format json
        raise ValueError(f"{entry.id}: a json document needs json_records")
    doc = _json_document(entry, cfg, content)
    meta: dict[str, str | None] = {}
    for key in spec.document_fields:
        if key not in doc or isinstance(doc[key], dict | list):
            raise LayoutError(f"{entry.id}: the document has no top-level value {key!r}")
        meta[key] = _json_text(doc[key])
    if year is not None and cfg.query_years is not None:
        said = meta.get(cfg.query_years.echo_field)
        if said != str(year):
            raise LayoutError(
                f"{entry.id}: asked for {year}, the document says {cfg.query_years.echo_field} {said!r}"
            )
    added = {*meta, spec.array_field, *DOCUMENT_FIELDS}
    records: list[dict[str, str | None]] = []
    for name in spec.arrays:
        items = doc.get(name)
        if not isinstance(items, list):
            raise LayoutError(f"{entry.id}: the document has no array {name!r}")
        if not items:
            raise LayoutError(
                f"{entry.id}: array {name!r} is empty, so this document's {name} table would be missing without a word"
            )
        for item in items:
            if not isinstance(item, dict):
                raise LayoutError(f"{entry.id}: array {name!r} holds something other than records")
            if any(isinstance(v, dict | list) for v in item.values()):
                raise LayoutError(f"{entry.id}: a record in {name!r} holds an object or a list, not a value")
            clash = sorted(set(item) & added)
            if clash:
                raise LayoutError(
                    f"{entry.id}: the publisher's own fields include {', '.join(clash)}, a name the adapter adds"
                )
            records.append({**{k: _json_text(v) for k, v in item.items()}, **meta, spec.array_field: name})
            if len(records) > cfg.max_rows:
                raise LayoutError(f"{entry.id}: the document has more than {cfg.max_rows:,} records")
    return records


def json_documents(entry: CatalogEntry, cfg: HttpsFileConfig) -> list[tuple[str, int | None]]:
    """The documents a json source reads, in order: its api_url, or one URL per year with the year it holds."""
    url = entry.source.api_url
    q = cfg.query_years
    if q is None:
        return [(url, None)]
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if parts.fragment or any(k == q.param for k, _ in query):
        raise LayoutError(
            f"{entry.id}: api_url has a fragment or its own {q.param!r} parameter, so the year asked for "
            "would not be the one sent"
        )
    return [
        (urlunsplit(parts._replace(query=urlencode([*query, (q.param, str(y))]))), y)
        for y in range(q.first, q.last + 1)
    ]


def _pinned(entry: CatalogEntry, cfg: HttpsFileConfig, sha256: str) -> None:
    if cfg.expected_sha256 is not None and sha256 != cfg.expected_sha256:
        raise LayoutError(
            f"{entry.id}: the publisher's document changed (sha256 {sha256[:12]}..., not the pinned "
            f"{cfg.expected_sha256[:12]}...); a maintainer reviews it before it is read"
        )


def _json_pages(read: Read, cfg: HttpsFileConfig) -> Iterator[Page]:
    left = read.max_rows
    total = 0  # max_rows caps the whole load, every document together, as it caps one csv or xlsx file
    for url, year in json_documents(read.entry, cfg):
        raw = read.get(url)
        _pinned(read.entry, cfg, raw.sha256)
        recs = json_records(read.entry, cfg, raw.content, year=year)
        total += len(recs)
        if total > cfg.max_rows:
            raise LayoutError(
                f"{read.entry.id}: the documents hold more than {cfg.max_rows:,} records together"
            )
        if left is not None:
            recs = recs[: max(0, left)]
            left -= len(recs)
        yield Page(fetch=raw, records=with_document(recs, raw))
        if left is not None and left <= 0:
            return


def _resolved_file(read_entry: CatalogEntry, get: Fetcher) -> tuple[RawFetch, Page] | None:
    """The file a ``resolve`` extension names (adapters.resolve_file, which fetches and checks both), and the
    metadata it was named in as a page of its own (no records); None when the source names no resolve extension."""
    found = resolve_file(read_entry, get)
    if found is None:
        return None
    index, raw = found
    return raw, Page(fetch=index, records=[])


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


def _empty_answer(n: int, recs: list[dict[str, str | None]], sha256: str) -> dict[str, str]:
    """An answer with no rows to declared body ``n`` (0-based) is a recorded fact, never silence (#674): a key of
    its own for each such body, holding the answer's sha256. Nothing for an answer with rows."""
    return {} if recs else {f"empty_answer_body_{n + 1}": sha256}


def _records_of(
    entry: CatalogEntry, cfg: HttpsFileConfig, content: bytes
) -> tuple[list[str], list[dict[str, str | None]], dict[str, str]]:
    """One downloaded file read as the config says: its named sheets, or the one table."""
    read = _read_sheets if cfg.sheets is not None else read_records
    return read(entry, cfg, content)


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
        header, recs, provenance = _records_of(entry, cfg, content)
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
            provenance = {**provenance, **_empty_answer(n, recs, page.fetch.sha256)}
        total += len(recs)
        if total > cfg.max_rows:
            raise LayoutError(f"{entry.id}: the declared answers hold more than {cfg.max_rows:,} rows in all")
        yield header, recs, provenance, page, index


def _file_link(entry: CatalogEntry, spec: LinkedFiles, el: Element, base: str) -> tuple[str, str] | None:
    """One element as a linked file (name, address): a link with matching text, in scope, and not the page itself."""
    if el.tag != "a" or "href" not in el.attrs:
        return None
    matched = match_whole(spec.link_text_pattern, el.text())
    if matched is None:
        return None
    try:
        url = normalise(el.attrs["href"], base)
    except ScopeRefused:
        return None
    if not in_scope(entry.source, url) or unquote(urlsplit(url).path) == unquote(urlsplit(base).path):
        return None
    return str(matched.group(1)), url


def linked_files(entry: CatalogEntry, cfg: HttpsFileConfig, page: bytes, base: str) -> list[tuple[str, str]]:
    """(the pattern's group, the file's address) for each link on the page whose text matches and whose address is
    in the source's scope, in page order. None, more than ``max_files``, or one name or address standing for two,
    means the page changed, and nothing is read."""
    spec = cfg.linked
    if spec is None:
        raise ValueError(f"{entry.id}: no linked files are declared")
    found: dict[str, str] = {}
    for el in parse_page(page).iter():
        link = _file_link(entry, spec, el, base)
        if link is None:
            continue
        name, url = link
        if found.setdefault(name, url) != url:
            raise LayoutError(f"{entry.id}: the page links two different files as {name[:80]!r}")
    if not found:
        raise LayoutError(f"{entry.id}: the page links no file whose text matches; the page changed")
    if len(found) > spec.max_files:
        raise LayoutError(f"{entry.id}: the page links {len(found)} files, more than {spec.max_files}")
    if len(set(found.values())) != len(found):
        raise LayoutError(f"{entry.id}: the page links one file under two names")
    return list(found.items())


# The rows below a sheet row that the row guard reads as that row's values.
_GUARD_ROWS = 1_000


def _is_text(value: str | None) -> bool:
    if value is None:
        return False
    try:
        float(value.replace(",", "").rstrip("%"))
    except ValueError:
        return bool(value.strip())
    return False


def _unheaded(header: Mapping[str, str], below: Sequence[Mapping[str, str]]) -> bool:
    """Whether a row below holds a value in a column the header row gives no name."""
    return any(v.strip() for row in below for column, v in row.items() if column not in header)


def _sheet_tables(where: str, records: Sequence[Mapping[str, str | None]]) -> Iterator[GuardTable]:
    """What the row guard checks of a sheet read cell by cell, which names no header: every text cell as a field
    name (one that identifies a person), and every row of two or more texts as the header of the rows below it, as
    a table's header row is."""
    sheets: dict[str, dict[int, dict[str, str]]] = {}
    for r in records:
        row = sheets.setdefault(str(r["sheet_name"]), {}).setdefault(int(str(r["sheet_row"])), {})
        row[str(r["sheet_column"])] = str(r["value"])
    for n, (sheet, rows) in enumerate(sheets.items(), start=1):
        texts = [v for row in rows.values() for v in row.values() if _is_text(v)]
        ids = list(dict.fromkeys(v for v in texts if is_identifier(v)))
        if ids:
            yield GuardTable(f"{where}, sheet {n}", ids)
        numbers = sorted(rows)
        for i, number in enumerate(numbers):
            header = {column: v for column, v in rows[number].items() if _is_text(v)}
            if len(header) < 2:
                continue
            below = [rows[k] for k in numbers[i + 1 : i + 1 + _GUARD_ROWS]]
            values = [{name: row.get(column) for column, name in header.items()} for row in below]
            table = GuardTable(
                f"{where}, sheet {n}, row {number}", list(header.values()), values, file=where, sheet=sheet
            )
            # A declared area figure is taken only under the sheet's first row, when every row below it is handed to
            # the check and every cell below is under a header.
            if i == 0 and len(numbers) - 1 <= _GUARD_ROWS and not _unheaded(header, below):
                elsewhere = [
                    (header.get(column, ""), v) for row in below for column, v in row.items() if _is_text(v)
                ]
                table = dataclasses.replace(table, declarable=True, elsewhere=elsewhere)
            yield table


def _guard_tables(
    where: str, cfg: HttpsFileConfig, header: list[str], records: Sequence[Mapping[str, str | None]]
) -> tuple[GuardTable, ...]:
    """What the file holds, for the row guard (hard rule 4): read before columns the contract doesn't name are
    dropped, and before cells are reshaped."""
    return tuple(_sheet_tables(where, records)) if cfg.cells else (GuardTable(where, header, records),)


def _linked_file(
    read: Read, cfg: HttpsFileConfig, raw: RawFetch, first: list[str] | None
) -> tuple[list[str], list[dict[str, str | None]], dict[str, str]]:
    """One linked file's labels, records and provenance; a file whose columns differ from the first's is refused."""
    header, recs, provenance = _records_of(read.entry, cfg, raw.content)
    if first is not None and header != first:
        raise LayoutError(f"{read.entry.id}: the file's columns differ from the first file's")
    return header, recs, provenance


def _as_record(
    read: Read, cfg: HttpsFileConfig, field: str, raw: RawFetch, name: str, recs: list[dict[str, str | None]]
) -> list[dict[str, str | None]]:
    """A linked file's records with its name and document fields; for a read that asks for some fields, only those
    and, beside each, the number format of the cell it was read from."""
    out = with_document([{**r, field: name} for r in recs], raw)
    if read.fields is None:
        return out
    added = {f + FORMAT_SUFFIX for f in (*DOCUMENT_FIELDS, *cfg.added_fields())}
    kept = {*read.fields, *(f + FORMAT_SUFFIX for f in read.fields)} - added
    return [{k: v for k, v in r.items() if k in kept} for r in out]


def _linked_pages(read: Read, cfg: HttpsFileConfig) -> Iterator[Page]:
    """Each linked file as its own page. The page that links them is kept too, with no records. A file that can't
    be read is kept and listed (``rejected``) and the next is read (ADR 0029); a refused request still stops the
    run, since that comes from the getter."""
    if cfg.linked is None:
        return
    index = read.get(read.entry.source.api_url)
    files = linked_files(read.entry, cfg, index.content, index.url)
    yield Page(fetch=index, records=[])
    left = read.max_rows
    total, loaded = 0, 0
    first: list[str] | None = None
    for name, url in files:
        raw = read.get(url)
        try:
            header, recs, provenance = _linked_file(read, cfg, raw, first)
        except LayoutError as e:
            yield Page(fetch=raw, records=[], rejected=(set_aside(redact_url(raw.url), f"{name}: {e}"),))
            continue
        first = header
        loaded += 1
        total += len(recs)
        if total > cfg.max_rows:
            raise LayoutError(
                f"{read.entry.id}: the linked files hold more than {cfg.max_rows:,} rows in all"
            )
        tables = _guard_tables(name, cfg, header, recs)
        recs = _as_record(read, cfg, cfg.linked.field, raw, name, recs)[:left]
        yield Page(fetch=raw, records=recs, provenance=provenance, tables=tables)
        if left is not None:
            left -= len(recs)
            if left <= 0:
                return
    if not loaded:
        raise LayoutError(f"{read.entry.id}: none of the {len(files)} linked files can be read as declared")


def pages(read: Read) -> Iterator[Page]:
    cfg: HttpsFileConfig = read.config
    if cfg.format == "json":
        yield from _json_pages(read, cfg)
        return
    if cfg.linked is not None:
        yield from _linked_pages(read, cfg)
        return
    left = read.max_rows
    for header, recs, provenance, page, index in _answers(read.entry, cfg, read.get):
        tables = _guard_tables("the file", cfg, header, recs) if cfg.cells else ()
        if left is not None:
            recs = recs[: max(0, left)]
            left -= len(recs)
        # The file first, so provenance lists the document the rows came from ahead of the metadata that named it.
        yield Page(
            fetch=page.fetch,
            records=with_document(recs, page.fetch),
            provenance=provenance,
            tables=tables,
        )
        if index is not None:
            yield index  # raw bytes kept, no records
        if left is not None and left <= 0:
            return


def publisher_fields(entry: CatalogEntry, get: Fetcher) -> set[str]:
    cfg = entry.source.config()
    if not isinstance(cfg, HttpsFileConfig):  # registered for https_file only
        raise TypeError(f"{entry.id}: read as {entry.source.kind}, not https_file")
    if cfg.format == "json":
        # The newest document: the fields it serves today.
        url, year = json_documents(entry, cfg)[-1]
        raw = get(url)
        _pinned(entry, cfg, raw.sha256)
        recs = json_records(entry, cfg, raw.content, year=year)
        spec = cfg.json_records
        added = {spec.array_field, *spec.document_fields} if spec is not None else set()
        return {k for r in recs for k in r} | added | set(DOCUMENT_FIELDS)
    if cfg.linked is not None:
        # The first linked file the page names: its columns are the ones every file is held to.
        index = get(entry.source.api_url)
        _name, url = linked_files(entry, cfg, index.content, index.url)[0]
        content = get(url).content
        header = _records_of(entry, cfg, content)[0]
        return set(header) | _added(cfg, header)
    # Every declared answer is read, so a body whose layout differs from the first's is refused here too (ADR 0021).
    headers = [header for header, _recs, _prov, _page, _index in _answers(entry, cfg, get)]
    return set(headers[0]) | _added(cfg, headers[0])


def _added(cfg: HttpsFileConfig, header: list[str]) -> set[str]:
    """The fields a record has beside the file's own labels."""
    formats = {h + FORMAT_SUFFIX for h in header} if cfg.format == "xlsx" and not cfg.cells else set()
    return formats | set(DOCUMENT_FIELDS) | set(cfg.added_fields())
