"""The trial pull (#1293): one fetch of each of the best new links, kept privately with what the file holds.

The top links the screen scored at or above the settings' cut-off, up to the settings' cap, are each asked for
once: with the scan's own browser fetcher (the honest user agent), robots.txt policy, pace and refusal stop, the
jobs' shared record of hosts that refused, government hosts only and a size cap. A link is tried once ever: what
happened is kept in ``links/latest/trials.csv``. A dashboard is recorded as found and left to the Tableau tools.
The file, its profile (link_profile.py) and its draft (link_drafts.py) go to the private ops dataset only.
Nothing printed names an address.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from health_data_registry import dashboard_scan as ds
from health_data_registry import discovery, link_drafts, private_settings
from health_data_registry import link_finder as lf
from health_data_registry.access import STOPS_ENV, stopped_until
from health_data_registry.crawl import REFUSALS
from health_data_registry.crawl_jobs import SitePace, keeping_refusals, record_refusal, settings_in
from health_data_registry.fetch import FetchResult
from health_data_registry.link_profile import Profile, Table, file_links, profile
from health_data_registry.registry import is_government_host
from health_data_registry.sitemaps import BrowserRobots, Pace

TRIALS_CSV: Final = lf.LINKS_DIR / "latest" / "trials.csv"
RESERVED: Final = "reserved"
MAX_MINUTES: Final = 60  # the workflow's step allows longer, so the run ends itself first
COLUMNS: Final = ("url", "status", "tried_at", "sha256", "format", "person_level", "rows", "draft", "note")
_SUFFIX: Final = {
    "csv": ".csv",
    "tsv": ".tsv",
    "xlsx": ".xlsx",
    "pdf": ".pdf",
    "html": ".html",
    "json": ".json",
}
_NOT_FETCHED: Final = {
    "dashboard": "a dashboard: found, left to the Tableau tools",
    "image": "no reader for this kind",
    "document": "no reader for this kind",
    "archive": "no reader for this kind",
}
Get = Callable[[str, frozenset[str]], FetchResult]


def candidates(previous: Path, cutoff: float) -> list[dict[str, str]]:
    """Scored links at or above the cut-off that were never tried, the highest score first."""
    tried = {r["url"] for r in discovery.read_csv(previous / TRIALS_CSV)}
    rows = [
        r
        for r in discovery.read_csv(previous / lf.SCORED_CSV)
        if not r.get("rule") and r["url"] not in tried and lf.as_score(r.get(lf.SCORE)) >= cutoff
    ]
    return sorted(rows, key=lambda r: (-lf.as_score(r.get(lf.SCORE)), r["url"]))


def _why_not(row: Mapping[str, str], scan: ds.Config, folders: lf.VendorFolders) -> str:
    """Why this link is recorded without a fetch; empty when it is fetched."""
    host = urlsplit(row["url"]).hostname or ""
    if why := _NOT_FETCHED.get(row.get("kind", "")):
        return why
    if host in scan.skip_hosts or not (is_government_host(host) or folders.holds(row["url"])):
        return "not a government host this job may open"
    return ""


def browser_get(
    max_bytes: int, allow: Callable[[str], bool] | None, folders: lf.VendorFolders | None = None
) -> Get:
    def get(url: str, hosts: frozenset[str]) -> FetchResult:
        from health_data_registry.browser_fetch import browser_fetch

        reach, gate, within = (folders or lf.VendorFolders()).narrow(url, hosts, allow)
        got = browser_fetch(url, allowed_hosts=reach, max_bytes=max_bytes, allow=gate, within=within)
        return got.page

    return get


def _draft(
    out: Path, row: Mapping[str, str], sha256: str, found: Profile, encoding: str, tables: Sequence[Table],
    publisher: str, today: str,
) -> str:  # fmt: skip
    """The draft's id, or empty: only a table the row guard read as population-level is drafted."""
    if found.person_level != "no":
        return ""
    docs = link_drafts.documents(
        found.format, encoding, tables, link=row, publisher=publisher, sha256=sha256, today=today
    )
    if docs is None:
        return ""
    folder = out / lf.LINKS_DIR / "drafts" / link_drafts.draft_id(row["url"], sha256)
    return link_drafts.write_draft(folder, docs)


