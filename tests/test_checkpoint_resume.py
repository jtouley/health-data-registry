"""A read that stops partway is carried on, not started over: PubMed's harvest across runs, and a paged refresh
across the tries of one job. Synthetic records only."""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry import analysis, crawl, eutils_harvest, ingest, private, retries, revisions, tools
from health_data_registry import fetch as fetch_module
from health_data_registry.adapters import socrata
from health_data_registry.crawl import refresh_dataset
from health_data_registry.fetch import FetchRefused, FetchResult
from health_data_registry.landing import ingestion
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.store import UNCONFIRMED_NOTE, Manifest, RawFetch, build_snapshot, write_ndjson
from tests.conftest import RECORDS, raw_fetch
from tests.pubmed_helpers import SOURCE, FakePubmed, article

LONG_AGO = 100  # a table last changed before any read here
YEARS = (2023, 2024, 2025)
RECORD_SETS = {f"{y}{n}": (y, article(f"{y}{n}", year=str(y))) for y in YEARS for n in range(5)}


class Stopped(BaseException):
    """The process is killed: nothing catches it."""


class Stopping(FakePubmed):
    """FakePubmed that raises ``error`` on the request numbered ``at``, and keeps what it answered."""

    def __init__(self, at: int, error: BaseException | None) -> None:
        super().__init__(RECORD_SETS)
        self.at, self.error, self.answered = at, error, list[str]()

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        if self.error is not None and len(self.answered) == self.at:
            raise self.error
        got = super().__call__(url)
        self.answered.append(url)
        return got


def _rows(catalogue: Registry, lake: Path) -> dict[str, Any]:
    ds = catalogue.get(SOURCE)
    return {p: private.stored_rows(lake, ds, p) for p in private.partitions(lake, ds)}


def _read_all(catalogue: Registry, lake: Path, get: Any, *, time_limit_s: float | None = None) -> bool:
    """One run of ``ingest --years all``; whether it finished."""
    ds = catalogue.get(SOURCE)
    config = ingestion(catalogue.root)
    assert config is not None
    job = ingest.Job(catalogue, lake, ds, config.crawl, years="all", get=get)
    crawl = ingest.crawl_of(job, [ds], lambda: None)
    if time_limit_s is not None:
        ticks = iter(range(1000))
        crawl.time_limit_s, crawl.clock, crawl.started = time_limit_s, lambda: float(next(ticks)), 0.0
    try:
        run = ingest.READERS["harvest"](job, crawl)
    except ingest.checkpoint.TimeUp:
        return False
    if run.done:
        crawl.complete()
    return run.done


@pytest.fixture
def few_years(monkeypatch: pytest.MonkeyPatch) -> None:
    real = eutils_harvest.config

    def config(ds: Any) -> Any:
        return real(ds).model_copy(update={"first_year": YEARS[0], "records_per_fetch": 2})

    monkeypatch.setattr(eutils_harvest, "config", config)
    monkeypatch.setattr(eutils_harvest, "years", lambda ds, asked: list(YEARS))


@pytest.mark.parametrize(
    ("stop", "time_limit"),
    [
        (Stopped(), None),
        (FetchRefused("connect_failed", "The publisher could not be reached."), None),
        (None, 6.0),
    ],
    ids=["killed", "publisher error", "time limit"],
)
def test_a_stopped_read_is_carried_on_without_asking_anything_twice(
    catalogue: Registry, tmp_path: Path, few_years: None, stop: BaseException | None, time_limit: float | None
) -> None:
    whole = Stopping(0, None)
    assert _read_all(catalogue, tmp_path / "unbroken", whole)
    first = Stopping(6, stop)
    with contextlib.suppress(Stopped):
        assert not _read_all(catalogue, tmp_path / "broken", first, time_limit_s=time_limit)
    second = Stopping(0, None)
    assert _read_all(catalogue, tmp_path / "broken", second)
    asked = first.answered + second.answered
    assert sorted(asked) == sorted(set(asked))  # no request answered twice
    assert set(asked) == set(whole.answered)  # and none left out
    stored = _rows(catalogue, tmp_path / "broken")
    assert stored == _rows(catalogue, tmp_path / "unbroken")
    pmids = [key for rows in stored.values() for key in rows]
    assert len(pmids) == len(set(pmids)) == len(RECORD_SETS)


class Network:
    """The network under the real getter: a Socrata source of ``RECORDS`` two to a page. ``updated`` is the table's
    version mark each time it is asked, the last repeating; 403 refuses the ask. ``fails`` are offsets that fail
    once."""

    def __init__(self, updated: list[int], fails: set[int] = frozenset()) -> None:  # type: ignore[assignment]
        self.updated, self.fails, self.asked = list(updated), set(fails), list[str]()

    def __call__(self, url: str, *, allowed_hosts: frozenset[str], **kwargs: Any) -> FetchResult:
        path = urlsplit(url).path
        query = parse_qs(urlsplit(url).query)
        status, body = 200, b"User-agent: *\nAllow: /\n"
        if "/api/views/" in path:
            self.asked.append("mark")
            mark = self.updated.pop(0) if len(self.updated) > 1 else self.updated[0]
            if mark == 403:
                raise FetchRefused("http_error", "status 403", status=403)
            body = json.dumps({"rowsUpdatedAt": mark}).encode()
        elif path != "/robots.txt" and "count" in url:
            self.asked.append("count")
            body = json.dumps([{"n": str(len(RECORDS))}]).encode()
        elif path != "/robots.txt":
            offset = int(query["$offset"][0])
            self.asked.append(f"page {offset}")
            if offset in self.fails:
                self.fails.remove(offset)
                raise FetchRefused("http_error", "The publisher answered with status 500.", status=500)
            body = json.dumps(RECORDS[offset : offset + 2]).encode()
        return FetchResult(
            url=url, final_url=url, status=status, content=body, content_type="application/json",
            sha256=hashlib.sha256(body).hexdigest(), retrieved_at=datetime(2026, 12, 26, tzinfo=UTC),
        )  # fmt: skip


