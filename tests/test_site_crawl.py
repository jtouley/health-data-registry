"""Going through every page of each named site, and the inventory it keeps (site_crawl.py). Made-up sites only."""

from __future__ import annotations

import copy
import json
import sqlite3
from argparse import Namespace
from collections.abc import Callable
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from health_data_registry import crawl_jobs
from health_data_registry import dashboard_scan as ds
from health_data_registry import link_finder as lf
from health_data_registry.access import stopped_until
from health_data_registry.crawl import REFUSALS
from health_data_registry.fetch import FetchRefused
from health_data_registry.site_crawl import Inventory, pattern_of
from health_data_registry.sitemaps import Pace
from tests.scan_settings_helpers import SETTINGS, write_settings

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "settings"
A = "https://www.example.gov"
B = "https://county.example.gov"


def _page(*hrefs: str) -> bytes:
    return ("<html><title>t</title>" + "".join(f"<a href='{h}'>{h}</a>" for h in hrefs) + "</html>").encode()


SITE_A = {
    f"{A}/health/one": _page(
        "/about", "/news/one", "/health/two", f"{B}/", "/cal?m=1", "/cal?m=2", "/cal?m=3"
    ),
    f"{A}/health/two": _page("/health/deeper", "/about"),
}


def _settings(**over: Any) -> dict[str, Any]:
    doc = yaml.safe_load((FIXTURES / "link_finder.yaml").read_text(encoding="utf-8"))
    return copy.deepcopy(doc) | over


def _run(
    tmp_path: Path, pages: dict[str, bytes], links: dict[str, Any], *, previous: Path | None = None,
    day: int = 26, refuse: str = "", failing: tuple[int, ...] = (), backlog: bool = False, crawl: bool = True,
    gate: Callable[[str], None] | None = None,
) -> tuple[list[str], Path, ds.Report]:  # fmt: skip
    settings = tmp_path / "settings"
    settings.mkdir(exist_ok=True)
    write_settings(settings, dict(SETTINGS, max_pages_per_run=1))
    (settings / "link_finder.yaml").write_text(yaml.safe_dump(links), encoding="utf-8")
    copies = tmp_path / "copies"
    for seed, locs in (("health", [f"{A}/health/one"]), ("outbreaks", [])):
        path = ds.sitemap_copy_path(copies, "www.example.gov", seed)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pages": [{"loc": u, "lastmod": "a"} for u in locs]}), encoding="utf-8")
    opened: list[str] = []

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        opened.append(url)
        if gate is not None:
            gate(url)
        if refuse and url.startswith(refuse):
            raise FetchRefused("blocked", "refused", status=403)
        return pages.get(url, _page())

    number = len(list(tmp_path.glob("out*")))
    out = tmp_path / f"out{number}"
    scanned = tmp_path / f"scan{number}"
    today = date(2026, 12, day)
    report = ds.weekly_run(
        root=ROOT, settings=settings, sitemaps=copies, out=scanned, robots=None, previous=previous, fetch=fetch,
        fetch_view=lambda url, hosts: ds.View(b"<html></html>", ()), today=today, registry=[],
        pace=Pace(10, sleep=lambda s: None), backlog=backlog,
    )  # fmt: skip
    if not crawl:
        return opened, out, report
    config, scan = crawl_jobs.settings_in(settings)
    parts = tmp_path / f"parts{number}"
    for group in range(len(config.groups()) + 1):
        if group in failing:
            continue
        crawl_jobs.crawl_part(
            config, scan, previous=scanned, out=parts / str(group), stops=tmp_path / "stops", number=group,
            minutes=60, fetch=fetch, robots=None, pace=Pace(10, sleep=lambda s: None), today=today.isoformat(),
        )  # fmt: skip
    crawl_jobs.merge_parts(
        config, scan, previous=scanned, parts=parts, out=out, registry=[], today=today.isoformat()
    )
    # The dataset keeps the scan's checkpoint and the other jobs' files beside what the merge writes.
    for name in (lf.SCORED_CSV, lf.FILE_LINKS_CSV, ds.INDEX_DIR / ds.CHECKPOINT):
        if (scanned / name).is_file():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_bytes((scanned / name).read_bytes())
    return opened, out, report


