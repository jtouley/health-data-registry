"""Shared by tests/test_doi_abstracts.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from health_data_registry.adapters import doi_abstracts as doi
from health_data_registry.fetch import FetchRefused
from health_data_registry.store import RawFetch

CC_BY = "https://creativecommons.org/licenses/by/4.0/"


WHEN = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)


def cr_item(n: int, **over: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "DOI": f"10.1093/ofid/ofaf695.{n:03d}",
        "title": [f"{n}. <i>Candida auris</i> in a cohort &amp; more"],
        "author": [{"given": "Ana", "family": "Ruiz"}, {"name": "IDWeek Study Group"}, {"family": "Lee"}],
        "container-title": ["Open Forum Infectious Diseases"],
        "volume": "13",
        "issue": "Supplement_1",
        "page": "S1",
        "published": {"date-parts": [[2026, 1, 9]]},
        "license": [
            {"URL": "https://www.elsevier.com/tdm/userlicense/1.0/", "content-version": "tdm"},
            {"URL": CC_BY, "content-version": "vor"},
        ],
        "abstract": "<jats:p>Background  we studied\nMRSA.</jats:p>",
    }
    item.update(over)
    return item


def crossref_body(items: list[Any], *, cursor: str | None = "next", total: int | None = None) -> bytes:
    msg: dict[str, Any] = {"items": items, "total-results": len(items) if total is None else total}
    if cursor is not None:
        msg["next-cursor"] = cursor
    return json.dumps({"status": "ok", "message": msg}).encode()


def oa_work(n: int, **over: Any) -> dict[str, Any]:
    w: dict[str, Any] = {
        "doi": f"https://doi.org/10.1093/OFID/ofaf695.{n:03d}",
        "title": f"{n}. Candida auris in a cohort",
        "publication_date": "2026-01-09",
        "publication_year": 2026,
        "authorships": [{"raw_author_name": "Ana Ruiz"}, {"author": {"display_name": "B. Lee"}}, "junk"],
        "abstract_inverted_index": {"in": [1], "Kenya": [2], "Cohort": [0]},
        "primary_location": {"license": "cc-by", "source": {"display_name": "OFID"}},
        "biblio": {"volume": "13", "issue": "Supplement_1", "first_page": "S10", "last_page": "S11"},
    }
    w.update(over)
    return w


def epmc_result(n: int, **over: Any) -> dict[str, Any]:
    r: dict[str, Any] = {
        "doi": f"10.1093/ofid/ofaf695.{n:03d}",
        "title": f"{n}. Candida auris in a cohort.",
        "authorString": "Ruiz A, Lee B.",
        "journalInfo": {"volume": "13", "issue": "Suppl 1", "journal": {"title": "Open Forum Infect Dis"}},
        "pageInfo": "S12",
        "firstPublicationDate": "2026-01-10",
        "abstractText": "Europe PMC text.",
        "license": "cc by",
        "pmid": "41000001",
        "pmcid": "PMC9000001",
    }
    r.update(over)
    return r


def raw(url: str, body: bytes) -> RawFetch:
    return RawFetch(url=url, content=body, sha256=hashlib.sha256(body).hexdigest(), retrieved_at=WHEN)


class FakeApis:
    """A getter that answers like the three APIs, from synthetic records, and remembers what it was asked."""

    def __init__(self, crossref_pages: list[bytes], *, epmc_fails: bool = False) -> None:
        self.pages = list(crossref_pages)
        self.urls: list[str] = []
        self.epmc_fails = epmc_fails

    def __call__(self, url: str) -> RawFetch:
        self.urls.append(url)
        host = urlsplit(url).hostname
        if host == doi.CROSSREF_HOST:
            return raw(url, self.pages.pop(0))
        if host == doi.OPENALEX_HOST:
            asked = parse_qs(urlsplit(url).query)["filter"][0].removeprefix("doi:").split("|")
            works = [oa_work(int(d.rsplit(".", 1)[1]), doi=f"https://doi.org/{d}") for d in asked]
            works.append(oa_work(500))  # a DOI nobody asked for is ignored
            return raw(url, json.dumps({"results": works}).encode())
        if self.epmc_fails:
            raise FetchRefused("http_error", "The publisher answered with status 503.", status=503)
        return raw(url, json.dumps({"resultList": {"result": [epmc_result(1), epmc_result(501)]}}).encode())


def two_pages() -> list[bytes]:
    return [
        crossref_body(
            [cr_item(1), cr_item(2, volume="12"), cr_item(3, license=None, abstract=None)], total=5
        ),
        crossref_body([cr_item(4), cr_item(1)], cursor="last", total=5),
        crossref_body([], cursor=None, total=5),
    ]
