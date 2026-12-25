"""A fake croiconference.org: tiny hand-written listing and abstract pages (hard rule 5), shared by
tests/test_croi_listing.py and the ingest smoke test (tests/ingest_smoke_helpers.py)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from health_data_registry.fetch import FetchRefused
from health_data_registry.store import RawFetch

INDEX, TEXT = "croi_abstracts_index", "croi_abstracts_text"
HOST = "www.croiconference.org"
BASE = f"https://{HOST}"
YEAR = 2025
PER_PAGE = 10
WHEN = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
TITLES = {
    0: "HIV incidence in Kenya: a prospective cohort",
    1: "Tuberculosis screening in South Africa",
    2: "Lenacapavir PrEP uptake in the United States",
}


def number(i: int) -> str:
    return str(100 + i)


def page_url(i: int, year: int = YEAR) -> str:
    return f"{BASE}/abstract/{5000 + i}-{year}/"


def poster_url(i: int) -> str:
    return f"{BASE}/wp-content/uploads/poster-{number(i)}.pdf"


def title(i: int) -> str:
    return TITLES.get(i % 3, "") + f" ({i})"


def listing_url(page: int, year: int = YEAR) -> str:
    return f"{BASE}/search-abstracts/page/{page}/?aa=&at=&an=&sn=&kw=&yr={year}&st=&q=1"


def listing_html(entries: list[int], total: int, *, year: int = YEAR) -> bytes:
    items = "".join(
        f'<div class="post-entry-content"><h3 class="entry-title"><a href="{page_url(i, year)}" '
        f'title="{number(i)} – {title(i)}">{number(i)} – {title(i)}</a></h3></div>'
        for i in entries
    )
    return (
        f'<form><select name="yr"><option value="">Any year</option><option value="{year}">{year}</option>'
        "</select></form>"
        f'<p class="abstract-search-results-count">{total:,} Results</p>'
        f'<div id="abstract-search-results-list">{items}</div>'
    ).encode()


def abstract_html(i: int, *, shown_number: str | None = None, sidebar_number: str | None = None) -> bytes:
    n = shown_number or number(i)
    side = sidebar_number or n
    return (
        '<body class="single single-abstract">'
        f'<h1 class="entry-title">{n} – {title(i)}</h1>'
        '<article class="abstract abstract-session-type-poster abstract-category-hiv-prevention">'
        f'<div class="entry-content"><p>Background</p><p>{title(i)}. We followed people with HIV in a '
        "cohort and report incidence over two years of follow-up in clinics.</p></div></article>"
        f'<div class="abstract-sidebar-content"><h4>Abstract Number</h4><div class="abstract-sidebar-text">{side}'
        "</div></div>"
        '<div class="abstract-sidebar-content"><h4>Session Title</h4><div class="abstract-sidebar-text">'
        "(P-A1) Prevention</div></div>"
        '<div class="abstract-sidebar-content"><h4>Authors</h4><div class="abstract-sidebar-text">'
        "A. Author, B. Author</div></div>"
        f'<a title="Download Poster" href="{poster_url(i)}">Download Poster</a>'
    ).encode()


class Site:
    """croiconference.org with ``n`` abstracts for YEAR, 10 to a listing page. A getter: url -> RawFetch."""

    def __init__(self, n: int = 13, year: int = YEAR) -> None:
        self.calls: list[str] = []
        self.pages: dict[str, bytes | int] = {}
        self.add_year(n, year)

    def add_year(self, n: int, year: int) -> None:
        ids = list(range(n))
        for p in range(max(1, -(-n // PER_PAGE))):
            self.pages[listing_url(p + 1, year)] = listing_html(
                ids[p * PER_PAGE : (p + 1) * PER_PAGE], n, year=year
            )
        for i in ids:
            self.pages[page_url(i, year)] = abstract_html(i)

    def __call__(self, url: str) -> RawFetch:
        self.calls.append(url)
        body = self.pages.get(url, 404)
        if isinstance(body, int):
            raise FetchRefused("http_error", f"The publisher answered with status {body}.", status=body)
        return RawFetch(url=url, content=body, sha256=hashlib.sha256(body).hexdigest(), retrieved_at=WHEN)
