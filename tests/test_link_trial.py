"""The trial pull and the file profile (link_trial.py, link_profile.py). Synthetic files only; no request."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import dashboard_scan as ds
from health_data_registry import discovery, fetch
from health_data_registry import link_finder as lf
from health_data_registry import link_trial as lt
from health_data_registry.access import stopped_until
from health_data_registry.crawl import REFUSALS
from health_data_registry.crawl_jobs import record_refusal
from health_data_registry.link_profile import profile
from health_data_registry.site_crawl import Inventory
from health_data_registry.sitemaps import Pace
from tests.scan_settings_helpers import write_settings

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "settings"
ROOT = Path(__file__).resolve().parents[1]
HOST = "https://www.example.gov"
CSV = b"Year,County,Cases,Note\n2024,Alpha,12,\n2024,Beta,*,\n2025,Alpha,9,\n2025,Beta,30,x\n2025,Gamma,4,\n"
PEOPLE = b"Onset Date,Age,Sex,City\n1/2/2025,44,F,Alpha\n"


def test_a_table_is_profiled_as_sent() -> None:
    found, encoding, _ = profile(CSV, "toy counts")
    table = found.tables[0]
    assert (found.format, encoding, found.person_level, table["rows"]) == ("csv", "utf-8", "no", 5)
    assert table["periods"] == {"Year": ["2024", "2025"]}
    assert table["places"] == {"County": ["Alpha", "Beta", "Gamma"]}
    assert table["flags"] == {"Cases": {"*": 1}}
    assert table["blanks"]["Note"] == 4


@pytest.mark.parametrize("content, words", [(PEOPLE, "toy"), (CSV, "Toy line list")])
def test_a_person_level_file_keeps_column_names_only(content: bytes, words: str) -> None:
    found, _, _ = profile(content, words)
    assert found.person_level == "yes"
    assert set(found.tables[0]) == {"name", "columns", "rows"}


@pytest.mark.parametrize(
    "content", [b"%PDF-1.4 broken", b"PK\x03\x04junk", b"<html><p>none</p></html>", b"\x00\x01"]
)
def test_a_file_with_no_readable_table_is_not_checked(content: bytes) -> None:
    assert profile(content, "")[0].person_level == "not checked"


def test_html_and_json_tables_are_read() -> None:
    page = b"<table><tr><th>State</th><th>Cases</th></tr><tr><td>Ohio</td><td>3</td></tr></table>"
    assert profile(page, "")[0].tables[0]["rows"] == 1
    assert profile(b'[{"state": "Ohio", "cases": "3"}]', "")[0].format == "json"


def _scored(folder: Path, rows: list[tuple[str, str, float]]) -> None:
    lf.write_csv(
        folder / lf.SCORED_CSV,
        ["url", "kind", "text", "rule", "holds_data"],
        [{"url": u, "kind": k, "text": "toy", "rule": "", "holds_data": s} for u, k, s in rows],
    )


def _trial(folder: Path, out: Path, get: lt.Get) -> dict[str, int]:
    settings = lf.load_settings(FIXTURES)
    assert settings is not None
    return lt.trial(
        folder, out, settings, ds.load_config(write_settings(folder)), stops=folder / "stops", get=get,
        robots=None, pace=Pace(10, sleep=lambda s: None), today="2026-12-26",
    )  # fmt: skip


def _got(url: str, content: bytes) -> fetch.FetchResult:
    return fetch.FetchResult(
        url, url, 200, content, "text/csv", hashlib.sha256(content).hexdigest(), datetime.now(UTC)
    )


def test_the_best_new_links_are_each_fetched_once(tmp_path: Path) -> None:
    _scored(
        tmp_path,
        [
            (f"{HOST}/a.csv", "csv", 0.95),
            (f"{HOST}/b.csv", "csv", 0.9),
            (f"{HOST}/c.csv", "csv", 0.8),
            (f"{HOST}/low.csv", "csv", 0.2),
            (f"{HOST}/dash", "dashboard", 0.99),
            ("https://files.example.com/x.csv", "csv", 0.99),
        ],
    )
    asked: list[str] = []

    def get(url: str, hosts: frozenset[str]) -> fetch.FetchResult:
        asked.append(url)
        assert hosts == frozenset({"www.example.gov"})
        return _got(url, CSV)

    out = tmp_path / "out"
    counts = _trial(tmp_path, out, get)
    assert asked == [f"{HOST}/a.csv", f"{HOST}/b.csv"]  # the cap is 2
    assert counts["read"] == 2 and counts["recorded without a fetch"] == 2
    rows = {r["url"]: r for r in discovery.read_csv(out / lt.TRIALS_CSV)}
    sha = rows[f"{HOST}/a.csv"]["sha256"]
    assert (out / "links" / "files" / f"{sha}.csv").read_bytes() == CSV
    report = json.loads((out / "links" / "trials" / f"{sha}.json").read_text())
    assert report["tables"][0]["rows"] == 5
    assert rows[f"{HOST}/dash"]["status"] == "not fetched"

    (tmp_path / lt.TRIALS_CSV).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / lt.TRIALS_CSV).write_bytes((out / lt.TRIALS_CSV).read_bytes())
    asked.clear()
    _trial(tmp_path, out, get)
    assert asked == [f"{HOST}/c.csv"]


def test_a_refusal_stops_the_host_and_is_recorded_for_every_job(tmp_path: Path) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95), (f"{HOST}/b.csv", "csv", 0.9)])
    asked: list[str] = []

    def get(url: str, hosts: frozenset[str]) -> fetch.FetchResult:
        asked.append(url)
        raise fetch.FetchRefused("blocked", "refused", status=403)

    _trial(tmp_path, tmp_path / "out", get)
    assert asked == [f"{HOST}/a.csv"]
    assert stopped_until("www.example.gov", root=tmp_path / "stops")
    rows = discovery.read_csv(tmp_path / "out" / lt.TRIALS_CSV)
    assert [r["url"] for r in rows] == [f"{HOST}/a.csv"]  # the other keeps its turn


def test_a_person_level_file_is_kept_flagged_and_never_drafted(tmp_path: Path) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95), (f"{HOST}/b.csv", "csv", 0.9)])
    counts = _trial(
        tmp_path, tmp_path / "out", lambda url, hosts: _got(url, PEOPLE if "a.csv" in url else CSV)
    )
    rows = {r["url"]: r for r in discovery.read_csv(tmp_path / "out" / lt.TRIALS_CSV)}
    assert (rows[f"{HOST}/a.csv"]["person_level"], rows[f"{HOST}/a.csv"]["draft"]) == ("yes", "")
    drafted = rows[f"{HOST}/b.csv"]["draft"]
    assert (tmp_path / "out" / "links" / "drafts" / drafted / "catalog" / f"{drafted}.yaml").is_file()
    assert counts["drafts"] == 1 and "person-level" not in counts


def _folders(tmp_path: Path) -> tuple[Path, Path]:
    settings = tmp_path / "settings"
    settings.mkdir()
    write_settings(settings)
    (settings / "link_finder.yaml").write_bytes((FIXTURES / "link_finder.yaml").read_bytes())
    return settings, tmp_path / "previous"


def _offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``link-trial`` as a command, with no request and no 10-second wait."""
    monkeypatch.setattr(lt, "browser_get", lambda *a: lambda url, hosts: _got(url, CSV))
    # robots.txt is read by the browser too: a fake one, so nothing is requested.
    monkeypatch.setattr(ds, "browser_fetch_page", lambda *a, **k: lambda url, hosts: b"")
    monkeypatch.setattr(lt, "Pace", lambda seconds: Pace(seconds, sleep=lambda s: None))
    monkeypatch.setenv("HDR_HOST_STOPS", str(tmp_path / "hosts"))


