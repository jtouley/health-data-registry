"""The config-driven ingest job and the one checkpoint its crawls share (ADR 0029). Fakes only: no publisher, no
Hugging Face."""

from __future__ import annotations

import dataclasses
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry import checkpoint, doi_harvest, ingest, private
from health_data_registry.adapters import doi_abstracts as doi
from health_data_registry.fetch import FetchRefused
from health_data_registry.landing import ingestion
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import RawFetch
from tests.doi_abstracts_helpers import FakeApis, two_pages

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def catalogue() -> Registry:
    return load_registry()


@pytest.fixture(autouse=True)
def _outside_a_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HDR_PRIVATE_HF_OWNER", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def cfg() -> Any:
    found = ingestion(ROOT)
    assert found is not None
    return found.crawl.model_copy(update={"retry_waits_s": [5.0]})


class Apis(FakeApis):
    """The fake APIs, answering Crossref by its cursor, so that a resumed run gets the page it asks for."""

    def __init__(self) -> None:
        super().__init__([])

    def __call__(self, url: str) -> RawFetch:
        if urlsplit(url).hostname == doi.CROSSREF_HOST:
            cursor = parse_qs(urlsplit(url).query)["cursor"][0]
            self.pages = [two_pages()[["*", "next", "last"].index(cursor)]]
        return super().__call__(url)


class Killed(BaseException):
    """The runner goes away: nothing catches it."""


class Dying:
    """A publisher that answers, and ends the run (or fails one request) at the given request."""

    def __init__(self, apis: Any, at: int, error: BaseException) -> None:
        self.apis, self.at, self.error, self.urls = apis, at, error, []

    def __call__(self, url: str) -> RawFetch:
        if len(self.urls) == self.at:
            self.at = -1
            raise self.error
        self.urls.append(url)
        return self.apis(url)


def rows(lake: Path, registry: Registry, source: str) -> list[dict[str, Any]]:
    ds = registry.get(source)
    partition = f"year={max(s.year for s in ds.entry.source.supplements)}"
    drop = ("retrieved_at", "openalex_retrieved_at", "europepmc_retrieved_at")
    stored = private.stored_rows(lake, ds, partition)
    return [{k: v for k, v in row.items() if k not in drop} for _, row in sorted(stored.items())]


def job(registry: Registry, lake: Path, name: str, get: Any, **over: Any) -> ingest.Job:
    return ingest.Job(registry, lake, ingest.dataset(registry, name), cfg(), get=get, **over)


def test_a_killed_crawl_resumes_and_asks_for_nothing_twice(catalogue: Registry, tmp_path: Path) -> None:
    whole = Dying(Apis(), -1, Killed())
    assert ingest.ingest(job(catalogue, tmp_path / "whole", "idweek", whole)) == 0
    first = Dying(Apis(), 2, Killed())
    with pytest.raises(Killed):
        ingest.ingest(job(catalogue, tmp_path / "cut", "idweek", first))
    second = Dying(Apis(), -1, Killed())
    assert ingest.ingest(job(catalogue, tmp_path / "cut", "idweek", second)) == 0
    assert first.urls + second.urls == whole.urls
    got = rows(tmp_path / "cut", catalogue, "idweek_abstracts")
    assert got and got == rows(tmp_path / "whole", catalogue, "idweek_abstracts")
    # A finished crawl forgets its units: the next one reads the publisher again.
    again = Dying(Apis(), -1, Killed())
    assert ingest.ingest(job(catalogue, tmp_path / "cut", "idweek", again)) == 0
    assert again.urls == whole.urls


def test_a_publisher_error_is_tried_again_in_the_same_run(catalogue: Registry, tmp_path: Path) -> None:
    get = Dying(Apis(), 1, FetchRefused("rate_limited", "Run it again later."))
    waited: list[float] = []
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", get), sleep=waited.append) == 0
    assert waited == [5.0] and len(get.urls) == len(set(get.urls))


