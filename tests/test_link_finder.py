"""Link records from the health pages the dashboard scan opens (link_finder.py). Synthetic pages only."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from health_data_registry import dashboard_scan as ds
from health_data_registry import discovery
from health_data_registry import link_finder as lf
from health_data_registry.sitemaps import Pace, Page
from tests.scan_settings_helpers import SETTINGS, write_settings

ROOT = Path(__file__).resolve().parents[1]
HOST = "https://www.example.gov"
FIXTURES = ROOT / "tests" / "fixtures" / "settings"

PAGE = b"""<html><head><title>Toy diseases</title></head><body>
<h2>Weekly data</h2>
<a href="/health/files/toy.csv?utm_source=x&amp;rev=abc&amp;sid=9;">Toy fever counts</a>
<a href="/health/linked?utm_medium=y">More about toy fever</a>
<a href="/health/linked">Again</a>
<a href="/budget/plan">Budget</a>
<a href="/health/calendar?month=2">Calendar</a>
<a href="mailto:someone@example.gov">Mail</a>
<a href="#top">Top</a>
<h3>Maps</h3>
<a href="https://maps.example.gov/apps/dashboards/toy#/abc">Map</a>
<iframe src="https://tableau.example.gov/views/Toy/Main" title="Toy dashboard"></iframe>
</body></html>"""


@pytest.fixture
def scan_config(tmp_path: Path) -> ds.Config:
    return ds.load_config(write_settings(tmp_path))


def test_addresses_lose_session_and_tracking_parameters_and_keep_the_rest() -> None:
    got = lf.clean_address("/a/f.pdf;jsessionid=12?rev=3&utm_source=n&fbclid=z&apikey=k&hash=4#p", HOST)
    assert got == f"{HOST}/a/f.pdf?rev=3&hash=4"
    assert lf.clean_address("mailto:a@example.gov", HOST) is None
    assert lf.clean_address("http://www.example.gov/x") is None


def test_every_link_with_its_text_heading_and_kind(scan_config: ds.Config) -> None:
    got = {x.url: x for x in lf.links_on(PAGE, f"{HOST}/health/one", scan_config, "2026-12-26")}
    csv_link = got[f"{HOST}/health/files/toy.csv?rev=abc&sid=9%3B"]
    assert (csv_link.text, csv_link.heading, csv_link.kind, csv_link.page_title) == (
        "Toy fever counts",
        "Weekly data",
        "csv",
        "Toy diseases",
    )
    assert got[f"{HOST}/health/linked"].text == "More about toy fever"
    assert got["https://tableau.example.gov/views/Toy/Main"].text == "Toy dashboard"
    assert got["https://tableau.example.gov/views/Toy/Main"].kind == "dashboard"
    assert got["https://maps.example.gov/apps/dashboards/toy"].heading == "Maps"
    assert len(got) == 6


def _run(
    tmp_path: Path, *, links: bool, cap: int = 10, previous: Path | None = None
) -> tuple[list[str], Path]:
    settings = tmp_path / "settings"
    settings.mkdir(exist_ok=True)
    write_settings(settings, dict(SETTINGS, max_pages_per_run=cap))
    if links:
        (settings / "link_finder.yaml").write_bytes((FIXTURES / "link_finder.yaml").read_bytes())
    copies = tmp_path / "copies"
    for seed, pages in (("health", [Page(f"{HOST}/health/one", "a")]), ("outbreaks", [])):
        path = ds.sitemap_copy_path(copies, "www.example.gov", seed)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pages": [{"loc": p.loc, "lastmod": "a"} for p in pages]}))
    opened: list[str] = []

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        opened.append(url)
        return (
            PAGE
            if url.endswith("/one")
            else b"<html><title>Linked</title><a href='/health/x.pdf'>x</a></html>"
        )

    def view(url: str, hosts: frozenset[str]) -> ds.View:
        return ds.View(b"<html></html>", ())

    out = tmp_path / f"out{len(list(tmp_path.glob('out*')))}"
    ds.weekly_run(
        root=ROOT,
        settings=settings,
        sitemaps=copies,
        out=out,
        robots=None,
        previous=previous,
        fetch=fetch,
        fetch_view=view,
        today=date(2026, 12, 26),
        registry=[],
        pace=Pace(10, sleep=lambda s: None),
    )
    return opened, out


def test_without_link_settings_the_scan_records_no_link(tmp_path: Path) -> None:
    opened, out = _run(tmp_path, links=False)
    assert opened == [f"{HOST}/health/one"]
    assert not (out / "links").exists()
    assert "links_read" not in (out / "dashboards" / "checkpoint.json").read_text()


def test_a_linked_health_page_is_opened_after_the_listed_ones(tmp_path: Path) -> None:
    opened, out = _run(tmp_path, links=True)
    assert opened == [f"{HOST}/health/one", f"{HOST}/health/linked"]
    rows = discovery.read_csv(out / lf.LINKS_CSV)
    assert f"{HOST}/health/x.pdf" in {r["url"] for r in rows}


def test_the_page_cap_holds_and_the_next_run_goes_on(tmp_path: Path) -> None:
    opened, out = _run(tmp_path, links=True, cap=1)
    assert opened == [f"{HOST}/health/one"]
    opened, again = _run(tmp_path, links=True, cap=1, previous=out)
    assert opened == [f"{HOST}/health/linked"]
    pages = {r["page_url"] for r in discovery.read_csv(again / lf.LINKS_CSV)}
    assert pages == {f"{HOST}/health/one", f"{HOST}/health/linked"}


def test_a_page_read_before_links_were_recorded_is_read_once_more(tmp_path: Path) -> None:
    _, out = _run(tmp_path, links=False)
    opened, again = _run(tmp_path, links=True, previous=out)
    assert opened[0] == f"{HOST}/health/one"
    opened, _ = _run(tmp_path, links=True, previous=again)
    assert opened == []