def test_the_commands_print_counts_and_never_an_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, previous = _folders(tmp_path)
    _scored(previous, [(f"{HOST}/a.csv", "csv", 0.95)])
    _offline(tmp_path, monkeypatch)
    # No whole catalog loaded three times over.
    monkeypatch.setattr(lf, "load_registry", lambda root: [])
    monkeypatch.delenv(discovery.KEY_ENV, raising=False)
    token = REFUSALS.set(None)
    try:
        assert lt.command(settings, previous, tmp_path / "out", tmp_path / "hosts") == 0
    finally:
        REFUSALS.reset(token)
    settings_read = lf.load_settings(FIXTURES)
    assert settings_read is not None
    config = ds.load_config(write_settings(tmp_path))
    inventory = Inventory(
        settings_read, config, out=previous, previous=None, sitemaps=None, today="2026-12-26"
    )
    inventory.add(lf.Link(f"{HOST}/p", "", "", "toy", f"{HOST}/x", "page"))
    inventory.close()
    assert lf.score_command(ROOT, settings, previous, tmp_path / "scored") == 1  # no key: nothing scored
    said = capsys.readouterr().out
    assert "read: 1" in said and "waiting: 1" in said and "example" not in said
    assert lf.check_command(ROOT, settings, None, None) == 1  # no key: nothing is asked
    (settings / "link_finder.yaml").unlink()
    assert lt.command(settings, previous, tmp_path / "out", tmp_path / "hosts") == 1
    assert lf.score_command(ROOT, settings, previous, tmp_path / "out") == 1