def _keep(
    out: Path,
    row: Mapping[str, str],
    got: FetchResult,
    scan: ds.Config,
    today: str,
    inside: list[dict[str, str]],
) -> dict[str, Any]:
    """Save the file, its report and its draft; the link's line of trials.csv."""
    words = " ".join([row.get("text", ""), row.get("heading", ""), urlsplit(row["url"]).path])
    found, encoding, tables = profile(got.content, words)
    name = got.sha256 + _SUFFIX.get(found.format, ".bin")
    saved = out / lf.LINKS_DIR / "files" / name
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_bytes(got.content)
    # Kept in the private inventory, cleaned, and never sent to the screen (link_finder.rule_for).
    cleaned = (lf.clean_address(u) for u in file_links(got.content, tables))
    inside.extend({"page_url": row["url"], "url": u} for u in dict.fromkeys(cleaned) if u is not None)
    report = {
        "link": dict(row),
        "file": name,
        "sha256": got.sha256,
        "retrieved_at": got.retrieved_at.isoformat(),
        "content_type": got.content_type,
        **asdict(found),
    }
    ds.write_text(out / lf.LINKS_DIR / "trials" / f"{got.sha256}.json", json.dumps(report, indent=1) + "\n")
    publisher = ds.publisher_for(scan, row["url"]) or (urlsplit(row["url"]).hostname or "")
    draft = _draft(out, row, got.sha256, found, encoding, tables, publisher, today)
    return {
        "url": row["url"], "status": "read", "tried_at": today, "sha256": got.sha256, "format": found.format,
        "person_level": found.person_level, "rows": sum(t["rows"] for t in found.tables), "draft": draft, "note": found.note,
    }  # fmt: skip


def _one(
    line: dict[str, Any],
    run: ds.PageRun,
    fetch: Get,
    out: Path,
    row: Mapping[str, str],
    today: str,
    inside: list[dict[str, str]],
) -> None:
    """Fetch one link and keep what came, into its line of trials.csv."""
    got = run.load(row["url"], row["url"], fetch)
    if got is None:
        line.update(status="refused or not read", note=run.failures[-1].reason)
        return
    try:
        line.update(_keep(out, row, got, run.config, today, inside))
    except Exception as e:  # one file that can't be kept costs only itself
        line.update(status="not kept", note=private_settings.where(e))


