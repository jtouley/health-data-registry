"""The config-driven ingest job and the one checkpoint its crawls share (ADR 0029). Fakes only: no publisher, no
Hugging Face."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry import (
    adapters,
    checkpoint,
    derived_marts,
    doi_harvest,
    ingest,
    listing,
    private,
    private_fill,
    private_listing,
)
from health_data_registry import crawl as crawl_module
from health_data_registry import fetch as fetch_module
from health_data_registry.access import CrawlStopped
from health_data_registry.adapters import doi_abstracts as doi
from health_data_registry.fetch import FetchRefused, FetchResult
from health_data_registry.landing import ingestion
from health_data_registry.registry import Registry
from health_data_registry.source_config import PostRequest
from health_data_registry.store import RawFetch, read_fetch_log
from tests import croi_pages
from tests.declared_request_helpers import request as declared_request
from tests.doi_abstracts_helpers import FakeApis, two_pages
from tests.ingest_helpers import Recording, crawl, response

ROOT = Path(__file__).resolve().parents[1]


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


def rows(lake: Path, registry: Registry, source: str) -> list[dict[str, Any]]:
    ds = registry.get(source)
    partition = f"year={max(s.year for s in ds.entry.source.supplements)}"
    drop = ("retrieved_at", "openalex_retrieved_at", "europepmc_retrieved_at")
    stored = private.stored_rows(lake, ds, partition)
    return [{k: v for k, v in row.items() if k not in drop} for _, row in sorted(stored.items())]


def job(registry: Registry, lake: Path, name: str, get: Any, **over: Any) -> ingest.Job:
    return ingest.Job(registry, lake, ingest.dataset(registry, name), cfg(), get=get, **over)


def test_a_killed_crawl_resumes_and_asks_for_nothing_twice(catalogue: Registry, tmp_path: Path) -> None:
    whole = Recording(Apis())
    assert ingest.ingest(job(catalogue, tmp_path / "whole", "idweek", whole)) == 0
    first = Recording(Apis(), error=Killed(), after=2)
    with pytest.raises(Killed):
        ingest.ingest(job(catalogue, tmp_path / "cut", "idweek", first))
    second = Recording(Apis())
    assert ingest.ingest(job(catalogue, tmp_path / "cut", "idweek", second)) == 0
    assert first.urls + second.urls == whole.urls
    got = rows(tmp_path / "cut", catalogue, "idweek_abstracts")
    assert got and got == rows(tmp_path / "whole", catalogue, "idweek_abstracts")
    # A finished crawl forgets its units: the next one reads the publisher again.
    again = Recording(Apis())
    assert ingest.ingest(job(catalogue, tmp_path / "cut", "idweek", again)) == 0
    assert again.urls == whole.urls


def test_a_publisher_error_is_tried_again_in_the_same_run(catalogue: Registry, tmp_path: Path) -> None:
    get = Recording(Apis(), error=FetchRefused("rate_limited", "Run it again later."), after=1)
    waited: list[float] = []
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", get), sleep=waited.append) == 0
    assert waited == [5.0] and len(get.urls) == len(set(get.urls))


def test_a_blocked_client_is_not_asked_again(
    catalogue: Registry, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    get = Recording(Apis(), error=FetchRefused("blocked", "The publisher refused this client."))
    waited: list[float] = []
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", get), sleep=waited.append) == 1
    assert waited == [] and get.urls == []
    assert "0 responses saved; the next run goes on from there" in capsys.readouterr().err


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
    """Private datasets held in memory: what was uploaded is what a later download writes."""

    def __init__(self, private: bool = True) -> None:
        self.private, self.calls = private, []
        self.repos: dict[str, dict[str, bytes]] = {}

    def repo_info(self, repo_id: str, repo_type: str) -> Any:
        return SimpleNamespace(private=self.private)

    def snapshot_download(self, repo_id: str, **kw: Any) -> None:
        assert kw["repo_type"] == "dataset"
        self.calls.append(("get", repo_id, tuple(kw["allow_patterns"])))
        for name, content in self.repos.get(repo_id, {}).items():
            if any(fnmatch(name, p) for p in kw["allow_patterns"]):
                target = Path(kw["local_dir"]) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

    def upload_folder(self, **kw: Any) -> None:
        assert kw["repo_type"] == "dataset"  # HfApi's default is a model repo
        self.calls.append(("put", kw["repo_id"], tuple(kw["allow_patterns"])))
        folder = Path(kw["folder_path"])
        for path in folder.rglob("*"):
            name = path.relative_to(folder).as_posix()
            wanted = any(fnmatch(name, p) for p in kw["allow_patterns"])
            if path.is_file() and wanted and not any(fnmatch(name, p) for p in kw["ignore_patterns"]):
                self.repos.setdefault(kw["repo_id"], {})[name] = path.read_bytes()


def test_a_restart_on_a_new_machine_asks_for_nothing_twice(catalogue: Registry, tmp_path: Path) -> None:
    hub = FakeHub()
    whole = Recording(Apis())
    assert ingest.ingest(job(catalogue, tmp_path / "whole", "idweek", whole)) == 0
    every_one = cfg().model_copy(update={"flush_every_units": 1})
    first = Recording(Apis(), error=Killed(), after=2)
    with pytest.raises(Killed):
        ingest.ingest(
            ingest.Job(catalogue, tmp_path / "a", ingest.dataset(catalogue, "idweek"), every_one, get=first),
            api=hub,
        )
    second = Recording(Apis())  # an empty lake: only what the hub holds comes back
    assert ingest.ingest(job(catalogue, tmp_path / "b", "idweek", second), api=hub) == 0
    assert first.urls + second.urls == whole.urls


def test_an_api_that_could_not_be_read_leaves_the_crawl_to_go_on_from(
    catalogue: Registry, tmp_path: Path
) -> None:
    down = Apis()
    down.epmc_fails = True
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", down), sleep=lambda _: None) == 1
    back = Recording(Apis())
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", back)) == 0
    assert {urlsplit(u).hostname for u in back.urls} == {doi.EUROPEPMC_HOST}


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


def test_a_replayed_request_keeps_its_provenance(tmp_path: Path) -> None:
    def post(url: str) -> RawFetch:
        return dataclasses.replace(
            response(url), method="POST", request_sha256="f" * 64, request_index=1, capture_url="https://c"
        )

    first = crawl(tmp_path).wrap(post)("u1")
    replayed = crawl(tmp_path).wrap(response)("u1")
    for name in ("method", "request_sha256", "request_index", "capture_url"):
        assert getattr(replayed, name) == getattr(first, name)


class Declaring:
    """A polite getter's declared-request surface: one body per call."""

    def __init__(self) -> None:
        self.sent: list[int] = []

    def get(self, url: str, source: Any, i: int) -> RawFetch:
        self.sent.append(i)
        return response(f"{url}#{i}")

    def declared_for(self, source: Any) -> Any:
        return lambda url: (self.get(url, source, i) for i in range(2))