def _load(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch, network: Network, waits: list[float]
) -> Manifest:
    """One load of the toy Socrata source through the real getter and access policy, pages of two rows."""
    real = socrata.pages
    monkeypatch.setattr(socrata, "pages", lambda *args, **kwargs: real(*args, **(kwargs | {"page_size": 2})))
    monkeypatch.setenv(retries.UNTIL_ENV, str(time.time() + 3600))
    monkeypatch.setattr(fetch_module, "fetch", network)
    # Every page goes through the getter bound to its source: none is found by its address alone.
    monkeypatch.setattr(crawl, "_source_for", lambda *args: pytest.fail("a read lost its source"))
    policy = crawl.policy_for(registry, sleep=lambda s: None)
    get = crawl.fetcher(registry, sleep=lambda s: None, robots=policy)
    return refresh_dataset(registry.get("toy_cases"), lake, get, waits=waits)


def _data(network: Network) -> list[str]:
    return [a for a in network.asked if a.startswith("page")]


def test_a_load_that_never_stops_asks_exactly_what_it_asks_without_retries(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain, kept = Network([LONG_AGO]), Network([LONG_AGO])
    assert _load(registry, tmp_path / "a", monkeypatch, plain, []).row_count == len(RECORDS)
    assert _load(registry, tmp_path / "b", monkeypatch, kept, [0.0]).row_count == len(RECORDS)
    assert kept.asked == plain.asked
    assert not list((tmp_path / "b").glob(".pages-*"))  # the saved pages go with the job


SINCE = 4_000_000_000  # the table changed after any read here began
RESUMED = ["page 0", "page 2", "page 2", "page 4", "page 6"]


@pytest.mark.parametrize(
    ("updated", "data", "noted"),
    [
        ([LONG_AGO], RESUMED, False),  # carries on from the failed page
        ([SINCE, LONG_AGO], [*RESUMED, "page 0", "page 2", "page 4", "page 6"], False),  # changed: read again
        ([403], RESUMED, True),  # can't be checked: stored, and said
    ],
    ids=["unchanged", "changed", "refused"],
)
def test_a_resumed_load_is_checked_after_its_last_page(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    updated: list[int], data: list[str], noted: bool,
) -> None:  # fmt: skip
    network = Network(updated, fails={2})
    made = _load(registry, tmp_path, monkeypatch, network, [0.0])
    assert made.row_count == len(RECORDS)
    assert _data(network) == data
    assert network.asked.index("mark") > network.asked.index("page 6")  # nothing is asked between the pages
    assert any(n == UNCONFIRMED_NOTE for n in made.notes) is noted


def test_a_closing_check_the_host_refuses_blocks_it_as_on_main(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = Network([403], fails={2})
    _load(registry, tmp_path, monkeypatch, network, [0.0])
    assert network.asked[-1] == "mark"  # nothing is asked of the host after it refused


def test_no_answer_tool_says_how_a_load_was_read(registry: Registry, tmp_path: Path) -> None:
    ds = registry.get("toy_cases")
    page = tmp_path / "page.ndjson"
    write_ndjson(page, RECORDS)
    lake = tmp_path / "lake"
    lake.mkdir()
    fetched = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)
    build_snapshot(lake, ds, [fetched], [page], notes=[UNCONFIRMED_NOTE])
    engine = Engine(registry=registry, lake=lake, hub=None, fetch_at_run_time=False)
    asked: dict[str, Any] = {"condition": "Legionellosis"}
    place: dict[str, Any] = asked | {"location": "Michigan"}
    answers: list[Any] = []
    for fmt in ("csv", "json"):
        answers += [
            tools.get_series(registry, engine, locations=["Michigan"], fmt=fmt, **asked),
            tools.get_aligned_with_gbd(registry, engine, locations=["Michigan"], fmt=fmt, **asked),
            tools.query_sql(engine, "SELECT label FROM toy_cases LIMIT 1", fmt=fmt),
            analysis.get_rate(registry, engine, locations=["Michigan"], year=2023, fmt=fmt, **asked),
            analysis.compare_rates(registry, engine, year=2023, other_year=2022, fmt=fmt, **place),
            analysis.get_trend(registry, engine, fmt=fmt, **place),
            analysis.age_adjust(registry, engine, year=2023, fmt=fmt, **place),
            analysis.check_signal(registry, engine, year=2023, week=10, fmt=fmt, **place),
            revisions.compare_publications(registry, engine, year=2022, fmt=fmt, **asked),
            tools.describe_dataset(registry, "toy_cases", engine, fmt=fmt),
            tools.list_sources(registry, engine, fmt=fmt),
            tools.list_caveats(registry, engine, source_id="toy_cases", fmt=fmt),
            tools.search_datasets(registry, topic="legionella", engine=engine, fmt=fmt),
            tools.suggest_datasets(registry, "legionellosis in Michigan", engine=engine, fmt=fmt),
        ]
    assert any("Michigan" in str(out).title() for out in answers)  # the calls read the copy
    assert [out for out in answers if UNCONFIRMED_NOTE in str(out)] == []
    assert UNCONFIRMED_NOTE in str(tools.get_provenance(registry, engine, source_id="toy_cases"))
