"""OData v4 adapter type: follows ``@odata.nextLink`` and reads the ``value`` array.

Any OData v4 feed reads the same way; which feed is the catalog entry's ``api_url``. A source whose licence forbids
redistribution (catalog ``licence.redistribution: false``) is never written to the public lake or published: the
server answers from its privately saved tables (kept_live.py) or reads it live (live.py): that is decided by the catalog, not by this module.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from health_data_registry.access import redact_url
from health_data_registry.adapters import Fetcher, LayoutError, Page
from health_data_registry.adapters.socrata import load_json, rows_of
from health_data_registry.registry import CatalogEntry
from health_data_registry.store import RawFetch

MAX_PAGES = 200


def pages(
    entry: CatalogEntry, fetcher: Fetcher, *, max_rows: int | None = None, max_pages: int = MAX_PAGES
) -> Iterator[Page]:
    url: str | None = entry.source.api_url
    seen = 0
    for _ in range(max_pages):
        if url is None:
            return
        raw = fetcher(url)
        doc, values = _read(entry, raw)
        records, rejected = rows_of(values, _scalars, entry.id, raw.url)
        if max_rows is not None:
            records = records[: max(0, max_rows - seen)]
        seen += len(records)
        yield Page(fetch=raw, records=records, rejected=rejected)
        if max_rows is not None and seen >= max_rows:
            return
        nxt = doc.get("@odata.nextLink")
        url = str(nxt) if nxt else None
    if url is None:  # the last allowed page was the feed's last
        return
    raise LayoutError(f"{entry.id}: more than {max_pages} pages; refusing to continue")


def _read(entry: CatalogEntry, raw: RawFetch) -> tuple[dict[str, Any], list[Any]]:
    """The reply and its ``value`` array; a reply of any other shape is refused."""
    doc = load_json(raw.content, entry.id, raw.url)
    if not isinstance(doc, dict) or not isinstance(doc.get("value"), list):
        raise LayoutError(f"{entry.id}: expected an OData 'value' array from {redact_url(raw.url)}")
    return doc, doc["value"]


def _scalars(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if not isinstance(v, dict | list)}


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    sep = "&" if "?" in entry.source.api_url else "?"
    raw = fetcher(f"{entry.source.api_url}{sep}$top=1")
    _doc, values = _read(entry, raw)
    if not values:
        return set()
    if not isinstance(values[0], dict):
        raise LayoutError(f"{entry.id}: a row that is not an object from {redact_url(raw.url)}")
    return set(values[0])
