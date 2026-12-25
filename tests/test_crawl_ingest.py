"""crawl.py's ingestion path: what each request is sent with, where a large response is left, and what a refresh
hands on. Fakes only: no publisher is asked."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import adapters, crawl, fetch, landing
from health_data_registry.browser_fetch import BrowserResult
from health_data_registry.crawl import refresh_dataset
from health_data_registry.registry import Dataset, Registry
from health_data_registry.store import FetchLog, RawFetch, read_fetch_log
from tests.conftest import RECORDS, raw_fetch
from tests.ingest_helpers import Recording

WHEN = datetime(2026, 12, 1, tzinfo=UTC)
ROOMY = 10**12  # more disk than any ceiling, so the config's own ceiling is what caps


class Sent:
    """fetch.fetch and the browser fetcher: note what each request was sent with, and answer it."""

    def __init__(self, path: Path | None = None) -> None:
        self.path, self.calls = path, []

    def __call__(self, url: str, **kw: Any) -> fetch.FetchResult:
        self.calls.append(kw)
        content = b"" if self.path else b"body"
        return fetch.FetchResult(url, url, 200, content, None, "0" * 64, WHEN, path=self.path)

    def browser(self, url: str, **kw: Any) -> BrowserResult:
        return BrowserResult(self(url, **kw), ())


def getter(
    monkeypatch: pytest.MonkeyPatch, catalogue: Registry, lake: Path, source: str, sent: Sent
) -> crawl.PoliteGetter:
    monkeypatch.setattr(fetch, "fetch", sent)
    monkeypatch.setattr(landing.Ingestion, "room", lambda *_: ROOMY)
    return crawl.fetcher(catalogue, FetchLog(lake, source), robots=False, browser=sent.browser)


def ceiling(ds: Dataset) -> int:
    config = landing.ingestion(ds.root)
    assert config is not None
    reads_files = adapters.TYPES[ds.entry.source.kind].reads_files and ds.entry.tier != "private"
    return config.max_response_bytes if reads_files else config.max_in_memory_bytes


def plain(get: crawl.PoliteGetter, ds: Dataset) -> None:
    get.for_source(ds.entry.source)(ds.entry.source.api_url)


def declared(get: crawl.PoliteGetter, ds: Dataset) -> None:
    next(get.declared_for(ds.entry.source)(ds.entry.source.api_url))


# A plain GET, a GET whose redirects go back to its type, and a declared POST.
@pytest.mark.parametrize(
    ("source", "ask"),
    [("census_county_pop", plain), ("cms_hai_national", plain), ("cdc_atlasplus_sti", declared)],
)
def test_a_load_is_asked_with_its_type_a_time_limit_a_ceiling_and_a_place_on_disk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    catalogue: Registry,
    source: str,
    ask: Callable[[crawl.PoliteGetter, Dataset], None],
) -> None:
    ds, sent = catalogue.get(source), Sent()
    ask(getter(monkeypatch, catalogue, tmp_path, source, sent), ds)
    (kw,) = sent.calls
    assert kw["headers"] == {"Accept": adapters.TYPES[ds.entry.source.kind].accept}
    assert kw["timeout"] == crawl.FETCH_TIMEOUT_S
    assert (kw["max_bytes"], kw["spool"]) == (ceiling(ds), tmp_path / "raw")
    assert kw["allowed_hosts"] == ds.entry.source.hosts  # never another source's
    if ask is declared:
        request = ds.entry.source.config().request
        sent_as = (kw["method"], kw["body"], kw["content_type"])
        assert sent_as == ("POST", request.payloads()[0], request.content_type)
        assert kw["max_redirects"] == 0


def test_a_browser_load_has_the_in_memory_ceiling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalogue: Registry
) -> None:
    ds, sent = catalogue.get("mdhhs_hiv_trends"), Sent()
    assert ds.entry.source.browser
    plain(getter(monkeypatch, catalogue, tmp_path, ds.id, sent), ds)
    (kw,) = sent.calls
    assert (kw["max_bytes"], kw["timeout"]) == (ceiling(ds), crawl.FETCH_TIMEOUT_S)


@pytest.mark.parametrize(
    ("source", "large", "on_disk"),
    [
        ("census_county_pop", True, True),
        ("census_county_pop", False, False),
        ("cdc_abcs_group_a_strep", True, False),  # its type parses in memory, whatever the size
    ],
)
def test_only_a_large_file_of_a_type_that_reads_files_stays_on_disk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    catalogue: Registry,
    source: str,
    large: bool,
    on_disk: bool,
) -> None:
    config = landing.ingestion(catalogue.get(source).root)
    assert config is not None
    over = 3 if large else 1000
    monkeypatch.setattr(
        landing, "ingestion", lambda _root: config.model_copy(update={"parse_in_chunks_over_bytes": over})
    )
    spooled = tmp_path / "spooled"
    spooled.write_bytes(b"0123456789")
    get = getter(monkeypatch, catalogue, tmp_path / "lake", source, Sent(spooled))
    got = get(catalogue.get(source).entry.source.api_url)
    assert (got.content, got.path) == ((b"", spooled) if on_disk else (b"0123456789", None))


def toy_publisher(url: str) -> RawFetch:
    return raw_fetch(url, RECORDS if "offset=0" in url else [])


def test_a_refresh_reads_the_contract_fields_up_to_the_row_limit_into_its_lake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry: Registry
) -> None:
    lakes: list[Path | None] = []
    pages = adapters.pages
    monkeypatch.setattr(adapters, "pages", lambda *a, **kw: lakes.append(kw.get("lake")) or pages(*a, **kw))
    ds, get = registry.get("toy_cases"), Recording(toy_publisher)
    made = refresh_dataset(ds, tmp_path, get, max_rows=1)
    assert made.partial and lakes == [tmp_path]
    (url,) = get.urls
    assert "limit=1" in url and all(c.source_field in url for c in ds.contract.columns)


def test_a_load_read_over_robots_txt_says_so_beside_its_records(tmp_path: Path, registry: Registry) -> None:
    read_over = ["https://data.cdc.gov/resource/toy0-toy0.json"]
    get = crawl.PoliteGetter(get=toy_publisher, overridden=read_over)
    made = refresh_dataset(registry.get("toy_cases"), tmp_path, get)
    meta = tmp_path / "raw_records" / "toy_cases" / f"{made.snapshot_id}.meta.json"
    assert json.loads(meta.read_text(encoding="utf-8"))["robots_overrides"] == read_over
    assert any(read_over[0] in n for n in made.notes)  # and in the words an answer carries


def test_a_private_tier_source_is_never_streamed_beside_the_public_raw_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalogue: Registry
) -> None:
    ds = next(d for d in catalogue if d.entry.tier == "private" and not d.entry.source.browser)
    sent = Sent()
    plain(getter(monkeypatch, catalogue, tmp_path, ds.id, sent), ds)
    (kw,) = sent.calls
    assert kw["max_bytes"] == ceiling(ds) and "spool" not in kw


def test_a_live_read_keeps_the_fetchers_own_limits(
    monkeypatch: pytest.MonkeyPatch, catalogue: Registry
) -> None:
    ds, sent = catalogue.get("census_county_pop"), Sent()
    monkeypatch.setattr(fetch, "fetch", sent)
    plain(crawl.fetcher(catalogue, None, robots=False), ds)
    (kw,) = sent.calls
    assert "max_bytes" not in kw and "spool" not in kw


@pytest.mark.parametrize("room", [0, 1])
def test_a_load_is_held_to_what_the_disk_has_left_and_asks_nothing_of_a_full_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalogue: Registry, room: int
) -> None:
    ds, sent = catalogue.get("census_county_pop"), Sent()
    get = getter(monkeypatch, catalogue, tmp_path, ds.id, sent)
    lakes: list[Path] = []
    monkeypatch.setattr(landing.Ingestion, "room", lambda _config, lake: lakes.append(lake) or room)
    if room:
        plain(get, ds)
    else:
        with pytest.raises(fetch.FetchRefused) as refused:
            plain(get, ds)
        assert refused.value.code == "disk_full"
    assert [kw["max_bytes"] for kw in sent.calls] == ([1] if room else [])
    assert lakes == [tmp_path]


def landed(lake: Path, source: str) -> dict[str, Any]:
    found = landing.latest_landed(lake, source)
    assert found is not None
    return found


def test_a_load_that_stops_at_a_later_page_keeps_what_arrived_and_says_it_is_not_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry: Registry
) -> None:
    def publisher(url: str) -> RawFetch:
        if url.endswith("2"):
            raise fetch.FetchRefused("timeout", "slow")
        return raw_fetch(url, RECORDS)

    def two_pages(_entry: Any, get: Any, **_kw: Any) -> Any:
        yield adapters.Page(fetch=get("https://data.cdc.gov/1"), records=[])
        get("https://data.cdc.gov/2")

    monkeypatch.setattr(adapters, "pages", two_pages)
    ds = registry.get("toy_cases")
    with pytest.raises(fetch.FetchRefused):
        refresh_dataset(ds, tmp_path, publisher)
    doc = landed(tmp_path, ds.id)
    assert (doc["got"], doc["fetched_all"]) == (1, False)
    assert "FetchRefused" in doc["problem"]


def test_a_load_that_fails_after_every_answer_arrived_says_all_arrived(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry: Registry
) -> None:
    def broken(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("no room to build")

    monkeypatch.setattr(crawl, "build_snapshot", broken)
    ds = registry.get("toy_cases")
    with pytest.raises(RuntimeError):
        refresh_dataset(ds, tmp_path, toy_publisher)
    doc = landed(tmp_path, ds.id)
    assert (doc["fetched_all"], doc["problem"]) == (True, None)


def test_what_the_pages_said_about_a_load_reaches_its_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry: Registry
) -> None:
    fetched = raw_fetch("https://data.cdc.gov/a", [])
    said = adapters.Page(
        fetch=fetched,
        records=[],
        layout={"sheet": "a layout"},
        provenance={"edition": "one"},
        rejected=[{"reason": "unreadable"}],
        person_level="one row per person",
    )
    built: list[dict[str, Any]] = []
    monkeypatch.setattr(adapters, "pages", lambda *_a, **_kw: iter([said, said]))
    monkeypatch.setattr(crawl, "build_snapshot", lambda *args, **kw: built.append(kw) or args)
    ds = registry.get("toy_cases")
    crawl.refresh_dataset(ds, tmp_path, toy_publisher)
    (kw,) = built
    assert (kw["layouts"], kw["provenance"]) == ({"sheet": "a layout"}, {"edition": "one"})
    assert (kw["unread"], len(kw["rejected"]), kw["person_level"]) == (2, 2, "one row per person")
    assert (kw["partial"], kw["rebuilt_from"], kw["notes"], kw["robots_overrides"]) == (False, None, [], [])


def test_reading_saved_answers_again_lists_nothing_new(tmp_path: Path, registry: Registry) -> None:
    ds = registry.get("toy_cases")
    made = refresh_dataset(ds, tmp_path, toy_publisher)
    listings = sorted((tmp_path / "landing" / ds.id).iterdir())
    again = crawl.parse_landed(ds, tmp_path)
    assert again.row_count == made.row_count
    assert sorted((tmp_path / "landing" / ds.id).iterdir()) == listings


def test_a_key_in_an_address_is_sent_and_never_written_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalogue: Registry
) -> None:
    ds, sent = catalogue.get("census_county_pop"), Sent()
    asked: list[str] = []
    monkeypatch.setattr(landing.Ingestion, "room", lambda *_: ROOMY)
    monkeypatch.setattr(fetch, "fetch", lambda url, **kw: asked.append(url) or sent(url, **kw))
    url = f"{ds.entry.source.api_url}?api_key=made-up-key"
    got = crawl.fetcher(catalogue, FetchLog(tmp_path, ds.id), robots=False)(url)
    assert asked == [url]
    assert "made-up-key" not in got.url
    assert "made-up-key" not in json.dumps(read_fetch_log(tmp_path, ds.id))
