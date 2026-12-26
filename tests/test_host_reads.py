"""One reader per host, list first, small batches and a stop for everyone (ingest.py): an in-process fake publisher
and made-up files. Nothing is fetched and no store is real."""

from __future__ import annotations

import functools
import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import access, adapters, browser_fetch, cli, crawl, ingest, private, private_fill
from health_data_registry import fetch as fetch_module
from health_data_registry.adapters import Page
from health_data_registry.fetch import FetchRefused, FetchResult
from health_data_registry.landing import ingestion
from health_data_registry.registry import Registry, load_registry
from tests.ingest_helpers import FakeHub
from tests.workflows_helpers import workflow_jobs

ROOT = Path(__file__).resolve().parents[1]
FIRST, SECOND = "mdhhs_sti_trends", "mdhhs_hiv_trends"  # two sources of one host that share a listing page
HOST = "www.michigan.gov"
MEDIA = f"https://{HOST}/mdhhs/-/media/made-up"


class Publisher:
    """A made-up site: a listing page linking made-up files. It records every request and can refuse one."""

    def __init__(self, listing: str, names: list[str]) -> None:
        links = "".join(f'<a href="{MEDIA}/{n}">File {n}</a>' for n in names)
        self.pages = {listing: f"<html><body>{links}</body></html>".encode()}
        self.pages |= {f"{MEDIA}/{n}": f"made-up {n}".encode() for n in names}
        self.asked: list[str] = []
        self.conditions: list[dict[str, str]] = []
        self.refuse: dict[str, int] = {}

    def answer(self, url: str) -> FetchResult:
        self.asked.append(url)
        now = datetime.now(UTC)
        if url.endswith("/robots.txt"):
            raise FetchRefused("http_error", "no such file", status=404)
        if (status := self.refuse.get(url)) is not None:
            raise FetchRefused("http_error", f"status {status}", status=status)
        validators = access.CONDITIONAL.get()
        body = self.pages[url]
        etag = f'"{hashlib.sha256(body).hexdigest()[:8]}"'
        if validators:
            self.conditions.append(validators)
            if validators.get("If-None-Match") == etag:
                raise access.NotModified
        return FetchResult(url, url, 200, body, None, hashlib.sha256(body).hexdigest(), now, etag=etag)

    def fetch(self, url: str, **kwargs: Any) -> FetchResult:
        return self.answer(url)

    def browser(self, url: str, **kwargs: Any) -> browser_fetch.BrowserResult:
        return browser_fetch.BrowserResult(page=self.answer(url), captured=())

    @property
    def files(self) -> list[str]:
        return [u.rsplit("/", 1)[1] for u in self.asked if u.startswith(MEDIA)]


def _pages(entry: Any, get: Any, **kwargs: Any) -> Iterator[Page]:
    """What the source's adapter does with a listing: read it, then each file it links, a page each."""
    bound = get.for_source(entry.source)
    listing = bound(entry.source.api_url)
    yield Page(fetch=listing, records=[])
    for url, _ in ingest._file_links(listing.content, entry.source.api_url):
        yield Page(fetch=bound(url), records=[])


@pytest.fixture
def sources() -> Registry:
    return load_registry(ROOT)


