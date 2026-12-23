"""Shared by tests/test_tableau.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from health_data_registry.registry import CatalogEntry
from health_data_registry.store import RawFetch


def entry(
    worksheets: dict[str, str],
    views: tuple[str, ...] = ("TB",),
    suppressed_by: dict[str, str] | None = None,
    walk_filter: str | None = None,
    walk_place_field: str | None = None,
    period: str | None = None,
    suppression_words: list[str] | None = None,
) -> CatalogEntry:
    views_cfg = []
    for v in views:
        item: dict[str, object] = {"view": v, "worksheets": worksheets, "suppressed_by": suppressed_by or {}}
        if walk_filter:
            item["walk_filter"] = walk_filter
            item["walk_place_field"] = walk_place_field
        if period:
            item["period"] = period
        if suppression_words:
            item["suppression_words"] = suppression_words
        views_cfg.append(item)
    return CatalogEntry.model_validate({
        "id": "toy_dashboard", "title": "Toy dashboard", "agency": "City", "publisher": "City health department",
        "level": "city", "research_areas": ["infectious_disease"], "years": {"start": 2019},
        "geography": ["city"], "shape": "rate_table", "grain": "One row per place and year.", "refresh": "annual",
        "licence": {"id": "no-terms-stated", "redistribution": False, "terms_url": "https://example.gov/"},
        "citation": "City.", "codebook_url": "https://example.gov/",
        "source": {"portal": "tableau", "host": "dash.example.gov", "dataset": "Toy", "government_host": True,
                   "browser": True, "landing_url": "https://dash.example.gov/views/Toy/Main",
                   "api_url": "https://dash.example.gov/views/Toy",
                   "tableau": {"views": views_cfg}},
        "contract": "contracts/toy_dashboard.odcs.yaml", "semantic_model": "semantic/toy_dashboard.yaml",
        "status": "draft",
    })  # fmt: skip


def raw(
    url: str,
    body: bytes,
    *,
    walk_choices: tuple[str, ...] = (),
    walk_bodies: tuple[bytes, ...] = (),
    walk_shown: tuple[str, ...] = (),
) -> RawFetch:
    return RawFetch(
        url=url,
        content=body,
        sha256=hashlib.sha256(body).hexdigest(),
        retrieved_at=datetime(2026, 11, 24, tzinfo=UTC),
        walk_choices=walk_choices,
        walk_bodies=walk_bodies,
        walk_shown=walk_shown,
    )
