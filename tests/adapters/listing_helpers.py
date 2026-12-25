"""Shared by tests/adapters/test_listing.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from typing import Any

from health_data_registry.registry import CatalogEntry
from tests.adapters.helpers import HOST, entry

LISTING = {
    "url_template": "https://{host}/search/?yr={year}&page={page}",
    "years": {"first": 2025, "last": 2025},
    "page_size": 2,
    "item_link_selector": "h3.entry-title > a",
    "item_path_pattern": r"/abstract/[a-z0-9-]+/",
    "results_count_selector": "p.results-count",
    "results_count_pattern": r"([\d,]+) Results",
    "fields": {"title": "h1.entry-title", "body": "div.entry-content"},
}


def listing_entry(**source: Any) -> CatalogEntry:
    return entry(
        "html_table", {"shape": "listing", "listing": source.pop("listing", LISTING)},
        scope_paths=[r"/search/", r"/abstract/[a-z0-9-]+/"],
        min_interval_s=source.pop("min_interval_s", 120.0), **source,
    )  # fmt: skip


def item_html(slug: str) -> bytes:
    return f'<h1 class="entry-title">{slug.title()}</h1><div class="entry-content">Text of {slug}.</div>'.encode()


def item(slug: str) -> str:
    return f"https://{HOST}/abstract/{slug}/"
