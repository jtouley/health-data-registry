"""The crawl's jobs after the dashboard scan (#1293): one per group of sites, then one that merges their parts.

A job reads one group (the link settings' ``group`` on each site), so a host has one reader, and keeps its own copy
of the inventory, its refusals and the dashboards it saw. Group 0 is the settings' ``shared_group``: hosts other
scheduled jobs read too, crawled in publisher-reads, in turns short enough that a waiting job is not held for long.
The merge job takes in whatever parts arrived and writes the inventory, the coverage and the dashboard list; a job
that failed costs only its own progress. Nothing printed names an address or a group.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from health_data_registry import dashboard_scan as ds
from health_data_registry import link_finder as lf
from health_data_registry import private_settings
from health_data_registry.access import STOPS_ENV, record_stop, stopped_until
from health_data_registry.crawl import REFUSALS
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import load_registry
from health_data_registry.site_crawl import Inventory
from health_data_registry.sitemaps import BrowserRobots, Pace
from health_data_registry.source_config import Fetching

FOUND: Final = lf.LINKS_DIR / "latest" / "found.json"
# The longest one crawl job asks for pages; the workflow's job timeout leaves setup and upload around it.
MAX_MINUTES: Final = 90


def settings_in(folder: Path) -> tuple[lf.Settings, ds.Config]:
    links = lf.load_settings(folder)
    if links is None:
        raise ds.ScanError(f"there is no {private_settings.LINK_FINDER} in the settings folder")
    return links, ds.load_config(folder / private_settings.DASHBOARD_SCAN)


def group_name(settings: lf.Settings, number: int) -> str:
    """Job numbers are public and group names are not: 0 is the shared group, then the others in order."""
    if number == 0:
        return settings.shared_group
    names = settings.groups()
    return names[number - 1]


def matrix(settings: lf.Settings) -> dict[str, str]:
    """The workflow's outputs: whether the shared group has sites, and the other groups' numbers."""
    joined = settings.join is not None and settings.join.group == settings.shared_group
    shared = joined or any(s.group == settings.shared_group for s in settings.sites)
    return {
        "shared": "true" if shared else "false",
        "groups": json.dumps(list(range(1, len(settings.groups()) + 1))),
    }


def _catalogued_are_shared(settings: lf.Settings, catalogued: frozenset[str]) -> None:
    """A site on a host a catalogued source is read from must be in the shared group: one reader per host."""
    for site in settings.sites:
        vendor = (lf.Folder.parse(site.vendor_folder).host,) if site.vendor_folder else ()
        hosts = frozenset().union(*(lf.variants(h) for h in (site.host, *site.aliases, *vendor)))
        if site.group != settings.shared_group and hosts & catalogued:
            raise ds.ScanError("a site on a catalogued source's host must be in the shared crawl group")


class SitePace(Pace):
    """One pace for a site, under ``www.`` or its bare host, and its vendor's host when it has a folder there."""

    def __init__(self, seconds: float, folders: lf.VendorFolders | None = None, **how: Any) -> None:
        super().__init__(seconds, **how)  # Pace's sleep and clock
        self.folders = folders or lf.VendorFolders()

    def wait(self, url: str) -> None:
        super().wait(lf.bare(self.folders.clock(url)))  # a vendor's www. and bare host share it


def _nothing_asked(url: str, hosts: frozenset[str]) -> bytes:
    raise ds.ScanError("a replay asks for nothing, and this page was not kept")


def kept_page(folder: Path, url: str) -> Path:
    """Where a run by hand keeps ``url``'s text."""
    return folder / hashlib.sha256(url.encode()).hexdigest()


def keeping_pages(fetch: ds.FetchPage, folder: Path) -> ds.FetchPage:
    """For a run by hand: each page read is kept under ``folder``, and a kept one is read from there, not asked for
    again."""

    def one(url: str, hosts: frozenset[str]) -> bytes:
        kept = kept_page(folder, url)
        landed = kept.with_suffix(".url")
        if kept.is_file():
            body = kept.read_bytes()
            return ds.Landed(body, landed.read_text(encoding="utf-8")) if landed.is_file() else body
        body = fetch(url, hosts)
        if lf.is_file(body):  # listed as a file, not kept
            return body
        folder.mkdir(parents=True, exist_ok=True)
        if isinstance(body, ds.Landed):
            ds.write_text(landed, body.final_url)
        part = kept.with_suffix(".tmp")
        part.write_bytes(body)
        part.replace(kept)  # whole or not there: a killed run leaves no half page to reuse
        return body

    return one


