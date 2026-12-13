"""dashboard_export adapter type, flavour atlasplus: CDC NCHHSTP AtlasPlus's own data service (ADR 0023).

AtlasPlus answers a declared POST (``qtOutputData``, a body of integer ids) with ``{"sourcedata": [[...], ...]}``: one
list per table cell, every dimension an integer code that only AtlasPlus's codebook (``getInitData/0``, a GET)
decodes. This reader never decodes, renames or computes anything (hard rule 15). It hands on:

- one record per ``sourcedata`` row, ``record_kind`` ``sourcedata``, each value as sent, as text, under the name of
  its position (``p00`` to ``p<row_width - 1>``), the suppression code included (ADR 0018, hard rule 4), with the
  provenance of the answer it came from (``document_url``, ``document_sha256``, ``document_retrieved_at``);
- one record per codebook ``varvals`` entry, ``record_kind`` ``codebook``, each field as sent, as text, under
  CDC's own name (``id``, ``name``, ``vtid``, ...), in the same snapshot, so staging decodes by a join and the
  build pins both together (ADR 0023 section 5, ADR 0017).

The order of fetches, each kept hash-addressed as received: the codebook (GET), the technical notes (GET, no
records), every declared body (POST, through the core: this reader never holds, picks or builds one), and the
codebook again. If the two codebook answers differ, CDC changed its codebook while the refresh ran: the read is
refused and no snapshot is built (the source keeps its last one). The fetch log holds both reads with their hashes.
A refresh in which no declared body returned a single row is refused too: the codebook's own records would
otherwise pass the has-rows check on a copy with no data.

Refused rather than guessed: an answer that is not UTF-8 JSON or not ``{"sourcedata": [...]}`` (an empty ``{}``
is an answer with no rows, as AtlasPlus sends for ids with no data), a row that is not a list of ``row_width``
plain values, a codebook without a ``varvals`` list of flat objects, and two answers with the same bytes and rows.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from health_data_registry.adapters import DOCUMENT_FIELDS, LayoutError, Page, Read, Scoped, with_document
from health_data_registry.registry import CatalogEntry
from health_data_registry.source_config import DashboardExportConfig
from health_data_registry.store import RawFetch

RECORD_KIND = "record_kind"
SOURCEDATA, CODEBOOK = "sourcedata", "codebook"


def position(i: int) -> str:
    """The field name of a ``sourcedata`` row's ``i``-th value (0-based): ``p00``, ``p01``, ..."""
    return f"p{i:02d}"


def _text(value: Any) -> str | None:
    """A JSON scalar as the text the document held: numbers as written (the parser keeps them as text), null as
    empty, true and false as that text."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _loads(entry: CatalogEntry, what: str, content: bytes) -> Any:
    try:
        text = content.decode("utf-8-sig")
        return json.loads(
            text, parse_int=str, parse_float=str, parse_constant=_constant, object_pairs_hook=_unique
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise LayoutError(
            f"{entry.id}: {what} is not the JSON AtlasPlus sends ({type(e).__name__})"
        ) from None


def _constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object whose keys each appear once: a repeated key would keep one value and silently drop the other."""
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key appears twice in one object")
    return out


def _rows(entry: CatalogEntry, cfg: DashboardExportConfig, raw: RawFetch) -> list[dict[str, str | None]]:
    """The answer to one declared body, one record per ``sourcedata`` row, each value as sent by its position."""
    n = raw.request_index
    which = f"the answer to request body {n + 1}" if n is not None else "an answer"
    doc = _loads(entry, which, raw.content)
    if doc == {}:
        return []  # AtlasPlus's answer when no cell matches the ids asked
    if not isinstance(doc, dict) or set(doc) != {"sourcedata"} or not isinstance(doc["sourcedata"], list):
        keys = sorted(doc) if isinstance(doc, dict) else type(doc).__name__
        raise LayoutError(f'{entry.id}: {which} is not {{"sourcedata": [...]}} (found {keys})')
    width = cfg.atlasplus.row_width
    out: list[dict[str, str | None]] = []
    for k, row in enumerate(doc["sourcedata"]):
        if not isinstance(row, list) or len(row) != width:
            got = len(row) if isinstance(row, list) else type(row).__name__
            raise LayoutError(
                f"{entry.id}: row {k + 1} of {which} holds {got} values, not the {width} the catalog entry reads by "
                "position; CDC may have changed its table, so it is not read"
            )
        if any(isinstance(v, dict | list) for v in row):
            raise LayoutError(
                f"{entry.id}: row {k + 1} of {which} holds a nested value; each value is read as sent"
            )
        out.append({RECORD_KIND: SOURCEDATA, **{position(i): _text(v) for i, v in enumerate(row)}})
    return out