def test_the_links_inside_a_pulled_file_are_kept(tmp_path: Path) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95)])
    inside = b"County,Link\nAlpha,https://www.example.gov/more.pdf\n"
    _trial(tmp_path, tmp_path / "out", lambda url, hosts: _got(url, inside))
    rows = discovery.read_csv(tmp_path / "out" / lf.FILE_LINKS_CSV)
    assert rows == [{"page_url": f"{HOST}/a.csv", "url": f"{HOST}/more.pdf"}]


@pytest.mark.parametrize(
    "content",
    [
        b"Toy case report,2025,,\n" + PEOPLE,
        b"Source:,Toy department\n" + PEOPLE,
        b"Report,2026\nPatient Name,Date of Birth,Sex\nA B,1/2/1980,F\n",
    ],
)
def test_a_title_or_preamble_does_not_hide_a_case_list(content: bytes) -> None:
    assert profile(content, "toy")[0].person_level == "yes"


def test_a_file_not_read_whole_is_not_called_population_level() -> None:
    table = "<table><tr><th>State</th><th>Cases</th></tr><tr><td>Ohio</td><td>3</td></tr></table>"
    assert profile((table * 11).encode(), "")[0].person_level == "not checked"


def test_a_header_under_a_title_is_found() -> None:
    found, _, tables = profile(b"Toy counts,for 2025,,\nYear,County,Cases,Rate\n2025,Alpha,3,1.0\n", "")
    assert tables[0].columns == ["Year", "County", "Cases", "Rate"] and tables[0].header_row == 2
    assert found.person_level == "no"


@pytest.mark.parametrize("content", [PEOPLE, b"County,Link\nAlpha,x\n" * 1 + b"https://[bad,y\n"])
def test_nothing_unsafe_is_taken_out_of_a_file(tmp_path: Path, content: bytes) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95)])
    held = content + b"https://www.example.gov/rec?token=SECRET,https://[::1]/x\n"
    _trial(tmp_path, tmp_path / "out", lambda url, hosts: _got(url, held))
    kept = (tmp_path / "out" / lf.FILE_LINKS_CSV).read_text(encoding="utf-8")
    assert "SECRET" not in kept and "[" not in kept


def test_a_link_found_inside_a_file_is_never_sent(tmp_path: Path) -> None:
    settings = lf.load_settings(FIXTURES)
    assert settings is not None
    link = lf.Link(f"{HOST}/a.csv", "", "", "", f"{HOST}/more.pdf", "pdf")
    rule = lf.rule_for(link, 1, 1, settings, {}, frozenset({f"{HOST}/a.csv"}))
    assert rule == "found inside a file: not sent to the screen"


def test_a_file_that_cannot_be_kept_costs_only_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95), (f"{HOST}/b.csv", "csv", 0.9)])
    keep = lt._keep

    def breaks(out: Path, row: Mapping[str, str], *a: Any) -> dict[str, Any]:
        if row["url"].endswith("a.csv"):
            raise OSError("no room")
        return keep(out, row, *a)

    monkeypatch.setattr(lt, "_keep", breaks)
    _trial(tmp_path, tmp_path / "out", lambda url, hosts: _got(url, CSV))
    rows = {r["url"]: r["status"] for r in discovery.read_csv(tmp_path / "out" / lt.TRIALS_CSV)}
    assert rows == {f"{HOST}/a.csv": "not kept", f"{HOST}/b.csv": "read"}


def test_a_job_killed_mid_trial_never_pulls_the_file_again(tmp_path: Path) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95), (f"{HOST}/b.csv", "csv", 0.9)])
    settings = lf.load_settings(FIXTURES)
    assert settings is not None
    scan = ds.load_config(write_settings(tmp_path))
    assert lt.reserve(tmp_path, settings, scan, "2026-12-26") == 2  # saved off the runner before any fetch
    asked: list[str] = []

    def dies(url: str, hosts: frozenset[str]) -> fetch.FetchResult:
        asked.append(url)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _trial(tmp_path, tmp_path / "out", dies)
    # The next day's job starts from the dataset, which holds the choice and nothing else.
    assert lt.candidates(tmp_path, settings.trial.cutoff) == [] and asked == [f"{HOST}/a.csv"]


def test_a_refusal_rests_a_host_the_whole_wait_a_429_included(tmp_path: Path) -> None:
    record_refusal(tmp_path, "www.example.gov", 429)
    until = stopped_until("www.example.gov", root=tmp_path)
    assert until and datetime.fromisoformat(until) - datetime.now(UTC) > timedelta(days=6)