def record_refusal(stops: Path, host: str, status: int | None) -> None:
    """A refusal, for every job that reads this host (access.record_stop)."""
    record_stop(stops, host, hours=Fetching().refused_wait_hours, status=status, whole=True)


def keeping_refusals[T](
    get: Callable[[str, frozenset[str]], T], stops: Path
) -> Callable[[str, frozenset[str]], T]:
    def one(url: str, hosts: frozenset[str]) -> T:
        try:
            return get(url, hosts)
        except FetchRefused as e:
            if ds.is_refusal(e):
                record_refusal(stops, e.host or urlsplit(url).hostname or "", e.status)
            raise

    return one


def crawl_part(
    settings: lf.Settings,
    scan: ds.Config,
    *,
    previous: Path,
    out: Path,
    stops: Path,
    number: int,
    minutes: int,
    fetch: ds.FetchPage,
    robots: BrowserRobots | None,
    pace: Pace,
    today: str,
    clock: Callable[[], float] = time.monotonic,
    backlog: bool = False,
    catalogued: frozenset[str] = frozenset(),
    only: Callable[[str], bool] | None = None,
) -> int:
    """One job's share of the crawl, written under ``out``; the pages opened."""
    # With no inventory to go on from (a run by hand), the sites are seeded from their start pages.
    crawling = (previous / lf.INVENTORY).is_file()
    inventory = Inventory(
        settings, scan, out=out, previous=previous, sitemaps=None, today=today, crawling=crawling
    )
    before = found_in(previous)

    def save(run: ds.PageRun) -> None:  # after each page: a killed job loses no dashboard of an opened page
        ds.write_text(out / FOUND, json.dumps([*before, *map(asdict, run.found)]) + "\n")

    run = ds.PageRun(scan, inventory.hosts(), pace, robots, ds.Checkpoint(), save, clock=clock)
    run.stop_at = clock() + min(minutes, MAX_MINUTES) * 60
    run.in_folder = lf.VendorFolders.of(settings, scan.skip_hosts).holds
    name = group_name(settings, number)
    save(run)
    # A host resting after any job's refusal isn't asked, and a host scheduled jobs read is left to the shared
    # group, which takes turns with them.
    run.stopped.update(h for h in inventory.hosts() if stopped_until(h, root=stops))
    if name != settings.shared_group:
        run.stopped.update(catalogued)
    inventory.only = only
    opened = inventory.crawl(run, keeping_refusals(fetch, stops), name, backlog=backlog)
    inventory.close()
    return opened


def found_in(folder: Path) -> list[dict[str, str]]:
    path = folder / FOUND
    if not path.is_file():
        return []
    doc: list[dict[str, str]] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def merge_parts(
    settings: lf.Settings,
    scan: ds.Config,
    *,
    previous: Path,
    parts: Path,
    out: Path,
    registry: Iterable[Any],
    today: str,
) -> dict[str, int]:
    """Take in every part that arrived (``parts/<number>/``): inventory, coverage and dashboards."""
    inventory = Inventory(
        settings, scan, out=out, previous=previous, sitemaps=None, today=today, crawling=True
    )
    found: list[ds.FoundDashboard] = []
    merged = 0
    for folder in sorted(parts.glob("*")):
        if (folder / lf.INVENTORY).is_file():
            inventory.merge(folder / lf.INVENTORY)
            found += [ds.FoundDashboard(**item) for item in found_in(folder)]
            merged += 1
    inventory.write_coverage(out)
    links = inventory.link_count()
    why = inventory.not_opened()
    inventory.close()
    records = ds.merge_index(
        ds.read_index_csv(previous / ds.INDEX_CSV), found, today=today, registry=registry, config=scan
    )
    ds.write_index(out, records, ds.read_failures(previous / ds.INDEX_FAILURES))
    print(not_opened_line(why))
    return {"parts merged": merged, "links on record": links, "dashboards on record": len(records)}


def not_opened_line(why: Mapping[str, int]) -> str:
    """One public line: how many sites couldn't be opened, and why, never which."""
    said = ", ".join(f"{reason}: {count}" for reason, count in sorted(why.items()))
    return f"sites not opened: {sum(why.values())}" + (f" ({said})" if said else "")


# ------------------------------------------------------------------------------------------------- the commands


