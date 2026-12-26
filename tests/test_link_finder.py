"""Link records from the health pages the dashboard scan opens (link_finder.py). Synthetic pages only."""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from dataclasses import asdict, fields
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from health_data_registry import cli, discovery, fetch, link_trial
from health_data_registry import dashboard_scan as ds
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


# ---------------------------------------------------------------------------------------------------- the score


def _settings() -> lf.Settings:
    got = lf.load_settings(FIXTURES)
    assert got is not None
    return got


def _link(url: str, text: str = "Toy fever counts", page: str = f"{HOST}/health/one") -> lf.Link:
    return lf.Link(page, "Toy", "Data", text, url, "page")


def _screen(asked: list[dict[str, Any]], **over: Any) -> discovery.Poster:
    """A fake screen: a link whose text says "counts" scores high."""

    def post(url: str, body: bytes, headers: Mapping[str, str]) -> bytes:
        doc = json.loads(body)
        asked.append(doc)
        blocks = doc["input"].split("\n\n")
        answers: dict[str, Any] = {}
        for n, block in enumerate(blocks, 1):
            answers[f"link{n}_holds_data"] = {"noul": 0.9 if "counts" in block else 0.1}
            answers[f"link{n}_places"] = {"choice": "state", "confidence": 0.8}
        answers |= over
        return json.dumps({"answers": answers, "usage": {"total_tokens": 7}}).encode()

    return post


def _index(folder: Path, links: list[lf.Link]) -> None:
    lf.write_csv(folder / lf.LINKS_CSV, [f.name for f in fields(lf.Link)], [asdict(x) for x in links])


def test_rules_decide_before_the_screen_and_answers_are_kept(tmp_path: Path) -> None:
    pages = [f"{HOST}/health/{n}" for n in range(4)]
    links = [_link(f"{HOST}/nav", "Home", page) for page in pages]
    links += [
        _link(f"{HOST}/a.csv"),
        _link(f"{HOST}/b", "Meetings"),
        _link("https://social.example.com/x", "Follow us"),
        _link(f"{HOST}/held", "Held"),
        _link(f"{HOST}/c", "More counts"),
        _link(f"{HOST}/d", "Forms"),
    ]
    _index(tmp_path, links)
    registry = [
        SimpleNamespace(
            entry=SimpleNamespace(
                title="Held source",
                codebook_url=f"{HOST}/held",
                source=SimpleNamespace(api_url=f"{HOST}/held/api", landing_url=f"{HOST}/held/page"),
            )
        )
    ]
    asked: list[dict[str, Any]] = []
    counts = lf.score(tmp_path, tmp_path, _settings(), "k", registry, post=_screen(asked), today="2026-12-26")
    rows = {r["url"]: r for r in discovery.read_csv(tmp_path / lf.SCORED_CSV)}
    assert rows[f"{HOST}/nav"]["rule"] == "site navigation"
    assert rows[f"{HOST}/held"]["rule"] == "already in the catalog"
    assert rows["https://social.example.com/x"]["rule"] == "mail or social link"
    assert rows[f"{HOST}/a.csv"]["holds_data"] == "0.9"
    assert rows[f"{HOST}/b"]["holds_data"] == "0.1"
    assert (counts["screened"], counts["by rule"], counts["tokens"]) == (4, 3, 14)
    assert len(asked) == 2  # three links a request
    assert "Toy fever counts" in asked[0]["input"] and "link1_holds_data" in asked[0]["questions"]

    again: list[dict[str, Any]] = []
    counts = lf.score(tmp_path, tmp_path, _settings(), "k", registry, post=_screen(again))
    assert not again and counts["kept"] == 4


def test_one_bad_answer_costs_only_its_link_and_a_refused_key_stops(tmp_path: Path) -> None:
    links = [_link(f"{HOST}/a"), _link(f"{HOST}/b")]
    got = lf.ask(links, _settings().screen, "k", post=_screen([], link1_holds_data={"noul": 7}))
    assert list(got.answers) == [f"{HOST}/b"]
    assert "no usable answer" in got.notes[f"{HOST}/a"]

    def refused(url: str, body: bytes, headers: Mapping[str, str]) -> bytes:
        raise fetch.FetchRefused("http_error", "no", status=403)

    _index(tmp_path, links)
    counts = lf.score(tmp_path, tmp_path, _settings(), "k", [], post=refused)
    assert counts["key refused"] == 1 and counts["waiting"] == 2


def test_requests_fit_one_post() -> None:
    long = [_link(f"{HOST}/{n}", "x" * 300) for n in range(60)]
    screen = _settings().screen.model_copy(update={"links_per_request": 50})
    got = list(lf.batches(long, screen))
    assert sum(len(batch) for batch, _ in got) == 60
    assert all(0 < len(body) <= fetch.MAX_POST_BODY for _, body in got)


def test_how_often_each_band_is_right() -> None:
    known = lf.known_links([], ROOT / "eval" / "plain_links.yaml", None)
    assert known and not any(truth for _, truth in known)
    pairs = [(_link(f"{HOST}/{n}"), truth) for n, truth in enumerate([True, False, True])]
    asked = lf.Asked(
        answers={x.url: {"holds_data": v} for (x, _), v in zip(pairs, [1.0, 0.05, 0.85], strict=True)}
    )
    assert lf.bands(pairs, asked)[-1][1:] == (2, 2)
    assert lf.bands(pairs, asked)[0][1:] == (1, 0)


def test_the_workflows_commands_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "dashboard-scan.yml").read_text("utf-8"))["jobs"]
    seen: list[str] = []
    monkeypatch.setattr(lf, "score_command", lambda *a: seen.append("score") or 0)
    monkeypatch.setattr(link_trial, "command", lambda *a: seen.append("trial") or 0)
    for job, command in (("score", "link-score"), ("trial", "link-trial")):
        text = "\n".join(s.get("run", "") for s in jobs[job]["steps"])
        line = next(x for x in text.splitlines() if f"health-data-registry {command}" in x)
        assert cli.main(shlex.split(line.split("health-data-registry ", 1)[1])) == 0
    assert seen == ["score", "trial"]
    # Only the step that asks the screen holds its key, and the step that reads publishers holds no token.
    keyed = [s["name"] for s in jobs["score"]["steps"] if "DISCOVERY_SCREEN_KEY" in str(s.get("env"))]
    assert keyed == ["Score"]
    assert "env" not in next(s for s in jobs["trial"]["steps"] if s.get("name") == "Trial pull")
