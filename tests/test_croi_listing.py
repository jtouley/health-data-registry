"""CROI as config on the crawler factory (#300, PR A): the html_table listing crawl into its two private stores, on a
fake croiconference.org (tiny hand-written pages, a fake clock, no network).

Ported from the CROI branch's crawl tests (#30, D26 to D28) as listing-shape cases:

- D26: a year is stored only at the listing's own total; a short or failed listing stores nothing, keeps the
  checkpoint, and resumes; a year not held never reads as "no prior work";
- D27: data first, checkpoint last; a crash after any single write resumes to identical stores;
- D28: one crawler per host, across processes;
- slices: a request budget stops the crawl between two requests, and the next run carries on;
- abstract text only in the text store; poster PDFs linked, never fetched; the 120 s floor.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import access, checkpoint, listing, private, private_listing, tools
from health_data_registry import crawl as crawl_mod
from health_data_registry import fetch as fetch_mod
from health_data_registry.access import in_scope
from health_data_registry.adapters import html, html_table
from health_data_registry.listing import ListingState
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from tests.croi_pages import (
    BASE,
    HOST,
    INDEX,
    PER_PAGE,
    TEXT,
    WHEN,
    YEAR,
    Site,
    abstract_html,
    listing_html,
    listing_url,
    number,
    page_url,
    poster_url,
    title,
)
from tests.host_lock_helpers import holding


@pytest.fixture(autouse=True)
def _locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_CRAWL_LOCKS", str(tmp_path / "locks"))


class Clock:
    def __init__(self) -> None:
        self.now = 2_000_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(listing, "time", SimpleNamespace(time=c, sleep=c.sleep))
    return c


def crawl(
    catalogue: Registry, lake: Path, site: Site, years: list[int] | None = None, **kw: Any
) -> private_listing.CrawlRun:
    return private_listing.crawl_into_private(catalogue, lake, INDEX, years or [YEAR], get=site, **kw)


def stores(lake: Path, year: int = YEAR) -> dict[str, bytes]:
    """The rows a fellow's answers are read from (each store's year partition), byte for byte."""
    out = {}
    for sid in (INDEX, TEXT):
        p = lake / "private" / sid / f"year={year}.jsonl"
        if p.is_file():
            out[sid] = p.read_bytes()
    return out


def rows(lake: Path, sid: str, year: int = YEAR) -> list[dict[str, Any]]:
    p = lake / "private" / sid / f"year={year}.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]


def manifest(lake: Path, sid: str, year: int = YEAR) -> dict[str, Any] | None:
    return private.read_manifest(lake / "private" / sid, f"year={year}")


def held_so_far(lake: Path, year: int = YEAR) -> int:
    """The abstracts both stores hold of an unfinished year, each marked as not complete."""
    held = set()
    for sid in (INDEX, TEXT):
        m = manifest(lake, sid, year)
        assert m is not None and m["complete"] is False and m["rows"] == len(rows(lake, sid, year))
        held.add((m["rows"], m["listing_total"]))
    ((n, _total),) = held
    return int(n)


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory, catalogue: Registry) -> dict[int, dict[str, bytes]]:
    """The stores a clean crawl of the 3- and 13-abstract sites writes: every other run must write the same."""
    out = {}
    for n in (3, 13):
        lake = tmp_path_factory.mktemp(f"site{n}")
        c = Clock()
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("HDR_CRAWL_LOCKS", str(lake / "locks"))
            mp.setattr(listing, "time", SimpleNamespace(time=c, sleep=c.sleep))
            assert crawl(catalogue, lake, Site(n)).finished
        out[n] = stores(lake)
    return out


# ----------------------------------------------------------------------------------------------- a whole year


@pytest.mark.parametrize("n", [3, 13])
def test_a_year_is_stored_whole_in_both_stores(
    tmp_path: Path, catalogue: Registry, clock: Clock, n: int, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(n)
    run = crawl(catalogue, tmp_path, site)
    assert [(y.year, y.complete, y.total, y.stored, y.code) for y in run.years] == [(YEAR, True, n, n, None)]
    assert run.ok and run.finished
    assert stores(tmp_path) == reference[n]
    pages = -(-n // PER_PAGE)
    assert len(site.calls) == pages + n  # each listing page and each abstract once
    assert set(clock.slept) == {120.0}  # never faster than the catalog's 120 s floor
    for sid in (INDEX, TEXT):
        m = manifest(tmp_path, sid)
        assert m is not None and m["complete"] is True and m["rows"] == n


def test_an_abstract_address_may_carry_no_year(catalogue: Registry) -> None:
    """One page addressed by its title (or by a number, a year and a counter) used to stop its whole year."""
    entry = catalogue.get(INDEX).entry
    assert entry.source.html_table and entry.source.html_table.listing
    cfg = entry.source.html_table.listing
    paths = [
        "2457-2025",
        "1739-2025-td",
        "2469-2025-2",
        "controversies-in-hepatitis-b",
        "hiv-incidence-in-2019",
    ]
    links = "".join(
        f'<div class="post-entry-content"><h3 class="entry-title"><a href="{BASE}/abstract/{p}/">1 – T</a></h3></div>'
        for p in paths
    )
    page = f'<p class="abstract-search-results-count">5 Results</p><div id="abstract-search-results-list">{links}</div>'
    _, items = html_table.listing_page(entry, cfg, page.encode(), listing_url(1))
    assert [i.year for i in items] == [2025, 2025, 2025, None, None]


def test_the_index_rows_carry_the_page_as_printed_and_the_word_rule_tags(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    crawl(catalogue, tmp_path, Site(3))
    first = rows(tmp_path, INDEX)[0]
    assert first == {
        "abstract_number": "100",
        "year": YEAR,
        "conference": "CROI (Conference on Retroviruses and Opportunistic Infections)",
        "title": "HIV incidence in Kenya: a prospective cohort (0)",
        "authors": "A. Author, B. Author",
        "session_type": "poster",
        "session_title": "(P-A1) Prevention",
        "category": "hiv-prevention",
        "page_url": page_url(0),
        "poster_url": poster_url(0),
        "condition_tags": "hiv",
        "design_tags": "cohort",
        "data_source_tags": "",
        "geography_tags": "kenya",
        "parse_problems": None,
        "source_url": page_url(0),
        "raw_sha256": hashlib.sha256(abstract_html(0)).hexdigest(),
        "retrieved_at": WHEN.isoformat(),
    }


def test_a_stored_year_costs_no_request(tmp_path: Path, catalogue: Registry, clock: Clock) -> None:
    site = Site(3)
    crawl(catalogue, tmp_path, site)
    site.calls.clear()
    run = crawl(catalogue, tmp_path, site)
    assert run.finished and run.years[0].skipped and site.calls == []
    assert "already stored whole" in " ".join(run.lines())


def test_a_lost_store_is_rebuilt_from_the_kept_pages(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(3)
    crawl(catalogue, tmp_path, site)
    (tmp_path / "private" / INDEX / f"year={YEAR}.jsonl").unlink()
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished
    assert site.calls == [
        listing_url(1)
    ]  # the listing's total is checked once; no abstract page is read again
    assert stores(tmp_path) == reference[3]


def test_text_only_in_the_text_store_and_posters_linked_never_fetched(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    crawl(catalogue, tmp_path, site)
    index, text = rows(tmp_path, INDEX), rows(tmp_path, TEXT)
    assert all("abstract_text" not in r for r in index)
    body = (tmp_path / "private" / INDEX / f"year={YEAR}.jsonl").read_text(encoding="utf-8")
    assert "We followed people with HIV" not in body  # no sentence of the text in the index
    assert all(r["abstract_text"].startswith("Background\n") for r in text)
    assert set(text[0]) == {
        "abstract_number",
        "year",
        "abstract_text",
        "page_url",
        "raw_sha256",
        "retrieved_at",
    }
    assert index[0]["poster_url"] == poster_url(0)
    assert not any(u.endswith(".pdf") or "/wp-content/" in u for u in site.calls)
    assert (
        not (tmp_path / "datasets").exists() and not (tmp_path / "raw").exists()
    )  # nothing in the public lake
    kept = list((tmp_path / "private" / "_crawl" / "raw").iterdir())  # the pages read, kept privately
    assert len(kept) == 4  # the listing page and three abstract pages
    for p in (tmp_path / "private").rglob("*.jsonl"):
        assert p.stat().st_mode & 0o077 == 0
    assert (tmp_path / "private" / "_crawl").stat().st_mode & 0o077 == 0


def test_a_poster_link_is_outside_the_scope_the_crawl_may_fetch(catalogue: Registry) -> None:
    from health_data_registry.access import in_scope

    src = catalogue.get(INDEX).entry.source
    assert in_scope(src, page_url(0)) and in_scope(src, listing_url(1))
    assert not in_scope(src, poster_url(0))


def test_one_crawl_builds_both_stores(catalogue: Registry) -> None:
    index, text = catalogue.get(INDEX), catalogue.get(TEXT)
    assert private_listing.group(catalogue, index) == private_listing.group(catalogue, text) == [index, text]
    assert index.entry.hosting == text.entry.hosting == "private"
    assert index.entry.private_store and text.entry.private_store


# ------------------------------------------------------------------------------- D26: complete or nothing


def test_an_empty_listing_page_before_the_total_stores_nothing_and_resumes(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(13)
    good = site.pages[listing_url(2)]
    site.pages[listing_url(2)] = listing_html([], 13)  # "13 Results" and none listed
    run = crawl(catalogue, tmp_path, site)
    year = run.years[0]
    assert (year.complete, year.code, year.total, year.crawled) == (False, "crawl_incomplete", 13, 10)
    assert not run.ok and "13 results but 10 item pages were read" in (year.stopped or "")
    assert any("run the same command again to carry on" in line for line in run.lines())
    assert held_so_far(tmp_path) == 10  # what was read is stored as part of the year
    site.pages[listing_url(2)] = good
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished
    assert [u for u in site.calls if "/abstract/" in u] == [page_url(i) for i in range(10, 13)]  # resumed
    assert stores(tmp_path) == reference[13]


@pytest.mark.parametrize("status", [503, 403])
def test_a_failed_listing_page_stops_the_year(
    tmp_path: Path, catalogue: Registry, clock: Clock, status: int
) -> None:
    site = Site(13)
    site.pages[listing_url(2)] = status
    run = crawl(catalogue, tmp_path, site)
    year = run.years[0]
    assert (
        not year.complete and year.code == "crawl_incomplete" and f"status {status}" in (year.stopped or "")
    )
    assert not run.ok and held_so_far(tmp_path) == 10


def test_a_listing_that_runs_out_before_its_total_is_never_complete(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    site.pages[listing_url(2)] = 404
    year = crawl(catalogue, tmp_path, site).years[0]
    assert year.code == "crawl_incomplete" and "13 results but 10 item pages were read" in (
        year.stopped or ""
    )
    assert held_so_far(tmp_path) == 10


def test_a_listed_page_of_another_year_stops_the_year(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    site.pages[listing_url(2)] = listing_html([10, 11, 12], 13).replace(b"5012-2025", b"5012-2024")
    site.pages[page_url(12, 2024)] = abstract_html(12)
    year = crawl(catalogue, tmp_path, site).years[0]
    assert not year.complete and year.code == "layout_changed" and "an item of 2024" in (year.stopped or "")
    assert stores(tmp_path) == {}


def test_a_page_whose_number_differs_from_the_listing_is_stored_and_named(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    site.pages[page_url(1)] = abstract_html(
        1, shown_number="777"
    )  # heading and sidebar agree, the listing doesn't
    run = crawl(catalogue, tmp_path, site)
    assert run.finished and run.years[0].stored == 3
    row = rows(tmp_path, INDEX)[1]
    assert row["abstract_number"] == "777" and row["title"] == title(1)
    assert row["parse_problems"] == "Abstract Number: the listing numbers this page differently"
    assert any(
        "1 of 3 saved pages didn't parse in full" in line and page_url(1) in line for line in run.lines()
    )


def test_a_heading_with_another_number_keeps_the_whole_heading_and_is_named(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    site.pages[page_url(1)] = abstract_html(1, shown_number="999", sidebar_number=number(1))  # heading only
    assert crawl(catalogue, tmp_path, site).finished
    row = rows(tmp_path, INDEX)[1]
    assert row["abstract_number"] == number(1) and row["title"] == f"999 – {title(1)}"
    assert "starts with a number that isn't the page's Abstract Number" in row["parse_problems"]


def older_page(i: int, heading: str) -> bytes:
    """An abstract page before 2025: the heading is the title alone, the number is only in the sidebar."""
    return abstract_html(i).replace(f"{number(i)} – {title(i)}</h1>".encode(), f"{heading}</h1>".encode())


def older_listing(headings: list[str]) -> bytes:
    page = listing_html(list(range(len(headings))), len(headings))
    for i, heading in enumerate(headings):
        page = page.replace(f">{number(i)} – {title(i)}</a>".encode(), f">{heading}</a>".encode())
    return page


@pytest.mark.parametrize(
    "heading",
    ["Invented study of an invented cohort", "COVID-19 – an invented review", "HIV-1 – invented methods"],
)
def test_a_year_that_prints_titles_without_numbers_is_read_and_no_title_is_cut(
    tmp_path: Path, catalogue: Registry, clock: Clock, heading: str
) -> None:
    site = Site(1)
    site.pages[listing_url(1)] = older_listing([heading])
    site.pages[page_url(0)] = older_page(0, heading)
    run = crawl(catalogue, tmp_path, site)
    assert run.finished and not run.years[0].unread
    eng = Engine(registry=catalogue, lake=tmp_path, hub=None, fetch_at_run_time=False)
    said = tools.query_sql(eng, f"SELECT count(*) FROM {INDEX}", fmt="json")
    assert isinstance(said, dict) and not any("printed its number, title" in n for n in said["notes"])
    row = rows(tmp_path, INDEX)[0]
    assert (row["abstract_number"], row["title"], row["parse_problems"]) == (number(0), heading, None)


def test_one_odd_page_in_the_middle_of_a_year_is_saved_kept_and_named(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    odd = b'<body class="single-abstract"><article class="abstract"><h2>Invented new layout</h2></article>'
    site.pages[page_url(6)] = odd
    run = crawl(catalogue, tmp_path, site)
    year = run.years[0]
    assert run.finished and (year.stored, year.crawled, year.code) == (13, 13, None)
    assert (tmp_path / "private" / "_crawl" / "raw" / hashlib.sha256(odd).hexdigest()).read_bytes() == odd
    row = next(r for r in rows(tmp_path, INDEX) if r["page_url"] == page_url(6))
    assert (row["abstract_number"], row["title"]) == (None, None)
    for named in ("Abstract Number: missing", "title: the page has no heading", "block_text"):
        assert named in row["parse_problems"]
    text = next(r for r in rows(tmp_path, TEXT) if r["page_url"] == page_url(6))
    assert text["abstract_text"] is None
    report = [line for line in run.lines() if "didn't parse in full" in line]
    assert len(report) == 1 and "1 of 13 saved pages" in report[0] and page_url(6) in report[0]
    # ... and an answer from these rows says so
    eng = Engine(registry=catalogue, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = tools.find_prior_work(catalogue, eng, condition="hiv", conference="CROI", fmt="json")
    assert isinstance(out, dict) and "refused" not in out
    assert any("1 abstract(s) in the years searched couldn't be read in full" in n for n in out["notes"])
    # ... as the contract's quality rule counts it wherever the whole table is read
    sql = tools.query_sql(eng, f"SELECT count(*) FROM {INDEX}", fmt="json")
    assert isinstance(sql, dict) and any(
        "1 of the abstracts are held without a number" in n for n in sql["notes"]
    )


def test_the_report_names_an_unread_page_the_day_it_is_saved(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    site.pages[page_url(1)] = b'<body class="single-abstract"><h2>Invented new layout</h2>'
    run = crawl(catalogue, tmp_path, site, max_requests=5)  # the year is nowhere near complete
    assert not run.years[0].complete and held_so_far(tmp_path) == 4
    assert any("1 of 4 saved pages didn't parse in full" in line for line in run.lines())


def break_block_text(mp: pytest.MonkeyPatch) -> None:
    """The body parser refuses every page, as after a regression."""
    from dataclasses import replace

    from health_data_registry.adapters import extensions

    def broken(args: Any, content: bytes, url: str) -> list[dict[str, str]]:
        raise extensions.ExtensionLayoutRefused(f"{url} is laid out another way")

    extensions._load()
    mp.setitem(extensions.EXTENSIONS, "block_text", replace(extensions.EXTENSIONS["block_text"], run=broken))


def test_a_parsing_fix_reads_the_saved_pages_again_with_no_request(
    tmp_path: Path,
    catalogue: Registry,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    reference: dict[int, dict[str, bytes]],
) -> None:
    site = Site(3)
    with monkeypatch.context() as mp:
        break_block_text(mp)
        assert crawl(catalogue, tmp_path, site).finished
    assert [r["abstract_text"] for r in rows(tmp_path, TEXT)] == [None] * 3
    site.calls.clear()
    run = crawl(catalogue, tmp_path, site)  # the year is stored; its saved pages are read again
    assert site.calls == [] and run.finished
    assert stores(tmp_path) == reference[3]


def test_a_stored_year_gets_the_raised_numbers_from_its_saved_pages(
    tmp_path: Path, catalogue: Registry, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A year stored when 10<sup>5</sup> read as 105 is built again from its saved pages, with no request."""
    site = Site(3)
    site.pages[page_url(1)] = abstract_html(1).replace(
        b"<p>Background</p>", b"<p>Background: over 10<sup>5</sup> copies/mL</p>"
    )
    with monkeypatch.context() as mp:
        mp.setattr(html, "raises_a_number", lambda node, before: False)  # as version 1 read it
        assert crawl(catalogue, tmp_path, site).finished
    assert "over 105 copies/mL" in rows(tmp_path, TEXT)[1]["abstract_text"]
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished
    assert site.calls == []
    assert "over 10^5 copies/mL" in rows(tmp_path, TEXT)[1]["abstract_text"]


