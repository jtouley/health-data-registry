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
from health_data_registry.store import FetchLog, RawFetch
from tests.conftest import RECORDS, raw_fetch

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


class Toy:
    """The toy publisher, noting the addresses asked for."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def __call__(self, url: str) -> RawFetch:
        self.urls.append(url)
        return raw_fetch(url, RECORDS if "offset=0" in url else [])


def test_a_refresh_reads_the_contract_fields_up_to_the_row_limit_into_its_lake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry: Registry
) -> None:
    lakes: list[Path | None] = []
    pages = adapters.pages
    monkeypatch.setattr(adapters, "pages", lambda *a, **kw: lakes.append(kw.get("lake")) or pages(*a, **kw))
    ds, get = registry.get("toy_cases"), Toy()
    made = refresh_dataset(ds, tmp_path, get, max_rows=1)
    assert made.partial and lakes == [tmp_path]
    (url,) = get.urls
    assert "limit=1" in url and all(c.source_field in url for c in ds.contract.columns)


def test_a_load_read_over_robots_txt_says_so_beside_its_records(tmp_path: Path, registry: Registry) -> None:
    read_over = ["https://data.cdc.gov/resource/toy0-toy0.json"]
    get = crawl.PoliteGetter(get=Toy(), overridden=read_over)
    made = refresh_dataset(registry.get("toy_cases"), tmp_path, get)
    meta = tmp_path / "raw_records" / "toy_cases" / f"{made.snapshot_id}.meta.json"
    assert json.loads(meta.read_text(encoding="utf-8"))["robots_overrides"] == read_over
    assert any(read_over[0] in n for n in made.notes)  # and in the words an answer carries
