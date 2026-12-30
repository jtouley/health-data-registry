"""The OpenAlex lookups (ADR 0032): what is asked and stored, a used-up allowance, the run's counts, and where the key goes. Offline."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import duckdb
import pytest
import yaml

from health_data_registry import access, cli, crawl, dbt_raw, fetch, ingest, landing, openalex_match, private
from health_data_registry import openalex_harvest as harvest
from health_data_registry.adapters import openalex
from health_data_registry.registry import Registry, load_registry
from health_data_registry.source_config import OpenAlexConfig
from health_data_registry.store import RawFetch
from tests.ingest_helpers import FakeHub
from tests.openalex_helpers import answer, asked, rate_limit, work

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "private"
REGISTRY = load_registry(REPO)
WORKS = REGISTRY.get("openalex_works")
LOOKUPS = REGISTRY.get("openalex_lookups")
NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)


@pytest.fixture
def seed_lake(tmp_path: Path) -> Path:
    """A lake holding the made-up seed stores."""
    for seed in harvest.seed_stores(REGISTRY, WORKS):
        shutil.copytree(FIXTURES / seed, tmp_path / "private" / seed)
    return tmp_path


class Fake:
    """OpenAlex: every asked id has one work, unless ``works`` says what a request returns."""

    def __init__(
        self, works: Callable[[str, list[str]], bytes] | None = None, remaining: float = 1.0
    ) -> None:
        self.urls: list[str] = []
        self.remaining = remaining
        self.works = works or (
            lambda kind, values: answer([work(sum(map(ord, v)), **{kind: v}) for v in values])
        )

    def authors(self, url: str) -> bytes:
        """A page of first authors' later works: only the abstract itself, as OpenAlex holds it, unless a test
        says otherwise."""
        ids = parse_qs(urlsplit(url).query)["filter"][0].split(",")[0].partition(":")[2].split("|")
        mine = []
        for author in ids:
            held = work(900_000 + int(author[1:]), title="The abstract")
            held["authorships"][0]["author"]["id"] = f"https://openalex.org/{author}"
            mine.append(held)
        return answer(mine)

    def __call__(self, url: str) -> RawFetch:
        if url.endswith("/rate-limit"):
            content = rate_limit(self.remaining)
        else:
            self.urls.append(url)
            content = self.authors(url) if "cursor=" in url else self.works(*asked(url))
        return RawFetch(url, content, hashlib.sha256(content).hexdigest(), NOW)


def _run(lake: Path, get: Fake, telemetry: harvest.Telemetry | None = None) -> harvest.Summary:
    return harvest.harvest(REGISTRY, lake, WORKS, send=get, flush_every=2, now=NOW, telemetry=telemetry)


def _used_up() -> fetch.FetchRefused:
    """OpenAlex's refusal as the fetcher hands it on, after its own back-off."""
    return fetch.FetchRefused("blocked", "too many requests", status=429)


def _with(registry: Registry, **settings: Any) -> Registry:
    """The registry with other settings on the works source's openalex block."""
    ds = registry.get("openalex_works")
    cfg = ds.entry.source.config().model_copy(update=settings)
    source = ds.entry.source.model_copy(update={"openalex": cfg})
    entry = ds.entry.model_copy(update={"source": source})
    changed = dataclasses.replace(ds, entry=entry)
    return dataclasses.replace(registry, datasets={**registry.datasets, ds.id: changed})


def _rows(lake: Path, ds: Any) -> list[dict[str, Any]]:
    return [r for p in private.partitions(lake, ds) for r in private.stored_rows(lake, ds, p).values()]


def _records(lake: Path) -> list[dict[str, Any]]:
    """The lookups of records: not those of first authors' later works."""
    return [r for r in _rows(lake, LOOKUPS) if not r["asked_id"].startswith("author:")]


def test_every_seed_id_is_asked_once_and_its_answer_stored(seed_lake: Path) -> None:
    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    total = sum(map(len, ids.values()))
    assert ids["doi"] and ids["pmid"]
    got = _run(seed_lake, Fake())
    assert got.due == got.asked == got.found == total and got.stopped is None
    looked = _records(seed_lake)
    assert {r["asked_id"] for r in looked} == {f"{k}:{v}" for k, values in ids.items() for v in values}
    assert len(_rows(seed_lake, WORKS)) == total + 1  # and the one first author's abstract
    again = Fake()
    assert _run(seed_lake, again).due == 0 and not again.urls


def test_an_id_with_no_work_is_recorded_as_looked_up(seed_lake: Path) -> None:
    _run(seed_lake, Fake(lambda _kind, _values: answer([])))
    looked = _rows(seed_lake, LOOKUPS)
    assert looked and {r["works_found"] for r in looked} == {"0"}
    assert not _rows(seed_lake, WORKS)


def test_an_answer_that_cannot_be_shared_out_is_asked_for_in_halves(seed_lake: Path) -> None:
    """A work found by another of its DOIs can't be told apart in a batch, so the batch is halved."""

    def works(kind: str, values: list[str]) -> bytes:
        return answer([work(sum(map(ord, v)), **{kind: f"10.9999/other.{v}" if kind == "doi" else v})
                       for v in values])  # fmt: skip

    got = _run(seed_lake, Fake(works))
    assert got.found == got.due
    assert all(r["works_found"] == "1" for r in _records(seed_lake))


def test_a_run_reads_everything_due_whatever_it_costs_or_the_account_has_left(seed_lake: Path) -> None:
    """The job has no limit of its own: only OpenAlex's refusal stops it."""
    dear = Fake(lambda _kind, _values: answer([], cost=5.0), remaining=0.0)
    telemetry = harvest.Telemetry()
    got = _run(seed_lake, dear, telemetry)
    assert got.asked == got.due and got.stopped is None
    assert telemetry.cost_usd == pytest.approx(5.0 * len(dear.urls))
    assert telemetry.left_usd == 0.0 and telemetry.waiting == 0 and len(telemetry.ids) == got.due


