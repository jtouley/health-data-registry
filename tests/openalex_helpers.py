"""A made-up OpenAlex for the tests: answers /works filter requests and /rate-limit, offline."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit


def work(
    n: int, *, title: str = "A synthetic work", doi: str | None = None, pmid: str | None = None
) -> dict[str, Any]:
    """One made-up work as OpenAlex lays it out, affiliations included."""
    address = None if doi is None else f"https://doi.org/{doi}"
    ids = {"openalex": f"https://openalex.org/W{n}"}
    if address:
        ids["doi"] = address
    if pmid:
        ids["pmid"] = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}"
    return {
        "id": ids["openalex"],
        "doi": address,
        "ids": ids,
        "title": title,
        "type": "article",
        "publication_date": "2021-03-05",
        "publication_year": 2021,
        "language": "en",
        "authorships": [
            {
                "author_position": "first",
                "raw_author_name": "Sam Synthetic",
                "author": {"id": "https://openalex.org/A1", "display_name": "Sam Synthetic", "orcid": None},
                "institutions": [{"display_name": "Nowhere Hospital"}],
                "raw_affiliation_strings": ["Nowhere Hospital"],
            }
        ],
        "is_authors_truncated": False,
        "biblio": {"volume": "1"},
        "primary_location": {"source": {"display_name": "Synthetic Journal"}},
        "cited_by_count": 0,
        "referenced_works": [],
        "is_retracted": False,
        "is_pulled": False,
        "pull_notice_works": [],
        "updated_date": "2026-01-01T00:00:00",
    }


def asked(url: str) -> tuple[str, list[str]]:
    """(doi or pmid, the ids one /works request asks for)."""
    kind, _, values = parse_qs(urlsplit(url).query)["filter"][0].partition(":")
    return kind, values.split("|")


def answer(
    works: list[Mapping[str, Any]],
    *,
    cost: float = 0.0001,
    count: int | None = None,
    cursor: str | None = None,
) -> bytes:
    """A /works page; ``cursor`` is where the next one starts, None after the last."""
    meta = {"count": len(works) if count is None else count, "cost_usd": cost, "next_cursor": cursor}
    return json.dumps({"meta": meta, "results": works}).encode()


def rate_limit(remaining: float) -> bytes:
    return json.dumps({"api_key": "syn...key", "rate_limit": {"daily_remaining_usd": remaining}}).encode()


def openalex_publisher(marker: str) -> Callable[[str, bytes | None], bytes]:
    """Every request finds one work, for the first id asked, titled with ``marker``."""

    def serve(url: str, _body: bytes | None) -> bytes:
        if url.endswith("/rate-limit"):
            return rate_limit(1.0)
        if "cursor=" in url:  # the later works of first authors: none
            return answer([])
        kind, values = asked(url)
        n = sum(map(ord, values[0]))
        found = work(n, title=f"A synthetic work, {marker}", **{kind: values[0]})
        return answer([found])

    return serve
