"""Shared by tests/test_tableau.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from health_data_registry.registry import CatalogEntry
from health_data_registry.store import RawFetch


def _words(suppressed_by: dict[str, str] | None, words: list[str] | None) -> list[str]:
    """A view with a marker field declares its words; "<16" unless a test names others."""
    if words is not None:
        return words
    return ["<16"] if suppressed_by else []


def entry(
    worksheets: dict[str, str],
    views: tuple[str, ...] = ("TB",),
    suppressed_by: dict[str, str] | None = None,
    period: str | None = None,
    suppression_words: list[str] | None = None,
) -> CatalogEntry:
    return CatalogEntry.model_validate({
        "id": "toy_dashboard", "title": "Toy dashboard", "agency": "City", "publisher": "City health department",
        "level": "city", "research_areas": ["infectious_disease"], "years": {"start": 2019},
        "geography": ["city"], "shape": "rate_table", "grain": "One row per place and year.", "refresh": "annual",
        "licence": {"id": "no-terms-stated", "redistribution": False, "terms_url": "https://example.gov/"},
        "citation": "City.", "codebook_url": "https://example.gov/",
        "source": {"portal": "tableau", "host": "dash.example.gov", "dataset": "Toy", "government_host": True,
                   "browser": True, "landing_url": "https://dash.example.gov/views/Toy/Main",
                   "api_url": "https://dash.example.gov/views/Toy",
                   "tableau": {"views": [{"view": v, "worksheets": worksheets,
                                          "suppressed_by": suppressed_by or {},
                                          "suppression_words": _words(suppressed_by, suppression_words),
                                          "period": period} for v in views]}},
        "contract": "contracts/toy_dashboard.odcs.yaml", "semantic_model": "semantic/toy_dashboard.yaml",
        "status": "draft",
    })  # fmt: skip


def raw(url: str, body: bytes) -> RawFetch:
    return RawFetch(url=url, content=body, sha256=hashlib.sha256(body).hexdigest(),
                    retrieved_at=datetime(2026, 11, 24, tzinfo=UTC))  # fmt: skip
