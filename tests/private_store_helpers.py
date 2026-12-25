"""Shared by tests/test_private_store.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from typing import Any


def a_row(doi_: str, **over: Any) -> dict[str, Any]:
    r: dict[str, Any] = {
        "doi": doi_, "conference": "IDWeek", "year": 2025, "granularity": "abstract", "title": "T",
        "doi_url": f"https://doi.org/{doi_}", "page_url": f"https://doi.org/{doi_}", "abstract_tier": "link_only",
        "metadata_sources": "crossref", "metadata_terms": "x", "source_url": "https://api.crossref.org/x",
        "raw_sha256": "0" * 64, "retrieved_at": "2026-11-24T12:00:00+00:00",
    }  # fmt: skip
    r.update(over)
    return r