def test_an_unreadable_account_status_stops_nothing_and_is_left_out(seed_lake: Path) -> None:
    class NoStatus(Fake):
        def __call__(self, url: str) -> RawFetch:
            if url.endswith("/rate-limit"):
                return RawFetch(url, b"{}", hashlib.sha256(b"{}").hexdigest(), NOW)
            return super().__call__(url)

    telemetry = harvest.Telemetry()
    got = _run(seed_lake, NoStatus(), telemetry)
    assert got.asked == got.due and telemetry.left_usd is None
    assert not any("allowance" in line for line in telemetry.lines(seed_lake, WORKS.id))


def test_the_old_spend_records_are_left_alone_and_change_nothing(seed_lake: Path) -> None:
    folder = seed_lake / "hosts" / openalex.HOST / "asked" / datetime.now(UTC).date().isoformat()
    folder.mkdir(parents=True)
    (folder / "old.json").write_text(json.dumps({"spent": [[datetime.now(UTC).isoformat(), 99.0]]}))
    (folder / "broken.json").write_text("not json")
    get = Fake()
    assert ingest.ingest(_job(seed_lake, get)) == 0
    assert get.urls and _rows(seed_lake, LOOKUPS)


def test_the_rate_limit_answer_is_never_saved(seed_lake: Path) -> None:
    _run(seed_lake, Fake())
    assert not any(b"syn...key" in p.read_bytes() for p in seed_lake.rglob("*") if p.is_file())


def _job(lake: Path, get: Fake, *, time_limit_s: float | None = None) -> ingest.Job:
    """The real ingest job over the lake, with several small batches and no storage but the lake."""
    registry = _with(REGISTRY, ids_per_request=4)
    cfg = landing.ingestion(registry.root)
    assert cfg is not None
    crawling = cfg.crawl.model_copy(update={"retry_waits_s": [], "time_limit_s": time_limit_s or 18000})
    return ingest.Job(registry, lake, registry.get("openalex_works"), crawling, get=get)


