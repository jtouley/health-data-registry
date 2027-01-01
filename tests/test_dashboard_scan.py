"""Dashboard scan: the health-page list from sitemap copies, then the browser scan of those pages.
Synthetic sitemaps, made-up hosts and fake pages only."""

from __future__ import annotations

import hashlib
import json
import shlex
import time
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
import yaml

from health_data_registry import cli, private_settings
from health_data_registry import dashboard_scan as ds
from health_data_registry.fetch import FetchRefused
from health_data_registry.sitemaps import Pace, Page
from tests.conftest import write_registry
from tests.scan_settings_helpers import COMMIT, SETTINGS, write_settings

P1 = "https://www.example.gov/health/one"
P2 = "https://www.example.gov/health/two"
P3 = "https://www.example.gov/outbreaks/three"
ROOT = Path(__file__).resolve().parents[1]
HOSTS = frozenset({"www.example.gov"})
TABLEAU = "https://tableau.example.gov/views/ToyDashboard/Main"
POWERBI = "https://bi.example.gov/view?r=toy"
ARCGIS = "https://maps.example.gov/apps/dashboards/toy"
TAB_MAIN = "https://tableau.example.gov/views/ToyDashboard/Main"
TAB_NOTES = "https://tableau.example.gov/views/ToyDashboard/Notes"


def _write_config(root: Path, doc: dict[str, Any] | None = None) -> ds.Config:
    return ds.load_config(write_settings(root, doc))


def _write_copy(
    folder: Path, seed: str, pages: list[tuple[str, str | None]], *, host: str = "www.example.gov"
) -> None:
    path = ds.sitemap_copy_path(folder, host, seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"seed": seed, "pages": [{"loc": loc, "lastmod": mod} for loc, mod in pages]}),
        encoding="utf-8",
    )


