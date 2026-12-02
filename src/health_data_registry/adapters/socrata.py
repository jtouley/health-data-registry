"""Socrata (SODA 2.x) adapter, e.g. data.cdc.gov.

Pages with $limit/$offset ordered by the row id so pages never overlap or skip, and reads the column
metadata (/api/views/<id>.json) for the nightly check that a source still matches its contract.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from health_data_registry.adapters import Fetcher, LayoutError, Page
from health_data_registry.fetch import MAX_URL_LENGTH
from health_data_registry.registry import CatalogEntry

PAGE_SIZE = 50_000


def page_url(api_url: str, *, limit: int, offset: int, fields: list[str] | None = None) -> str:
    parts = urlsplit(api_url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("$limit", "$offset", "$order", "$select")]
    if any("`" in f for f in fields or ()):
        # The names are quoted with backticks below, so one inside a name would end the quote (SoQL injection).
        raise ValueError("a Socrata field name can't contain a backtick")
    paging = [("$order", ":id"), ("$limit", str(limit)), ("$offset", str(offset))]
    if fields:
        # Only the columns the contract reads: the rest are never used, so they aren't fetched. Each name is quoted
        # with backticks, so a publisher field named after a SoQL keyword (NHANES's `group`) is read as a field.
        select = [("$select", ",".join(f"`{f}`" for f in sorted(fields)))]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query + select + paging), ""))
        # A contract that reads hundreds of columns (NHSN's 322) can't name them in one link the fetcher accepts
        # (fetch.MAX_URL_LENGTH). Then every column is fetched: the raw layer keeps them as sent and staging reads
        # only the contract's, so the answer is the same and only the download is larger.
        if len(url) <= MAX_URL_LENGTH:
            return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query + paging), ""))


def pages(
    entry: CatalogEntry,
    fetcher: Fetcher,
    *,
    max_rows: int | None = None,
    fields: list[str] | None = None,
    page_size: int | None = None,
) -> Iterator[Page]:
    offset = 0
    while True:
        size = PAGE_SIZE if page_size is None else page_size
        limit = size if max_rows is None else min(size, max_rows - offset)
        if limit <= 0:
            return
        raw = fetcher(page_url(entry.source.api_url, limit=limit, offset=offset, fields=fields))
        records = json.loads(raw.content)
        if not isinstance(records, list):
            raise LayoutError(f"{entry.id}: expected a JSON array from {raw.url}")
        yield Page(fetch=raw, records=[_flat(r) for r in records])
        if len(records) < limit:
            return
        offset += len(records)


def _flat(record: dict[str, Any]) -> dict[str, Any]:
    # Socrata returns nested objects for location/url columns; keep them as JSON text, unchanged.
    return {
        k: (json.dumps(v, sort_keys=True) if isinstance(v, dict | list) else v) for k, v in record.items()
    }


def metadata_path(entry: CatalogEntry) -> str:
    return f"/api/views/{entry.source.dataset}.json"


def metadata_url(entry: CatalogEntry) -> str:
    return f"https://{entry.source.host}{metadata_path(entry)}"


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    """The field names the publisher serves today, for the contract drift check."""
    meta = json.loads(fetcher(metadata_url(entry)).content)
    return {str(c["fieldName"]) for c in meta.get("columns", []) if not str(c["fieldName"]).startswith(":")}