def test_a_blocked_client_is_not_asked_again(
    catalogue: Registry, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    get = Dying(Apis(), 0, FetchRefused("blocked", "The publisher refused this client."))
    waited: list[float] = []
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", get), sleep=waited.append) == 1
    assert waited == [] and get.urls == []
    assert "0 responses saved; the next run goes on from there" in capsys.readouterr().err


def response(url: str) -> RawFetch:
    body = url.encode()
    return RawFetch(url, body, hashlib.sha256(body).hexdigest(), datetime(2026, 1, 1, tzinfo=UTC))


def crawl(tmp_path: Path, config: str = "a", **over: Any) -> checkpoint.Crawl:
    raw = tmp_path / "raw"
    raw.mkdir(exist_ok=True)

    def keep(fetched: RawFetch) -> None:
        (raw / fetched.sha256).write_bytes(fetched.content)

    return checkpoint.Crawl(tmp_path, "one", "latest", config, raw, keep, **over)


def test_the_time_limit_and_the_flushes_come_between_two_responses(tmp_path: Path) -> None:
    now = [0.0]
    sent: list[int] = []
    c = crawl(
        tmp_path, flush=lambda: sent.append(c.asked), every_units=2, time_limit_s=10, clock=lambda: now[0]
    )
    get = c.wrap(response)
    for url in ("u1", "u2", "u3"):
        get(url)
    assert sent == [2]
    now[0] = 11.0
    with pytest.raises(checkpoint.TimeUp):
        get("u4")
    assert get("u1").content == b"u1"  # a saved unit costs no time and no request
    resumed = crawl(tmp_path, config="changed")
    assert resumed.saved("u3") is not None and resumed.errors == {}
    (tmp_path / "raw" / hashlib.sha256(b"u3").hexdigest()).write_bytes(b"other")
    assert resumed.saved("u3") is None  # changed bytes are asked for again


def test_a_new_source_of_a_known_kind_is_listed_with_no_code(catalogue: Registry) -> None:
    ds = catalogue.get("idweek_abstracts")
    entry = ds.entry.model_copy(
        update={
            "id": "made_up_abstracts",
            "source": ds.entry.source.model_copy(update={"conference": "made_up"}),
        }
    )
    held = [*catalogue, dataclasses.replace(ds, entry=entry)]
    built: Any = _Listed(held)
    assert "made_up" in ingest.jobs(built, "harvest")
    assert ingest.dataset(built, "made_up").id == "made_up_abstracts"
    every = {name for kind in ingest.KINDS for name in ingest.jobs(catalogue, kind)}
    assert {ingest.dataset(catalogue, n).entry.hosting for n in every} == {"private"}
    with pytest.raises(ingest.IngestRefused, match="not a kind"):
        ingest.jobs(catalogue, "other")


class _Listed(list):
    def get(self, source_id: str) -> Any:
        return next(ds for ds in self if ds.id == source_id)


class FakeHub:
    """Private datasets as folders of one call log."""

    def __init__(self, private: bool = True) -> None:
        self.private, self.calls = private, []

    def repo_info(self, repo_id: str, repo_type: str) -> Any:
        return SimpleNamespace(private=self.private)

    def snapshot_download(self, repo_id: str, **kw: Any) -> None:
        self.calls.append(("get", repo_id, tuple(kw["allow_patterns"])))

    def upload_folder(self, **kw: Any) -> None:
        self.calls.append(("put", kw["repo_id"], tuple(kw["allow_patterns"])))


def test_a_run_restores_then_keeps_its_stores_and_its_checkpoint(catalogue: Registry, tmp_path: Path) -> None:
    hub = FakeHub()
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", Apis()), api=hub) == 0
    store = "jtouley/health-data-registry-private-idweek-abstracts"
    state = "jtouley/health-data-registry-ops-ingest-idweek-abstracts"
    assert [c[:2] for c in hub.calls] == [
        ("get", state),
        ("get", store),
        ("put", store),
        ("put", state),  # the saved bytes ...
        ("put", state),  # ... then the checkpoint that names them
    ]
    assert hub.calls[-2][2] == ("private/idweek_abstracts/raw/*",)
    assert "crawl_state/**" in hub.calls[-1][2]
    croi = ingest.storage(hub, tmp_path, catalogue.get("croi_abstracts_index"), [], cfg())
    assert croi.state == "jtouley/health-data-registry-ops-croi-crawl"  # the checkpoint it already has


def test_nothing_is_read_into_a_public_dataset(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hub = FakeHub(private=False)
    monkeypatch.setattr(ingest, "client", lambda: hub)
    monkeypatch.setattr(doi_harvest, "getter", lambda *_: Apis())  # were it to read on, no publisher is asked
    assert ingest.command(catalogue, tmp_path, "idweek", years=None, scheduled=False, store=True) == 1
    assert hub.calls == [] and "public on Hugging Face" in capsys.readouterr().err
