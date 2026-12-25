"""The weekly document check, on made-up hosts and files: what it reads, what it leaves alone, what it keeps."""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import document_watch as watcher
from health_data_registry import editions, private_settings
from health_data_registry.fetch import FetchRefused, FetchResult
from health_data_registry.registry import load_registry

NOW = datetime(2031, 3, 5, tzinfo=UTC)
HOST = "health.toyland.gov"
PAGE = f"https://{HOST}/reports"
PDF = f"https://{HOST}/files/weekly.pdf"
SETTINGS = """
version: 1
max_requests_per_run: 50
max_run_minutes: 30
recheck_days: 6
refusals_to_skip_host: 3
document_types: [pdf, xlsx]
skip_hosts: [blocked.toyland.gov]
publisher_hosts: [county.toyland.org]
"""
COLUMNS = ["url", "host", "first_seen", "seen_in", "status", "http", "retrieved_at", "sha256", "content_type"]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


MARKS = "address,page that links to it,person-level (yes / no)\n"


def index_at(folder: Path, *rows: dict[str, str], marked: str = "") -> Path:
    found = folder / "sources" / "2031-01-02" / "found.csv"
    found.parent.mkdir(parents=True)
    found.write_text(MARKS + (f"{marked},,yes\n" if marked else ""))
    path = folder / "sources" / "2031-01-01" / "links.csv"
    path.parent.mkdir(parents=True)
    with path.open("w", newline="") as fh:
        out = csv.DictWriter(fh, COLUMNS)
        out.writeheader()
        out.writerows(rows)
    return folder


def saved(url: str, data: bytes = b"%PDF first", seen_in: str = "") -> dict[str, str]:
    return {"url": url, "status": "saved", "http": "200", "sha256": sha(data), "seen_in": seen_in,
            "retrieved_at": "2031-01-01T00:00:00+00:00", "content_type": "application/pdf"}  # fmt: skip


def plan_of(folder: Path) -> watcher.Plan:
    return watcher.plan(watcher.load_index(folder), watcher.parse_settings(SETTINGS), load_registry())


def publisher(answers: dict[str, bytes | int]) -> Callable[..., FetchResult]:
    def fetch(url: str, **_: Any) -> FetchResult:
        answer = answers[url]
        if isinstance(answer, int):
            raise FetchRefused("http_error", f"status {answer}", status=answer)
        return FetchResult(url, url, 200, answer, "application/pdf", sha(answer), NOW, etag='"v2"')

    return fetch


def run(folder: Path, out: Path, answers: dict[str, bytes | int], now: datetime = NOW) -> watcher.Outcome:
    planned = plan_of(folder)
    held = [r["sha256"] for rs in watcher.load_index(folder).history.values() for r in rs if "sha256" in r]
    store = editions.Editions(out, editions.run_stamp(now), held)
    clock = [0.0]

    def reader(url: str, **kw: Any) -> editions.Read:
        kw["robots"].rules[watcher.host_of(url)] = _allow_all()  # no robots.txt request in a test
        return editions.read(url, fetcher=publisher(answers), **kw)

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    settings = watcher.parse_settings(SETTINGS)
    return watcher.watch(planned, settings, store, now=now, net=editions.Net(reader, sleep, lambda: clock[0]))


def _policy(hosts: frozenset[str], gate: Any = None, sleep: Callable[[float], None] = lambda _: None) -> Any:
    robots = editions.access_policy(hosts, [], budget_s=10, gate=gate, sleep=sleep)
    for host in hosts:
        robots.rules[host] = _allow_all()
    return robots


def _allow_all() -> Any:
    from urllib.robotparser import RobotFileParser

    rules = RobotFileParser()
    rules.parse([])
    return rules


def test_a_new_edition_is_stored_beside_nothing_it_replaces(tmp_path: Path) -> None:
    folder = index_at(tmp_path / "index", saved(PDF))
    out = run(folder, tmp_path / "out", {PDF: b"%PDF second"})
    assert [c["change"] for c in out.changes] == ["new edition"]
    assert (tmp_path / "out" / "raw" / sha(b"%PDF second")).read_bytes() == b"%PDF second"
    assert not (tmp_path / "out" / "raw" / sha(b"%PDF first")).exists()


def test_the_same_bytes_are_not_stored_again(tmp_path: Path) -> None:
    folder = index_at(tmp_path / "index", saved(PDF))
    out = run(folder, tmp_path / "out", {PDF: b"%PDF first"})
    assert out.changes == []
    assert not (tmp_path / "out" / "raw").exists()


def test_a_new_link_on_a_saved_page_is_read_in_the_same_run(tmp_path: Path) -> None:
    folder = index_at(tmp_path / "index", saved(PDF, seen_in=PAGE))
    new = f"https://{HOST}/files/new.pdf"
    html = (
        b'<a href="/files/new.pdf">new</a><a href="https://other.example/x.pdf">x</a><a href="/a.twbx">b</a>'
    )
    out = run(folder, tmp_path / "out", {PDF: b"%PDF first", PAGE: html, new: b"%PDF new"})
    assert [(c["url"], c["change"]) for c in out.changes] == [(new, "new document")]


