"""OData v4 adapter type: follows ``@odata.nextLink`` and reads the ``value`` array.

Any OData v4 feed reads the same way; which feed is the catalog entry's ``api_url``. A source whose licence forbids
redistribution (catalog ``licence.redistribution: false``) is read live for each question, held in memory only
(live.py), never written to any lake and never published: that is decided by the catalog, not by this module.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from health_data_registry.adapters import Fetcher, LayoutError, Page, not_objects
from health_data_registry.registry import CatalogEntry
from health_data_registry.store import as_sent, load_json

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
        doc = load_json(raw.content)
        values = doc.get("value")
        if not isinstance(values, list):
            raise LayoutError(f"{entry.id}: expected an OData 'value' array from {raw.url}")
        records = [_flat(v) for v in values if isinstance(v, dict)]
        if max_rows is not None:
            records = records[: max(0, max_rows - seen)]
        seen += len(records)
        yield Page(fetch=raw, records=records, rejected=not_objects(values))
        if max_rows is not None and seen >= max_rows:
            return
        nxt = doc.get("@odata.nextLink")
        url = str(nxt) if nxt else None
    raise LayoutError(f"{entry.id}: more than {max_pages} pages; refusing to continue")


def _flat(record: dict[str, Any]) -> dict[str, Any]:
    # A nested object or array is kept as JSON text, unchanged.
    return {k: (as_sent(v) if isinstance(v, dict | list) else v) for k, v in record.items()}


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    sep = "&" if "?" in entry.source.api_url else "?"
    doc = json.loads(fetcher(f"{entry.source.api_url}{sep}$top=1").content)
    values = doc.get("value") or []
    return set(values[0]) if values else set()