def _coverage(out: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((out / lf.COVERAGE).read_text(encoding="utf-8"))
    return doc


def _rate(out: Path, michigan_health: str) -> None:
    """The screen's answer for the made-up outside site; empty when it gave none."""
    row = {"url": "https://health.example.mi.us/x", "michigan_health": michigan_health}
    lf.write_csv(out / lf.SCORED_CSV, ["url", "michigan_health"], [row])


def test_without_link_settings_the_scan_is_the_dashboard_scan(tmp_path: Path) -> None:
    settings = write_settings(tmp_path).parent
    assert ds.open_inventory(
        settings, ds.load_config(settings / "dashboard_scan.yaml"), out=tmp_path / "out", previous=None,
        sitemaps=tmp_path, day="2026-12-26",
    ) is None  # fmt: skip
    assert not (tmp_path / "out").exists()


def test_every_page_of_a_site_is_followed_health_first_and_news_last(tmp_path: Path) -> None:
    opened, out, _ = _run(tmp_path, SITE_A, _settings(join=None))
    assert opened[:3] == [f"{A}/health/one", f"{A}/health/two", f"{A}/health/deeper"]
    assert opened[-1] == f"{A}/news/one"
    assert sorted(opened[3:-1]) == [f"{A}/about", f"{A}/cal?m=1", f"{A}/cal?m=2"]  # the third is set aside
    site = _coverage(out)["sites"]["www.example.gov"]
    assert (site["opened"], site["left"], site["set_aside"]) == (7, 0, 1)
    assert _coverage(out)["patterns_set_aside"] == [["www.example.gov/cal?m", 1]]
    assert _coverage(out)["never_opened"] == 0
    assert site["links"]["page"] == 8


def test_a_cap_leaves_the_rest_for_the_next_run(tmp_path: Path) -> None:
    links = _settings(join=None, max_pages_per_run=2)
    first, out, _ = _run(tmp_path, SITE_A, links)
    assert _coverage(out)["never_opened"] > 0
    again, _, _ = _run(tmp_path, SITE_A, links, previous=out)
    assert again and not set(again) & set(first)


def test_sites_take_turns_and_a_refusal_leaves_the_other_going(tmp_path: Path) -> None:
    links = _settings(join=None)
    links["sites"].append({"host": "county.example.gov", "start": [f"{B}/", f"{B}/two"], "cap": 20})
    opened, out, report = _run(tmp_path, SITE_A, links, refuse=B)
    assert opened[1:3] == [f"{B}/", f"{A}/health/two"]  # A has had its listed page, so B goes first
    assert f"{B}/two" not in opened and len(opened) == 8
    assert _coverage(out)["sites"]["county.example.gov"]["refused"] is True
    assert report.problem() == ""  # a crawled site's refusal is in the coverage, not a failed run
    later, _, _ = _run(tmp_path, SITE_A, links, previous=out, day=27)
    assert not any(u.startswith(B) for u in later)  # the wait holds into the next run


def test_a_public_health_site_the_screen_rates_joins(tmp_path: Path) -> None:
    pages = {f"{A}/health/one": _page("https://health.example.mi.us/x", "https://clinic.example.org/")}
    links = _settings()
    _, out, _ = _run(tmp_path, pages, links)
    lf.write_csv(
        out / lf.SCORED_CSV,
        ["url", "michigan_health"],
        [
            {"url": "https://health.example.mi.us/x", "michigan_health": "0.95"},
            {"url": "https://clinic.example.org/", "michigan_health": "0.99"},
        ],
    )
    opened, again, _ = _run(tmp_path, pages, links, previous=out, day=27)
    assert opened == ["https://health.example.mi.us/"]
    assert _coverage(again)["hosts_for_a_person"] == ["clinic.example.org"]
    assert "health.example.mi.us" in _coverage(again)["sites"]
    third, _, _ = _run(tmp_path, pages, links, previous=again, day=28)
    assert third == []  # it stays joined, and nothing is opened twice


def test_addresses_of_one_run_of_pages_share_a_pattern() -> None:
    assert pattern_of(f"{A}/e/2026/04?view=a&d=1") == pattern_of(f"{A}/e/1999/12?d=7&view=b")


def test_a_site_gets_turns_by_its_cap_and_the_listed_pages_count(tmp_path: Path) -> None:
    links = _settings(join=None)
    links["sites"][0]["cap"] = 2  # one of them is the listed page the scan opened itself
    links["sites"].append(
        {"host": "county.example.gov", "start": [f"{B}/{n}" for n in "abcdefghi"], "cap": 4},
    )
    opened, _, _ = _run(tmp_path, SITE_A, links)
    assert sum(u.startswith(A) for u in opened) == 2
    assert sum(u.startswith(B) for u in opened) == 4


def _grouped() -> dict[str, Any]:
    links = _settings(join=None)
    links["sites"][0]["group"] = "shared"
    links["sites"].append({"host": "county.example.gov", "start": [f"{B}/"], "cap": 5, "group": "small"})
    return links


def test_every_site_is_in_exactly_one_crawl_group(tmp_path: Path) -> None:
    (tmp_path / "link_finder.yaml").write_text(yaml.safe_dump(_grouped()), encoding="utf-8")
    write_settings(tmp_path)
    config, _ = crawl_jobs.settings_in(tmp_path)
    groups = [crawl_jobs.group_name(config, n) for n in range(len(config.groups()) + 1)]
    assert groups == ["shared", "small"] and len(set(groups)) == len(groups)
    assert sorted(h for g in groups for h in (s.host for s in config.sites if s.group == g)) == sorted(
        s.host for s in config.sites
    )
    assert crawl_jobs.matrix(config) == {"shared": "true", "groups": "[1]"}


def test_a_failed_job_costs_only_its_own_sites(tmp_path: Path) -> None:
    pages = SITE_A | {f"{B}/": _page("/about")}
    _, out, _ = _run(tmp_path, pages, _grouped(), failing=(0,))
    sites = _coverage(out)["sites"]
    assert sites["county.example.gov"]["opened"] == 2
    assert sites["www.example.gov"]["opened"] == 1 and sites["www.example.gov"]["left"] > 0
    opened, again, _ = _run(tmp_path, pages, _grouped(), previous=out, day=27)
    assert any(u.startswith(A) for u in opened) and not any(u.startswith(B) for u in opened)
    assert _coverage(again)["sites"]["county.example.gov"]["opened"] == 2  # kept through the merge


def test_a_backlog_day_asks_only_for_what_was_never_opened(tmp_path: Path) -> None:
    _, out, _ = _run(tmp_path, SITE_A, _settings(join=None, max_pages_per_run=1))
    opened, _, report = _run(tmp_path, SITE_A, _settings(join=None), previous=out, day=27, backlog=True)
    assert f"{A}/health/one" not in opened and report.problem() == ""


def test_an_unusable_link_file_costs_the_links_and_not_the_scan(tmp_path: Path) -> None:
    opened, out, _ = _run(tmp_path, SITE_A, {"version": 1}, failing=(0,), crawl=False)
    assert opened == [f"{A}/health/one"] and (out / "dashboards").exists() is False
    assert not (out.parent / "scan0" / lf.INVENTORY).exists()


def test_joining_needs_a_never_list_and_stops_at_its_total(tmp_path: Path) -> None:
    links = _settings()
    del links["join"]["never"]
    (tmp_path / "link_finder.yaml").write_text(yaml.safe_dump(links), encoding="utf-8")
    with pytest.raises(ds.ScanError):
        lf.load_settings(tmp_path)


def test_a_host_named_never_after_it_joined_is_left(tmp_path: Path) -> None:
    pages = {f"{A}/health/one": _page("https://health.example.mi.us/x")}
    _, out, _ = _run(tmp_path, pages, _settings())
    _rate(out, "0.95")
    _, again, _ = _run(tmp_path, pages, _settings(), previous=out, day=27)
    links = _settings()
    links["join"]["never"] = ["example.mi.us"]
    _, third, _ = _run(tmp_path, pages, links, previous=again, day=28)
    assert "health.example.mi.us" not in _coverage(third)["sites"]


def _part(
    tmp_path: Path, previous: Path, out: Path, fetch: ds.FetchPage, day: int = 26, minutes: int = 60
) -> int:
    config, scan = crawl_jobs.settings_in(tmp_path / "settings")
    ticks = iter(range(0, 10_000, 30))  # each look at the clock is half a minute on
    return crawl_jobs.crawl_part(
        config, scan, previous=previous, out=out, stops=tmp_path / "stops", number=1, minutes=minutes,
        fetch=fetch, robots=None, pace=Pace(10, sleep=lambda s: None), today=date(2026, 12, day).isoformat(),
        clock=lambda: next(ticks),
    )  # fmt: skip


@pytest.mark.parametrize("how", ["time", "killed"])
def test_a_group_stopped_partway_goes_on_from_what_it_saved(tmp_path: Path, how: str) -> None:
    pages = {f"{B}/": _page(*(f"/{c}" for c in "abcdef"))}
    links = _grouped()
    _, scanned, _ = _run(tmp_path, pages, links, failing=(1,))
    opened: list[str] = []

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        if how == "killed" and len(opened) == 3:
            raise KeyboardInterrupt  # the job dies here: nothing after this line of it runs
        opened.append(url)
        return pages.get(url, _page())

    first = tmp_path / "first"
    if how == "killed":
        with pytest.raises(KeyboardInterrupt):
            _part(tmp_path, scanned, first, fetch)
    else:
        _part(tmp_path, scanned, first, fetch, minutes=3)
    assert 0 < len(opened) < 7
    done = len(opened)
    how = "resumed"
    # The next run's scan takes in the part that was saved, before anything is opened.
    (scanned / "links" / "parts" / "1" / "1").parent.mkdir(parents=True)
    first.rename(scanned / "links" / "parts" / "1" / "1")
    _, after, _ = _run(tmp_path, pages, links, previous=scanned, day=27, failing=(1,))
    _part(
        tmp_path, after.parent / f"scan{after.name.removeprefix('out')}", tmp_path / "second", fetch, day=27
    )
    assert len(opened) == len(set(opened)) == 7 and len(opened) > done  # every page once
    second = tmp_path / "second" / lf.INVENTORY
    with sqlite3.connect(second) as db:
        kept = {u for (u,) in db.execute("SELECT url FROM links")}
    assert {f"{B}/{c}" for c in "abcdef"} <= kept


def test_a_page_robots_txt_closes_is_marked_and_counted(tmp_path: Path) -> None:
    pages = SITE_A

    def closed(url: str) -> None:
        if url.endswith("/about"):
            raise FetchRefused("robots_disallowed", "The publisher's robots.txt asks tools not to read this.")

    opened, out, _ = _run(tmp_path, pages, _settings(join=None), gate=closed)
    site = _coverage(out)["sites"]["www.example.gov"]
    assert site["closed_by_robots"] == 1 and site["failed"] == 0 and f"{A}/about" in opened


def test_a_screen_with_no_answer_joins_nothing(tmp_path: Path) -> None:
    pages = {f"{A}/health/one": _page("https://health.example.mi.us/x")}
    _, out, _ = _run(tmp_path, pages, _settings())
    _rate(out, "")
    _, again, _ = _run(tmp_path, pages, _settings(), previous=out, day=27)
    assert "health.example.mi.us" not in _coverage(again)["sites"]


def test_an_address_that_cannot_be_read_is_counted_and_nothing_stops(tmp_path: Path) -> None:
    pages = {f"{A}/health/one": _page("https://[bad", "/health/two")}
    opened, out, _ = _run(tmp_path, pages, _settings(join=None))
    assert f"{A}/health/two" in opened
    assert _coverage(out)["sites"]["www.example.gov"]["links"]["unreadable"] == 1


def _queued(folder: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(folder / lf.INVENTORY) as db:
        return db.execute("SELECT state, url FROM pages ORDER BY url").fetchall()


def test_a_host_another_job_rests_keeps_its_pages_waiting(tmp_path: Path) -> None:
    pages = {f"{B}/": _page("/a", "/b")}
    _, scanned, _ = _run(tmp_path, pages, _grouped(), failing=(1,))
    crawl_jobs.record_refusal(tmp_path / "stops", "county.example.gov", 429)
    asked: list[str] = []
    assert _part(tmp_path, scanned, tmp_path / "part", lambda url, hosts: asked.append(url) or b"") == 0
    assert not asked and all(
        state == "queued" for state, url in _queued(tmp_path / "part") if url.startswith(B)
    )


def test_the_runs_page_limit_holds_over_the_thirds_of_a_job(tmp_path: Path) -> None:
    pages = {f"{B}/": _page(*(f"/{c}" for c in "abcdef"))}
    links = _grouped() | {"max_pages_per_run": 3}
    _, scanned, _ = _run(tmp_path, pages, links, failing=(1,))

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        return pages.get(url, _page())

    first = _part(tmp_path, scanned, tmp_path / "part", fetch)
    assert first == 3 and _part(tmp_path, tmp_path / "part", tmp_path / "part", fetch) == 0


def test_one_host_is_never_in_two_crawl_groups() -> None:
    links = _grouped()
    links["sites"][1]["aliases"] = ["www.example.gov"]
    with pytest.raises(ValueError, match="one reader per host"):
        lf.Settings.model_validate(links)


def test_a_killed_job_loses_no_dashboard_of_an_opened_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = "https://tableau.example.gov/views/Toy/Sheet"
    pages = {f"{B}/": _page(view)}
    _, scanned, _ = _run(tmp_path, pages, _grouped(), failing=(1,))
    read = Inventory.read

    def killed(self: Inventory, url: str, body: bytes, lastmod: str | None = None, **kw: Any) -> None:
        read(self, url, body, lastmod, **kw)
        raise KeyboardInterrupt  # the job dies as soon as the page is marked opened

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(Inventory, "read", killed)
        _part(tmp_path, scanned, tmp_path / "part", lambda url, hosts: pages[url])
    (scanned / "links" / "parts" / "1").mkdir(parents=True)
    (tmp_path / "part").rename(scanned / "links" / "parts" / "1" / "1")
    _, after, _ = _run(tmp_path, pages, _grouped(), previous=scanned, day=27, failing=(1,))
    scan_after = after.parent / f"scan{after.name.removeprefix('out')}"
    assert view in (scan_after / ds.INDEX_CSV).read_text(encoding="utf-8")


def test_a_part_that_cannot_be_read_is_kept_aside(tmp_path: Path) -> None:
    pages = {f"{B}/": _page("/a")}
    _, scanned, _ = _run(tmp_path, pages, _grouped(), failing=(1,))
    (tmp_path / "bad" / "9" / lf.INVENTORY).parent.mkdir(parents=True)
    (tmp_path / "bad" / "9" / lf.INVENTORY).write_bytes(b"not a database, long enough to be read as one" * 9)
    config, scan = crawl_jobs.settings_in(tmp_path / "settings")
    counts = crawl_jobs.merge_parts(
        config, scan, previous=scanned, parts=tmp_path / "bad", out=tmp_path / "merged", registry=[],
        today="2026-12-26",
    )  # fmt: skip
    assert counts["links on record"] >= 0 and list((tmp_path / "merged" / "links" / "damaged").iterdir())


def _folder_with(tmp_path: Path, links: dict[str, Any]) -> Path:
    settings = tmp_path / "settings"
    settings.mkdir()
    write_settings(settings)
    (settings / "link_finder.yaml").write_text(yaml.safe_dump(links), encoding="utf-8")
    return settings


def test_a_run_by_hand_with_no_inventory_starts_from_the_sites_start_pages(tmp_path: Path) -> None:
    _folder_with(tmp_path, _grouped())
    asked: list[str] = []

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        asked.append(url)
        return _page("/a")

    assert _part(tmp_path, tmp_path / "run", tmp_path / "run", fetch) == 2
    assert _part(tmp_path, tmp_path / "run", tmp_path / "run", fetch) == 0 and len(asked) == 2


def test_the_crawl_command_runs_by_hand_from_an_empty_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, run = _folder_with(tmp_path, _grouped()), tmp_path / "run"
    monkeypatch.setattr(ds, "browser_fetch_page", lambda *a, **k: lambda url, hosts: _page("/a"))
    allow_all = SimpleNamespace(allowed=lambda url: True, wait_turn=lambda url: None)
    monkeypatch.setattr(ds, "robots_for", lambda *a: allow_all)
    monkeypatch.setattr(crawl_jobs, "Pace", lambda seconds: Pace(seconds, sleep=lambda s: None))
    monkeypatch.setattr(crawl_jobs, "load_registry", lambda root: SimpleNamespace(hosts=frozenset()))
    monkeypatch.setenv("HDR_HOST_STOPS", str(tmp_path / "hosts"))
    args = Namespace(
        cmd="link-crawl", settings=settings, previous=run, out=run, hosts=tmp_path / "hosts", group=1,
        minutes=60, backlog=False, pages=None, replay=False,
    )  # fmt: skip
    token = REFUSALS.set(None)
    try:
        assert crawl_jobs.command(ROOT, args) == 0
    finally:
        REFUSALS.reset(token)
    assert capsys.readouterr().out.strip() == "2 page(s) opened"


def test_a_run_by_hand_replays_its_kept_pages_and_asks_only_for_the_rest(tmp_path: Path) -> None:
    settings, scan = crawl_jobs.settings_in(_folder_with(tmp_path, _grouped()))
    kept, asked = tmp_path / "kept", []

    def site(url: str, hosts: frozenset[str]) -> bytes:
        asked.append(url)
        return _page("/a", "/b") if url == f"{B}/" else _page()

    def crawl(out: str, *, replay: bool) -> int:
        return crawl_jobs.crawl_part(
            settings, scan, previous=tmp_path / out, out=tmp_path / out, stops=tmp_path / "stops", number=1,
            minutes=60, fetch=crawl_jobs.keeping_pages(site, kept), robots=None,
            pace=Pace(10, sleep=lambda s: None), today="2026-12-26",
            only=(lambda url: crawl_jobs.kept_page(kept, url).is_file()) if replay else None,
        )  # fmt: skip

    assert crawl("first", replay=False) == 3 and len(asked) == 3
    next(p for p in kept.iterdir() if p.read_bytes() == _page()).unlink()  # one page was never kept
    assert crawl("again", replay=True) == 2 and len(asked) == 3
    assert [state for state, _ in _queued(tmp_path / "again")].count("not saved") == 1
    assert crawl("again", replay=False) == 1 and len(asked) == 4


@pytest.mark.parametrize("on_actions", ["true", ""])
def test_no_scheduled_job_keeps_or_replays_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], on_actions: str
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", on_actions)
    args = Namespace(cmd="link-crawl", pages=tmp_path if on_actions else None, replay=not on_actions)
    assert crawl_jobs.command(ROOT, args) == 1
    said = capsys.readouterr().err
    assert ("by hand" if on_actions else "--replay needs --pages") in said
    workflow = (ROOT / ".github" / "workflows" / "dashboard-scan.yml").read_text(encoding="utf-8")
    assert "--pages" not in workflow and "--replay" not in workflow


def _crawl_pages(tmp_path: Path, answer: Callable[[str], bytes], day: str = "2026-12-26") -> int:
    settings, scan = crawl_jobs.settings_in(tmp_path / "settings")
    ticks = iter(range(0, 1_000_000, 100))
    return crawl_jobs.crawl_part(
        settings, scan, previous=tmp_path / "run", out=tmp_path / "run", stops=tmp_path / "stops", number=1,
        minutes=60, fetch=lambda url, hosts: answer(url), robots=None, pace=Pace(10, sleep=lambda s: None),
        today=day, clock=lambda: next(ticks),
    )  # fmt: skip


def test_a_server_error_is_asked_twice_more_and_again_next_run(tmp_path: Path) -> None:
    _folder_with(tmp_path, _grouped())
    asked: list[str] = []

    def down(url: str) -> bytes:
        asked.append(url)
        raise FetchRefused("http_error", "status 502", status=502)

    assert _crawl_pages(tmp_path, down) == 3 and asked == [f"{B}/"] * 3
    assert _queued(tmp_path / "run")[0][0] == "unreachable"
    config, scan = crawl_jobs.settings_in(tmp_path / "settings")
    later = Inventory(config, scan, out=tmp_path / "run", previous=None, sitemaps=None, today="2026-12-28")
    later.close()
    assert _queued(tmp_path / "run")[0][0] == "queued"


def test_only_what_a_person_clicks_is_followed_and_a_file_is_listed_not_read(tmp_path: Path) -> None:
    _folder_with(tmp_path, _grouped())
    start = (
        b'<html><a href="/report">Report</a><a href="/wp-json/x">json</a><link href="/style">'
        b'<a href="https://county.example.gov/report">same</a><script>"https://county.example.gov/hidden.zip"</script>'
    )
    pages = {f"{B}/": start, f"{B}/report": b"%PDF-1.4 made up"}
    asked: list[str] = []
    assert _crawl_pages(tmp_path, lambda url: asked.append(url) or pages[url]) == 2
    assert asked == [f"{B}/", f"{B}/report"]
    states = dict((url, state) for state, url in _queued(tmp_path / "run"))
    assert states[f"{B}/report"] == "file"
    with sqlite3.connect(tmp_path / "run" / lf.INVENTORY) as db:
        assert db.execute("SELECT kind FROM links WHERE url = ?", (f"{B}/report",)).fetchone() == ("file",)


def test_a_www_and_a_bare_address_are_one_page_at_one_pace(tmp_path: Path) -> None:
    _folder_with(tmp_path, _grouped())
    asked: list[str] = []
    page = _page("/a", "https://www.county.example.gov/a")
    assert _crawl_pages(tmp_path, lambda url: asked.append(url) or page) == 2
    waits: list[float] = []
    pace = crawl_jobs.SitePace(10, sleep=waits.append, clock=lambda: 0.0)
    pace.wait(f"{B}/a")
    pace.wait("https://www.county.example.gov/b")
    assert waits == [10]


def test_no_tidy_requeue_or_restart_lowers_a_sites_count_for_the_day(tmp_path: Path) -> None:
    links = _grouped()
    links["sites"][1]["cap"] = 2
    _folder_with(tmp_path, links)
    page = _page("/a", "/b", "/c")
    assert _crawl_pages(tmp_path, lambda url: page) == 2
    with sqlite3.connect(tmp_path / "run" / lf.INVENTORY) as db:
        db.execute("DELETE FROM pages WHERE state = 'opened'")  # as a tidy or a by-hand requeue might
        db.execute("INSERT INTO links VALUES ('mailto:a@example.gov', '', '', '', '', 'mail', '')")
    assert _crawl_pages(tmp_path, lambda url: page) == 0
    with sqlite3.connect(tmp_path / "run" / lf.INVENTORY) as db:
        assert not db.execute("SELECT 1 FROM links WHERE url LIKE 'mailto:%'").fetchone()


def test_a_redirected_page_is_read_and_filed_where_it_ended_up(tmp_path: Path) -> None:
    _folder_with(tmp_path, _grouped())
    landed = f"{B}/health-department/"
    asked: list[str] = []

    def answer(url: str) -> bytes:
        asked.append(url)
        if url == f"{B}/":
            return ds.Landed(_page("annual", landed), landed)
        return _page()

    assert _crawl_pages(tmp_path, answer) == 2
    assert asked == [
        f"{B}/",
        f"{B}/health-department/annual",
    ]  # relative to where it landed, which isn't asked
    states = {url: state for state, url in _queued(tmp_path / "run")}
    assert states[f"{B}/"] == "moved" and states[landed] == "opened"


def test_first_words_go_ahead_and_a_new_word_reorders_what_waits(tmp_path: Path) -> None:
    links = _grouped()
    links["sites"][1]["cap"] = 1
    _folder_with(tmp_path, links)
    asked: list[str] = []
    page = _page("/data", "/zzz", "/communicable-disease")
    assert _crawl_pages(tmp_path, lambda url: asked.append(url) or page) == 1
    links["first_words"] = ["communicable disease"]
    (tmp_path / "settings" / "link_finder.yaml").write_text(yaml.safe_dump(links), encoding="utf-8")
    assert _crawl_pages(tmp_path, lambda url: asked.append(url) or page, day="2026-12-27") == 1
    assert asked[-1] == f"{B}/communicable-disease"


def test_a_page_is_counted_before_it_is_asked_for(tmp_path: Path) -> None:
    _folder_with(tmp_path, _grouped())

    def killed(url: str) -> bytes:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _crawl_pages(tmp_path, killed)
    with sqlite3.connect(tmp_path / "run" / lf.INVENTORY) as db:
        assert db.execute("SELECT opened FROM counted").fetchall() == [(1,)]


# ------------------------------------------------------------------------------------------------ vendor folders

C = "https://health.example.mi.us"
VENDOR = "https://cms.example.com/sites/county"


def _vendor_links() -> dict[str, Any]:
    doc = _settings(join=None)
    doc["sites"] = [
        {"host": "health.example.mi.us", "start": [f"{C}/"], "cap": 20,
         "vendor_folder": "cms.example.com/sites/county/"}
    ]  # fmt: skip
    doc["vendor_domains"] = ["example.com"]
    return doc


def test_a_vendor_folders_pages_are_the_sites_own_and_the_rest_of_the_host_is_not(tmp_path: Path) -> None:
    pages = {f"{C}/": _page(f"{VENDOR}/data", "https://cms.example.com/sites/other/data")}
    opened, out, _ = _run(tmp_path, pages, _vendor_links())
    assert f"{VENDOR}/data" in opened and not any("/sites/other/" in u for u in opened)
    assert _coverage(out)["sites"]["health.example.mi.us"]["opened"] == 2


def test_a_start_page_that_led_elsewhere_is_asked_again_only_when_the_settings_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def moved(url: str) -> None:
        if url.startswith(C):
            raise FetchRefused("redirect_refused", "sent elsewhere")

    links = _vendor_links()
    _, out, _ = _run(tmp_path, {}, links, gate=moved)
    said = capsys.readouterr().out
    assert "sites not opened: 1 (start page on another host: 1)" in said
    assert "example" not in said.split("sites not opened")[1].splitlines()[0]
    opened, out, _ = _run(tmp_path, {}, links, previous=out, day=27, gate=moved)
    assert f"{C}/" not in opened
    links["sites"][0]["aliases"] = ["new.example.mi.us"]
    opened, out, _ = _run(tmp_path, {}, links, previous=out, day=28)
    assert f"{C}/" in opened
    assert "sites not opened: 0\n" in capsys.readouterr().out


def test_a_vendors_refusal_rests_the_vendor_and_not_the_government_host(tmp_path: Path) -> None:
    def refused(url: str) -> None:
        if url.startswith(C):
            raise FetchRefused("blocked", "refused", status=403, host="cms.example.com")

    _, out, _ = _run(tmp_path, {}, _vendor_links(), gate=refused)
    assert stopped_until("cms.example.com", root=tmp_path / "stops")
    assert not stopped_until("health.example.mi.us", root=tmp_path / "stops")
    assert _coverage(out)["sites"]["health.example.mi.us"]["refused"]


def test_a_failed_scoring_step_leaves_the_crawl_to_go_on(tmp_path: Path) -> None:
    links = _settings(join=None, max_pages_per_run=2)
    first, out, _ = _run(tmp_path, SITE_A, links)
    inventory = (out / lf.INVENTORY).read_bytes()

    def broke(url: str, body: bytes, headers: Any) -> bytes:
        raise FetchRefused("http_error", "payment required", status=402)

    config = crawl_jobs.settings_in(tmp_path / "settings")[0]
    lf.score(out, tmp_path / "scores", config, "k", [], post=broke)
    assert (out / lf.INVENTORY).read_bytes() == inventory
    # The scores are uploaded beside the merged inventory, as the workflow does.
    (out / lf.SCORED_CSV).write_bytes((tmp_path / "scores" / lf.SCORED_CSV).read_bytes())
    again, later, _ = _run(tmp_path, SITE_A, links, previous=out, day=27)
    assert again and not set(again) & set(first)
    assert _coverage(later)["sites"]["www.example.gov"]["opened"] == len(first) + len(again)


def test_the_merge_says_how_many_sites_were_not_opened_and_names_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def down(url: str) -> None:
        raise FetchRefused("http_error", "down", status=404)

    _run(tmp_path, SITE_A, _settings(join=None), gate=down)
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("sites not opened"))
    assert line == "sites not opened: 1 (start page failed to load: 1)"