def test_a_refusal_is_recorded_and_never_asked_again(tmp_path: Path) -> None:
    folder = index_at(tmp_path / "index", saved(PDF))
    out = run(folder, folder / "documents", {PDF: 403})
    assert out.counts["refused"] == 1
    later = plan_of(folder)
    assert later.items == () and later.left_out["refused before"] == 1


def test_a_file_that_is_gone_is_reported_once(tmp_path: Path) -> None:
    folder = index_at(tmp_path / "index", saved(PDF))
    first = run(folder, folder / "documents", {PDF: 404})
    again = run(folder, folder / "documents", {PDF: 404}, now=NOW + timedelta(days=7))
    assert [c["change"] for c in first.changes] == ["gone"]
    assert again.attempted == 1 and again.changes == []


def test_saved_progress_leaves_what_was_just_checked_for_later(tmp_path: Path) -> None:
    folder = index_at(tmp_path / "index", saved(PDF))
    run(folder, folder / "documents", {PDF: b"%PDF first"})
    assert run(folder, folder / "documents", {}, now=NOW + timedelta(days=1)).attempted == 0


def test_a_web_page_in_place_of_a_file_is_not_an_edition(tmp_path: Path) -> None:
    folder = index_at(tmp_path / "index", saved(PDF))
    out = run(folder, tmp_path / "out", {PDF: b"<html>not found</html>"})
    assert out.changes == [] and out.counts == {"failed": 1}


@pytest.mark.parametrize(
    "url",
    [
        f"https://{HOST}/arcgis/rest/services/a/FeatureServer/0.pdf",
        f"https://{HOST}/workbooks/a.twbx",
        "https://cdn.who.int/a.pdf",
        "https://blocked.toyland.gov/a.pdf",
        "https://news.example.com/a.pdf",
        f"http://{HOST}/a.pdf",
    ],
)
def test_addresses_that_are_never_read(tmp_path: Path, url: str) -> None:
    assert plan_of(index_at(tmp_path, saved(url))).items == ()


def test_a_named_publisher_host_is_read(tmp_path: Path) -> None:
    assert len(plan_of(index_at(tmp_path, saved("https://county.toyland.org/a.pdf"))).items) == 1


LINELIST = f"https://{HOST}/files/line%20list.csv"


def test_a_person_level_address_in_the_saved_lists_is_never_requested(tmp_path: Path) -> None:
    planned = plan_of(index_at(tmp_path, saved(LINELIST), saved(PDF), marked=LINELIST))
    assert [i.url for i in planned.items] == [PDF] and planned.left_out == {"marked person-level": 1}


def test_a_person_level_link_on_a_saved_page_is_never_requested(tmp_path: Path) -> None:
    spelled = f"HTTP://{HOST.upper()}/files/LineList.csv"
    folder = index_at(tmp_path / "index", saved(PDF, seen_in=PAGE), marked=spelled)
    html = b'<a href="/files/linelist.csv">data</a><a href="https://[bad">broken</a>'
    out = run(folder, tmp_path / "out", {PDF: b"%PDF first", PAGE: html})  # asking for it would be a KeyError
    assert out.changes == [] and "new link" not in out.counts
    assert "linelist" not in next((tmp_path / "out" / "log").iterdir()).read_text().lower()


def test_a_redirect_to_a_person_level_address_is_never_followed(tmp_path: Path) -> None:
    linelist = f"https://{HOST}/files/linelist.pdf"
    planned = plan_of(index_at(tmp_path, saved(PDF), marked=linelist))
    asked: list[str] = []

    def fetch(url: str, **kw: Any) -> FetchResult:
        asked.append(url)
        assert kw["max_redirects"] == 0
        raise FetchRefused("too_many_redirects", "moved", status=302, location=linelist)

    robots = _policy(planned.hosts, planned.rules.gate)
    got = editions.read(PDF, hosts=planned.hosts, robots=robots, gate=planned.rules.gate, fetcher=fetch)
    assert asked == [PDF] and got.status == "failed" and "person-level" in got.reason


def test_a_host_holding_a_person_level_address_is_never_opened_in_the_browser(tmp_path: Path) -> None:
    row = {**saved(PDF), "content_type": "application/pdf (browser)"}
    assert plan_of(index_at(tmp_path, row, marked=LINELIST)).items == ()


def test_each_redirect_hop_is_checked_and_paced(tmp_path: Path) -> None:
    other = "https://other.toyland.gov/a.pdf"
    blocked = "https://blocked.toyland.gov/a.pdf"
    planned = plan_of(index_at(tmp_path, saved(PDF), saved(other)))
    moves = {PDF: other, other: blocked}
    waited: list[float] = []

    def fetch(url: str, **_: Any) -> FetchResult:
        raise FetchRefused("too_many_redirects", "moved", status=301, location=moves[url])

    robots = _policy(planned.hosts, planned.rules.gate, sleep=waited.append)
    robots.last["other.toyland.gov"] = robots.clock()
    got = editions.read(PDF, hosts=planned.hosts, robots=robots, gate=planned.rules.gate, fetcher=fetch)
    assert got.status == "failed" and "blocked host" in got.reason and waited