def test_an_empty_body_and_missing_authors_are_named(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    page = abstract_html(1).replace(b"<h4>Authors</h4>", b"<h4>Somebody</h4>")
    start = page.index(b'<div class="entry-content">') + len(b'<div class="entry-content">')
    site.pages[page_url(1)] = page[:start] + page[page.index(b"</div></article>") :]
    assert crawl(catalogue, tmp_path, site).finished
    problems = rows(tmp_path, INDEX)[1]["parse_problems"]
    assert "body: nothing read" in problems and "Authors: nothing read" in problems


def test_a_parser_regression_never_blanks_a_stored_row(
    tmp_path: Path, catalogue: Registry, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(3)
    assert crawl(catalogue, tmp_path, site).finished
    good = stores(tmp_path)
    break_block_text(monkeypatch)
    year = crawl(catalogue, tmp_path, site).years[0]
    assert stores(tmp_path) == good
    assert not year.complete and year.code == "layout_changed"
    assert "3 saved page(s) now read blank" in str(year.stopped) and page_url(0) in str(year.stopped)


def test_one_page_listed_under_two_years_is_named_and_the_run_goes_on(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    shared = "https://www.croiconference.org/abstract/a-title-with-no-year/"
    for year in (YEAR, YEAR + 1):
        site.add_year(3, year)
        key = listing_url(1, year)
        body = site.pages[key]
        assert isinstance(body, bytes)
        site.pages[key] = body.replace(page_url(0, year).encode(), shared.encode())
    site.pages[shared] = abstract_html(0)
    first, second = crawl(catalogue, tmp_path, site, [YEAR, YEAR + 1]).years
    assert first.complete and not second.complete and second.code == "duplicate_key"
    assert str(YEAR + 1) in str(second.stopped) and shared in str(second.stopped)
    assert stores(tmp_path, YEAR + 1) == {}


def test_a_page_selector_the_reader_cannot_use_is_refused_at_load() -> None:
    cfg = private_listing.listing_config(load_registry().get(INDEX).entry)
    with pytest.raises(ValueError, match="page_selector"):
        type(cfg).model_validate({**cfg.model_dump(), "page_selector": "body > div:has(a)"})


def test_a_challenge_page_stops_the_run_and_is_asked_for_again(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(3)
    good = site.pages[page_url(1)]
    site.pages[page_url(1)] = b'<body class="challenge"><p>Checking your browser.</p>'
    run = crawl(catalogue, tmp_path, site, [YEAR, YEAR + 1])
    assert [(y.year, y.code, y.crawled) for y in run.years] == [(YEAR, "challenge_page", 1)]
    assert not run.ok and held_so_far(tmp_path) == 1
    site.pages[page_url(1)] = good
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished
    assert page_url(1) in site.calls and page_url(0) not in site.calls
    assert stores(tmp_path) == reference[3]


def test_a_checkpoint_from_before_parsing_moved_downstream_keeps_its_pages(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    """A year in progress when this changed: its checkpoint names the old parsing and its items hold parsed
    records. No saved page is asked for again."""
    site = Site(13)
    crawl(catalogue, tmp_path, site, max_requests=5)
    folder = tmp_path / "private" / "_crawl" / "crawl_state" / "listing" / INDEX / str(YEAR)
    ck = json.loads((folder / "checkpoint.json").read_text())
    assert len(ck["done"]) == 4
    del ck["walked"]
    (folder / "checkpoint.json").write_text(json.dumps({**ck, "method": "0" * 64}))
    for p in (folder / "items").iterdir():
        doc = json.loads(p.read_text())
        del doc["listed_text"]
        p.write_text(json.dumps({**doc, "records": [{"heading": "as once parsed"}]}))
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished
    fetched = sorted(u for u in site.calls if "/abstract/" in u)
    assert fetched == sorted(page_url(i) for i in range(4, 13))
    assert listing_url(1) in site.calls and len(site.calls) == 2 + 9  # no walk started over
    assert stores(tmp_path) == reference[13]


def test_an_item_withdrawn_from_the_listing_does_not_leave_its_year_stuck(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    site.pages[page_url(2)] = 503
    crawl(catalogue, tmp_path, site)  # pages 0 and 1 saved
    site = Site(3)
    site.pages[listing_url(1)] = listing_html([1, 2], 2)
    for _ in range(2):
        run = crawl(catalogue, tmp_path, site)
    assert run.finished and [r["page_url"] for r in rows(tmp_path, INDEX)] == [page_url(1), page_url(2)]


def test_a_listing_of_zero_is_never_complete(tmp_path: Path, catalogue: Registry, clock: Clock) -> None:
    year = crawl(catalogue, tmp_path, Site(0)).years[0]
    assert not year.complete and year.code == "empty_listing" and stores(tmp_path) == {}


def test_two_pages_with_one_number_are_both_stored_and_named(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    site.pages[page_url(2)] = abstract_html(2, shown_number=number(1))
    site.pages[listing_url(1)] = listing_html([0, 1, 2], 3).replace(
        f"{number(2)} – {title(2)}".encode(), f"{number(1)} – {title(2)}".encode()
    )
    run = crawl(catalogue, tmp_path, site)
    assert run.finished and run.years[0].shared == [number(1)]
    assert [r["abstract_number"] for r in rows(tmp_path, INDEX)] == [number(0), number(1), number(1)]
    assert any("printed by more than one page" in line for line in run.lines())


def test_a_year_not_held_never_reads_as_no_prior_work(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    site.pages[listing_url(1)] = 503  # nothing of 2025 is read, so nothing of it is stored
    crawl(catalogue, tmp_path, site)
    eng = Engine(registry=catalogue, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = tools.find_prior_work(
        catalogue, eng, condition="influenza", years=str(YEAR), conference="CROI", fmt="json"
    )
    # No year of the store is held yet: the answer says the store can't be read, never that nothing matched.
    assert isinstance(out, dict) and out.get("refused") == "private_store_unavailable"
    assert "matched" not in out["message"]
    ok = tmp_path / "ok"
    crawl(catalogue, ok, Site(3))
    eng = Engine(registry=catalogue, lake=ok, hub=None, fetch_at_run_time=False)
    out = tools.find_prior_work(
        catalogue, eng, condition="influenza", years="2024-2025", conference="CROI", fmt="json"
    )
    # 2025 is held in full with no match, 2024 not at all: never answered as "no match" for 2024 (index_incomplete).
    assert isinstance(out, dict) and out.get("refused") == "index_incomplete"
    text = json.dumps(out)
    assert (
        "0 matching abstracts in 2025; 2024 is not in the index" in text
        and "holds no abstracts for 2024" in text
    )
    assert "not the same as no matching abstract" in text


def test_find_prior_work_reads_croi_beside_the_doi_conferences(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    crawl(catalogue, tmp_path, Site(3))
    eng = Engine(registry=catalogue, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = tools.find_prior_work(catalogue, eng, condition="tuberculosis", conference="CROI", fmt="json")
    assert isinstance(out, dict) and "refused" not in out, out
    cols = out["columns"]
    got = [dict(zip(cols, r, strict=True)) for r in out["rows"]]
    assert [(r["source_id"], r["title"], r["link"], r["doi"]) for r in got] == [
        (INDEX, title(1), page_url(1), None)
    ]
    # The crawl held its text, in the text store, so the row carries it.
    assert got[0]["abstract_text"] and not got[0]["abstract_text"].startswith("none")
    out = tools.find_prior_work(catalogue, eng, condition="hiv", conference="CROI", fmt="json")
    assert isinstance(out, dict) and len(out["rows"]) == 3
    assert all(r[out["columns"].index("abstract_text")] for r in out["rows"])
    counted = tools.find_prior_work(
        catalogue, eng, condition="hiv", conference="CROI", count_by=["year"], fmt="json"
    )
    assert isinstance(counted, dict) and counted["rows"] == [[YEAR, 3]]  # each abstract page counted once


def test_years_outside_the_catalog_are_refused(tmp_path: Path, catalogue: Registry) -> None:
    with pytest.raises(ValueError, match="outside"):
        private_listing.crawl_into_private(catalogue, tmp_path, INDEX, [2014], get=Site(3))
    with pytest.raises(private_listing.NotAListing):
        private_listing.listing_config(catalogue.get("cdc_nndss_weekly").entry)
    assert private_listing.years_of(catalogue.get(INDEX).entry) == [2022, 2023, 2024, 2025, 2026]


# ------------------------------------------------------------------------------------------------ slices


def test_a_slice_stops_between_two_requests_and_the_next_carries_on(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(13)
    run = crawl(catalogue, tmp_path, site, max_requests=5)
    year = run.years[0]
    assert (year.complete, year.code, year.crawled, run.requests) == (False, "slice_spent", 4, 5)
    assert len(site.calls) == 5 and run.ok and not run.finished  # a slice that ends mid-year is not a failure
    assert any("this slice is done; run the same command again to carry on" in line for line in run.lines())
    assert held_so_far(tmp_path) == 4
    assert len(clock.slept) == 4  # no wait is spent on a request that is never sent
    calls = len(site.calls)
    while not (run := crawl(catalogue, tmp_path, site, max_requests=5)).finished:
        assert run.ok and run.requests == 5
    assert stores(tmp_path) == reference[13]
    abstracts = [u for u in site.calls if "/abstract/" in u]
    assert sorted(abstracts) == sorted(
        page_url(i) for i in range(13)
    )  # each abstract read once over the slices
    assert len(site.calls) - calls <= 13 + 4  # only a listing page re-read where a slice stopped part way


def test_a_slice_goes_on_to_the_next_year_with_what_is_left(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3, year=2024)
    site.add_year(3, 2025)
    run = crawl(catalogue, tmp_path, site, years=[2024, 2025], max_requests=6)
    assert [(y.year, y.complete, y.code) for y in run.years] == [
        (2024, True, None),
        (2025, False, "slice_spent"),
    ]
    assert run.requests == 6 and run.ok
    assert manifest(tmp_path, INDEX, 2024) and held_so_far(tmp_path, 2025) == 1
    run = crawl(catalogue, tmp_path, site, years=[2024, 2025], max_requests=6)
    assert (
        run.finished and run.years[0].skipped and run.requests == 3
    )  # 2025's listing again, its last two pages


# ------------------------------------------------------------------------------- D27: crash after any write


class Crash(BaseException):
    """The process dies here (not an Exception: nothing in the crawl may catch it)."""


def _count_writes(monkeypatch: pytest.MonkeyPatch, crash_at: int | None) -> list[str]:
    """Count every write the crawl makes (pace, raw page, item, checkpoint, store rows and manifest), and crash
    right after the ``crash_at``-th has landed: between it and the next."""
    seen: list[str] = []

    def after(what: str) -> None:
        seen.append(what)
        if crash_at is not None and len(seen) == crash_at:
            raise Crash(what)

    def wrap(module: Any, name: str, label: Any) -> None:
        real = getattr(module, name)

        def counted(*a: Any, **kw: Any) -> Any:
            out = real(*a, **kw)
            after(label(a))
            return out

        monkeypatch.setattr(module, name, counted)

    wrap(access, "atomic_write", lambda a: a[0].name)  # the pace store
    wrap(listing, "atomic_write", lambda a: a[0].name)  # items and checkpoints
    wrap(listing, "write_raw", lambda a: "write_raw")  # raw pages
    wrap(private, "write_rows", lambda a: f"rows:{a[1].id}")  # a store's rows, then its manifest
    return seen


def test_a_crash_after_any_write_resumes_to_identical_stores(
    tmp_path: Path,
    catalogue: Registry,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    reference: dict[int, dict[str, bytes]],
) -> None:
    n = 13
    writes = _count_writes(monkeypatch, None)
    crawl(catalogue, tmp_path / "clean", Site(n))
    total = len(writes)
    assert {"checkpoint.json", "write_raw", f"rows:{INDEX}", f"rows:{TEXT}"} <= set(writes)
    monkeypatch.undo()

    def fresh() -> None:
        monkeypatch.setattr(listing, "time", SimpleNamespace(time=clock, sleep=clock.sleep))
        monkeypatch.setenv("HDR_CRAWL_LOCKS", str(tmp_path / "locks"))

    fresh()
    for k in range(1, total + 1):
        lake = tmp_path / f"crash-{k}"
        writes = _count_writes(monkeypatch, k)
        site = Site(n)
        with pytest.raises(Crash):
            crawl(catalogue, lake, site)  # the host lock goes with the "process"
        where = writes[-1]
        monkeypatch.undo()
        fresh()
        for _ in range(3):
            if crawl(catalogue, lake, site).finished:
                break
        assert stores(lake) == reference[n], f"crash after write {k} ({where})"
        fetched = [u for u in site.calls if "/abstract/" in u]
        assert len(fetched) - len(set(fetched)) <= 1, f"crash after write {k} re-read more than one abstract"
        assert not list(lake.rglob("*.tmp")), "no temp file left behind"


# ------------------------------------------------------------------------------- D28: one crawler per host


def test_a_second_process_cannot_crawl_croi_at_the_same_time(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(3)
    with holding(HOST, tmp_path / "locks" / f"{HOST}.lock"):
        run = crawl(catalogue, tmp_path, site)
        assert (run.years[0].complete, run.years[0].code) == (False, "host_locked")
        assert site.calls == []  # refused before any request
        assert any("run the same command again to carry on" in line for line in run.lines())
    assert crawl(catalogue, tmp_path, site).finished  # free once the other process let go
    assert stores(tmp_path) == reference[3]


def test_a_killed_crawler_leaves_no_stale_lock(tmp_path: Path, catalogue: Registry, clock: Clock) -> None:
    with holding(HOST, tmp_path / "locks" / f"{HOST}.lock") as p:
        p.kill()
        p.join(30)
        assert crawl(catalogue, tmp_path, Site(3)).finished


# ------------------------------------------------------------------------------------------------ the CLI


def test_the_cli_refuses_in_plain_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from health_data_registry import cli

    monkeypatch.setenv("HDR_LAKE", str(tmp_path))
    assert cli.parse_years("2022-2026") == [2022, 2023, 2024, 2025, 2026]
    assert cli.parse_years("2025") == [2025] and cli.parse_years(None) is None
    with pytest.raises(ValueError, match="backwards"):
        cli.parse_years("2026-2022")
    assert cli.main(["crawl-listing", "cdc_nndss_weekly"]) == 1
    assert "crawl-listing stopped" in capsys.readouterr().err
    assert cli.main(["crawl-listing", INDEX, "--years", "soon"]) == 1
    assert "Give a year" in capsys.readouterr().err
    assert cli.main(["crawl-listing", INDEX, "--years", "2014"]) == 1
    assert "outside" in capsys.readouterr().err
    assert cli.main(["crawl-listing", INDEX, "--max-requests", "0"]) == 1
    assert "1 or more" in capsys.readouterr().err


def test_the_cli_exits_0_on_a_slice_and_says_to_run_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    catalogue: Registry,
    clock: Clock,
) -> None:
    from health_data_registry import cli
    from health_data_registry import crawl as crawl_module

    monkeypatch.setenv("HDR_LAKE", str(tmp_path))
    site = Site(13)
    monkeypatch.setattr(crawl_module, "fetcher", lambda *a, **kw: site)
    assert cli.main(["crawl-listing", INDEX, "--years", str(YEAR), "--max-requests", "3"]) == 0
    out = capsys.readouterr().out
    assert "3 requests sent; this slice is done; run the same command again to carry on" in out
    site.pages[listing_url(2)] = 503
    assert cli.main(["crawl-listing", INDEX, "--years", str(YEAR)]) == 1  # a stop that isn't the budget
    assert "status 503" in capsys.readouterr().out


def test_refresh_names_the_crawl_command(catalogue: Registry, tmp_path: Path) -> None:
    from health_data_registry.crawl import PrivateTier, refresh_dataset

    with pytest.raises(PrivateTier, match="crawl-listing croi_abstracts_index"):
        refresh_dataset(catalogue.get(INDEX), tmp_path, Site(3))


# ------------------------------------------------------------------------------- nothing reaches a release


def test_croi_never_reaches_the_public_release(catalogue: Registry) -> None:
    from health_data_registry import publish

    for sid in (INDEX, TEXT):
        ds = catalogue.get(sid)
        assert ds.entry.hosting == "private" and not ds.entry.licence.redistribution
        assert not ds.entry.hosted
    assert {INDEX, TEXT}.isdisjoint(d.id for d in publish.public_sources(catalogue))


# ------------------------------------------------------------------------------------ one year never blocks the next


def test_a_year_that_cannot_finish_leaves_the_next_year_to_be_crawled(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    site.add_year(3, YEAR + 1)
    site.pages[page_url(2)] = 503
    first, second = crawl(catalogue, tmp_path, site, [YEAR, YEAR + 1]).years
    assert not first.complete and held_so_far(tmp_path) == 2
    assert second.complete and set(stores(tmp_path, YEAR + 1)) == {INDEX, TEXT}


def test_two_categories_on_one_page_are_left_empty_and_named_never_cut_to_one(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    site.pages[page_url(1)] = abstract_html(1).replace(
        b"abstract-category-hiv-prevention",
        b"abstract-category-hiv-prevention abstract-category-pharmacology",
    )
    assert crawl(catalogue, tmp_path, site).finished
    row = rows(tmp_path, INDEX)[1]
    assert row["category"] is None and "hiv-prevention, pharmacology" in row["parse_problems"]


def test_a_store_other_than_the_text_store_may_never_read_the_text() -> None:
    def member(sid: str, cols: dict[str, str]) -> Any:
        columns = [SimpleNamespace(name=n, source_field=f) for n, f in cols.items()]
        return SimpleNamespace(id=sid, contract=SimpleNamespace(column_names=list(cols), columns=columns))

    text = member("t", {"abstract_text": "body", "year": "year"})
    clean = member("i", {"title": "heading", "year": "year"})
    private_listing._refuse_text_outside_text_store([clean, text], "body")
    leaky = member("i", {"title": "heading", "summary": "body"})
    with pytest.raises(private_listing.NotAListing, match="reads the abstract text .body. as summary"):
        private_listing._refuse_text_outside_text_store([leaky, text], "body")


def test_a_years_range_is_bounded_before_it_is_built() -> None:
    from health_data_registry import cli

    with pytest.raises(ValueError, match="spans more than 60 years"):
        cli.parse_years("2000-999999999")


def test_a_person_level_year_is_read_saved_and_flagged_and_its_rows_not_stored(
    tmp_path: Path, catalogue: Registry, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard's finding stops no request and deletes nothing: the year's pages are all read and kept, the flag
    recorded, and only the rows the source is served from are held back (hard rule 4)."""
    from health_data_registry.adapters import row_guard

    def reads_as_persons(name: str, *_a: object, **_k: object) -> None:
        raise row_guard.RowLevelRefused(f"{name}: one row per person")

    monkeypatch.setattr(row_guard, "check_grain", reads_as_persons)
    site = Site(13)
    run = crawl(catalogue, tmp_path, site)
    (year,) = run.years
    assert year.code == "row_level_refused" and not year.complete and stores(tmp_path) == {}
    assert len(site.calls) == -(-13 // PER_PAGE) + 13  # every page asked for, none cut short
    held = json.loads((tmp_path / "crawl_state" / "person_level" / f"{INDEX}.json").read_text())
    assert "one row per person" in held[str(YEAR)]["reason"] and held[str(YEAR)]["sha256"]
    kept = {p.name for p in private_listing.crawl_root(tmp_path).rglob("*") if p.is_file()}
    assert any(sha in name for sha in held[str(YEAR)]["sha256"] for name in kept)


# ---------------------------------------------------------------------- pages the publisher says are gone (#161)


def no_match(catalogue: Registry, lake: Path, **kw: Any) -> dict[str, Any]:
    eng = Engine(registry=catalogue, lake=lake, hub=None, fetch_at_run_time=False)
    out = tools.find_prior_work(catalogue, eng, conference="CROI", fmt="json", **kw)
    assert isinstance(out, dict)
    return out


def test_a_gone_page_does_not_hold_its_year_back_and_is_asked_for_again(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(3)
    held_back = site.pages[page_url(1)]
    site.pages[page_url(1)] = 410
    run = crawl(catalogue, tmp_path, site)
    assert run.finished and (run.years[0].stored, run.years[0].total, run.years[0].missing) == (2, 3, 1)
    assert any("1 listed page(s) are gone" in line for line in run.lines())
    for sid in (INDEX, TEXT):
        m = manifest(tmp_path, sid)
        assert m is not None and (m["listing_total"], m["missing_pages"]) == (3, [page_url(1)])
    # the listing page's bytes are kept beside the item pages'
    raw = (
        private_listing.crawl_root(tmp_path) / "raw" / hashlib.sha256(site.pages[listing_url(1)]).hexdigest()
    )
    assert raw.read_bytes() == site.pages[listing_url(1)]

    # answers from the year say how many are missing, and never that nothing was presented
    out = no_match(catalogue, tmp_path, years=str(YEAR))
    assert "1 listed abstract of 2025 is not in the index" in json.dumps(out, default=str)
    out = no_match(catalogue, tmp_path, years=str(YEAR), condition="influenza")
    assert out.get("refused") == "index_incomplete"
    eng = Engine(registry=catalogue, lake=tmp_path, hub=None, fetch_at_run_time=False)
    eng.select(INDEX, f"SELECT count(*) FROM {INDEX}")
    said = eng.held_manifest(INDEX)
    assert said is not None and any("1 of the pages listed for 2025" in n for n in said.notes)

    site.calls.clear()  # still gone: the listing's total is checked, that one page is asked for, and nothing else
    assert crawl(catalogue, tmp_path, site).finished
    assert site.calls == [listing_url(1), page_url(1)]

    site.pages[page_url(1)] = 503  # not gone, and the stored year stands
    run = crawl(catalogue, tmp_path, site)
    assert run.years[0].stored == 2 and any("a missing page was not read" in line for line in run.lines())

    site.pages[page_url(1)] = held_back
    site.calls.clear()
    run = crawl(catalogue, tmp_path, site)
    assert site.calls == [listing_url(1), page_url(1)] and (run.years[0].stored, run.years[0].missing) == (
        3,
        0,
    )
    assert stores(tmp_path) == reference[3]
    m = manifest(tmp_path, INDEX)
    assert m is not None and m["missing_pages"] == []
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished and site.calls == []


def test_a_spent_budget_asks_for_no_missing_page(tmp_path: Path, catalogue: Registry, clock: Clock) -> None:
    site = Site(3)
    site.pages[page_url(1)] = 404
    assert crawl(catalogue, tmp_path, site).finished
    site.calls.clear()
    run = crawl(catalogue, tmp_path, site, max_requests=0)
    assert site.calls == [] and run.years[0].stored == 2 and run.ok


@pytest.mark.parametrize("answer", [500, 403])
def test_a_page_that_is_not_gone_still_holds_its_year_back(
    tmp_path: Path, catalogue: Registry, clock: Clock, answer: int
) -> None:
    site = Site(3)
    site.pages[page_url(1)] = answer
    assert not crawl(catalogue, tmp_path, site).finished
    assert held_so_far(tmp_path) == 1  # part of the year, never a whole one


def test_a_year_whose_every_page_is_gone_is_not_stored(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(3)
    for i in range(3):
        site.pages[page_url(i)] = 404
    run = crawl(catalogue, tmp_path, site)
    assert not run.finished and stores(tmp_path) == {}


def test_a_retry_is_charged_to_the_slices_request_budget(
    tmp_path: Path, catalogue: Registry, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#942: the budget counts HTTP attempts, so a struggling host can't stretch a slice. The retry under way is
    finished; the next request is refused."""
    site = Site(3)
    calls: list[str] = []

    def busy_once(url: str, **kw: Any) -> fetch_mod.FetchResult:
        calls.append(url)
        if len(calls) == 1:
            raise fetch_mod.FetchRefused("http_error", "status 503", status=503)
        got = site(url)
        return fetch_mod.FetchResult(
            url=url, final_url=url, status=200, content=got.content, content_type="text/html",
            sha256=got.sha256, retrieved_at=got.retrieved_at,
        )  # fmt: skip

    monkeypatch.setattr(fetch_mod, "fetch", busy_once)
    get = crawl_mod.fetcher(catalogue, sleep=clock.sleep, robots=False)
    run = private_listing.crawl_into_private(catalogue, tmp_path, INDEX, [YEAR], get=get, max_requests=2)
    assert calls == [listing_url(1), listing_url(1)]  # the listing page and its retry spend both
    assert run.requests == 2 and run.years[0].code == "slice_spent"


# ------------------------------------------------------------------- a year is readable as it comes in (ADR 0029)

SO_FAR = "4 of the 13 abstracts listed for 2025 so far"


def one_slice(catalogue: Registry, lake: Path, site: Site, requests: int = 5) -> private_listing.CrawlRun:
    """One listing page and ``requests - 1`` abstracts."""
    return crawl(catalogue, lake, site, max_requests=requests)


def engine(catalogue: Registry, lake: Path) -> Engine:
    return Engine(registry=catalogue, lake=lake, hub=None, fetch_at_run_time=False)


def test_an_unfinished_year_is_searchable_and_never_reads_as_complete(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    run = one_slice(catalogue, tmp_path, site)
    assert len(site.calls) == 5 and held_so_far(tmp_path) == 4  # no request is sent to store it
    assert run.ok and not run.finished and any("not complete yet" in line for line in run.lines())

    out = no_match(catalogue, tmp_path, years=str(YEAR))
    assert len(out["rows"]) == 4 and SO_FAR in json.dumps(out, default=str)
    assert out["search_outcome"] == ["found_coverage_partial"]
    assert {y["status"] for y in out["search_years"]} == {"index_incomplete"}
    out = no_match(catalogue, tmp_path, years=str(YEAR), condition="influenza")
    assert out.get("refused") == "index_incomplete" and SO_FAR in json.dumps(out, default=str)
    out = no_match(
        catalogue, tmp_path, condition="influenza"
    )  # no years asked: found nothing, not all searched
    assert out["search_outcome"] == ["none_matched_coverage_partial"] and SO_FAR in json.dumps(
        out, default=str
    )
    for by in (["year"], ["conference"]):
        out = no_match(catalogue, tmp_path, count_by=by)
        assert any("counts are not complete" in n and SO_FAR in n for n in out["notes"]), out
        out = no_match(catalogue, tmp_path, count_by=by, condition="influenza")
        assert out["rows"] == []  # part of a year never counts 0

    for sid in (INDEX, TEXT):
        eng = engine(catalogue, tmp_path)
        answer = tools.query_sql(eng, f"SELECT count(*) AS n FROM {sid}", fmt="json")
        said = json.dumps(answer, default=str)
        assert "4 of the 13 abstracts listed for CROI 2025 so far" in said, said
        assert "sample" not in said
    assert private.complete_partitions(tmp_path, INDEX, kind="rows").read == []  # dbt never reads it


def test_each_slice_replaces_the_copy_with_a_fuller_one_until_the_year_is_whole(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(13)
    one_slice(catalogue, tmp_path, site)
    one_slice(catalogue, tmp_path, site)
    assert held_so_far(tmp_path) == 8  # the listing page again and four more abstracts
    while not one_slice(catalogue, tmp_path, site).finished:
        pass
    assert stores(tmp_path) == reference[13]
    out = no_match(catalogue, tmp_path, years=str(YEAR))
    assert "so far" not in json.dumps(out, default=str) and out["search_outcome"] == ["found"]
    abstracts = [u for u in site.calls if "/abstract/" in u]
    assert sorted(abstracts) == sorted(page_url(i) for i in range(13))  # nothing asked for twice


@pytest.mark.parametrize("end", ["time", "blocked", "challenge"])
def test_however_a_slice_ends_what_it_read_is_stored(
    tmp_path: Path, catalogue: Registry, clock: Clock, end: str
) -> None:
    site = Site(3)
    if end == "challenge":
        site.pages[page_url(2)] = b'<body class="challenge"><p>Checking your browser.</p>'

    def get(url: str) -> Any:
        if url == page_url(2) and end == "time":
            raise checkpoint.TimeUp("this run's time is spent")
        if url == page_url(2) and end == "blocked":
            raise fetch_mod.FetchRefused("blocked", "refused", status=403)
        return site(url)

    with contextlib.suppress(checkpoint.TimeUp):
        private_listing.crawl_into_private(catalogue, tmp_path, INDEX, [YEAR], get=get)
    assert held_so_far(tmp_path) == 2


@pytest.mark.parametrize("distrust", ["layout", "checkpoint", "person"])
def test_nothing_is_stored_when_the_saved_pages_cannot_be_trusted(
    tmp_path: Path, catalogue: Registry, clock: Clock, monkeypatch: pytest.MonkeyPatch, distrust: str
) -> None:
    from health_data_registry.adapters import row_guard

    site = Site(13)
    if distrust == "layout":
        site.pages[listing_url(1)] = b"<p>nothing</p>"
    elif distrust == "checkpoint":
        path = private_listing.crawl_root(tmp_path) / "crawl_state" / "listing" / INDEX / str(YEAR)
        path.mkdir(parents=True)
        (path / "checkpoint.json").write_text("not json")
    else:

        def reads_as_persons(name: str, *_a: object, **_k: object) -> None:
            raise row_guard.RowLevelRefused(f"{name}: one row per person")

        monkeypatch.setattr(row_guard, "check_grain", reads_as_persons)
    run = one_slice(catalogue, tmp_path, site)
    assert not run.finished and stores(tmp_path) == {}


def test_a_copy_so_far_never_replaces_a_complete_year_or_a_fuller_copy(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    one_slice(catalogue, tmp_path, site, requests=8)
    assert held_so_far(tmp_path) == 7
    shutil.rmtree(private_listing.crawl_root(tmp_path))  # the crawl's own state is lost, the stores are not
    one_slice(catalogue, tmp_path, site, requests=3)
    assert held_so_far(tmp_path) == 7

    crawl(catalogue, tmp_path, site)
    whole = stores(tmp_path)
    (tmp_path / "private" / TEXT / f"year={YEAR}.jsonl").unlink()  # one member holds it whole, one doesn't
    shutil.rmtree(private_listing.crawl_root(tmp_path))
    one_slice(catalogue, tmp_path, site, requests=3)
    assert stores(tmp_path)[INDEX] == whole[INDEX] and manifest(tmp_path, INDEX)["complete"] is True  # type: ignore[index]


def test_rows_left_without_their_manifest_read_as_so_far_and_are_marked_again(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    """A crash between writing the rows and the manifest."""
    site = Site(13)
    one_slice(catalogue, tmp_path, site)
    for sid in (INDEX, TEXT):
        (tmp_path / "private" / sid / f"year={YEAR}.manifest.json").unlink()
    answer = tools.query_sql(engine(catalogue, tmp_path), f"SELECT count(*) FROM {INDEX}", fmt="json")
    said = json.dumps(answer, default=str)
    assert "4 abstracts listed for CROI 2025 so far" in said and "sample" not in said
    one_slice(catalogue, tmp_path, site, requests=0)
    assert held_so_far(tmp_path) == 4


def test_the_total_follows_the_listing_and_a_withdrawn_page_never_holds_completion(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    one_slice(catalogue, tmp_path, site)
    grown = Site(14)
    one_slice(catalogue, tmp_path, grown, requests=2)
    assert held_so_far(tmp_path) >= 4 and manifest(tmp_path, INDEX)["listing_total"] == 14  # type: ignore[index]
    # one of the abstracts already stored is withdrawn: the year completes without it
    grown.pages[listing_url(1)] = listing_html(list(range(1, 11)), 13)
    grown.pages[listing_url(2)] = listing_html([11, 12, 13], 13)
    assert crawl(catalogue, tmp_path, grown).finished
    assert (
        page_url(0) not in {r["page_url"] for r in rows(tmp_path, INDEX)} and len(rows(tmp_path, INDEX)) == 13
    )


@pytest.fixture
def stored_with_a_gone_page(tmp_path: Path, catalogue: Registry, clock: Clock) -> Site:
    """A year of 13 stored whole without its page 1, which answers 404."""
    site = Site(13)
    site.pages[page_url(1)] = 404
    assert crawl(catalogue, tmp_path, site).finished
    site.calls.clear()
    return site


def missing_and_total(lake: Path) -> tuple[Any, Any, Any]:
    m = manifest(lake, INDEX)
    assert m is not None and m["complete"] is True
    return m["rows"], m["listing_total"], m["missing_pages"]


def test_a_gone_page_the_listing_drops_is_no_longer_missing(
    tmp_path: Path, catalogue: Registry, stored_with_a_gone_page: Site
) -> None:
    site = stored_with_a_gone_page
    assert missing_and_total(tmp_path) == (12, 13, [page_url(1)])
    site.pages[listing_url(1)] = listing_html([0, *range(2, 11)], 12)
    site.pages[listing_url(2)] = listing_html([11, 12], 12)
    assert crawl(catalogue, tmp_path, site).finished
    assert not [u for u in site.calls if "/abstract/" in u]  # nothing read before is read again
    assert missing_and_total(tmp_path) == (12, 12, [])
    out = no_match(catalogue, tmp_path, years=str(YEAR), condition="influenza")
    assert out.get("refused") != "index_incomplete"
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished and site.calls == []


def test_a_stored_year_stands_while_its_changed_listing_is_walked_again(
    tmp_path: Path, catalogue: Registry, stored_with_a_gone_page: Site
) -> None:
    """One abstract is withdrawn and two are added, read over several slices."""
    now = Site(15)
    now.pages[page_url(1)] = 404
    now.pages[listing_url(1)] = listing_html(list(range(1, 11)), 14)
    now.pages[listing_url(2)] = listing_html(list(range(11, 15)), 14)
    seen = []
    for _ in range(4):
        run = crawl(catalogue, tmp_path, now, max_requests=3)
        assert run.ok
        seen.append(missing_and_total(tmp_path))
    before, after = (12, 13, [page_url(1)]), (13, 14, [page_url(1)])
    assert seen[0] == before and seen[-1] == after and set(map(str, seen)) == {str(before), str(after)}
    held = {r["page_url"] for r in rows(tmp_path, INDEX)}
    assert held == {page_url(i) for i in range(2, 15)}


def test_a_running_server_reads_a_year_as_it_grows(
    tmp_path: Path, catalogue: Registry, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(13)
    one_slice(catalogue, tmp_path, site)
    eng = engine(catalogue, tmp_path)

    def found() -> list[Any]:
        out = tools.find_prior_work(catalogue, eng, conference="CROI", years=str(YEAR), fmt="json")
        held = [eng.select(sid, f"SELECT count(*) FROM {sid}")[1][0][0] for sid in (INDEX, TEXT)]
        return [*held, SO_FAR in json.dumps(out, default=str)]

    assert found() == [4, 4, True]
    assert crawl(catalogue, tmp_path, site).finished
    assert found() == [4, 4, True]  # held as long as a downloaded copy is
    for sid in (INDEX, TEXT):
        eng._private_at[sid] -= private.HUB_TTL_S
    eng._private_at[INDEX] += 60.0  # read a minute apart: both are read again together
    assert found() == [13, 13, False]
    assert abs(eng._private_at[INDEX] - eng._private_at[TEXT]) < 30


@pytest.mark.parametrize("code", ["private_store_unavailable", "private_store_refused"])
def test_a_held_copy_answers_while_its_store_cannot_be_reached_but_not_when_it_is_refused(
    tmp_path: Path, catalogue: Registry, clock: Clock, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    assert crawl(catalogue, tmp_path, Site(3)).finished
    eng = engine(catalogue, tmp_path)
    count = f"SELECT count(*) FROM {INDEX}"
    assert eng.select(INDEX, count)[1][0][0] == 3
    eng._private_at[INDEX] -= private.HUB_TTL_S

    def refuse(_ds: Any) -> Any:
        raise QueryRefused(code, "not now")

    monkeypatch.setattr(eng, "_read_private", refuse)
    if code == "private_store_unavailable":
        assert eng.select(INDEX, count)[1][0][0] == 3
    else:
        with pytest.raises(QueryRefused, match="not now"):
            eng.select(INDEX, count)


def test_a_listing_ordered_differently_each_time_is_complete_once_its_walks_show_every_item(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    site = Site(13)
    site.pages[listing_url(2)] = listing_html(
        [0, 1, 10], 13
    )  # two items of page 1 again, so 11 and 12 are missed
    year = crawl(catalogue, tmp_path, site).years[0]
    assert (year.complete, year.code, year.crawled) == (False, "crawl_incomplete", 11)
    assert "13 results but 11 item pages were read" in (year.stopped or "")
    site.pages[listing_url(1)] = listing_html([11, 12, 0, 1, 2, 3, 4, 5, 6, 7], 13)
    site.calls.clear()
    assert crawl(
        catalogue, tmp_path, site
    ).finished  # 8, 9 and 10 were shown by the first walk and still count
    assert site.calls == [listing_url(1), page_url(11), page_url(12)]  # no page read twice, no page 2 needed
    assert stores(tmp_path) == reference[13]


def test_links_from_walks_that_add_up_to_more_than_the_total_are_not_complete(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(13)
    site.pages[listing_url(2)] = listing_html([0, 10, 11], 13)  # 12 is missed
    assert not crawl(catalogue, tmp_path, site).finished
    # One item is withdrawn and one added: the total stays 13, and the walks together now show 14.
    for i in (12, 13):
        site.pages[page_url(i)] = abstract_html(i)
    site.pages[listing_url(1)] = listing_html([12, 13, *range(1, 9)], 13)
    year = crawl(catalogue, tmp_path, site).years[0]
    assert not year.complete and year.code == "crawl_incomplete"
    site.pages[listing_url(2)] = listing_html([9, 10, 11], 13)
    assert crawl(
        catalogue, tmp_path, site
    ).finished  # a fresh count: the withdrawn item is no part of the year
    ck = ListingState(private_listing.crawl_root(tmp_path), INDEX).load(str(YEAR), 1)
    assert len(ck.listed_done()) == 13 and page_url(0) not in ck.listed_done()


def test_an_address_with_greek_letters_is_read(tmp_path: Path, catalogue: Registry, clock: Clock) -> None:
    written = f"{BASE}/abstract/ifn-%ce%b1-and-nf-%ce%bab-%c2%b5g/"  # as a listing writes it
    asked = f"{BASE}/abstract/ifn-%CE%B1-and-nf-%CE%BAb-%C2%B5g/"  # as it is asked for and kept
    site = Site(3)
    site.pages[listing_url(1)] = site.pages[listing_url(1)].replace(page_url(2).encode(), written.encode())
    site.pages[asked] = abstract_html(2)
    assert crawl(catalogue, tmp_path, site).finished
    assert asked in site.calls
    ck = ListingState(private_listing.crawl_root(tmp_path), INDEX).load(str(YEAR), 1)
    assert asked in ck.listed_done()


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/abstract/a-%D0%B1/",  # a Cyrillic letter
        f"{BASE}/abstract/a%20b/",
        f"{BASE}/abstract/a%2F%CE%B1/",  # a second folder
        f"{BASE}/abstract/%CE%B1.pdf",
        f"{BASE}/wp-content/%CE%B1/",
        "https://example.org/abstract/%CE%B1/",
    ],
)
def test_greek_letters_widen_nothing_else(catalogue: Registry, url: str) -> None:
    source = catalogue.get(INDEX).entry.source
    assert in_scope(source, f"{BASE}/abstract/%CE%B1-%CF%89/")
    assert not in_scope(source, url)


# One listed page (5) answers 404; the first walk's second page repeats two items, so 11 and 12 aren't shown.
def gone_and_short(tmp_path: Path, catalogue: Registry) -> Site:
    site = Site(13)
    site.pages[page_url(5)] = 404
    site.pages[listing_url(2)] = listing_html([0, 1, 10], 13)
    assert not crawl(catalogue, tmp_path, site).finished
    return site


def listed(tmp_path: Path) -> set[str]:
    ck = ListingState(private_listing.crawl_root(tmp_path), INDEX).load(str(YEAR), 1)
    return set(ck.listed_done())


def test_a_gone_page_the_listing_dropped_never_stops_the_listing_being_walked(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = gone_and_short(tmp_path, catalogue)
    site.pages[listing_url(1)] = listing_html([0, 1, 2, 3, 4, 6, 7, 8, 9, 10], 12)  # the dead link is dropped
    site.pages[listing_url(2)] = listing_html([0, 11], 12)  # 12 isn't shown yet
    assert not crawl(catalogue, tmp_path, site).finished
    site.pages[listing_url(2)] = listing_html([11, 12], 12)
    assert crawl(catalogue, tmp_path, site).finished
    assert page_url(12) in listed(tmp_path)


@pytest.mark.parametrize("added", [[11, 12, 13], [11, 12, 13, 14]])
def test_links_past_the_total_beside_a_gone_page_start_the_count_over(
    tmp_path: Path, catalogue: Registry, clock: Clock, added: list[int]
) -> None:
    site = gone_and_short(tmp_path, catalogue)
    for i in added:
        site.pages[page_url(i)] = abstract_html(i)
    # Item 0 is withdrawn and others added: with the gone page, the walks now show more links than the total.
    site.pages[listing_url(1)] = listing_html([*added, 1, 2, 3, 4, 6, 7, 8][:10], 13)
    assert not crawl(catalogue, tmp_path, site).finished
    site.pages[listing_url(1)] = listing_html([*range(1, 11)], 13)
    site.pages[listing_url(2)] = listing_html([11, 12, 13], 13)
    assert crawl(catalogue, tmp_path, site).finished  # a fresh count, from the listing asked again
    assert listed(tmp_path) == {page_url(i) for i in range(1, 14) if i != 5}


def test_a_changed_total_is_noticed_when_only_gone_pages_are_left(
    tmp_path: Path, catalogue: Registry, clock: Clock
) -> None:
    site = Site(1)
    site.pages[page_url(0)] = 404
    assert not crawl(catalogue, tmp_path, site).finished  # nothing read: the year isn't complete
    site.pages[listing_url(1)] = listing_html([0, 1], 2)
    site.pages[page_url(1)] = abstract_html(1)
    assert crawl(catalogue, tmp_path, site).finished
    assert listed(tmp_path) == {page_url(1)}


def as_before_the_settings_changed(catalogue: Registry) -> Registry:
    """The catalogue with CROI's listing as it was before it declared an unstable order and a wider address."""
    old: dict[str, Any] = {
        "stable_order": True,
        "url_template": "https://{host}/search-abstracts/page/{page}/?aa=&at=&an=&sn=&kw=&yr={year}&st=&q=1",
        "item_path_pattern": "/abstract/(?:[0-9]+-([0-9]{4})(?:-[a-z0-9]+)?|[a-z0-9][a-z0-9-]*)/",
    }
    datasets = dict(catalogue.datasets)
    for sid in (INDEX, TEXT):
        entry = datasets[sid].entry
        cfg = entry.source.config()
        table = cfg.model_copy(update={"listing": cfg.listing.model_copy(update=old)})
        source = entry.source.model_copy(
            update={"html_table": table, "scope_paths": ["/abstract/[a-z0-9][a-z0-9-]*/"]}
        )
        datasets[sid] = replace(datasets[sid], entry=entry.model_copy(update={"source": source}))
    return replace(catalogue, datasets=datasets)


def test_changed_listing_settings_keep_an_unfinished_years_saved_pages(
    tmp_path: Path, catalogue: Registry, clock: Clock, reference: dict[int, dict[str, bytes]]
) -> None:
    before = as_before_the_settings_changed(catalogue)
    site = Site(13)
    old_url = listing_url(1).replace("?aa&at&an&sn&kw&", "?aa=&at=&an=&sn=&kw=&").replace("&st&", "&st=&")
    site.pages[old_url] = site.pages[listing_url(1)]
    site.pages[old_url.replace("/page/1/", "/page/2/")] = listing_html([0, 1, 10], 13)
    assert not crawl(before, tmp_path, site).finished  # unfinished: 11 saved pages, 11 and 12 not shown
    saved = held_so_far(tmp_path)
    assert saved == 11
    site.calls.clear()
    assert crawl(catalogue, tmp_path, site).finished
    assert [u for u in site.calls if "/abstract/" in u] == [page_url(11), page_url(12)]
    assert stores(tmp_path) == reference[13]