def test_a_declared_request_is_saved_replayed_and_timed_like_any_other(tmp_path: Path) -> None:
    request = PostRequest.model_validate(
        declared_request(params=[], bodies=[{"n": 1}, {"n": 2}])
    )  # the real shape
    source: Any = SimpleNamespace(config=lambda: SimpleNamespace(request=request))
    first, again = Declaring(), Declaring()
    got = list(crawl(tmp_path).wrap(first).declared_for(source)("u"))
    resumed = crawl(tmp_path)
    assert [f.sha256 for f in resumed.wrap(again).declared_for(source)("u")] == [f.sha256 for f in got]
    assert first.sent == [0, 1] and again.sent == []
    stopped = crawl(tmp_path, config="c", time_limit_s=0.0)
    stopped.units.clear()
    with pytest.raises(checkpoint.TimeUp):
        list(stopped.wrap(Declaring()).declared_for(source)("u"))


def test_has_answers_for_the_same_arguments_as_the_call(tmp_path: Path) -> None:
    get = crawl(tmp_path).wrap(lambda url, *_args: response(url))
    get("u1")
    assert get.has("u1") and not get.has("u1", 1)


def test_a_person_level_place_keeps_its_bytes_is_flagged_and_the_fill_goes_on(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real guard over a made-up page with a name field: the place's responses stay saved and are flagged, its
    rows are not stored, and the fill reads the next place."""
    ds = next(d for d in catalogue if ingest.kind_of(d) == "fill" and len(private_fill.parts(d)) > 1)
    first, second = private_fill.parts(ds)[:2]
    stored: list[str] = []

    def made_up(entry: Any, get: Any, *, scope: Any, **_kw: Any) -> Any:
        fetched = get(f"https://{entry.source.host}/{len(get_urls)}")
        get_urls.append(fetched.url)
        record = {"patient_name": "Made Up"} if len(get_urls) == 1 else {"cases": "1"}
        yield adapters.guard_page(entry.id, adapters.Page(fetch=fetched, records=[record]))

    get_urls: list[str] = []
    monkeypatch.setattr(adapters, "pages", made_up)
    monkeypatch.setattr(private_fill, "checked", lambda *_a: None)
    monkeypatch.setattr(private, "write_records", lambda _l, _d, name, *_a: stored.append(name) or 1)
    c = crawl(tmp_path)
    summary = private_fill.fill(
        tmp_path, ds, c.wrap(response), only=[first.name, second.name], hold_host=False, sleep=lambda _s: None
    )
    assert summary.failed is None and stored == [second.name]
    (said,) = summary.warnings
    assert first.name in said and "patient_name" in said and "Made Up" not in said
    sha = response(get_urls[0]).sha256
    assert (tmp_path / "raw" / sha).is_file() and any(u["sha256"] == sha for u in c.units.values())
    assert (private.area(tmp_path, ds.id) / private.RAW_DIR / sha).is_file()
    held = json.loads((tmp_path / "crawl_state" / "person_level" / f"{ds.id}.json").read_text())
    assert held == {first.name: {"reason": held[first.name]["reason"], "sha256": [sha]}}
    assert "patient_name" in held[first.name]["reason"]


@pytest.mark.parametrize("workflow", ["crawl-doi.yml", "fill-private.yml"])
def test_a_branch_run_holds_no_write_token(workflow: str) -> None:
    text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    (line,) = [x for x in text.splitlines() if "HF_TOKEN:" in x]
    assert "github.ref == 'refs/heads/main' &&" in line


STORE = "jtouley/health-data-registry-private-idweek-abstracts"
STATE = "jtouley/health-data-registry-ops-ingest-idweek-abstracts"


def made_files(root: Path, *names: str) -> None:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(name, encoding="utf-8")


def files_under(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def test_each_private_dataset_gets_only_its_own_files_and_gives_them_back_in_place(
    catalogue: Registry, tmp_path: Path
) -> None:
    ds = catalogue.get("idweek_abstracts")
    hub = FakeHub()
    area = private.area(tmp_path / "out", ds.id)
    made_files(area, "year=2025.jsonl", "year=2025.manifest.json", "part.tmp", "raw/answer.jsonl", "raw/abc")
    made_files(area, "raw/half.tmp")
    state = [
        "crawl_state/units/one.json",
        "fetch_log/idweek_abstracts.jsonl",
        "private/_crawl/checkpoint.json",
    ]
    made_files(tmp_path / "out", *state, "crawl_state/units/one.tmp", "datasets/elsewhere.parquet")
    ingest.storage(hub, tmp_path / "out", ds, [ds], cfg()).save()
    assert set(hub.repos[STORE]) == {"year=2025.jsonl", "year=2025.manifest.json"}
    raw = {"private/idweek_abstracts/raw/answer.jsonl", "private/idweek_abstracts/raw/abc"}
    assert set(hub.repos[STATE]) == {*state, *raw}

    ingest.storage(hub, tmp_path / "back", ds, [ds], cfg()).restore()
    stored = {f"private/{ds.id}/{name}" for name in hub.repos[STORE]}
    assert files_under(tmp_path / "back") == {*state, *raw, *stored}


DASHBOARD, FILLED = "detroit_dhd_epi_annual", "mdhhs_sti_county"


class FakeFill:
    """private_fill.fill: asks its getter for one page, and answers with the summary it is given."""

    def __init__(self, **summary: Any) -> None:
        self.summary, self.if_due = summary, []

    def __call__(self, _lake: Path, ds: Any, get: Any, *, if_due: bool) -> Any:
        self.if_due.append(if_due)
        get(f"https://{ds.entry.source.host}/page")
        return private_fill.FillSummary(ds.id, **self.summary)


def filled(monkeypatch: pytest.MonkeyPatch, **summary: Any) -> tuple[FakeFill, list[str]]:
    fake, marts = FakeFill(**summary), []
    monkeypatch.setattr(private_fill, "fill", fake)
    monkeypatch.setattr(
        derived_marts, "materialize", lambda _l, _r, source: marts.append(source) or ["a_mart"]
    )
    return fake, marts


@pytest.mark.parametrize(("source", "asked"), [(DASHBOARD, 2), (FILLED, 1)])
def test_only_a_dashboard_is_read_again_after_a_stopped_fill(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, asked: int
) -> None:
    """A saved dashboard answer is one day's screen; a store's saved page is the page."""
    _, marts = filled(monkeypatch, failed="p2", reason="the layout changed")
    get = Recording()
    for _ in range(2):
        assert ingest.ingest(job(catalogue, tmp_path, source, get)) == 1
    assert len(get.urls) == asked and marts == []


def test_a_page_that_couldnt_be_read_is_asked_for_again_and_the_run_is_incomplete(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    filled(monkeypatch, written=["p1"], rows=7, unread={"p2": "the layout changed"})
    get = Recording()
    for _ in range(2):
        assert ingest.ingest(job(catalogue, tmp_path, FILLED, get)) == 1
    said = capsys.readouterr()
    assert len(get.urls) == 2  # never the saved page again, which would read the same way for good
    assert (
        "p2 couldn't be read: the layout changed" in said.out
        and "partitions couldn't be read (p2)" in said.err
    )


@pytest.mark.parametrize(
    ("source", "scheduled", "if_due"),
    [(DASHBOARD, True, True), (DASHBOARD, False, False), (FILLED, True, False)],
)
def test_only_a_scheduled_dashboard_read_waits_until_it_is_due(
    catalogue: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    scheduled: bool,
    if_due: bool,
) -> None:
    fake, _ = filled(monkeypatch)
    assert ingest.ingest(job(catalogue, tmp_path, source, response, scheduled=scheduled)) == 0
    assert fake.if_due == [if_due]


def test_a_fill_says_what_it_stored_warned_and_built(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    _, marts = filled(monkeypatch, written=["p1"], rows=7, warnings=["p1 looks short"])
    assert ingest.ingest(job(catalogue, tmp_path, DASHBOARD, response)) == 0
    out = capsys.readouterr().out
    for line in ("1 partitions stored, 7 records", f"::warning::{DASHBOARD}: p1 looks short", "a_mart"):
        assert line in out and line in (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert marts == [DASHBOARD]
    marts.clear()
    assert ingest.ingest(job(catalogue, tmp_path, FILLED, response)) == 0 and marts == []


def test_a_stopped_fill_and_a_read_not_due_say_so(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    filled(monkeypatch, failed="p2", reason="the layout changed")
    assert ingest.ingest(job(catalogue, tmp_path, FILLED, response)) == 1
    assert "stopped at partition p2: the layout changed" in capsys.readouterr().err
    _, marts = filled(monkeypatch, not_due="2026-12-20")
    assert ingest.ingest(job(catalogue, tmp_path, DASHBOARD, response, scheduled=True)) == 0
    assert "last read 2026-12-20, so no read is due yet" in capsys.readouterr().out and marts == []


def down(_url: str) -> RawFetch:
    raise FetchRefused("rate_limited", "Run it again later.")


class FakeListing:
    """private_listing.crawl_into_private: records what it is asked, and ends as told."""

    def __init__(self, ok: bool = True) -> None:
        self.ok, self.seen = ok, []

    def __call__(self, _r: Any, _lake: Path, source: str, years: Any, *, get: Any, max_requests: int) -> Any:
        self.seen.append((source, years, get, max_requests))
        return SimpleNamespace(ok=self.ok, lines=lambda: ["one year looked at"], requests=0, years=[])


def listed(monkeypatch: pytest.MonkeyPatch, *, ok: bool = True) -> FakeListing:
    fake = FakeListing(ok)
    monkeypatch.setattr(private_listing, "crawl_into_private", fake)
    return fake


@pytest.mark.parametrize(
    ("asked", "years"), [(None, None), ("2019-2021", range(2019, 2022)), ("2020", range(2020, 2021))]
)
def test_a_listing_run_reads_the_years_and_the_slice_asked_for(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asked: str | None, years: Any
) -> None:
    fake = listed(monkeypatch)
    get = Recording()
    for over in ({}, {"max_requests": 3}):
        assert ingest.ingest(job(catalogue, tmp_path, "croi_abstracts_index", get, years=asked, **over)) == 0
    assert [(s, y, m) for s, y, _, m in fake.seen] == [
        ("croi_abstracts_index", years, cfg().listing_max_requests),
        ("croi_abstracts_index", years, 3),
    ]
    saving = fake.seen[0][2]  # the listing walks its own pages: the checkpoint only times and flushes them
    saving("u")
    saving("u")
    assert get.urls == ["u", "u"]


def test_a_year_that_was_not_stored_fails_the_run_and_waits_for_nothing(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = listed(monkeypatch, ok=False)
    waited: list[float] = []
    run = job(catalogue, tmp_path, "croi_abstracts_index", response)
    assert ingest.ingest(run, sleep=waited.append) == 1
    assert waited == [] and len(fake.seen) == 1  # no publisher error, so nothing to try again for
    assert "a year was not stored" in capsys.readouterr().err


def test_a_publisher_that_keeps_failing_ends_the_run_after_the_configured_waits(
    catalogue: Registry, tmp_path: Path
) -> None:
    waited: list[float] = []
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", down), sleep=waited.append) == 1
    assert waited == [5.0]


@pytest.mark.parametrize(("per_try", "asked_for"), [(2, [5, 3]), (5, [5])])
def test_the_listing_request_limit_holds_across_every_try_of_one_job(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, per_try: int, asked_for: list[int]
) -> None:
    limits: list[int] = []

    def crawl(*_args: Any, get: Any, max_requests: int) -> Any:
        limits.append(max_requests)
        with pytest.raises(FetchRefused):
            get("u")
        return SimpleNamespace(ok=False, lines=lambda: [], requests=per_try, years=[])

    monkeypatch.setattr(private_listing, "crawl_into_private", crawl)
    run = job(catalogue, tmp_path, "croi_abstracts_index", down, max_requests=5)
    assert ingest.ingest(run, sleep=lambda _s: None) == 1
    assert limits == asked_for


@pytest.mark.parametrize(("retried", "code"), [(True, 0), (False, 1)])
def test_a_retry_that_runs_out_before_the_failed_year_is_not_a_finished_slice(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retried: bool, code: int
) -> None:
    """The first try fails on 2024; the second spends what is left. It succeeds only if 2024 was read whole."""

    def year(number: int, complete: bool, stop: str | None) -> Any:
        return SimpleNamespace(year=number, complete=complete, code=stop)

    tries = [
        SimpleNamespace(
            ok=False, lines=lambda: [], requests=7, years=[year(2024, False, "crawl_incomplete")]
        ),
        SimpleNamespace(
            ok=True,
            lines=lambda: [],
            requests=1,
            years=[year(2024, retried, None if retried else "slice_spent"), year(2025, False, "slice_spent")],
        ),
    ]

    def crawl(*_args: Any, get: Any, **_kw: Any) -> Any:
        with pytest.raises(FetchRefused):
            get("u")
        return tries.pop(0)

    monkeypatch.setattr(private_listing, "crawl_into_private", crawl)
    run = job(catalogue, tmp_path, "croi_abstracts_index", down, max_requests=8)
    assert ingest.ingest(run, sleep=lambda _s: None) == code and tries == []


@pytest.mark.parametrize("asked", [0, -1])
def test_a_request_limit_below_one_is_refused(
    catalogue: Registry, tmp_path: Path, capsys: pytest.CaptureFixture[str], asked: int
) -> None:
    assert (
        ingest.command(
            catalogue,
            tmp_path,
            "croi_abstracts_index",
            years=None,
            scheduled=False,
            store=False,
            max_requests=asked,
        )  # fmt: skip
        == 1
    )
    assert "--max-requests is 1 or more" in capsys.readouterr().err


@pytest.mark.parametrize(
    "stop", [CrawlStopped("held", "another crawler holds it"), checkpoint.TimeUp("time is spent")]
)
def test_a_run_that_was_stopped_is_not_a_success(
    catalogue: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stop: Exception,
) -> None:
    def stopped(*_args: Any, **_kw: Any) -> Any:
        raise stop

    monkeypatch.setattr(private_listing, "crawl_into_private", stopped)
    assert ingest.ingest(job(catalogue, tmp_path, "croi_abstracts_index", response)) == 1
    assert str(stop) in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flush_every_units", "flush_every_s", "sends"),
    [(1, 600.0, True), (1000, 1e-9, True), (1000, 600.0, False)],
)
def test_what_is_saved_is_sent_during_the_run_when_the_config_says(
    catalogue: Registry, tmp_path: Path, flush_every_units: int, flush_every_s: float, sends: bool
) -> None:
    hub = FakeHub()
    config = cfg().model_copy(update={"flush_every_units": flush_every_units, "flush_every_s": flush_every_s})
    puts: list[int] = []  # what private storage had been sent when each request went out
    apis = Apis()

    def watched(url: str) -> RawFetch:
        puts.append(sum(call[0] == "put" for call in hub.calls))
        return apis(url)

    ds = ingest.dataset(catalogue, "idweek")
    assert ingest.ingest(ingest.Job(catalogue, tmp_path, ds, config, get=watched), api=hub) == 0
    assert puts[0] == 0 and (puts[-1] > 0) is sends


def test_a_run_past_its_time_limit_asks_for_nothing(catalogue: Registry, tmp_path: Path) -> None:
    config = cfg().model_copy(update={"time_limit_s": 1e-9})
    get = Recording(Apis())
    ds = ingest.dataset(catalogue, "idweek")
    assert ingest.ingest(ingest.Job(catalogue, tmp_path, ds, config, get=get)) == 1
    assert get.urls == []


def test_a_crawl_is_one_scope_under_one_set_of_declarations(catalogue: Registry, tmp_path: Path) -> None:
    def of(ds: Any, **over: Any) -> checkpoint.Crawl:
        return ingest.crawl_of(ingest.Job(catalogue, tmp_path, ds, cfg(), **over), [ds], lambda: None)

    ds = ingest.dataset(catalogue, "idweek")
    edited = dataclasses.replace(ds, entry=ds.entry.model_copy(update={"title": "Another title"}))
    latest = of(ds)
    assert of(ds, years="2024").path != latest.path == of(edited).path
    assert of(edited).config != latest.config == of(ds, years="2024").config


def test_a_crawl_keeps_each_response_in_the_private_area_of_its_source(
    catalogue: Registry, tmp_path: Path
) -> None:
    ds = catalogue.get(FILLED)
    crawled = ingest.crawl_of(job(catalogue, tmp_path, FILLED, response), [ds], lambda: None)
    crawled.wrap(response)("u")
    assert (private.area(tmp_path, ds.id) / private.RAW_DIR / response("u").sha256).read_bytes() == b"u"
    assert crawled.saved("u") is not None


@pytest.mark.parametrize(
    ("years", "asked"), [(None, [None]), ("2024", [2024]), ("1999", []), ("all", "every verified one")]
)
def test_a_harvest_asks_for_the_years_the_run_names_through_its_checkpoint(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, years: str | None, asked: Any
) -> None:
    ds = ingest.dataset(catalogue, "idweek")
    listed = [s.model_copy(update={"year": y, "verified": v}) for y, v in [(2025, True), (2024, True), (2023, False)]
              for s in ds.entry.source.supplements[:1]]  # fmt: skip
    entry = ds.entry.model_copy(update={"source": ds.entry.source.model_copy(update={"supplements": listed})})
    seen: list[int | None] = []

    def harvest(_r: Any, _lake: Path, conference: str, *, year: int | None, get: Any, enrich: bool) -> Any:
        assert conference == "idweek" and enrich
        seen.append(year)
        get(f"u{year}")
        return SimpleNamespace(lines=list, retry=False)

    monkeypatch.setattr(doi_harvest, "harvest", harvest)
    get = Recording()
    made = dataclasses.replace(ds, entry=entry)
    assert ingest.ingest(ingest.Job(catalogue, tmp_path, made, cfg(), years=years, get=get)) == 0
    assert seen == ([2024, 2025] if asked == "every verified one" else asked)
    assert get.urls == [f"u{y}" for y in seen]


def test_a_year_that_is_no_year_is_refused(catalogue: Registry, tmp_path: Path) -> None:
    with pytest.raises(ingest.IngestRefused, match="is a year or `all`"):
        ingest.ingest(job(catalogue, tmp_path, "idweek", response, years="last"))


def test_the_catalogue_sorts_into_kinds_and_a_listing_is_filled_by_one_run(
    catalogue: Registry, tmp_path: Path
) -> None:
    kinds = {kind: ingest.jobs(catalogue, kind) for kind in ingest.KINDS}
    assert {"idweek", "shea"} <= set(kinds["harvest"])
    assert DASHBOARD in kinds["dashboard"] and FILLED in kinds["fill"]
    assert kinds["listing"] == ["croi_abstracts_index"]
    index, text = catalogue.get("croi_abstracts_index"), catalogue.get("croi_abstracts_text")
    assert ingest.members(catalogue, text) == [index, text]
    assert ingest.members(catalogue, catalogue.get(FILLED)) == [catalogue.get(FILLED)]
    with pytest.raises(ingest.IngestRefused, match="filled by the run of croi_abstracts_index"):
        ingest.ingest(job(catalogue, tmp_path, text.id, response))
    with pytest.raises(ingest.IngestRefused, match="loaded by refresh"):
        ingest.ingest(job(catalogue, tmp_path, "census_county_pop", response))


def test_a_run_reads_politely_with_its_own_log_and_the_shared_robots_policy(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[tuple[Any, Any, Any]] = []
    policy = object()
    monkeypatch.setattr(crawl_module, "shared_robots", lambda registry: policy)
    monkeypatch.setattr(
        crawl_module,
        "fetcher",
        lambda registry, log, *, robots: made.append((registry, log, robots)) or response,
    )
    fake = listed(monkeypatch)
    assert ingest.ingest(job(catalogue, tmp_path, "croi_abstracts_index", None)) == 0
    ((registry, log, robots),) = made
    assert registry is catalogue and robots is policy
    assert (log.lake, log.source) == (tmp_path, "croi_abstracts_index")
    assert fake.seen[0][2]("u").content == b"u"
    given = Recording()
    assert ingest.ingest(job(catalogue, tmp_path, "croi_abstracts_index", given)) == 0 and len(made) == 1


@pytest.mark.parametrize("token", [None, "   "])
def test_a_run_that_could_keep_nothing_reads_nothing(
    catalogue: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    token: str | None,
) -> None:
    monkeypatch.delenv("HF_TOKEN", raising=False)
    if token is not None:
        monkeypatch.setenv("HF_TOKEN", token)
    monkeypatch.setattr(doi_harvest, "getter", lambda *_: Recording(Apis(), error=Killed()))
    assert ingest.command(catalogue, tmp_path, "idweek", years=None, scheduled=False, store=True) == 1
    assert "HF_CRAWL_TOKEN" in capsys.readouterr().err


def test_the_hub_client_carries_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = "made-up-value"
    monkeypatch.setenv("HF_TOKEN", f" {sent}\n")
    assert ingest.client().token == sent


def test_a_harvest_given_no_getter_reads_with_its_own_sources_polite_one(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[tuple[Any, ...]] = []
    asked = Recording()
    monkeypatch.setattr(doi_harvest, "getter", lambda *args: made.append(args) or asked)

    def harvest(registry: Any, lake: Path, conference: str, *, year: Any, get: Any, enrich: bool) -> Any:
        assert (registry, lake) == (catalogue, tmp_path)
        get("u")
        return SimpleNamespace(lines=lambda: [f"{conference} looked at"], retry=False)

    monkeypatch.setattr(doi_harvest, "harvest", harvest)
    ds = ingest.dataset(catalogue, "idweek")
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", None)) == 0
    assert made == [(catalogue, tmp_path, ds)] and asked.urls == ["u"]


def test_the_polite_getter_of_a_harvest_is_held_to_its_sources_hosts_and_pace_and_logs_them(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = ingest.dataset(catalogue, "idweek")
    get = doi_harvest.getter(catalogue, tmp_path, ds)
    assert get.policy is not None
    budget = doi_harvest.CRAWL_DELAY_BUDGET_S * len(ds.entry.source.supplements)
    assert (get.policy.hosts, get.policy.budget) == (ds.entry.source.hosts, budget)
    assert {host: get.pace_for(host) for host in doi.MIN_INTERVAL_S} == dict(doi.MIN_INTERVAL_S)
    reach: list[Any] = []

    def answer(url: str, **kw: Any) -> FetchResult:
        reach.append(kw["allowed_hosts"])
        return FetchResult(url, url, 200, b"{}", None, "0" * 64, datetime(2026, 1, 1, tzinfo=UTC))

    monkeypatch.setattr(fetch_module, "fetch", answer)
    monkeypatch.setattr(get.policy, "sleep", lambda _s: None)
    get(f"https://{doi.OPENALEX_HOST}/works")  # no catalogued source's own address
    assert reach and set(reach) == {ds.entry.source.hosts}
    assert [row["status"] for row in read_fetch_log(tmp_path, ds.id)] == ["ok"]


def test_every_year_asked_for_is_reported_and_one_that_stops_fails_the_run(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def harvest(_r: Any, _lake: Path, _c: str, *, year: Any, get: Any, enrich: bool) -> Any:
        if year == 2025:
            raise doi_harvest.HarvestRefused("the last year is refused")
        return SimpleNamespace(lines=lambda: [f"year {year} stored"], retry=False)

    monkeypatch.setattr(doi_harvest, "harvest", harvest)
    ds = ingest.dataset(catalogue, "idweek")
    one = ds.entry.source.supplements[0]
    listed = [one.model_copy(update={"year": y, "verified": True}) for y in (2023, 2024, 2025)]
    entry = ds.entry.model_copy(update={"source": ds.entry.source.model_copy(update={"supplements": listed})})
    made = dataclasses.replace(ds, entry=entry)
    assert ingest.ingest(ingest.Job(catalogue, tmp_path, made, cfg(), years="all", get=response)) == 1
    said = capsys.readouterr()
    assert "the last year is refused" in said.err
    assert "year 2023 stored" in said.out and "year 2024 stored" in said.out


@pytest.mark.parametrize(
    ("asked", "given"),
    [
        ({"years": "2024", "scheduled": True, "max_requests": 3}, ("2024", True, 3)),
        ({"years": "", "scheduled": False}, (None, False, None)),
    ],
)
def test_the_command_runs_the_source_named_with_what_was_asked_and_gives_its_exit_code(
    catalogue: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asked: dict[str, Any],
    given: tuple[Any, ...],
) -> None:
    ran: list[tuple[ingest.Job, Any]] = []
    hub = object()
    monkeypatch.setattr(ingest, "client", lambda: hub)
    monkeypatch.setattr(ingest, "ingest", lambda job, *, api: ran.append((job, api)) or 3)
    for store, api in ((True, hub), (False, None)):
        assert ingest.command(catalogue, tmp_path, "idweek", store=store, **asked) == 3
        held, sent_to = ran[-1]
        assert sent_to is api
        assert (held.registry, held.lake, held.ds.id) == (catalogue, tmp_path, "idweek_abstracts")
        assert (held.years, held.scheduled, held.max_requests) == given
        config = ingestion(catalogue.root)
        assert config is not None and held.cfg == config.crawl


def test_a_failed_run_says_the_publishers_last_error_on_the_job_summary_too(
    catalogue: Registry, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    get = Recording(Apis(), error=FetchRefused("blocked", "Made-up refusal."))
    assert ingest.ingest(job(catalogue, tmp_path, "idweek", get)) == 1
    for said in (capsys.readouterr().err, summary.read_text(encoding="utf-8")):
        assert "Made-up refusal." in said


def test_a_stores_owner_is_the_one_configured(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    hub = FakeHub()
    ds = catalogue.get("idweek_abstracts")
    ingest.storage(hub, tmp_path, ds, [ds], cfg()).restore()
    assert [repo.split("/")[0] for _, repo, _ in hub.calls] == ["someone", "someone"]


def test_a_fill_of_a_store_that_keeps_no_raw_pages_reads_them_again(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    filled(monkeypatch, failed="p2", reason="the layout changed")
    monkeypatch.setattr(private, "keeps_raw", lambda _ds: False)
    get = Recording()
    for _ in range(2):
        assert ingest.ingest(job(catalogue, tmp_path, FILLED, get)) == 1
    assert len(get.urls) == 2


def test_a_fill_and_its_marts_read_the_runs_own_lake(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        private_fill,
        "fill",
        lambda lake, ds, _get, **_kw: seen.append((lake, ds.id)) or private_fill.FillSummary(ds.id),
    )
    monkeypatch.setattr(derived_marts, "materialize", lambda *args: seen.append(args) or [])
    assert ingest.ingest(job(catalogue, tmp_path, DASHBOARD, response)) == 0
    assert seen == [(tmp_path, DASHBOARD), (tmp_path, catalogue, DASHBOARD)]


@pytest.mark.parametrize("end", ["slice", "time"])
def test_the_year_so_far_reaches_the_private_datasets(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    monkeypatch.setenv("HDR_CRAWL_LOCKS", str(tmp_path / "locks"))
    now = [2_000_000.0]  # the 120 s pace passes on a clock of our own
    monkeypatch.setattr(
        listing, "time", SimpleNamespace(time=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    )
    site = croi_pages.Site(13)

    def get(url: str) -> RawFetch:
        if end == "time" and url == croi_pages.page_url(4):
            raise checkpoint.TimeUp("this run's time is spent")
        return site(url)

    hub = FakeHub()
    run = job(
        catalogue,
        tmp_path,
        "croi_abstracts_index",
        get,
        years="2025",
        max_requests=5 if end == "slice" else 50,
    )
    assert ingest.ingest(run, api=hub) == (
        0 if end == "slice" else 1
    )  # unfinished: the report and exit say so
    for sid in ("croi-abstracts-index", "croi-abstracts-text"):
        kept = hub.repos[f"jtouley/health-data-registry-private-{sid}"]
        held = json.loads(kept["year=2025.manifest.json"])
        assert (held["complete"], held["rows"], held["listing_total"]) == (False, 4, 13)
        assert len(kept["year=2025.jsonl"].splitlines()) == 4