def test_robots_skips_are_not_refusals_and_block_no_host(tmp_path: Path) -> None:
    rows = [
        {**saved(f"https://{HOST}/{n}.pdf"), "status": "robots", "http": "", "sha256": ""} for n in range(3)
    ]
    assert len(plan_of(index_at(tmp_path, *rows)).items) == 3


@pytest.mark.parametrize(
    "text",
    [
        "address,page that links to it,person level\nhttps://health.toyland.gov/a.pdf,,no\n",
        MARKS + "https://health.toyland.gov/a.pdf,,Y?\n",
        MARKS + "the line list,,yes\n",
    ],
)
def test_a_person_level_mark_that_cant_be_read_stops_the_run(tmp_path: Path, text: str) -> None:
    folder = index_at(tmp_path, saved(PDF))
    (folder / "sources" / "2031-01-02" / "found.csv").write_text(text)
    with pytest.raises(watcher.WatchError):
        watcher.load_index(folder)


def test_a_malformed_saved_address_does_not_stop_the_run(tmp_path: Path) -> None:
    assert [i.url for i in plan_of(index_at(tmp_path, saved("https://[bad/a.pdf"), saved(PDF))).items] == [
        PDF
    ]


def test_the_catalogs_government_flag_and_pace_apply() -> None:
    declared = SimpleNamespace(host=HOST, government_host=False, min_interval_s=120.0)
    ds: Any = SimpleNamespace(entry=SimpleNamespace(source=declared))
    robots = editions.access_policy(frozenset({HOST, "county.toyland.gov"}), [ds], budget_s=10)
    assert robots.government == {"county.toyland.gov"} and robots.pace_for(HOST) == 120.0


def test_a_host_that_refused_three_times_and_never_answered_since_is_left_alone(tmp_path: Path) -> None:
    refused = [{**saved(f"https://{HOST}/{n}.pdf"), "status": "refused", "sha256": ""} for n in range(3)]
    other = f"https://{HOST}/other.pdf"
    listed = {"url": other, "status": "not tried: site refused 3 in a row"}
    planned = plan_of(index_at(tmp_path, *refused, listed))
    assert planned.items == () and planned.left_out["a blocked host"] == 4


def test_what_waited_longest_goes_first_then_what_a_source_depends_on() -> None:
    def item(url: str, tier: int, checked: datetime | None) -> watcher.Item:
        return watcher.Item(url, "document", tier, checked=checked.isoformat() if checked else None)

    items = [
        item("a", 2, NOW - timedelta(days=20)),
        item("b", 0, NOW - timedelta(days=7)),
        item("c", 2, None),
        item("d", 2, NOW - timedelta(days=7)),
        item("e", 0, NOW - timedelta(days=1)),
    ]
    assert [i.url for i in watcher.due(items, NOW, 6)] == ["c", "a", "b", "d"]


@pytest.mark.parametrize(
    "change",
    [
        ("max_requests_per_run: 50", "max_requests_per_run: 100000"),
        ("refusals_to_skip_host: 3", "refusals_to_skip_host: 9"),
        ("[pdf, xlsx]", "[pdf, twbx]"),
        ("version: 1", "version: 1\npace_s: 1"),
        ("[blocked.toyland.gov]", "['https://blocked.toyland.gov/']"),
    ],
)
def test_settings_cannot_loosen_the_limits(change: tuple[str, str]) -> None:
    with pytest.raises(watcher.WatchError):
        watcher.parse_settings(SETTINGS.replace(*change))


def test_the_run_prints_counts_and_never_an_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = index_at(tmp_path / "index", saved(PDF))
    (tmp_path / private_settings.DOCUMENT_WATCH).write_text(SETTINGS)
    monkeypatch.setenv(private_settings.DIR_ENV, str(tmp_path))
    monkeypatch.setattr(watcher.editions, "read", lambda url, **_: editions.Read("refused", http=403))
    code = watcher.main(["--index", str(folder), "--out", str(tmp_path / "out")])
    said = capsys.readouterr()
    assert code == 1 and "nothing could be read" in said.err
    assert "toyland" not in said.out + said.err


def test_without_settings_the_run_stops_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(private_settings.DIR_ENV, str(tmp_path))
    code = watcher.main(["--index", str(tmp_path), "--out", str(tmp_path / "out")])
    assert code == private_settings.SETTINGS_FAILED
    assert "document_watch.yaml" in capsys.readouterr().err


def test_a_304_keeps_the_edition_held() -> None:
    robots = _policy(frozenset({HOST}))
    got = editions.read(
        PDF, hosts=frozenset({HOST}), robots=robots, etag='"v1"', fetcher=publisher({PDF: 304})
    )
    assert got.status == "unchanged"


def test_a_log_line_cut_short_is_left_out(tmp_path: Path) -> None:
    log = tmp_path / "a.ndjson"
    log.write_text(json.dumps({"url": PDF}) + '\n{"url": "ht')
    assert editions.rows([log]) == [{"url": PDF}]