def test_settings_load_from_the_given_file(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    assert [item.name for item in config.scan_sitemaps] == ["health", "outbreaks"]
    assert config.pace_s >= 10
    assert config.skip_hosts == frozenset({"blocked.example.gov"})


def test_missing_settings_stop_the_run(tmp_path: Path) -> None:
    with pytest.raises(ds.ScanError, match="can't be read"):
        ds.load_config(tmp_path / "missing.yaml")


def test_settings_refuse_a_host_that_is_not_government(tmp_path: Path) -> None:
    bad = dict(SETTINGS, page_hosts=["pages.example.org"])
    with pytest.raises(ds.ScanError, match="not a government host"):
        _write_config(tmp_path, bad)


def test_health_pages_keeps_only_the_listed_paths(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    copies = {
        "health": [
            Page("https://www.example.gov/health/adult-immunizations", "2026-12-01"),
            Page("https://www.example.gov/about", "2026-12-01"),
            Page("https://county.example.gov/health", "2026-12-01"),
            Page("https://blocked.example.gov/health", "2026-12-01"),
        ],
        "outbreaks": [
            Page("https://www.example.gov/outbreaks/home", "2026-12-02"),
            Page("https://www.example.gov/health/adult-immunizations", "2026-12-03"),
        ],
    }
    pages = ds.health_pages(copies, config)
    assert [p.loc for p in pages] == [
        "https://www.example.gov/health/adult-immunizations",
        "https://www.example.gov/outbreaks/home",
    ]


def test_page_list_reads_the_sitemap_copy_layout(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    folder = tmp_path / "sitemaps-copy"
    _write_copy(
        folder,
        "health",
        [
            ("https://www.example.gov/health/keep", "a"),
            ("https://www.example.gov/budget", "a"),
        ],
    )
    _write_copy(folder, "outbreaks", [("https://www.example.gov/outbreaks/keep", "b")])
    pages = ds.page_list(folder, config)
    assert [p.loc for p in pages] == [
        "https://www.example.gov/health/keep",
        "https://www.example.gov/outbreaks/keep",
    ]


def test_a_missing_sitemap_copy_stops_with_the_reason(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    with pytest.raises(ds.ScanError, match="missing"):
        ds.page_list(tmp_path / "empty", config)


def test_config_refuses_a_pace_below_the_government_host_floor(tmp_path: Path) -> None:
    bad = dict(SETTINGS, pace_s=9)
    with pytest.raises(ds.ScanError, match="pace_s"):
        _write_config(tmp_path, bad)


def _page(*bits: str, title: str = "Toy health page") -> bytes:
    return f"<html><head><title>{title}</title></head><body>{''.join(bits)}</body></html>".encode()


class FakePages:
    """Fake browser: answers by URL, or raises what the URL maps to. Records every open."""

    def __init__(self, served: Mapping[str, bytes | FetchRefused]) -> None:
        self.served = served
        self.calls: list[str] = []

    def __call__(self, url: str, hosts: frozenset[str]) -> bytes:
        self.calls.append(url)
        assert hosts == frozenset({url.split("/")[2]})
        answer = self.served[url]
        if isinstance(answer, FetchRefused):
            raise answer
        return answer


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def _listed(*urls: str, lastmod: str = "1") -> list[ds.ListedPage]:
    return [ds.ListedPage(u, lastmod, "health") for u in urls]


def _fast_pace() -> Pace:
    clock = Clock()
    return Pace(10, sleep=clock.sleep, clock=clock.clock)


def _scan(
    config: ds.Config,
    pages: list[ds.ListedPage],
    fetch: FakePages,
    *,
    previous: ds.Checkpoint | None = None,
    allowed: frozenset[str] = HOSTS,
) -> ds.ScanResult:
    return ds.scan(
        pages,
        config,
        fetch=fetch,
        allowed_hosts=allowed,
        previous=previous,
        pace=_fast_pace(),
        robots=None,
    )


def test_dashboards_are_read_from_links_iframes_and_tableau_viz(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    html = _page(
        f'<a href="{TABLEAU}">tab</a>',
        f'<iframe src="{POWERBI}"></iframe>',
        f'<tableau-viz src="{TABLEAU}"></tableau-viz>',
        f'<a href="{ARCGIS}">map</a>',
        '<a href="https://www.example.gov/health/other">not a dashboard</a>',
        title="Immunizations",
    )
    found = ds.dashboards_on(html, P1, config)
    by_url = {f.dashboard_url: f for f in found}
    assert set(by_url) == {TABLEAU, POWERBI, ARCGIS}
    assert by_url[TABLEAU].platform == "tableau" and by_url[TABLEAU].page_title == "Immunizations"
    assert by_url[POWERBI].platform == "powerbi"
    assert by_url[ARCGIS].platform == "arcgis"
    assert all(f.page_url == P1 for f in found)


def test_scan_paces_caps_and_records_findings(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    pages = FakePages(
        {
            P1: _page(f'<iframe src="{TABLEAU}"></iframe>'),
            P2: _page(f'<a href="{POWERBI}">bi</a>'),
            P3: _page(),
        }
    )
    clock = Clock()
    result = ds.scan(
        _listed(P1, P2, P3),
        config,
        fetch=pages,
        allowed_hosts=HOSTS,
        pace=Pace(config.pace_s, sleep=clock.sleep, clock=clock.clock),
        robots=None,
    )
    assert result.opened == [P1, P2, P3]
    assert {f.dashboard_url for f in result.found} == {TABLEAU, POWERBI}
    assert pages.calls == [P1, P2, P3]
    assert clock.slept == [10.0, 10.0]
    assert result.checkpoint.scanned[P1] == "1"


def test_scan_stops_at_the_cap_and_the_next_run_resumes(tmp_path: Path) -> None:
    config = _write_config(tmp_path, dict(SETTINGS, max_pages_per_run=1))
    served = {P1: _page(), P2: _page(), P3: _page()}
    first = _scan(config, _listed(P1, P2, P3), FakePages(served))
    assert first.opened == [P1]
    second_fetch = FakePages(served)
    second = _scan(config, _listed(P1, P2, P3), second_fetch, previous=first.checkpoint)
    assert second.opened == [P2]
    assert second_fetch.calls == [P2]


def test_only_new_or_changed_pages_open(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    done = ds.Checkpoint(scanned={P1: "1", P2: "1"})
    fetch = FakePages({P1: _page(), P2: _page(), P3: _page()})
    listed = [ds.ListedPage(P1, "1", "health"), ds.ListedPage(P2, "2", "health"), *_listed(P3)]
    result = _scan(config, listed, fetch, previous=done)
    assert fetch.calls == [P3, P2]  # never tried before changed
    assert result.opened == [P3, P2]


def test_a_failed_page_is_recorded_with_its_reason(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    fetch = FakePages(
        {
            P1: FetchRefused("timeout", "www.example.gov took too long to load the page."),
            P2: _page(f'<iframe src="{TABLEAU}"></iframe>'),
        }
    )
    result = _scan(config, _listed(P1, P2), fetch)
    assert [f.page_url for f in result.failures] == [P1]
    assert "too long" in result.failures[0].reason
    assert result.opened == [P2]
    assert P1 not in result.checkpoint.scanned
    assert P1 in result.checkpoint.failed


def test_a_refusal_is_recorded_and_stops_that_host(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    fetch = FakePages(
        {
            P1: FetchRefused(
                "blocked",
                "www.example.gov refused this program's request (its firewall or edge network blocked it)",
                status=403,
            ),
            P2: _page(),
        }
    )
    result = _scan(config, _listed(P1, P2), fetch)
    assert fetch.calls == [P1]
    reasons = {f.page_url: f.reason for f in result.failures}
    assert "refused" in reasons[P1]
    assert "refused an earlier request" in reasons[P2]
    assert result.stopped_hosts == ("www.example.gov",)


def test_a_failed_page_is_opened_again_on_the_next_run(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    first_fetch = FakePages({P1: FetchRefused("timeout", "www.example.gov took too long to load the page.")})
    first = _scan(config, _listed(P1), first_fetch)
    assert first.opened == [] and P1 in first.checkpoint.failed
    second_fetch = FakePages({P1: _page(f'<iframe src="{TABLEAU}"></iframe>')})
    second = _scan(config, _listed(P1), second_fetch, previous=first.checkpoint)
    assert second_fetch.calls == [P1]
    assert second.opened == [P1]
    assert P1 not in second.checkpoint.failed
    assert {f.dashboard_url for f in second.found} == {TABLEAU}


def test_allowed_scan_hosts_are_the_government_hosts_the_settings_name(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    hosts = ds.allowed_scan_hosts(config)
    assert hosts == {"www.example.gov", "tableau.example.gov"}
    assert hosts.isdisjoint({"blocked.example.gov"})
    assert callable(ds.browser_fetch_page(hosts))


def _robots_txt(url: str, hosts: frozenset[str]) -> bytes:
    assert url == "https://www.example.gov/robots.txt" and hosts == HOSTS
    return b"User-agent: *\nDisallow: /health/\nCrawl-delay: 30\n"


def test_a_disallow_is_not_followed_only_on_a_reviewed_government_host() -> None:
    clock = Clock()
    robots = ds.robots_for(HOSTS, HOSTS, _robots_txt, Pace(10, sleep=clock.sleep, clock=clock.clock))
    robots.wait_turn(P1)
    assert robots.overridden == [P1] and robots.allowed(P1)
    assert clock.slept == [30.0]  # the publisher's Crawl-delay is still kept


def test_a_disallow_is_obeyed_on_any_other_host() -> None:
    robots = ds.robots_for(HOSTS, frozenset(), _robots_txt, _fast_pace())
    with pytest.raises(FetchRefused) as e:
        robots.wait_turn(P1)
    assert e.value.code == "robots_disallowed" and not robots.allowed(P1) and robots.overridden == []


def test_only_catalog_reviewed_hosts_count_as_reviewed() -> None:
    def entry(host: str, reviewed: bool) -> SimpleNamespace:
        source = SimpleNamespace(host=host, government_host=reviewed)
        return SimpleNamespace(entry=SimpleNamespace(source=source))

    registry = [entry("www.example.gov", True), entry("data.example.gov", False)]
    assert ds.reviewed_government_hosts(registry) == HOSTS


def test_a_refused_robots_txt_is_final() -> None:
    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        raise FetchRefused("blocked", "refused", status=403)

    with pytest.raises(FetchRefused):
        ds.robots_for(HOSTS, HOSTS, fetch, _fast_pace()).wait_turn(P1)


def test_a_skipped_host_is_never_opened(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    fetch = FakePages({})
    blocked = ds.ListedPage("https://blocked.example.gov/health", "1", "health")
    result = _scan(config, [blocked], fetch, allowed=HOSTS | {"blocked.example.gov"})
    assert fetch.calls == []
    assert result.failures[0].page_url == blocked.loc
    assert "not a host this scan may open" in result.failures[0].reason


def _toy_copies(tmp_path: Path) -> Path:
    copies = tmp_path / "sitemaps-copy"
    _write_copy(copies, "health", [(P1, "1")])
    _write_copy(copies, "outbreaks", [])
    return copies


def _bootstrap(*sheets: str) -> bytes:
    """A made-up bootstrapSession answer naming these sheets."""
    info = {"applicationPresModel": {"workbookPresModel": {"sheetsInfo": [{"sheet": s} for s in sheets]}}}
    chunk = json.dumps({"worldUpdate": info})
    return f"{len(chunk)};{chunk}".encode()


class FakeViews:
    """Fake Tableau views: each open answers with the same page and data, and is recorded."""

    def __init__(self, *sheets: str, html: bytes = b"<html></html>") -> None:
        self.answer = ds.View(html, (_bootstrap(*sheets),) if sheets else ())
        self.calls: list[str] = []

    def __call__(self, url: str, hosts: frozenset[str]) -> ds.View:
        self.calls.append(url)
        return self.answer


def _health_pages() -> FakePages:
    return FakePages({P1: _page(f'<iframe src="{TABLEAU}"></iframe>', title="Immunizations")})


def _toy_run(
    tmp_path: Path,
    out: Path,
    day: date,
    previous: Path | None = None,
    *,
    pages: FakePages | None = None,
    views: FakeViews | None = None,
    doc: dict[str, Any] | None = None,
) -> ds.Report:
    return ds.weekly_run(
        root=tmp_path,
        settings=write_settings(tmp_path, doc).parent,
        sitemaps=_toy_copies(tmp_path),
        out=out,
        previous=previous,
        fetch=pages or _health_pages(),
        fetch_view=views or FakeViews("Main", "Notes"),
        today=day,
        registry=(),
        robots=None,
        pace=_fast_pace(),
    )


def test_tableau_tabs_are_listed_and_the_publisher_is_written(tmp_path: Path) -> None:
    out = tmp_path / "run"
    views = FakeViews("Main", "Notes", html=_page(f'<a href="{TAB_NOTES}">Notes</a>', title="Toy workbook"))
    records = _toy_run(tmp_path, out, date(2026, 12, 23), views=views).records
    assert views.calls == [f"{TAB_MAIN}?:embed=y&:showVizHome=no"]
    urls = {r.dashboard_url: r for r in records}
    assert set(urls) == {TAB_MAIN, TAB_NOTES}
    assert urls[TAB_MAIN].tabs == "Main; Notes"
    assert urls[TAB_MAIN].page_url == P1 and urls[TAB_MAIN].page_title == "Immunizations"
    assert urls[TAB_MAIN].first_seen == "2026-12-23"
    assert urls[TAB_MAIN].held_by == ""
    assert urls[TAB_MAIN].publisher == "Example state health department"
    assert ds.read_index_csv(out / ds.INDEX_CSV) == records
    used = json.loads((out / ds.SETTINGS_USED).read_text(encoding="utf-8"))
    digest = hashlib.sha256((tmp_path / "dashboard_scan.yaml").read_bytes()).hexdigest()
    assert used["sha256"] == digest and used["commit"] is None  # a hand-made folder claims no commit


def test_the_fetched_settings_commit_and_hash_are_recorded(tmp_path: Path) -> None:
    data = write_settings(tmp_path).read_bytes()
    fetched = private_settings.Settings(private_settings.DASHBOARD_SCAN, data, "owner/dataset", COMMIT)
    private_settings.write_folder([fetched], tmp_path / "settings")
    ds.weekly_run(
        root=tmp_path,
        settings=tmp_path / "settings",
        sitemaps=_toy_copies(tmp_path),
        out=tmp_path / "run",
        fetch=_health_pages(),
        fetch_view=FakeViews("Main"),
        registry=(),
        robots=None,
        pace=_fast_pace(),
    )
    used = json.loads((tmp_path / "run" / ds.SETTINGS_USED).read_text(encoding="utf-8"))
    assert used == fetched.record()


def test_a_publisher_is_named_only_where_the_settings_say(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    city = "https://dash.city.example.gov/views/Toy/Main"
    assert ds.publisher_for(config, city) == "Example city health department"
    assert ds.publisher_for(config, TABLEAU) == "Example state health department"
    assert ds.publisher_for(config, "https://example.invalid/city.example.gov/views/Toy/Main") == ""
    assert ds.publisher_for(config, POWERBI) == ""  # a shared service: not guessed


def test_a_catalogued_dashboard_is_marked_held(tmp_path: Path) -> None:
    held = "https://tableau.example.gov/views/Held/Main"
    source = SimpleNamespace(
        api_url=held, landing_url="https://www.example.gov/health/held", host="tableau.example.gov"
    )
    registry = (SimpleNamespace(id="held_dashboard", entry=SimpleNamespace(source=source)),)
    assert ds.catalog_holder(held, registry) == "held_dashboard"
    assert ds.catalog_holder(TAB_MAIN, registry) == ""


def test_first_seen_is_kept_and_a_tab_added_later_is_found(tmp_path: Path) -> None:
    first = tmp_path / "run1"
    _toy_run(tmp_path, first, date(2026, 12, 16), views=FakeViews("Main"))
    later = FakeViews("Main", "Measles")
    second = _toy_run(tmp_path, tmp_path / "run2", date(2026, 12, 23), previous=first, views=later)
    assert len(later.calls) == 1
    assert second.records[0].first_seen == "2026-12-16"
    assert second.records[0].tabs == "Main; Measles"
    assert second.problem() == ""


def test_a_view_without_its_data_is_not_counted_as_listed(tmp_path: Path) -> None:
    out = tmp_path / "run"
    report = _toy_run(tmp_path, out, date(2026, 12, 23), views=FakeViews())
    assert [r.dashboard_url for r in report.records] == [TAB_MAIN]
    assert ds.read_checkpoint(out / ds.INDEX_DIR).tabs_listed == {}
    failures = json.loads((out / ds.INDEX_FAILURES).read_text(encoding="utf-8"))
    assert "tabs" in failures[0]["reason"]


def test_a_page_that_keeps_failing_does_not_use_up_the_cap(tmp_path: Path) -> None:
    config = _write_config(tmp_path, dict(SETTINGS, max_pages_per_run=2))
    urls = [f"https://www.example.gov/health/{n}" for n in "abcd"]
    gone = FetchRefused("http_error", "gone", status=404)
    fetch = FakePages({urls[0]: gone, urls[1]: gone, urls[2]: _page(), urls[3]: _page()})
    first = _scan(config, _listed(*urls), fetch)
    second = _scan(config, _listed(*urls), fetch, previous=first.checkpoint)
    assert second.opened == urls[2:]
    changed = _scan(config, _listed(*urls, lastmod="2"), fetch, previous=second.checkpoint)
    assert changed.opened == urls[2:]  # a changed page still opens while others fail


def test_the_failed_pages_take_turns() -> None:
    done = ds.Checkpoint(failed={P2: "x", P1: "x"})
    assert [p.loc for p in ds.pages_to_open(_listed(P1, P2), done)] == [P2, P1]


def _two_page_run(
    tmp_path: Path, fetch: FakePages, *, clock: Callable[[], float] = time.monotonic
) -> ds.Report:
    """A weekly run over two listed health pages."""
    copies = tmp_path / "sitemaps-copy"
    _write_copy(copies, "outbreaks", [])
    _write_copy(copies, "health", [(P1, "1"), (P2, "1")])
    return ds.weekly_run(
        root=tmp_path,
        settings=write_settings(tmp_path).parent,
        sitemaps=copies,
        out=tmp_path / "run",
        fetch=fetch,
        registry=(),
        robots=None,
        pace=_fast_pace(),
        clock=clock,
    )


def test_a_run_that_is_cut_off_keeps_what_it_found(tmp_path: Path) -> None:
    class Cut(FakePages):
        def __call__(self, url: str, hosts: frozenset[str]) -> bytes:
            if url == P2:
                raise KeyboardInterrupt
            return super().__call__(url, hosts)

    with pytest.raises(KeyboardInterrupt):
        _two_page_run(tmp_path, Cut({P1: _page(f'<iframe src="{TABLEAU}"></iframe>')}))
    out = tmp_path / "run"
    assert [r.dashboard_url for r in ds.read_index_csv(out / ds.INDEX_CSV)] == [TABLEAU]
    assert ds.read_checkpoint(out / ds.INDEX_DIR).scanned == {P1: "1"}


def test_a_run_stops_itself_before_the_job_would(tmp_path: Path) -> None:
    clock = Clock()

    class Slow(FakePages):
        def __call__(self, url: str, hosts: frozenset[str]) -> bytes:
            clock.t += ds.MAX_RUN_S
            return super().__call__(url, hosts)

    pages = Slow({P1: _page()})
    report = _two_page_run(tmp_path, pages, clock=clock.clock)
    assert pages.calls == [P1] and report.problem() == ""


@pytest.mark.parametrize(
    "bad",
    [
        {"pace_s": float("nan")},
        {"pace_s": float("inf")},
        {"pace_s": 10_000},
        {"max_pages_per_run": ds.MAX_PAGES + 1},
    ],
)
def test_settings_cannot_pass_the_fixed_bounds(tmp_path: Path, bad: dict[str, Any]) -> None:
    with pytest.raises(ds.ScanError, match="from"):
        _write_config(tmp_path, dict(SETTINGS, **bad))


def test_every_element_meets_the_host_rules_and_identity_keeps_what_names_it(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    routed = "https://maps.example.gov/apps/toy/index.html"
    html = _page(
        '<tableau-viz src="https://blocked.example.gov/views/A/B"></tableau-viz>',
        '<a href="https://bi.example.gov/view?r=one">a</a><a href="https://bi.example.gov/view?r=two">b</a>',
        f'<a href="{routed}#/aaa">c</a><a href="{routed}#/bbb?token=x">d</a>',
    )
    found = {f.dashboard_url for f in ds.dashboards_on(html, P1, config)}
    assert found == {
        "https://bi.example.gov/view?r=one",
        "https://bi.example.gov/view?r=two",
        f"{routed}#/aaa",
        f"{routed}#/bbb",
    }
    held = "https://bi.example.gov/view?r=one"
    source = SimpleNamespace(api_url=held, landing_url=P1)
    registry = (SimpleNamespace(id="held", entry=SimpleNamespace(source=source)),)
    assert ds.catalog_holder(held, registry, "powerbi") == "held"
    assert ds.catalog_holder("https://bi.example.gov/view?r=two", registry, "powerbi") == ""


def _command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fetch: FakePages,
    *,
    doc: dict[str, Any] | None = None,
    copies: Path | None = None,
    root: Path | None = None,
) -> int:
    """The CLI's command with fake browser and clock; the real one reads robots.txt with the same fetcher."""
    made: list[str] = []

    class Robots:
        overridden: ClassVar[list[str]] = []

        def wait_turn(self, url: str) -> None:
            pass

        def allowed(self, url: str) -> bool:
            return True

    def robots_for(*_: object) -> Robots:
        made.append("robots")
        return Robots()

    monkeypatch.setattr(ds, "browser_fetch_page", lambda hosts, **_: fetch)
    monkeypatch.setattr(ds, "browser_fetch_view", lambda hosts, **_: FakeViews("Main"))
    monkeypatch.setattr(ds, "robots_for", robots_for)
    monkeypatch.setattr(ds, "Pace", lambda seconds: _fast_pace())
    # Failures exercise fake pages and settings. Keep the successful command on the full checkout.
    code = ds.command(
        root or write_registry(tmp_path / "registry"),
        write_settings(tmp_path, doc).parent,
        copies or _toy_copies(tmp_path),
        tmp_path / "run",
        None,
    )
    assert made in ([], ["robots"])  # a run that opens pages reads robots.txt
    assert made or code == 1
    return code


def _no_values_in(text: str) -> None:
    for value in ("example", "health/", "outbreaks"):
        assert value not in text


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (FetchRefused("blocked", "www.example.gov refused", status=403), "refused"),
        (FetchRefused("timeout", "www.example.gov was slow"), "no page the scan tried"),
    ],
)
def test_a_run_that_loads_nothing_fails_without_quoting_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: FetchRefused,
    why: str,
) -> None:
    assert _command(monkeypatch, tmp_path, FakePages({P1: answer})) == 1
    said = capsys.readouterr()
    assert why in said.err
    _no_values_in(said.out + said.err)
    assert (tmp_path / "run" / ds.INDEX_FAILURES).is_file()


def test_a_run_that_matches_no_page_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = dict(SETTINGS, path_prefixes=["/nowhere/"])
    assert _command(monkeypatch, tmp_path, FakePages({}), doc=doc) == 1
    assert "no page in the sitemap copies matched" in capsys.readouterr().err


def test_a_run_that_works_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _command(monkeypatch, tmp_path, _health_pages(), root=ROOT) == 0


@pytest.mark.parametrize(
    ("doc", "copies"),
    [
        (dict(SETTINGS, page_hosts=["pages.example.org"]), None),
        (SETTINGS, Path("nowhere-at-all")),
    ],
)
def test_a_stopped_run_never_quotes_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    doc: dict[str, Any],
    copies: Path | None,
) -> None:
    assert _command(monkeypatch, tmp_path, FakePages({}), doc=doc, copies=copies) == 1
    said = capsys.readouterr()
    for value in ("pages.example.org", "www.example.gov", "health/sitemap"):
        assert value not in said.out + said.err


def test_an_unexpected_error_prints_only_its_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise RuntimeError("www.example.gov")

    monkeypatch.setattr(ds, "weekly_run", boom)
    assert _command(monkeypatch, tmp_path, FakePages({})) == 1
    err = capsys.readouterr().err
    assert "RuntimeError" in err and "example" not in err


def _scan_workflow() -> dict[str, Any]:
    text = (ROOT / ".github" / "workflows" / "dashboard-scan.yml").read_text(encoding="utf-8")
    doc: dict[str, Any] = yaml.safe_load(text)
    return doc


def test_the_workflows_command_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = {s.get("name"): s for s in _scan_workflow()["jobs"]["scan"]["steps"]}
    line = next(x for x in steps["Scan"]["run"].splitlines() if "health-data-registry dashboard-scan" in x)
    # The expression at the end is the backlog flag on a day between weekly scans.
    argv = shlex.split(line.split("health-data-registry ", 1)[1].split(" ${{")[0])
    seen: list[tuple[object, ...]] = []
    monkeypatch.setattr(ds, "command", lambda *a: seen.append(a) or 0)
    assert cli.main(argv) == 0 and len(seen) == 1


def test_the_workflow_keeps_a_failed_runs_progress_and_ends_in_time() -> None:
    doc = _scan_workflow()
    job = doc["jobs"]["scan"]
    steps = {s.get("name"): s for s in job["steps"]}
    assert ds.MAX_RUN_S / 60 < steps["Scan"]["timeout-minutes"] < job["timeout-minutes"]
    assert steps["Upload to the source index"]["if"] == "always()"
    # Scheduled, with the settings fetched before the scan and outside the folder that is uploaded.
    assert doc[True]["schedule"]
    names = list(steps)
    assert names.index("Read the scan settings") < names.index("Scan")
    assert "private_settings fetch" in steps["Read the scan settings"]["run"]
