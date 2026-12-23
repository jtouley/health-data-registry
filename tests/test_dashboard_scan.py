"""Michigan dashboard scan: the health-page list from sitemap copies, then the browser scan of those pages.
Synthetic sitemaps and fake pages only."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import dashboard_scan as ds
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import load_registry
from health_data_registry.sitemaps import Pace, Page

ROOT = Path(__file__).resolve().parents[1]

# A synthetic config, so a later config-only pull request that changes a value in
# control_plane/dashboard_scan.yaml never has to change these tests. Only
# test_the_committed_config_loads reads the real file.
SYNTHETIC: dict[str, Any] = {
    "version": 1,
    "sitemap_seeds": ["mdhhs", "emergingdiseases"],
    "page_hosts": ["www.michigan.gov"],
    "path_prefixes": ["/mdhhs/", "/emergingdiseases/"],
    "skip_hosts": ["detroitmi.gov", "www.detroitmi.gov"],
    "pace_s": 10,
    "max_pages_per_run": 3,
    "tableau_hosts": ["mdhhstableau-public.michigan.gov"],
    "tableau_host_suffixes": [".tableau.com"],
    "powerbi_hosts": ["app.powerbigov.us"],
    "arcgis_hosts": ["www.arcgis.com"],
    "arcgis_host_suffixes": [".maps.arcgis.com"],
    "dashboard_publishers": [{"host": "example.invalid", "name": "Example health department"}],
    "default_dashboard_publisher": "Example state health department",
}


def _write_config(root: Path, doc: dict[str, Any] | None = None) -> ds.Config:
    path = root / ds.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc or SYNTHETIC), encoding="utf-8")
    return ds.load_config(root)


def _write_copy(
    folder: Path, seed: str, pages: list[tuple[str, str | None]], *, host: str = "www.michigan.gov"
) -> None:
    path = ds.sitemap_copy_path(folder, host, seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"seed": seed, "pages": [{"loc": loc, "lastmod": mod} for loc, mod in pages]}),
        encoding="utf-8",
    )


def test_the_committed_config_loads() -> None:
    config = ds.load_config(ROOT)
    assert "/mdhhs/" in config.path_prefixes and "/emergingdiseases/" in config.path_prefixes
    assert any(host == "detroitmi.gov" for host in config.skip_hosts)
    assert any(host == "codtableau.detroitmi.gov" for host in config.tableau_hosts)
    assert any(host == "app.powerbigov.us" for host in config.powerbi_hosts)
    assert config.pace_s >= 10
    assert config.max_pages_per_run >= 1


def test_health_pages_keeps_only_the_listed_paths(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    copies = {
        "mdhhs": [
            Page("https://www.michigan.gov/mdhhs/adult-child-immunizations", "2026-12-01"),
            Page("https://www.michigan.gov/som/about", "2026-12-01"),
            Page("https://www.kentcountymi.gov/health", "2026-12-01"),
            Page("https://detroitmi.gov/health", "2026-12-01"),
        ],
        "emergingdiseases": [
            Page("https://www.michigan.gov/emergingdiseases/home", "2026-12-02"),
            Page("https://www.michigan.gov/mdhhs/adult-child-immunizations", "2026-12-03"),
        ],
    }
    pages = ds.health_pages(copies, config)
    assert [p.loc for p in pages] == [
        "https://www.michigan.gov/emergingdiseases/home",
        "https://www.michigan.gov/mdhhs/adult-child-immunizations",
    ]


def test_page_list_reads_the_sitemap_copy_layout(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    folder = tmp_path / "sitemaps-copy"
    _write_copy(
        folder,
        "mdhhs",
        [
            ("https://www.michigan.gov/mdhhs/keep", "a"),
            ("https://www.michigan.gov/budget", "a"),
        ],
    )
    _write_copy(folder, "emergingdiseases", [("https://www.michigan.gov/emergingdiseases/keep", "b")])
    pages = ds.page_list(folder, config)
    assert [p.loc for p in pages] == [
        "https://www.michigan.gov/emergingdiseases/keep",
        "https://www.michigan.gov/mdhhs/keep",
    ]


def test_a_missing_sitemap_copy_stops_with_the_reason(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    with pytest.raises(ds.ScanError, match="missing"):
        ds.page_list(tmp_path / "empty", config)


def test_config_refuses_a_pace_below_the_government_host_floor(tmp_path: Path) -> None:
    bad = dict(SYNTHETIC, pace_s=9)
    with pytest.raises(ds.ScanError, match="pace_s"):
        _write_config(tmp_path, bad)


P1 = "https://www.michigan.gov/mdhhs/one"
P2 = "https://www.michigan.gov/mdhhs/two"
P3 = "https://www.michigan.gov/emergingdiseases/three"
HOSTS = frozenset({"www.michigan.gov"})
TABLEAU = "https://mdhhstableau-public.michigan.gov/views/ToyDashboard/Main"
POWERBI = "https://app.powerbigov.us/view?r=toy"
ARCGIS = "https://www.arcgis.com/apps/dashboards/toy"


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
    return [ds.ListedPage(u, lastmod, "mdhhs") for u in urls]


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
        '<a href="https://www.michigan.gov/mdhhs/other">not a dashboard</a>',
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
    config = _write_config(tmp_path, dict(SYNTHETIC, max_pages_per_run=1))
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
        [ds.ListedPage(P1, "1", "mdhhs"), ds.ListedPage(P2, "2", "mdhhs"), ds.ListedPage(P3, "1", "mdhhs")],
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
            P1: FetchRefused("timeout", "www.michigan.gov took too long to load the page."),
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
                "www.michigan.gov refused this program's request (its firewall or edge network blocked it)",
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
    assert result.stopped_hosts == ("www.michigan.gov",)


def test_a_failed_page_is_opened_again_on_the_next_run(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    first_fetch = FakePages({P1: FetchRefused("timeout", "www.michigan.gov took too long to load the page.")})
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


def test_allowed_scan_hosts_are_catalogued_or_the_adr_exception() -> None:
    config = ds.load_config(ROOT)
    hosts = ds.allowed_scan_hosts(config)
    assert any(host == "www.michigan.gov" for host in hosts)
    assert any(host == "mdhhstableau-public.michigan.gov" for host in hosts)
    assert not any(host == "detroitmi.gov" for host in hosts)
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
    assert seen == ["https://www.michigan.gov/robots.txt"]


def test_detroitmi_gov_is_never_opened(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    fetch = FakePages({})
    detroit = ds.ListedPage("https://detroitmi.gov/health", "1", "mdhhs")
    result = ds.scan(
        [detroit], config, fetch=fetch, allowed_hosts=HOSTS | {"detroitmi.gov"}, pace=_fast_pace()
    )
    assert fetch.calls == []
    assert result.failures[0].page_url == detroit.loc
    assert "not a host this scan may open" in result.failures[0].reason


TAB_MAIN = "https://mdhhstableau-public.michigan.gov/views/ToyDashboard/Main"
TAB_NOTES = "https://mdhhstableau-public.michigan.gov/views/ToyDashboard/Notes"
MEASLES = "https://mdhhstableau-public.michigan.gov/views/MeaslesTrackingDashboardv2/CaseMap"


def _toy_copies(tmp_path: Path) -> Path:
    copies = tmp_path / "sitemaps-copy"
    _write_copy(copies, "mdhhs", [(P1, "1")])
    _write_copy(copies, "emergingdiseases", [])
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
    return ds.weekly_run(
        root=tmp_path,
        sitemaps=_toy_copies(tmp_path),
        out=out,
        previous=previous,
        fetch=pages,
        today=day,
        registry=load_registry(ROOT),
        pace=_fast_pace(),
    )


def test_tableau_tabs_are_listed_and_the_catalog_mark_is_kept(tmp_path: Path) -> None:
    _write_config(tmp_path)
    out = tmp_path / "run"
    records = _toy_run(tmp_path, out, _toy_pages(notes=True), date(2026, 12, 23))
    urls = {r.dashboard_url: r for r in records}
    assert TAB_MAIN in urls and TAB_NOTES in urls
    assert urls[TAB_MAIN].page_url == P1
    assert urls[TAB_MAIN].first_seen == "2026-12-23"
    assert urls[TAB_MAIN].held_by == ""
    assert ds.catalog_holder(MEASLES, load_registry(ROOT)) == "mdhhs_measles_county"
    saved = ds.read_index_csv(out / ds.INDEX_CSV)
    assert {r.dashboard_url for r in saved} == {TAB_MAIN, TAB_NOTES}


def test_first_seen_is_kept_on_the_next_run(tmp_path: Path) -> None:
    _write_config(tmp_path)
    first = tmp_path / "run1"
    _toy_run(tmp_path, first, _toy_pages(notes=False), date(2026, 12, 16))
    second = _toy_run(
        tmp_path, tmp_path / "run2", _toy_pages(notes=False), date(2026, 12, 23), previous=first
    )
    assert second[0].first_seen == "2026-12-16"