@pytest.fixture
def site(sources: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Publisher:
    monkeypatch.setenv(access.LOCKS_ENV, str(tmp_path / "locks"))  # as one runner's own lock folder
    for name in ("HDR_PRIVATE_HF_OWNER", "GITHUB_STEP_SUMMARY", access.STOPS_ENV):
        monkeypatch.delenv(name, raising=False)
    listing = sources.get(FIRST).entry.source.api_url
    assert listing == sources.get(SECOND).entry.source.api_url
    made = Publisher(listing, [f"{n}.pdf?rev={n}" for n in "abcde"])
    now = [1_000_000.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(fetch_module, "fetch", made.fetch)
    monkeypatch.setattr(browser_fetch, "browser_fetch", made.browser)
    monkeypatch.setattr(crawl, "shared_robots", lambda reg: crawl.policy_for(reg, sleep=sleep))
    monkeypatch.setattr(
        private_fill, "fill", functools.partial(private_fill.fill, clock=lambda: now[0], sleep=sleep)
    )
    monkeypatch.setattr(private_fill, "checked", lambda *args: None)
    monkeypatch.setattr(adapters, "pages", _pages)
    return made


class Jobs:
    """This test's jobs: each is one job of a workflow run, on a runner of its own (its lake), and they share the
    private datasets."""

    def __init__(self, sources: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources, self.tmp_path, self.monkeypatch = sources, tmp_path, monkeypatch
        self.hub = FakeHub()

    def lake(self, number: int) -> Path:
        return self.tmp_path / str(number)

    def run(
        self, number: int, source: str = FIRST, *, lake: Path | None = None, scheduled: bool = False
    ) -> int:
        self.monkeypatch.setenv("GITHUB_RUN_ID", str(number))
        found = ingestion(ROOT)
        assert found is not None
        config = found.crawl.model_copy(update={"retry_waits_s": []})
        ds = self.sources.get(source)
        job = ingest.Job(self.sources, lake or self.lake(number), ds, config, scheduled=scheduled)
        return ingest.ingest(job, api=self.hub)


@pytest.fixture
def crawl_jobs(sources: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Jobs:
    return Jobs(sources, tmp_path, monkeypatch)


def declare(sources: Registry, source: str, field: str, value: Any) -> None:
    """Change one of a source's declarations, on this test's own registry."""
    object.__setattr__(sources.get(source).entry.source.fetching, field, value)


def test_the_listing_is_saved_and_an_unchanged_one_is_one_request(crawl_jobs: Jobs, site: Publisher) -> None:
    sources = crawl_jobs.sources
    assert crawl_jobs.run(1) == 0
    assert len(site.files) == 5
    (links,) = json.loads(
        (crawl_jobs.lake(1) / "crawl_state" / "links" / f"{FIRST}.json").read_text()
    ).values()
    assert links[0]["url"] == f"{MEDIA}/a.pdf?rev=a" and links[0]["text"] == "File a.pdf?rev=a"
    assert links[0]["listed_at"] and len(links) == 5
    site.asked.clear()
    assert crawl_jobs.run(2) == 0
    assert [u for u in site.asked if not u.endswith("/robots.txt")] == [
        sources.get(FIRST).entry.source.api_url
    ]


def test_a_new_edition_is_the_only_file_asked_for(crawl_jobs: Jobs, site: Publisher) -> None:
    sources = crawl_jobs.sources
    assert crawl_jobs.run(1) == 0
    listing = sources.get(FIRST).entry.source.api_url
    site.pages[listing] = site.pages[listing].replace(b"?rev=c", b"?rev=c2")
    site.pages[f"{MEDIA}/c.pdf?rev=c2"] = b"made-up c, again"
    site.asked.clear()
    assert crawl_jobs.run(2) == 0
    assert site.files == ["c.pdf?rev=c2"]


def test_a_run_takes_its_batch_in_order_and_the_next_carries_on(crawl_jobs: Jobs, site: Publisher) -> None:
    sources = crawl_jobs.sources
    declare(sources, FIRST, "files_per_run", 2)
    taken = []
    for number in (1, 2, 3):
        site.asked.clear()
        assert crawl_jobs.run(number) == 0
        taken.append([name[0] for name in site.files])
    assert taken == [["a", "b"], ["c", "d"], ["e"]]
    assert private.partitions(crawl_jobs.lake(3), sources.get(FIRST)) == ["all"]
    assert not private.partitions(crawl_jobs.lake(2), sources.get(FIRST))  # nothing half read is stored


def test_one_runs_jobs_on_a_host_share_the_listing_and_the_batch(crawl_jobs: Jobs, site: Publisher) -> None:
    sources = crawl_jobs.sources
    for source in (FIRST, SECOND):
        declare(sources, source, "files_per_run", 3)
    assert crawl_jobs.run(1, FIRST, lake=crawl_jobs.tmp_path / "a") == 0
    assert crawl_jobs.run(1, SECOND, lake=crawl_jobs.tmp_path / "b") == 0
    assert site.asked.count(sources.get(FIRST).entry.source.api_url) == 1
    assert len(site.files) == 3


@pytest.mark.parametrize("status", [401, 403, 429])
def test_the_first_refusal_stops_every_source_on_the_host_and_keeps_the_copy(
    crawl_jobs: Jobs, site: Publisher, status: int
) -> None:
    sources = crawl_jobs.sources
    assert crawl_jobs.run(1) == 0
    stored = dict(crawl_jobs.hub.repos)
    listing = sources.get(FIRST).entry.source.api_url
    site.pages[listing] = site.pages[listing].replace(b"?rev=b", b"?rev=b2").replace(b"?rev=c", b"?rev=c2")
    site.refuse[f"{MEDIA}/b.pdf?rev=b2"] = status
    site.asked.clear()
    assert crawl_jobs.run(2) == 1
    assert site.files == ["b.pdf?rev=b2"]  # asked once: no retry, and nothing after it
    for name, files in stored.items():  # nothing saved before is removed
        assert set(files) <= set(crawl_jobs.hub.repos[name])
    assert private.partitions(crawl_jobs.lake(2), sources.get(FIRST)) == ["all"]
    site.asked.clear()
    assert crawl_jobs.run(3, SECOND) == 1
    assert site.asked == []  # not even robots.txt
    stop = json.loads((crawl_jobs.lake(3) / "hosts" / HOST / "stop.json").read_text())
    wait = datetime.fromisoformat(stop["until"]) - datetime.fromisoformat(stop["refused_at"])
    assert wait == timedelta(hours=168) and stop["status"] == status


def test_a_stopped_host_is_refused_by_the_fetcher_until_its_wait_is_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    access.record_stop(tmp_path, HOST, hours=24, status=403)
    monkeypatch.setenv(access.STOPS_ENV, str(tmp_path))
    with pytest.raises(FetchRefused, match="nothing is asked of it until") as refused:
        fetch_module.fetch(f"https://{HOST}/x", allowed_hosts=frozenset({HOST}))
    assert refused.value.code == "host_stopped"
    assert access.stopped_until(HOST, root=tmp_path, now=datetime.now(UTC) + timedelta(hours=25)) is None
    access.record_stop(tmp_path, HOST, hours=1, status=429, now=an_hour_ago)
    assert access.stopped_until(HOST, root=tmp_path) is not None  # a shorter stop never cuts a longer one
    access.stop_path(tmp_path, HOST).write_text("damaged", encoding="utf-8")
    assert access.stopped_until(HOST, root=tmp_path) is not None


def test_a_file_with_no_edition_marker_is_asked_for_only_if_it_changed(
    crawl_jobs: Jobs, site: Publisher
) -> None:
    sources = crawl_jobs.sources
    declare(sources, FIRST, "version_params", [])
    assert crawl_jobs.run(1) == 0
    site.asked.clear()
    assert crawl_jobs.run(2) == 0
    assert site.files == []  # asked about within recheck_days
    declare(sources, FIRST, "recheck_days", 0)
    state = next(
        files for files in crawl_jobs.hub.repos.values() if f"crawl_state/files/{FIRST}.json" in files
    )
    index = json.loads(state[f"crawl_state/files/{FIRST}.json"])
    for entry in index["files"].values():
        entry["checked_at"] = "2020-01-01T00:00:00+00:00"
    state[f"crawl_state/files/{FIRST}.json"] = json.dumps(index).encode()
    assert crawl_jobs.run(3) == 0
    assert len(site.files) == 5 and len(site.conditions) == 5  # each asked conditionally, and answered 304
    assert private.partitions(crawl_jobs.lake(3), sources.get(FIRST)) == ["all"]


def test_a_scheduled_run_after_a_whole_pass_asks_nothing(crawl_jobs: Jobs, site: Publisher) -> None:
    assert crawl_jobs.run(1, scheduled=True) == 0
    site.asked.clear()
    assert crawl_jobs.run(2, scheduled=True) == 0
    assert site.asked == []


def test_a_new_release_looks_again_without_asking_for_the_files_it_holds(
    crawl_jobs: Jobs, site: Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert crawl_jobs.run(1, scheduled=True) == 0
    site.asked.clear()
    monkeypatch.setattr(ingest, "__version__", "999.0.0")
    assert crawl_jobs.run(2, scheduled=True) == 0
    assert site.asked and site.files == []


def test_the_browser_asks_conditionally_and_reads_a_304(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chromium abandons a 304 with nothing cached, so the answer is heard from the DevTools session."""
    url = f"https://{HOST}/a.pdf"
    sent: list[dict[str, str]] = []

    class Fake:
        """Playwright's manager, browser, context, page and DevTools session, as far as one 304 goes."""

        def __init__(self) -> None:
            self.heard: dict[str, Any] = {}
            self.chromium = self

        def __enter__(self) -> Fake:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def launch(self, **kwargs: Any) -> Fake:
            return self

        new_context = new_page = new_cdp_session = lambda self, *args, **kwargs: self

        def route(self, pattern: str, handler: Any) -> None:
            self.handler = handler

        def route_web_socket(self, pattern: str, handler: Any) -> None:
            return None

        def on(self, event: str, handler: Any) -> None:
            self.heard[event] = handler

        def send(self, *args: Any) -> None:
            return None

        def close(self) -> None:
            return None

        def goto(self, target: str, **kwargs: Any) -> None:
            request = type("Request", (), {"url": target, "resource_type": "document",
                                           "headers": {"accept": "*/*"},
                                           "is_navigation_request": lambda self: True})()  # fmt: skip
            route = type("Route", (), {"request": request, "abort": lambda self: None,
                                       "continue_": lambda self, headers=None: sent.append(headers)})()  # fmt: skip
            self.handler(route)
            self.heard["Network.responseReceivedExtraInfo"]({"statusCode": 304})
            raise RuntimeError("net::ERR_ABORTED")

    with access.conditional('"v1"', None), pytest.raises(access.NotModified):
        browser_fetch.browser_fetch(
            url, allowed_hosts=frozenset({HOST}), playwright=Fake, resolve=lambda h: ["93.184.216.34"]
        )
    assert sent == [{"accept": "*/*", "If-None-Match": '"v1"'}]


def test_the_later_days_wait_for_a_release_that_reads_in_batches() -> None:
    plan = workflow_jobs("fill-private.yml")["plan"]
    (step,) = [s for s in plan["steps"] if s.get("id") == "carry"]
    first = [s["cron"] for s in yaml.safe_load((ROOT / ".github" / "workflows" / "fill-private.yml").read_text(
        encoding="utf-8"))[True]["schedule"]][0]  # fmt: skip
    assert first in step["env"]["LATER"] and "host-state --help" in step["run"]
    assert "steps.carry.outputs.skip != 'true'" in plan["outputs"]["sources"]


def test_the_jobs_that_read_government_sites_take_turns(sources: Registry) -> None:
    for name, job_id in (("fill-private.yml", "fill"), ("sitemaps.yml", "snapshot"),
                         ("dashboard-scan.yml", "scan"), ("document-watch.yml", "watch"),
                         ("live-checks.yml", "live")):  # fmt: skip
        assert workflow_jobs(name)[job_id]["concurrency"] == {
            "group": "publisher-reads",
            "cancel-in-progress": False,
        }
    assert workflow_jobs("fill-private.yml")["fill"]["strategy"]["max-parallel"] == 1
    # The weekly refresh is not in that group, so it must read no host a private fill reads; nor does the drift check.
    filled = {sources.get(s).entry.source.host for s in ingest.jobs(sources, "fill")}
    assert not filled & {d.entry.source.host for d in sources if d.entry.hosting == "public"}
    for source in ingest.jobs(sources, "fill"):
        assert cli._drift_skip(sources.get(source).entry)