def _queue(
    previous: Path, settings: lf.Settings, scan: ds.Config, today: str
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """What is recorded without a fetch, and what is fetched: today's reserved links when there are any."""
    reserved = {
        r["url"]
        for r in discovery.read_csv(previous / TRIALS_CSV)
        if r.get("status") == RESERVED and r.get("tried_at") == today
    }
    if reserved:
        rows = discovery.read_csv(previous / lf.SCORED_CSV)
        return [], [r for r in rows if r["url"] in reserved]
    done: list[dict[str, Any]] = []
    queue: list[dict[str, str]] = []
    folders = lf.VendorFolders.of(settings, scan.skip_hosts)
    for row in candidates(previous, settings.trial.cutoff):
        if why := _why_not(row, scan, folders):
            done.append({"url": row["url"], "status": "not fetched", "tried_at": today, "note": why})
        elif len(queue) < settings.trial.max_per_run:
            queue.append(row)
    return done, queue


def reserve(previous: Path, settings: lf.Settings, scan: ds.Config, today: str) -> int:
    """Take each chosen link's one turn in ``trials.csv`` before anything is fetched, so it can be saved off the
    runner first: a job killed partway never pulls a file twice."""
    done, queue = _queue(previous, settings, scan, today)
    taken = [{"url": r["url"], "status": RESERVED, "tried_at": today} for r in queue]
    before = [
        r for r in discovery.read_csv(previous / TRIALS_CSV) if r["url"] not in {t["url"] for t in taken}
    ]
    lf.write_csv(previous / TRIALS_CSV, COLUMNS, [*before, *done, *taken])
    return len(taken)


def trial(
    previous: Path,
    out: Path,
    settings: lf.Settings,
    scan: ds.Config,
    *,
    stops: Path,
    get: Get,
    robots: BrowserRobots | None,
    pace: Pace,
    today: str,
) -> dict[str, int]:
    """Try the best new links and write ``trials.csv`` after each one, so a run that stops early asks for none of
    them again; the run's counts."""
    done, queue = _queue(previous, settings, scan, today)
    hosts = frozenset(urlsplit(r["url"]).hostname or "" for r in queue)
    run = ds.PageRun(scan, hosts, pace, robots, ds.Checkpoint())
    run.stop_at = run.clock() + MAX_MINUTES * 60
    folders = lf.VendorFolders.of(settings, scan.skip_hosts)
    run.in_folder = folders.holds
    fetch = keeping_refusals(get, stops)
    held = {r["url"] for r in queue}
    before = [r for r in discovery.read_csv(previous / TRIALS_CSV) if r["url"] not in held]
    inside = discovery.read_csv(previous / lf.FILE_LINKS_CSV)
    read = 0

    def save() -> None:
        lf.write_csv(out / TRIALS_CSV, COLUMNS, [*before, *done])
        lf.write_csv(out / lf.FILE_LINKS_CSV, ("page_url", "url"), inside)

    save()
    for row in queue:
        if run.clock() >= run.stop_at:
            break
        url = row["url"]
        # A host that refused isn't asked, and its link keeps its turn: nor the vendor a site's link may lead to.
        reads = folders.reads(url)
        if any(stopped_until(h, root=stops) for h in reads) or reads & run.stopped or not run.may_open(url):
            continue
        # Written before the fetch: a run that dies here has still had this link's one turn.
        line = {"url": url, "status": "tried", "tried_at": today}
        done.append(line)
        save()
        _one(line, run, fetch, out, row, today, inside)
        read += line["status"] == "read"
        save()
    return {
        "links tried": run.loads,
        "read": read,
        "drafts": sum(bool(r.get("draft")) for r in done),  # no count of flagged files: the log is public
        "recorded without a fetch": sum(r["status"] == "not fetched" for r in done),
    }


# -------------------------------------------------------------------------------------------------- the command


def add_arguments(p: Any) -> None:
    p.add_argument("--settings", type=Path, required=True, help="folder with the fetched settings files")
    p.add_argument("--previous", type=Path, required=True, help="local copy of the private source index")
    p.add_argument("--out", type=Path, required=True, help="folder the source-index files are written to")
    p.add_argument("--hosts", type=Path, required=True, help="folder of recorded refusals (host-state)")
    p.add_argument("--reserve", action="store_true", help="only take the chosen links' turns in trials.csv")


def _run(settings: Path, previous: Path, out: Path, hosts: Path) -> dict[str, int]:
    links = lf.load_settings(settings)
    if links is None:
        raise ds.ScanError(f"there is no {private_settings.LINK_FINDER} in the settings folder")
    scan = ds.load_config(settings / private_settings.DASHBOARD_SCAN)
    folders = lf.VendorFolders.of(links, scan.skip_hosts)
    pace = SitePace(scan.pace_s, folders=folders)
    today = datetime.now(UTC).date().isoformat()
    # The hosts of the links this run takes, those --reserve already listed in trials.csv included.
    wanted = frozenset(urlsplit(r["url"]).hostname or "" for r in _queue(previous, links, scan, today)[1])
    wanted = frozenset(
        h for h in wanted if (is_government_host(h) or h in folders.hosts) and h not in scan.skip_hosts
    )
    # robots.txt is obeyed: a found file is not a reviewed source.
    # A site's address may lead into its vendor folder, so that host's robots.txt is readable too.
    reach = wanted | folders.hosts
    read = ds.browser_fetch_page(reach, rendered=False, folders=folders)
    robots = ds.robots_for(reach, frozenset(), read, pace)
    os.environ[STOPS_ENV] = str(hosts)
    REFUSALS.set(partial(record_refusal, hosts))  # a refused robots.txt is recorded too
    return trial(
        previous, out, links, scan, stops=hosts, robots=robots, pace=pace,
        get=browser_get(links.trial.max_bytes, robots.allowed, folders), today=today,
    )  # fmt: skip


def _reserve(settings: Path, previous: Path) -> dict[str, int]:
    links, scan = settings_in(settings)
    return {"links reserved": reserve(previous, links, scan, datetime.now(UTC).date().isoformat())}


def command(settings: Path, previous: Path, out: Path, hosts: Path, only_reserve: bool = False) -> int:
    """``link-trial``: counts only are printed."""
    with private_settings.quiet_logs():
        try:
            counts = _reserve(settings, previous) if only_reserve else _run(settings, previous, out, hosts)
        except (ds.ScanError, private_settings.SettingsUnavailable) as e:
            print(f"::error::{e}", file=sys.stderr)
            return 1
        except Exception as e:  # its message could quote an address or a setting
            print(f"::error::the trial stopped on {private_settings.where(e)}.", file=sys.stderr)
            return 1
    print("; ".join(f"{k}: {v}" for k, v in counts.items()))
    return 0