def codebook_records(entry: CatalogEntry, raw: RawFetch) -> list[dict[str, str | None]]:
    """The codebook's ``varvals``, one record each, every field as sent, as text, under CDC's own name."""
    doc = _loads(entry, "the codebook", raw.content)
    varvals = doc.get("varvals") if isinstance(doc, dict) else None
    if not isinstance(varvals, list) or not varvals:
        raise LayoutError(f"{entry.id}: the codebook has no varvals list, so no code could be decoded")
    out: list[dict[str, str | None]] = []
    for k, v in enumerate(varvals):
        if not isinstance(v, dict) or any(isinstance(x, dict | list) for x in v.values()):
            raise LayoutError(f"{entry.id}: codebook entry {k + 1} is not a flat object")
        clash = {RECORD_KIND, *DOCUMENT_FIELDS} & set(v)
        if clash or any(k_.startswith("p") and k_[1:].isdigit() for k_ in v):
            raise LayoutError(
                f"{entry.id}: codebook entry {k + 1} has a field named like one this reader adds"
            )
        out.append({RECORD_KIND: CODEBOOK, **{str(key): _text(x) for key, x in v.items()}})
    return out


def _config(read_entry: CatalogEntry) -> DashboardExportConfig:
    cfg = read_entry.source.config()
    if not isinstance(cfg, DashboardExportConfig):  # registered for dashboard_export only
        raise TypeError(f"{read_entry.id}: read as {read_entry.source.kind}, not dashboard_export")
    return cfg


def pages(read: Read) -> Iterator[Page]:
    entry, get = read.entry, read.get
    cfg = _config(entry)
    if not isinstance(get, Scoped):
        raise LayoutError(f"{entry.id}: its declared request is sent only through the scoped getter")
    book = get(cfg.atlasplus.codebook_url)
    yield Page(fetch=book, records=with_document(codebook_records(entry, book), book))
    notes = get(cfg.atlasplus.notes_url)
    yield Page(fetch=notes, records=[])  # CDC's technical notes, kept as sent; the contract's facts, not rows
    left = read.max_rows
    seen: dict[str, int] = {}
    rows, cut = 0, False
    for raw in get.declared():  # one fetch per declared body, in declared order (ADR 0021, ADR 0023)
        recs = _rows(entry, cfg, raw)
        n = raw.request_index if raw.request_index is not None else -1
        if recs and raw.sha256 in seen:
            raise LayoutError(
                f"{entry.id}: the answer to request body {n + 1} is byte for byte the answer to request body "
                f"{seen[raw.sha256] + 1}, so its rows would load twice; the publisher may have ignored the request"
            )
        seen[raw.sha256] = n
        rows += len(recs)
        if left is not None:
            recs = recs[: max(0, left)]
            left -= len(recs)
        yield Page(fetch=raw, records=with_document(recs, raw))
        if left is not None and left <= 0:
            cut = True
            break
    if not rows and not cut:
        # The codebook's own records would otherwise satisfy the has-rows check on a copy with no data at all.
        raise LayoutError(
            f"{entry.id}: AtlasPlus sent no data rows for any of the catalog entry's requests, so no new copy was "
            "made. CDC may have renumbered the codes the entry asks for; this source keeps its last copy, if it has "
            "one, and a maintainer checks the entry against CDC's codebook."
        )
    again = get(cfg.atlasplus.codebook_url)
    if again.sha256 != book.sha256:
        raise LayoutError(
            f"{entry.id}: CDC changed its AtlasPlus codebook while this refresh ran, so the codes can't be decoded "
            "with certainty and no new copy was made. This source keeps its last copy, if it has one; run the "
            "refresh again."
        )
    yield Page(fetch=again, records=[])  # the same bytes as the first: kept so provenance shows both reads


def publisher_fields(entry: CatalogEntry, get: Any) -> set[str]:
    """The fields a read hands on, from the codebook alone (no data request: each takes 80 to 90 seconds), with
    every id the catalog entry declares checked against the codebook: an id CDC no longer lists is reported."""
    cfg = _config(entry)
    book = get(cfg.atlasplus.codebook_url)
    recs = codebook_records(entry, book)
    listed = {r.get("id") for r in recs}
    declared = [str(i) for i in sorted(cfg.request.declared_ids()) if str(i) not in listed]
    if declared:
        raise LayoutError(
            f"{entry.id}: the catalog entry asks for ids AtlasPlus's codebook no longer lists ({', '.join(declared[:10])}"
            f"{', ...' if len(declared) > 10 else ''}); a maintainer reviews the entry against the codebook"
        )
    fields = {k for r in recs for k in r}
    return fields | {position(i) for i in range(cfg.atlasplus.row_width)} | set(DOCUMENT_FIELDS)
