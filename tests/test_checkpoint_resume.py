"""A read that stops partway is carried on, not started over: PubMed's harvest across runs, and a paged refresh
across the tries of one job. Synthetic records only."""

from __future__ import annotations

import contextlib
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry import eutils_harvest, ingest, private, retries
from health_data_registry.adapters import socrata
from health_data_registry.crawl import refresh_dataset
from health_data_registry.fetch import FetchRefused
from health_data_registry.landing import ingestion
from health_data_registry.registry import Registry
from health_data_registry.store import RawFetch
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


class Paged:
    """A Socrata source of ``RECORDS`` two to a page. ``updated`` is the table's version mark at each time it is
    asked, the last repeating; None fails the ask. ``fails`` are offsets that fail once."""

    def __init__(self, updated: list[int | None], fails: set[int]) -> None:
        self.updated, self.fails, self.offsets = list(updated), set(fails), list[int]()

    def __call__(self, url: str) -> RawFetch:
        if "/api/views/" in url:
            mark = self.updated.pop(0) if len(self.updated) > 1 else self.updated[0]
            if mark is None:
                raise RuntimeError("no version mark")
            return raw_fetch(url, {"rowsUpdatedAt": mark})
        if "count" in url:
            return raw_fetch(url, [{"n": str(len(RECORDS))}])
        offset = int(parse_qs(urlsplit(url).query)["$offset"][0])
        self.offsets.append(offset)
        if offset in self.fails:
            self.fails.remove(offset)
            raise FetchRefused("http_error", "The publisher answered with status 503.", status=503)
        return raw_fetch(url, RECORDS[offset : offset + 2])


@pytest.mark.parametrize(
    ("updated", "again"),
    [
        ([LONG_AGO], [2]),  # the same version: only the failed page is asked again
        ([LONG_AGO, LONG_AGO + 1], [0, 2]),  # the table changed between the tries: from the start
        ([None], [0, 2]),  # no version mark: from the start, as before
    ],
    ids=["unchanged", "changed", "no mark"],
)
def test_a_new_try_carries_on_from_the_pages_of_the_same_version(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, updated: list[int | None],
    again: list[int],
) -> None:  # fmt: skip
    real = socrata.pages
    monkeypatch.setattr(socrata, "pages", lambda *args, **kwargs: real(*args, **(kwargs | {"page_size": 2})))
    monkeypatch.setenv(retries.UNTIL_ENV, str(time.time() + 3600))
    pub = Paged(updated, fails={2})
    made = refresh_dataset(registry.get("toy_cases"), tmp_path, pub, waits=[0.0])
    assert made.row_count == len(RECORDS)
    assert pub.offsets[:2] == [0, 2]
    assert pub.offsets[2 : 2 + len(again)] == again
    assert not list(tmp_path.glob("*-tries-*"))  # the saved pages go with the job
