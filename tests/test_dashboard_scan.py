"""Dashboard scan: the health-page list from sitemap copies, then the browser scan of those pages.
Synthetic sitemaps, made-up hosts and fake pages only."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import dashboard_scan as ds
from health_data_registry.fetch import FetchRefused
from health_data_registry.sitemaps import Pace, Page
from tests.scan_settings_helpers import COMMIT, SETTINGS, write_settings

P1 = "https://www.example.gov/health/one"
P2 = "https://www.example.gov/health/two"
P3 = "https://www.example.gov/outbreaks/three"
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
        out=tmp_path / "run",
    )
    assert result.opened == [P1, P2, P3]
    assert {f.dashboard_url for f in result.found} == {TABLEAU, POWERBI}
    assert pages.calls == [P1, P2, P3]
    assert clock.slept == [10.0, 10.0]
    assert result.checkpoint.first_pass_complete
    saved = json.loads((tmp_path / "run" / "checkpoint.json").read_text(encoding="utf-8"))
    assert saved["scanned"][P1] == "1"
    assert ds.read_checkpoint(tmp_path / "run").scanned[P1] == "1"


def test_scan_stops_at_the_cap_and_the_next_run_resumes(tmp_path: Path) -> None:
    config = _write_config(tmp_path, dict(SETTINGS, max_pages_per_run=1))
    served = {P1: _page(), P2: _page(), P3: _page()}
    first = ds.scan(
        _listed(P1, P2, P3), config, fetch=FakePages(served), allowed_hosts=HOSTS, pace=_fast_pace()
    )
    assert first.opened == [P1] and not first.checkpoint.first_pass_complete
    second_fetch = FakePages(served)
    second = ds.scan(
        _listed(P1, P2, P3),
        config,
        fetch=second_fetch,
        allowed_hosts=HOSTS,
        previous=first.checkpoint,
        pace=_fast_pace(),
    )
    assert second.opened == [P2]
    assert second_fetch.calls == [P2]


def test_after_the_first_pass_only_new_or_changed_pages_open(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    done = ds.Checkpoint(first_pass_complete=True, scanned={P1: "1", P2: "1"})
    fetch = FakePages({P1: _page(), P2: _page(), P3: _page()})
    result = ds.scan(
        [
            ds.ListedPage(P1, "1", "health"),
            ds.ListedPage(P2, "2", "health"),
            ds.ListedPage(P3, "1", "health"),
        ],
        config,
        fetch=fetch,
        allowed_hosts=HOSTS,
        previous=done,
        pace=_fast_pace(),
    )
    assert fetch.calls == [P2, P3]
    assert result.opened == [P2, P3]


def test_a_failed_page_is_recorded_with_its_reason(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    fetch = FakePages(
        {
            P1: FetchRefused("timeout", "www.example.gov took too long to load the page."),
            P2: _page(f'<iframe src="{TABLEAU}"></iframe>'),
        }
    )
    result = ds.scan(_listed(P1, P2), config, fetch=fetch, allowed_hosts=HOSTS, pace=_fast_pace())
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
    result = ds.scan(_listed(P1, P2), config, fetch=fetch, allowed_hosts=HOSTS, pace=_fast_pace())
    assert fetch.calls == [P1]
    reasons = {f.page_url: f.reason for f in result.failures}
    assert "refused" in reasons[P1]
    assert "refused an earlier request" in reasons[P2]
    assert result.stopped_hosts == ("www.example.gov",)


def test_a_failed_page_is_opened_again_on_the_next_run(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    first_fetch = FakePages({P1: FetchRefused("timeout", "www.example.gov took too long to load the page.")})
    first = ds.scan(_listed(P1), config, fetch=first_fetch, allowed_hosts=HOSTS, pace=_fast_pace())
    assert first.opened == [] and P1 in first.checkpoint.failed
    second_fetch = FakePages({P1: _page(f'<iframe src="{TABLEAU}"></iframe>')})
    second = ds.scan(
        _listed(P1),
        config,
        fetch=second_fetch,
        allowed_hosts=HOSTS,
        previous=first.checkpoint,
        pace=_fast_pace(),
    )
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


def test_robots_for_reads_robots_txt_with_the_same_fetch() -> None:
    seen: list[str] = []

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        seen.append(url)
        assert hosts == HOSTS
        return b"User-agent: *\nAllow: /\n"

    clock = Clock()
    robots = ds.robots_for(HOSTS, fetch, Pace(10, sleep=clock.sleep, clock=clock.clock))
    robots.wait_turn(P1)
    assert seen == ["https://www.example.gov/robots.txt"]


def test_a_skipped_host_is_never_opened(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    fetch = FakePages({})
    blocked = ds.ListedPage("https://blocked.example.gov/health", "1", "health")
    result = ds.scan(
        [blocked], config, fetch=fetch, allowed_hosts=HOSTS | {"blocked.example.gov"}, pace=_fast_pace()
    )
    assert fetch.calls == []
    assert result.failures[0].page_url == blocked.loc
    assert "not a host this scan may open" in result.failures[0].reason


def _toy_copies(tmp_path: Path) -> Path:
    copies = tmp_path / "sitemaps-copy"
    _write_copy(copies, "health", [(P1, "1")])
    _write_copy(copies, "outbreaks", [])
    return copies


def _toy_pages(*, notes: bool) -> FakePages:
    tabs = f'<a href="{TAB_MAIN}">Main</a>'
    if notes:
        tabs += f'<a href="{TAB_NOTES}">Notes</a>'
    return FakePages(
        {
            P1: _page(f'<iframe src="{TABLEAU}"></iframe>', title="Immunizations"),
            TABLEAU: _page(tabs, title="Toy workbook"),
        }
    )


def _toy_run(
    tmp_path: Path, out: Path, pages: FakePages, day: date, previous: Path | None = None
) -> list[ds.IndexRecord]:
    settings = write_settings(tmp_path)
    return ds.weekly_run(
        root=tmp_path,
        settings=settings,
        settings_commit=COMMIT,
        sitemaps=_toy_copies(tmp_path),
        out=out,
        previous=previous,
        fetch=pages,
        today=day,
        registry=(),
        pace=_fast_pace(),
    )


def test_tableau_tabs_are_listed_and_the_publisher_is_written(tmp_path: Path) -> None:
    out = tmp_path / "run"
    records = _toy_run(tmp_path, out, _toy_pages(notes=True), date(2026, 12, 23))
    urls = {r.dashboard_url: r for r in records}
    assert TAB_MAIN in urls and TAB_NOTES in urls
    assert urls[TAB_MAIN].page_url == P1
    assert urls[TAB_MAIN].first_seen == "2026-12-23"
    assert urls[TAB_MAIN].held_by == ""
    assert urls[TAB_MAIN].publisher == "Example state health department"
    city = "https://dash.city.example.gov/views/Toy/Main"
    config = ds.load_config(write_settings(tmp_path))
    assert ds.publisher_for(config, city) == "Example city health department"
    assert ds.publisher_for(config, "https://example.invalid/city.example.gov/views/Toy/Main") == (
        "Example state health department"
    )
    saved = ds.read_index_csv(out / ds.INDEX_CSV)
    assert {r.dashboard_url for r in saved} == {TAB_MAIN, TAB_NOTES}
    used = json.loads((out / ds.SETTINGS_USED).read_text(encoding="utf-8"))
    assert used["dataset_commit"] == COMMIT
    assert used["sha256"] == ds.settings_digest(tmp_path / "dashboard_scan.yaml")


def test_a_catalogued_dashboard_is_marked_held(tmp_path: Path) -> None:
    held = "https://tableau.example.gov/views/Held/Main"
    source = SimpleNamespace(
        api_url=held, landing_url="https://www.example.gov/health/held", host="tableau.example.gov"
    )
    registry = (SimpleNamespace(id="held_dashboard", entry=SimpleNamespace(source=source)),)
    assert ds.catalog_holder(held, registry) == "held_dashboard"
    assert ds.catalog_holder(TAB_MAIN, registry) == ""


def test_first_seen_is_kept_on_the_next_run(tmp_path: Path) -> None:
    first = tmp_path / "run1"
    _toy_run(tmp_path, first, _toy_pages(notes=False), date(2026, 12, 16))
    second = _toy_run(
        tmp_path, tmp_path / "run2", _toy_pages(notes=False), date(2026, 12, 23), previous=first
    )
    assert second[0].first_seen == "2026-12-16"