def test_a_reserved_link_is_fetched_by_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, previous = _folders(tmp_path)
    _scored(previous, [(f"{HOST}/a.csv", "csv", 0.95)])
    hosts: list[frozenset[str]] = []
    robots = ds.robots_for
    monkeypatch.setattr(ds, "robots_for", lambda allowed, *a: hosts.append(allowed) or robots(allowed, *a))
    _offline(tmp_path, monkeypatch)
    token = REFUSALS.set(None)
    try:
        assert lt.command(settings, previous, tmp_path / "out", tmp_path / "hosts", only_reserve=True) == 0
        assert lt.command(settings, previous, tmp_path / "out", tmp_path / "hosts") == 0
    finally:
        REFUSALS.reset(token)
    assert hosts == [frozenset({"www.example.gov"})]
    assert [r["status"] for r in discovery.read_csv(tmp_path / "out" / lt.TRIALS_CSV)] == ["read"]


def test_the_save_script_stops_when_a_dataset_is_not_private(tmp_path: Path) -> None:
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    # A stand-in for uv: it names a dataset, fails the private check, and records any upload.
    uv.write_text(
        '#!/bin/sh\ncase "$*" in *assert-private*) exit 1;; *upload*) touch "$SENT";; *) echo repo;; esac\n'
    )
    uv.chmod(0o755)
    (tmp_path / "run" / "links").mkdir(parents=True)
    (tmp_path / "host-state" / "hosts").mkdir(parents=True)
    env = {
        "PATH": f"{uv.parent}:/usr/bin:/bin", "SENT": str(tmp_path / "sent"), "PART": "1",
        "RUNNER_TEMP": str(tmp_path), "GITHUB_RUN_ID": "1",
    }  # fmt: skip
    (tmp_path / "save.sh").write_bytes((ROOT / "scripts" / "save_crawl_part.sh").read_bytes())
    done = subprocess.run(["/bin/bash", "save.sh"], cwd=tmp_path, env=env, capture_output=True, check=False)
    assert done.returncode != 0 and not (tmp_path / "sent").exists()


def test_a_reserved_link_that_is_never_asked_for_keeps_its_turn(tmp_path: Path) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95)])
    settings = lf.load_settings(FIXTURES)
    assert settings is not None
    lt.reserve(tmp_path, settings, ds.load_config(write_settings(tmp_path)), "2026-12-26")
    record_refusal(tmp_path / "stops", "www.example.gov", 403)
    asked: list[str] = []
    _trial(tmp_path, tmp_path / "out", lambda url, hosts: asked.append(url) or _got(url, CSV))
    assert not asked and discovery.read_csv(tmp_path / "out" / lt.TRIALS_CSV) == []


def _vendor_trial(tmp_path: Path) -> tuple[list[str], dict[str, str]]:
    """A trial whose one site keeps a folder on a vendor's host: what was asked, and each link's line."""
    settings = lf.load_settings(FIXTURES)
    assert settings is not None
    site = settings.sites[0].model_copy(update={"vendor_folder": "cms.example.com/sites/county/"})
    settings = settings.model_copy(update={"sites": [site]})
    asked: list[str] = []

    def get(url: str, hosts: frozenset[str]) -> fetch.FetchResult:
        asked.append(url)
        return _got(url, CSV)

    out = tmp_path / "out"
    lt.trial(
        tmp_path, out, settings, ds.load_config(write_settings(tmp_path)), stops=tmp_path / "stops", get=get,
        robots=None, pace=Pace(10, sleep=lambda s: None), today="2026-12-26",
    )  # fmt: skip
    return asked, {r["url"]: r["status"] for r in discovery.read_csv(out / lt.TRIALS_CSV)}


def test_a_file_in_a_sites_vendor_folder_is_tried_and_the_rest_of_that_host_is_not(tmp_path: Path) -> None:
    held = "https://cms.example.com/sites/county/a.csv"
    other = "https://cms.example.com/sites/other/b.csv"
    _scored(tmp_path, [(held, "csv", 0.95), (other, "csv", 0.9)])
    asked, rows = _vendor_trial(tmp_path)
    assert asked == [held]
    assert rows == {held: "read", other: "not fetched"}


def test_a_resting_vendor_is_not_reached_through_a_sites_own_link(tmp_path: Path) -> None:
    _scored(tmp_path, [(f"{HOST}/a.csv", "csv", 0.95)])
    record_refusal(tmp_path / "stops", "cms.example.com", 403)
    asked, rows = _vendor_trial(tmp_path)
    assert not asked and not rows  # the link keeps its turn