def add_crawl_arguments(p: Any) -> None:
    p.add_argument("--settings", type=Path, required=True, help="folder with the fetched settings files")
    p.add_argument("--previous", type=Path, required=True, help="the source index as the last job left it")
    p.add_argument("--out", type=Path, required=True, help="folder this job's part is written to")
    p.add_argument("--hosts", type=Path, required=True, help="folder of recorded refusals (host-state)")
    p.add_argument("--group", type=int, required=True, help="0: the shared group; then the others in order")
    p.add_argument("--minutes", type=int, default=MAX_MINUTES, help="how long to ask for pages")
    p.add_argument("--backlog", action="store_true", help="only pages never opened")
    p.add_argument("--pages", type=Path, help="run by hand only: keep each page's text here and reuse it")
    p.add_argument("--replay", action="store_true", help="with --pages: ask for nothing, read the kept pages")


def add_merge_arguments(p: Any) -> None:
    p.add_argument("--settings", type=Path, required=True, help="folder with the fetched settings files")
    p.add_argument("--previous", type=Path, required=True, help="the source index as the scan left it")
    p.add_argument("--parts", type=Path, required=True, help="folder holding each crawl job's part by number")
    p.add_argument("--out", type=Path, required=True, help="folder the source-index files are written to")


def _crawl(root: Path, a: Any) -> str:
    # Page text is publishers' own, kept on the person's machine only: no scheduled job keeps or replays it.
    if (a.pages or a.replay) and os.environ.get("GITHUB_ACTIONS"):
        raise ds.ScanError("--pages and --replay are for a run by hand, not for a scheduled job")
    if a.replay and not a.pages:
        raise ds.ScanError("--replay needs --pages, the folder of kept pages")
    settings, scan = settings_in(a.settings)
    folders = lf.VendorFolders.of(settings, scan.skip_hosts)
    sleep = (lambda s: None) if a.replay else time.sleep
    pace = SitePace(scan.pace_s, folders=folders, sleep=sleep)
    # The hosts of the settings' sites and of those that joined.
    with tempfile.TemporaryDirectory() as scratch:  # writes nothing under --out, which may start empty
        probe = Inventory(
            settings, scan, out=Path(scratch), previous=a.previous, sitemaps=None, today="", crawling=True
        )
        allowed = probe.hosts()
        probe.close()
    # robots.txt is obeyed on every host here: a reviewed source's override is for reading its known data, not for
    # going through a site.
    robots = None
    if not a.replay:
        read = ds.browser_fetch_page(allowed, rendered=False, folders=folders)
        robots = ds.robots_for(allowed, frozenset(), read, pace)
    fetch: ds.FetchPage
    if robots is None:
        fetch = _nothing_asked  # a replay has no fetcher at all
    else:
        fetch = ds.browser_fetch_page(allowed, allow=robots.allowed, keep_page=True, folders=folders)
    if a.pages:
        fetch = keeping_pages(fetch, a.pages)
    os.environ[STOPS_ENV] = str(a.hosts)
    REFUSALS.set(partial(record_refusal, a.hosts))  # a refused robots.txt is recorded too
    opened = crawl_part(
        settings, scan, previous=a.previous, out=a.out, stops=a.hosts, number=a.group, minutes=a.minutes,
        fetch=fetch, robots=robots, pace=pace,
        today=datetime.now(UTC).date().isoformat(), backlog=a.backlog, catalogued=load_registry(root).hosts,
        only=(lambda url: kept_page(a.pages, url).is_file()) if a.replay else None,
    )  # fmt: skip
    return f"{opened} page(s) opened"


def _merge(root: Path, a: Any) -> str:
    settings, scan = settings_in(a.settings)
    counts = merge_parts(
        settings, scan, previous=a.previous, parts=a.parts, out=a.out, registry=load_registry(root),
        today=datetime.now(UTC).date().isoformat(),
    )  # fmt: skip
    return "; ".join(f"{k}: {v}" for k, v in counts.items())


def command(root: Path, a: Any) -> int:
    """``link-groups``, ``link-crawl`` and ``link-merge``: counts only are printed."""
    with private_settings.quiet_logs():
        try:
            if a.cmd == "link-groups":
                links = settings_in(a.settings)[0]
                _catalogued_are_shared(links, load_registry(root).hosts)
                said = "\n".join(f"{k}={v}" for k, v in matrix(links).items())
            else:
                said = (_crawl if a.cmd == "link-crawl" else _merge)(root, a)
        except (ds.ScanError, private_settings.SettingsUnavailable) as e:
            print(f"::error::{e}", file=sys.stderr)
            return 1
        except Exception as e:  # its message could quote an address or a setting
            print(f"::error::{a.cmd} stopped on {private_settings.where(e)}.", file=sys.stderr)
            return 1
    print(said)
    return 0