def _stored(lake: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return (
        sorted(_rows(lake, WORKS), key=lambda r: str(r["id"])),
        sorted(_rows(lake, LOOKUPS), key=lambda r: str(r["asked_id"])),
    )


class _Killed(BaseException):
    """The process ends here: nothing after this point runs, the store of what was read included."""


class Interrupted(Fake):
    """A publisher whose ``at``-th request is met by ``stop``."""

    def __init__(self, at: int, stop: BaseException) -> None:
        super().__init__()
        self.at, self.stop = at, stop

    def __call__(self, url: str) -> RawFetch:
        if not url.endswith("/rate-limit") and len(self.urls) == self.at - 1:
            raise self.stop
        return super().__call__(url)


class Slow(Fake):
    def __call__(self, url: str) -> RawFetch:
        time.sleep(0.03)
        return super().__call__(url)


@pytest.mark.parametrize(
    "how",
    ["allowance used up", "time limit", "publisher error", "killed", "killed, then resumed with none left"],
)
def test_a_stopped_run_goes_on_where_it_stopped(
    seed_lake: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Stopped partway and started again: no batch is answered twice, none is skipped, and the stores end
    as an unbroken run leaves them."""
    whole = tmp_path_factory.mktemp("whole")
    shutil.copytree(seed_lake / "private", whole / "private")
    unbroken = Fake()
    assert ingest.ingest(_job(whole, unbroken)) == 0
    assert len(unbroken.urls) > 4

    if how == "allowance used up":
        first: Fake = Interrupted(4, _used_up())
        assert ingest.ingest(_job(seed_lake, first)) == 0  # a normal end
        assert len(_rows(seed_lake, LOOKUPS)) == 3 * 4
    elif how == "time limit":
        first = Slow()
        assert ingest.ingest(_job(seed_lake, first, time_limit_s=0.07)) == 1
    elif how == "publisher error":
        first = Interrupted(4, fetch.FetchRefused("http_error", "The publisher answered 500", status=500))
        assert ingest.ingest(_job(seed_lake, first)) == 1
    else:
        first = Interrupted(4, _Killed())
        with monkeypatch.context() as mp:
            # A killed process stores nothing more.
            mp.setattr(harvest._Run, "store", lambda _run: None)
            with pytest.raises(_Killed):
                ingest.ingest(_job(seed_lake, first))
        assert not _rows(seed_lake, LOOKUPS)
        if how.endswith("none left"):
            stopped = Interrupted(1, _used_up())
            assert ingest.ingest(_job(seed_lake, stopped)) == 0
            # Every saved answer is stored, and nothing was answered to do it.
            assert not stopped.urls and len(_rows(seed_lake, LOOKUPS)) == 3 * 4
    assert 0 < len(first.urls) < len(unbroken.urls)

    second = Fake()
    assert ingest.ingest(_job(seed_lake, second)) == 0
    assert first.urls + second.urls == unbroken.urls
    assert _stored(seed_lake) == _stored(whole)


def test_records_are_due_again_after_the_recheck_days_oldest_first() -> None:
    ids = {"pmid": ["1", "2", "3", "4"]}
    held = {
        ("pmid:1",): {"retrieved_at": "2026-12-25T00:00:00+00:00"},
        ("pmid:2",): {"retrieved_at": "2026-06-01T00:00:00+00:00"},
        ("pmid:3",): {"retrieved_at": "2026-01-01T00:00:00+00:00"},
    }
    got = harvest.pending(ids, held, recheck_days=90, now=NOW)
    assert got == [("pmid", "4"), ("pmid", "3"), ("pmid", "2")]


def test_ids_that_cannot_go_in_a_filter_are_left_out() -> None:
    assert openalex.askable("doi", "https://doi.org/10.9999/ABC") == "10.9999/abc"
    assert openalex.askable("doi", "10.9999/a|b") is None
    assert openalex.askable("doi", "10.9999/a,b") is None
    assert openalex.askable("doi", None) is None
    assert openalex.askable("pmid", "12345") == "12345"
    assert openalex.askable("pmid", "PMC1") is None


def test_batches_keep_to_the_count_and_to_the_longest_address() -> None:
    assert [len(b) for b in openalex.batches([str(i) for i in range(120)], 50)] == [50, 50, 20]
    long = [f"10.9999/{'x' * 200}.{i}" for i in range(40)]
    out = openalex.batches(long, 100)
    assert [v for b in out for v in b] == long
    for batch in out:
        url = openalex.works_url("https://api.openalex.org", "doi", batch, WORKS.entry.source.config().select)
        assert len(url) < fetch.MAX_URL_LENGTH


def test_a_stored_work_keeps_the_authors_names_and_no_affiliation_or_abstract() -> None:
    sent = {**work(1, doi="10.9999/a"), "abstract_inverted_index": {"word": [0]}}
    row = openalex.record(sent, WORKS.entry.source.config().select)
    assert "abstract_inverted_index" not in row
    assert "Nowhere Hospital" not in json.dumps(row)
    assert json.loads(str(row["authorships"]))[0]["author"]["display_name"] == "Sam Synthetic"
    assert row["is_retracted"] == "false" and row["cited_by_count"] == "0"


def test_no_catalog_entry_may_ask_for_the_abstract() -> None:
    with pytest.raises(ValueError, match="abstract"):
        OpenAlexConfig(seeds=[], lookups="x_y", select=["id", "abstract_inverted_index"])


def test_no_other_fetcher_reaches_openalex() -> None:
    assert openalex.HOST not in REGISTRY.hosts
    with pytest.raises(fetch.FetchRefused, match="not a catalogued publisher host"):
        crawl.fetcher(REGISTRY, robots=False)("https://api.openalex.org/works")


@pytest.mark.parametrize("key", ["synthetic-key", ""])
def test_the_key_goes_in_the_authorization_header_to_openalex_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    sent: list[tuple[str, dict[str, str]]] = []

    def fake(url: str, **kwargs: Any) -> fetch.FetchResult:
        sent.append((url, dict(kwargs.get("headers") or {})))
        content = b"{}"
        return fetch.FetchResult(url, url, 200, content, None, hashlib.sha256(content).hexdigest(), NOW)

    monkeypatch.setattr(fetch, "fetch", fake)
    monkeypatch.setenv("OPENALEX_API_KEY", key)
    get = crawl.fetcher(REGISTRY, robots=False, hosts=WORKS.entry.source.hosts).for_source(WORKS.entry.source)
    got = get("https://api.openalex.org/works?filter=pmid:1")
    url, headers = sent[-1]
    assert headers.get("Authorization") == (f"Bearer {key}" if key else None)
    assert "synthetic-key" not in url + got.url
    # A DOI harvest's getter binds no source: its OpenAlex request is not this source's, and carries no key.
    idweek = REGISTRY.get("idweek_abstracts").entry.source
    crawl.fetcher(REGISTRY, robots=False, hosts=idweek.hosts)("https://api.openalex.org/works?filter=doi:x")
    assert "Authorization" not in sent[-1][1]
    # Another source's requests never carry it.
    crawl.fetcher(REGISTRY, robots=False)("https://api.census.gov/data.json")
    assert "Authorization" not in sent[-1][1]


def test_every_workflow_asks_for_a_kind_the_command_takes(capsys: pytest.CaptureFixture[str]) -> None:
    asked = {
        kind
        for path in (REPO / ".github" / "workflows").glob("*.yml")
        for kind in re.findall(r"health-data-registry ingest-jobs ([a-z]+)", path.read_text(encoding="utf-8"))
    }
    assert "lookup" in asked
    for kind in sorted(asked | {*ingest.KINDS, ingest.KEEP}):
        assert cli.main(["ingest-jobs", kind, "--scheduled"]) == 0, kind
    assert 'sources=["openalex_works"]' in capsys.readouterr().out


def test_a_work_that_cannot_be_read_is_counted_and_holds_nothing_up(seed_lake: Path) -> None:
    def works(kind: str, values: list[str]) -> bytes:
        found = [work(sum(map(ord, v)), **{kind: v}) for v in values]
        found[0] = {**found[0], "authorships": "not a list"}
        return answer(found)

    got = _run(seed_lake, Fake(works))
    assert got.asked == got.due and got.unread and got.stopped is None
    unread = [r for r in _rows(seed_lake, LOOKUPS) if str(r["works_unread"]) == "1"]
    assert len(unread) == got.unread
    assert all(r["works_found"] == "1" and r["work_ids"] == "[]" for r in unread)
    assert {w["reason"] for r in unread for w in json.loads(r["unread"])} == {
        "authorships that are not a list"
    }
    assert len(_rows(seed_lake, WORKS)) == got.due - got.unread + 1  # the first author's abstract
    assert any("couldn't be read" in line for line in got.lines())


def test_a_lookup_names_each_work_by_the_id_the_works_table_holds(seed_lake: Path) -> None:
    _run(seed_lake, Fake())
    held = {r["work_id"] for r in _rows(seed_lake, WORKS)}
    named = {i for r in _rows(seed_lake, LOOKUPS) for i in json.loads(r["work_ids"])}
    assert named == held


def test_a_resume_with_the_allowance_used_up_stores_every_saved_answer(seed_lake: Path) -> None:
    """Saved answers are stored before anything is asked, so a refusal never loses one."""
    registry = _with(REGISTRY, ids_per_request=4)
    first = Fake()
    whole = harvest.seeds(registry, seed_lake, registry.get("openalex_works"))[0]
    saved: dict[str, RawFetch] = {}
    for kind, values in sorted(whole.items()):
        for batch in openalex.batches(values, 4):
            url = openalex.works_url(
                "https://api.openalex.org", kind, batch, WORKS.entry.source.config().select
            )
            saved[url] = first(url)
    # The first saved batch needs halving, and its halves were never asked.
    split = next(iter(saved))
    kind, values = openalex.asked_of(split)
    content = answer([work(1, **{kind: "10.9999/elsewhere" if kind == "doi" else "1"})])
    saved[split] = RawFetch(split, content, hashlib.sha256(content).hexdigest(), NOW)

    class Saved:
        def __init__(self, get: Callable[[str], RawFetch]) -> None:
            self.get = get

        def has(self, url: str) -> bool:
            return url in saved

        def __call__(self, url: str) -> RawFetch:
            return saved[url] if url in saved else self.get(url)

    never = Interrupted(1, _used_up())
    got = harvest.harvest(
        registry, seed_lake, registry.get("openalex_works"), send=never, flush_every=2,
        wrap=Saved, saved=list(saved), now=NOW,
    )  # fmt: skip
    total = sum(map(len, whole.values()))
    assert not never.urls and got.resumed == total - len(values)
    assert len(_rows(seed_lake, LOOKUPS)) == got.resumed
    assert got.due == len(values) and got.asked == 0 and got.stopped


def _real_openalex(
    monkeypatch: pytest.MonkeyPatch, rate: Callable[[], bytes], works: Callable[[str], bytes] | None = None
) -> None:
    """The real fetcher over a made-up OpenAlex: ``rate`` answers the account's status, ``works`` a works request."""

    def one_each(url: str) -> bytes:
        if "cursor=" in url:  # first authors' later works: the abstract itself
            return Fake().authors(url)
        kind, values = asked(url)
        return answer([work(sum(map(ord, v)), **{kind: v}) for v in values])

    def send(url: str, **_kwargs: Any) -> fetch.FetchResult:
        if url.endswith("/robots.txt"):
            content = b""
        elif url.endswith("/rate-limit"):
            content = rate()
        else:
            content = (works or one_each)(url)
        return fetch.FetchResult(url, url, 200, content, None, hashlib.sha256(content).hexdigest(), NOW)

    monkeypatch.setattr(fetch, "fetch", send)
    monkeypatch.setenv("OPENALEX_API_KEY", "synthetic-key")


@pytest.mark.parametrize("wait", [0.1, 86_400.0])
def test_openalex_refusing_ends_the_run_normally_and_it_is_counted(
    seed_lake: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], wait: float
) -> None:
    """The real fetcher and job, with a short and a long Retry-After: the run saves what it read, says why it
    stopped and what it sent, in counts only, and leaves the host until the next day."""
    works_requests: list[str] = []

    def works(url: str) -> bytes:
        works_requests.append(url)
        if len(works_requests) > 3:
            raise fetch.FetchRefused(
                "http_error", "The publisher answered with status 429.", status=429, retry_after=wait
            )
        kind, values = asked(url)
        return answer([work(sum(map(ord, v)), **{kind: v}) for v in values])

    _real_openalex(monkeypatch, lambda: rate_limit(0.0002), works)
    job = _job(seed_lake, Fake())
    job.get = None
    assert ingest.ingest(job) == 0
    said = capsys.readouterr()
    text = said.out + said.err
    # A short wait is backed off and asked again once; a long one isn't waited for.
    attempts = 2 if wait < 1 else 1
    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    waiting = sum(map(len, ids.values())) - 3 * 4
    assert len(_rows(seed_lake, LOOKUPS)) == 3 * 4
    assert f"requests sent: {1 + 3 + attempts}" in text
    # The figure read before the refusal no longer says what is left.
    assert "cost OpenAlex stated: $0.0003" in text and "is left today" not in text
    assert f"ids done: 12, still waiting: {waiting}" in text
    assert f"refused or failed requests by kind: status 429: {attempts}" in text
    assert "allowance for the day is used up" in text and "::error" not in text
    assert "https://" not in text and "synthetic-key" not in text
    assert access.stopped_until(openalex.HOST, root=seed_lake) is not None


@pytest.mark.parametrize(
    "refused",
    [
        fetch.FetchRefused("http_error", "status 429", status=429, retry_after=0.1),
        fetch.FetchRefused("http_error", "status 403", status=403),
        fetch.FetchRefused("http_error", "status 500", status=500, retry_after=86_400.0),
    ],
    ids=["429", "403", "500"],
)
def test_a_refused_account_status_neither_stops_nor_fails_a_run(
    seed_lake: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    refused: fetch.FetchRefused,
) -> None:
    def rate() -> bytes:
        raise refused

    monkeypatch.setattr(time, "sleep", lambda _s: None)
    _real_openalex(monkeypatch, rate)
    job = _job(seed_lake, Fake())
    job.get = None
    assert ingest.ingest(job) == 0
    text = capsys.readouterr().out
    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    assert len(_records(seed_lake)) == sum(map(len, ids.values()))
    assert "still waiting: 0" in text and "is left today" not in text and "::error" not in text
    assert access.stopped_until(openalex.HOST, root=seed_lake) is None


def test_ids_done_counts_each_id_once_however_often_the_run_tries(
    seed_lake: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class Once(Fake):
        failed = False

        def __call__(self, url: str) -> RawFetch:
            if not url.endswith("/rate-limit") and len(self.urls) == 3 and not self.failed:
                self.failed = True
                raise fetch.FetchRefused("http_error", "status 500", status=500)
            return super().__call__(url)

    job = _job(seed_lake, Once())
    job.cfg = job.cfg.model_copy(update={"retry_waits_s": [0.0]})
    assert ingest.ingest(job) == 0
    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    assert f"ids done: {sum(map(len, ids.values()))}, still waiting: 0" in capsys.readouterr().out


def test_counts_that_cannot_be_worked_out_cost_no_data_and_fail_nothing(
    seed_lake: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: Any) -> list[str]:
        raise ValueError("a torn line")

    monkeypatch.setattr(harvest.Telemetry, "lines", broken)
    assert ingest.ingest(_job(seed_lake, Fake())) == 0
    assert _rows(seed_lake, LOOKUPS)
    assert "counts couldn't be worked out" in capsys.readouterr().out


@pytest.mark.parametrize("when", ["asking", "resuming"])
def test_a_refused_single_record_ends_the_run_normally_and_it_is_read_again(
    seed_lake: Path, capsys: pytest.CaptureFixture[str], when: str
) -> None:
    def works(kind: str, values: list[str]) -> bytes:
        found = [work(sum(map(ord, v)), **{kind: v}) for v in values]
        found[1] = {**found[1], "is_authors_truncated": True}
        return answer(found)

    class Cut(Fake):
        def __init__(self, refuse: bool) -> None:
            super().__init__(works)
            self.refuse = refuse

        def __call__(self, url: str) -> RawFetch:
            if "/works/W" not in url:
                return super().__call__(url)
            if self.refuse:
                raise _used_up()
            return _single_record(url)

    first = Cut(refuse=True)
    assert ingest.ingest(_job(seed_lake, first)) == 0
    if when == "resuming":
        again = Cut(refuse=True)
        assert ingest.ingest(_job(seed_lake, again)) == 0
        assert not again.urls  # the saved answer is read, and nothing else is asked
    said = capsys.readouterr().out
    assert "allowance for the day is used up" in said and "FAIL" not in said and "-1 ids" not in said
    assert len(_rows(seed_lake, LOOKUPS)) == 1

    last = Cut(refuse=False)
    assert ingest.ingest(_job(seed_lake, last)) == 0
    assert first.urls[0] not in last.urls  # not paid for twice
    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    assert len(_records(seed_lake)) == sum(map(len, ids.values()))


def test_another_refusal_still_fails_the_run(seed_lake: Path, capsys: pytest.CaptureFixture[str]) -> None:
    refused = fetch.FetchRefused("blocked", "refused", status=403)
    assert ingest.ingest(_job(seed_lake, Interrupted(2, refused))) == 1
    assert len(_rows(seed_lake, LOOKUPS)) == 4
    assert "ids done: 4" in capsys.readouterr().out


@pytest.mark.parametrize("money", ["NaN", "Infinity", "-1"])
def test_a_sum_that_is_not_money_is_never_reported(money: str) -> None:
    with pytest.raises(openalex.OpenAlexLayoutError):
        openalex.account_remaining(f'{{"rate_limit": {{"daily_remaining_usd": {money}}}}}'.encode())
    got = openalex.parse_works(f'{{"meta": {{"count": 0, "cost_usd": {money}}}, "results": []}}'.encode())
    assert got == (0, None, [])


def test_a_field_that_would_change_the_request_is_refused() -> None:
    with pytest.raises(ValueError, match="select"):
        OpenAlexConfig.model_validate({"seeds": [], "lookups": "x_y", "select": ["id,doi"]})


def test_a_failed_run_prints_no_id_from_a_private_store(
    seed_lake: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """This repository's run logs are public, and a lookup's address holds the ids asked."""

    class Failing(Fake):
        def __call__(self, url: str) -> RawFetch:
            if url.endswith("/rate-limit"):
                return super().__call__(url)
            raise fetch.FetchRefused("http_error", f"The publisher answered 500 for {url}", status=500)

    assert ingest.ingest(_job(seed_lake, Failing())) == 1
    said = capsys.readouterr()
    text = said.out + said.err
    assert "FAIL openalex_works" in text
    assert "https://" not in text and "filter=" not in text
    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    assert not [i for values in ids.values() for i in values if i in text]


def test_a_lookup_without_its_key_asks_nothing(seed_lake: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = _job(seed_lake, Fake())
    job.get = None
    monkeypatch.setenv("OPENALEX_API_KEY", "")
    with pytest.raises(ingest.IngestRefused, match="OPENALEX_API_KEY"):
        ingest.ingest(job)


def test_a_work_is_always_filed_in_the_same_partition(seed_lake: Path) -> None:
    """write_rows trusts the partition to follow from the id; another rule would store a work twice."""
    _run(
        seed_lake,
        Fake(lambda kind, values: answer([work(100 + i, **{kind: v}) for i, v in enumerate(values)])),
    )
    for partition in private.partitions(seed_lake, WORKS):
        for row in private.stored_rows(seed_lake, WORKS, partition).values():
            assert partition == f"part={int(row['work_id'][1:]) % 32:02d}"


def _single_record(url: str) -> RawFetch:
    """A work's own record, naming 140 authors."""
    content = json.dumps({"authorships": [{}] * 140}).encode()
    return RawFetch(url, content, hashlib.sha256(content).hexdigest(), NOW)


def test_a_cut_author_list_is_counted_from_the_works_own_free_record(seed_lake: Path) -> None:
    class Cut(Fake):
        singles: list[str] = []

        def __call__(self, url: str) -> RawFetch:
            if "/works/W" not in url:
                return super().__call__(url)
            self.singles.append(url)
            return _single_record(url)

    def works(kind: str, values: list[str]) -> bytes:
        found = [work(sum(map(ord, v)), **{kind: v}) for v in values]
        found[0] = {**found[0], "is_authors_truncated": True}
        return answer(found)

    get = Cut(works)
    got = _run(seed_lake, get)
    rows = _rows(seed_lake, WORKS)
    cut = [r for r in rows if str(r["is_authors_truncated"]) == "true"]
    assert len(cut) == len(get.singles) > 0
    assert {r["authors_total"] for r in cut} == {"140"}
    assert {r["authors_total"] for r in rows if r not in cut} == {"1"}
    assert got.asked == got.due


@pytest.mark.parametrize("meta", ['{"count": 0}', '{"count": 0, "cost_usd": null}'])
def test_an_answer_that_states_no_cost_is_read_and_no_cost_is_made_up(meta: str) -> None:
    assert openalex.parse_works(f'{{"meta": {meta}, "results": []}}'.encode()) == (0, None, [])


def test_an_answer_that_cannot_be_read_is_asked_again_and_the_others_are_kept(seed_lake: Path) -> None:
    class Bad(Fake):
        def __call__(self, url: str) -> RawFetch:
            if url.endswith("/rate-limit") or len(self.urls) != 2:
                return super().__call__(url)
            self.urls.append(url)
            return RawFetch(url, b"{}", hashlib.sha256(b"{}").hexdigest(), NOW)

    first = Bad()
    assert ingest.ingest(_job(seed_lake, first)) == 1
    second = Fake()
    assert ingest.ingest(_job(seed_lake, second)) == 0
    assert first.urls[2] in second.urls
    assert not set(first.urls[:2]) & set(second.urls)


def _workflow_step() -> str:
    jobs = yaml.safe_load((REPO / ".github" / "workflows" / "crawl-openalex.yml").read_text(encoding="utf-8"))
    return next(s["run"] for s in jobs["jobs"]["lookup"]["steps"] if s.get("name") == "Look up what is due")


@pytest.mark.parametrize(
    "listed,list_exit,ingest_exit,passes,ran",
    [
        ('sources=["one", "two"]', 0, 0, True, ["one", "two"]),
        ("", 2, 0, False, []),  # the list command fails: an unknown kind did, and the run ended green
        ("sources=[]", 0, 0, False, []),  # the catalog has a lookup source, so none listed is a fault
        ('sources=["one", "two"]', 0, 1, False, ["one"]),
    ],
)
def test_the_workflow_step_fails_when_a_command_it_depends_on_does(
    tmp_path: Path, listed: str, list_exit: int, ingest_exit: int, passes: bool, ran: list[str]
) -> None:
    """The workflow's own shell, run as GitHub runs a `shell: bash` step, with a stand-in for the command."""
    log = tmp_path / "ran"
    uv = tmp_path / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'if [ "$4" = ingest-jobs ]; then\n'
        f"  printf '%s\\n' '{listed}'; exit {list_exit}\n"
        "fi\n"
        f'echo "$5" >> {log}; exit {ingest_exit}\n'
    )
    uv.chmod(0o755)
    (tmp_path / "step.sh").write_text(_workflow_step(), encoding="utf-8")
    done = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        check=False,
    )
    assert (done.returncode == 0) is passes, done.stderr
    assert (log.read_text().split() if log.exists() else []) == ran


def test_the_summary_counts_ids_without_a_work_and_ids_sharing_one(seed_lake: Path) -> None:
    """Counted from the held rows, so a later run that asks nothing says the same."""

    def works(kind: str, values: list[str]) -> bytes:
        return answer([work(7, **{kind: v}) for v in values] if kind == "doi" else [])

    ids, _ = harvest.seeds(REGISTRY, seed_lake, WORKS)
    first = _run(seed_lake, Fake(works)).held
    assert f"openalex_works: {len(ids['doi'])} ids share a work with another id (1 works)" in first
    assert (
        f"pubmed_case_reports: {len(ids['pmid'])} of {len(ids['pmid'])} ids looked up are without a work"
        in first
    )
    assert all(": 0 of " in line for line in first if "looked up" in line and not line.startswith("pubmed"))
    again = _run(seed_lake, Fake(works))
    assert again.due == 0 and again.held == first and set(first) <= set(again.lines())
    assert not any(value in line for line in first for values in ids.values() for value in values)


class Pages(Fake):
    """Each abstract's record names its own first author; an author's later works come two pages long."""

    def __init__(self, stop_at: int | None = None, stop: BaseException | None = None) -> None:
        def records(kind: str, values: list[str]) -> bytes:
            found = []
            for v in values:
                one = work(sum(map(ord, v)), **{kind: v})
                one["authorships"][0]["author"]["id"] = f"https://openalex.org/A{sum(map(ord, v))}"
                found.append(one)
            return answer(found)

        super().__init__(records)
        self.stop_at = stop_at
        self.stop = stop or fetch.FetchRefused("http_error", "The publisher answered 500", status=500)

    def authors(self, url: str) -> bytes:
        ids = parse_qs(urlsplit(url).query)["filter"][0].split(",")[0].partition(":")[2].split("|")
        page = parse_qs(urlsplit(url).query)["cursor"][0]
        later = []
        for author in ids:
            paper = work(int(author[1:]) * 10 + (page != "*"), title="A later paper")
            paper["authorships"][0]["author"]["id"] = f"https://openalex.org/{author}"
            later.append(paper)
        return answer(later, count=2 * len(ids), cursor="next" if page == "*" else None)

    def __call__(self, url: str) -> RawFetch:
        if self.stop_at is not None and "cursor=next" in url:
            self.stop_at -= 1
            if self.stop_at < 0:
                raise self.stop
        return super().__call__(url)


def _authors(lake: Path) -> list[dict[str, Any]]:
    return [r for r in _rows(lake, LOOKUPS) if r["asked_id"].startswith("author:")]


def test_each_abstracts_first_author_is_asked_for_later_works(seed_lake: Path) -> None:
    get = Pages()
    got = _run(seed_lake, get)
    abstracts = [r for r in _records(seed_lake) if r["asked_id"].startswith("doi:")]
    # A case report (asked by PMID) has no follow-on paper to find.
    assert got.authors_asked == got.authors_due == len(abstracts) == len(_authors(seed_lake))
    held = {r["work_id"] for r in _rows(seed_lake, WORKS)}
    for row in _authors(seed_lake):
        author = row["asked_id"].partition(":")[2].partition("@")[0]
        assert json.loads(row["work_ids"]) == sorted(
            [f"W{int(author[1:]) * 10}", f"W{int(author[1:]) * 10 + 1}"]
        )
        assert set(json.loads(row["work_ids"])) <= held
    walks = [u for u in get.urls if "cursor=" in u]
    assert all(
        "from_publication_date:2020-01-01" in u and "to_publication_date:2024-12-31" in u for u in walks
    )
    again = Pages()
    assert _run(seed_lake, again).authors_due == 0 and not again.urls


def _goes_on(lake: Path, whole: Path, second: Fake, first: Fake, unbroken: Fake) -> None:
    """A second run asks exactly what the first didn't, and ends with the stores of an unbroken run."""
    assert ingest.ingest(_job(lake, second)) == 0
    assert first.urls + second.urls == unbroken.urls
    assert _stored(lake) == _stored(whole)


def _unbroken(seed_lake: Path, tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Pages, int]:
    """(a second lake run without a stop, what it was asked, how many of those were for records)."""
    whole = tmp_path_factory.mktemp("whole")
    shutil.copytree(seed_lake / "private", whole / "private")
    unbroken = Pages()
    assert ingest.ingest(_job(whole, unbroken)) == 0
    return whole, unbroken, sum("cursor=" not in u for u in unbroken.urls)


@pytest.mark.parametrize("how", ["allowance used up", "publisher error"])
def test_a_walk_stopped_between_pages_asks_no_page_twice(
    seed_lake: Path, tmp_path_factory: pytest.TempPathFactory, how: str
) -> None:
    whole, unbroken, records = _unbroken(seed_lake, tmp_path_factory)
    assert len(unbroken.urls) - records >= 2  # two pages a walk

    if how == "allowance used up":
        first = Pages(stop_at=0, stop=_used_up())
        assert ingest.ingest(_job(seed_lake, first)) == 0
    else:
        first = Pages(stop_at=0)
        assert ingest.ingest(_job(seed_lake, first)) == 1
    assert sum("cursor=" in u for u in first.urls) == 1 and not _authors(seed_lake)  # stopped mid-walk

    _goes_on(seed_lake, whole, Pages(), first, unbroken)


class Bad(Pages):
    """Pages whose second one can't be followed."""

    def __init__(self, how: str) -> None:
        super().__init__()
        self.how = how

    def authors(self, url: str) -> bytes:
        body = json.loads(super().authors(url))
        if "cursor=next" not in url:
            return json.dumps(body).encode()
        if self.how == "no cursor":
            del body["meta"]["next_cursor"]
        else:
            body["meta"]["next_cursor"] = "next"
        return json.dumps(body).encode()


@pytest.mark.parametrize("how", ["no cursor", "the same page again"])
def test_a_walk_that_cannot_be_followed_is_set_aside_and_started_afresh(seed_lake: Path, how: str) -> None:
    assert ingest.ingest(_job(seed_lake, Bad(how))) == 0
    assert all(r["not_settled"] for r in _authors(seed_lake))
    again = Pages()
    assert ingest.ingest(_job(seed_lake, again)) == 0
    assert any("cursor=%2A" in u or "cursor=*" in u for u in again.urls)
    assert not any(r["not_settled"] for r in _authors(seed_lake))


def test_a_walk_with_fewer_works_than_counted_is_not_settled_and_tried_again_on_each_run(
    seed_lake: Path,
) -> None:
    class Short(Fake):
        def authors(self, url: str) -> bytes:
            return answer([], count=3)

    first = _run(seed_lake, Short(Pages().works))
    assert first.not_settled == first.authors_asked == first.authors_due > 0 and first.stopped is None
    assert {r["not_settled"] for r in _authors(seed_lake)} == {"OpenAlex gave fewer works than it counted"}
    for _later in (2, 3, 4):
        again = Short(Pages().works)
        assert _run(seed_lake, again).authors_due == first.authors_due
        # Tried again alone, so one that fails takes no other with it.
        assert again.urls and all(len(openalex.walk_of(u)[1]) == 1 for u in again.urls)


def _another_record(lake: Path) -> None:
    """One more record, with a new DOI, in the first seed store."""
    seed = harvest.seed_stores(REGISTRY, WORKS)[0]
    path = next((lake / "private" / seed).glob("*.jsonl"))
    row = json.loads(path.read_text().splitlines()[0])
    path.write_text(path.read_text() + json.dumps({**row, "doi": "10.9999/new", "record_id": "new"}) + "\n")


def test_authors_not_yet_tried_are_asked_before_those_not_settled(seed_lake: Path) -> None:
    class Short(Fake):
        def authors(self, url: str) -> bytes:
            return answer([], count=3)

    _run(seed_lake, Short(Pages().works))
    tried = {r["asked_id"] for r in _authors(seed_lake)}
    # Another abstract arrives, by an author never tried.
    _another_record(seed_lake)
    get = Pages()
    _run(seed_lake, get)
    walks = [openalex.walk_of(u) for u in get.urls if "cursor=*" in u or "cursor=%2A" in u]
    assert f"author:{walks[0][1][0]}@{walks[0][0]}" not in tried


@pytest.mark.parametrize("status", [400, 404])
def test_a_refused_page_sets_that_walk_aside_and_the_run_goes_on(seed_lake: Path, status: int) -> None:
    class Refused(Fake):
        def authors(self, url: str) -> bytes:
            raise fetch.FetchRefused("http_error", "refused", status=status)

    got = _run(seed_lake, Refused(Pages().works))
    assert got.stopped is None and got.not_settled == got.authors_due > 0
    assert {r["raw_sha256"] for r in _authors(seed_lake)} == {None}
    assert all(str(status) in r["not_settled"] for r in _authors(seed_lake))


def test_an_author_whose_walk_returns_nothing_is_not_settled(seed_lake: Path) -> None:
    """Not even the abstract came back, so "none found" would be a guess."""

    class Nothing(Fake):
        def authors(self, url: str) -> bytes:
            return answer([])

    got = _run(seed_lake, Nothing(Pages().works))
    assert got.not_settled == got.authors_due > 0
    assert all("not even the abstract" in r["not_settled"] for r in _authors(seed_lake))


def test_openalex_refusing_during_a_walk_keeps_its_pages(seed_lake: Path) -> None:
    class UsedUp(Pages):
        def __call__(self, url: str) -> RawFetch:
            if "cursor=next" in url:
                raise _used_up()
            return super().__call__(url)

    assert ingest.ingest(_job(seed_lake, UsedUp())) == 0
    assert not _authors(seed_lake)
    again = Pages()
    assert ingest.ingest(_job(seed_lake, again)) == 0
    assert _authors(seed_lake) and not any("cursor=%2A" in u or "cursor=*" in u for u in again.urls[:1])


def test_works_that_name_no_searched_author_are_asked_for_one_author_at_a_time(seed_lake: Path) -> None:
    """A list cut at 100, or a merged id: the work can't be given to one of several authors."""

    class Unnamed(Fake):
        def authors(self, url: str) -> bytes:
            ids = parse_qs(urlsplit(url).query)["filter"][0].split(",")[0].partition(":")[2].split("|")
            return answer([work(int(a[1:]) * 10, title="A later paper") for a in ids])

    get = Unnamed(Pages().works)
    got = _run(seed_lake, get)
    assert got.authors_asked == got.authors_due == len(_authors(seed_lake)) > 1
    assert all(r["works_found"] == "1" for r in _authors(seed_lake))


def test_a_saved_walk_outlives_a_run_that_stops_before_it(
    seed_lake: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    whole, unbroken, records = _unbroken(seed_lake, tmp_path_factory)
    first = Pages(stop_at=0, stop=_used_up())
    assert ingest.ingest(_job(seed_lake, first)) == 0
    # A new record is due and OpenAlex refuses it: the run stops before it gets to the walk.
    _another_record(seed_lake)

    class Refusing(Pages):
        def __call__(self, url: str) -> RawFetch:
            if not url.endswith("/rate-limit"):
                raise _used_up()
            return super().__call__(url)

    stopped = Refusing()
    assert ingest.ingest(_job(seed_lake, stopped)) == 0 and not stopped.urls
    third = Pages()
    assert ingest.ingest(_job(seed_lake, third)) == 0
    saved = next(u for u in first.urls if "cursor=" in u)
    assert saved not in third.urls


@pytest.mark.parametrize(
    ("printed", "key"),
    [
        ("Jane Doe", "doe j"),
        ("Doe, Jane", "doe j"),
        ("Jane Doe, MD, MPH", "doe j"),
        ("Jane Doe MD", "doe j"),
        ("Doe JA", "doe j"),
        ("J.A. Doe", "doe j"),
        ("John Smith Jr.", "smith j"),
        ("Smith, John, III", "smith j"),
        ("Maria de la Cruz", "cruz m"),
        ("de la Cruz, Maria", "cruz m"),
        ("Zoë Müller", "muller z"),
        ("Li Wu", "wu l"),
        ("Madonna", None),
        ("J. D", None),
        ("Doe,", None),
        ("", None),
    ],
)
def test_the_name_key_is_the_same_however_a_name_is_printed(printed: str, key: str | None) -> None:
    printed_as = openalex_match.PRINTED.replace("one.raw_author_name", "?")
    query = f"select {openalex_match.NAME_KEY} from (select {printed_as} as printed)"
    assert duckdb.execute(query, [printed]).fetchall() == [(key,)]


def test_without_settings_the_rule_has_no_row_and_with_them_one(tmp_path: Path) -> None:
    empty = duckdb.sql(openalex_match.sql(tmp_path)).fetchall()
    assert empty == [] and openalex_match.load(tmp_path) is None
    (tmp_path / "control_plane").mkdir()
    (tmp_path / openalex_match.CONFIG_PATH).write_text(
        "days_before: 180\ndays_after: 1095\nmin_title_overlap: 0.5\nmin_shared_authors: 0.25\n"
    )
    assert duckdb.sql(openalex_match.sql(tmp_path)).fetchall() == [(180, 1095, 0.5, 0.25)]


@pytest.mark.parametrize(
    "bad", ["min_title_overlap: 2", "min_title_overlap: .nan", "min_shared_authors: 0", "extra: 1"]
)
def test_settings_that_make_no_sense_are_refused(tmp_path: Path, bad: str) -> None:
    given = "days_before: 1\ndays_after: 1\nmin_title_overlap: 0.5\nmin_shared_authors: 0.5\n"
    name = bad.split(":")[0]
    lines = [line for line in given.splitlines() if not line.startswith(f"{name}:")]
    (tmp_path / "control_plane").mkdir()
    (tmp_path / openalex_match.CONFIG_PATH).write_text("\n".join([*lines, bad]) + "\n")
    with pytest.raises(ValueError, match=name):
        openalex_match.load(tmp_path)


def test_a_build_pinned_without_the_settings_refuses_ones_added_since(tmp_path: Path) -> None:
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="pin the build again"):
        dbt_raw.control_plane_sql(tmp_path, openalex_match.TABLE, {openalex_match.TABLE: "0" * 64})
    assert dbt_raw.control_plane_sql(tmp_path, openalex_match.TABLE, {openalex_match.TABLE: None})


def test_a_restore_brings_only_the_saved_answers_a_checkpoint_names(tmp_path: Path) -> None:
    """Every answer ever saved stays in the private state; a run downloads only those it may replay."""
    hub = FakeHub()
    stores = harvest.stores(REGISTRY, WORKS)
    held = ingest.storage(hub, tmp_path, WORKS, stores, _job(tmp_path, Fake()).cfg)
    units = {"source": "openalex_works", "units": {"u": {"sha256": "a" * 64}}}
    hub.repos[held.state] = {
        "crawl_state/units/openalex_works/x.json": json.dumps(units).encode(),
        f"private/openalex_works/raw/{'a' * 64}": b"named",
        f"private/openalex_works/raw/{'b' * 64}": b"not named",
    }
    held.restore()
    assert [p.name for p in (tmp_path / "private" / "openalex_works" / "raw").iterdir()] == ["a" * 64]
