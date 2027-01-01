"""Find dashboards on health pages, every week, from the sitemap copies already kept.

The weekly sitemap job (`sitemaps.py`) copies sitemaps to a private dataset. This scan reads those page lists,
keeps the health pages the private settings file names, opens each in the browser fetcher and records the
Tableau, Power BI and ArcGIS dashboards it finds in the private source-index dataset. Finding a dashboard never
loads it: that still takes a catalog entry and a contract.

`dashboard-scan` requires `--settings DIR`, a folder holding dashboard_scan.yaml as `private_settings.py`
fetches it, and reads every address and publisher name from that file. A missing or unusable file stops the run;
the code never falls back to addresses of its own. Fixed here, and only ever
tightened by settings: HTTPS only, government hosts only, at least 10 s between page loads, at most MAX_PAGES
page loads and MAX_RUN_S seconds a run. A refusal or challenge page is final for that host in that run.
robots.txt is obeyed, except on a host a catalog entry records as a reviewed government host, where a disallow is
not followed (ADR 0016's government-host policy). A Crawl-delay is always kept.

The run's log is public, so what it prints never quotes a settings value. Nothing here writes publisher page
bodies to git.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urljoin, urlsplit, urlunsplit

import yaml

from health_data_registry import private_settings
from health_data_registry.access import STOPS_ENV, ScopeRefused, normalise, redact_url
from health_data_registry.adapters.html import PageTooLarge, parse_html
from health_data_registry.adapters.tableau import split_chunks
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import is_government_host, load_yaml
from health_data_registry.sitemaps import PACE_S, BrowserRobots, Pace, Page

if TYPE_CHECKING:
    from health_data_registry.link_finder import VendorFolders
    from health_data_registry.site_crawl import Inventory

_KEYS: Final = frozenset(
    {
        "version",
        "sitemaps",
        "page_hosts",
        "path_prefixes",
        "skip_hosts",
        "pace_s",
        "max_pages_per_run",
        "tableau_hosts",
        "tableau_host_suffixes",
        "powerbi_hosts",
        "arcgis_hosts",
        "arcgis_host_suffixes",
        "publishers",
        "default_publisher",
    }
)
# Bounds no setting can loosen.
MAX_PACE_S: Final = 600.0
MAX_PAGES: Final = 500
MAX_RUN_S: Final = 90 * 60.0  # the workflow's Scan step allows longer, so the run ends itself first


class ScanError(ValueError):
    """The scan config can't be used, or a sitemap copy it needs is missing."""


@dataclass(frozen=True)
class Sitemap:
    """One sitemap copy: its short name, its address, and whether the dashboard scan reads it."""

    name: str
    url: str
    scan: bool

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()


@dataclass(frozen=True)
class Config:
    sitemaps: tuple[Sitemap, ...]
    page_hosts: tuple[str, ...]
    path_prefixes: tuple[str, ...]
    skip_hosts: frozenset[str]
    pace_s: float
    max_pages_per_run: int
    tableau_hosts: tuple[str, ...]
    tableau_host_suffixes: tuple[str, ...]
    powerbi_hosts: tuple[str, ...]
    arcgis_hosts: tuple[str, ...]
    arcgis_host_suffixes: tuple[str, ...]
    publishers: tuple[tuple[str, str], ...]
    default_publisher: str

    @property
    def scan_sitemaps(self) -> tuple[Sitemap, ...]:
        return tuple(item for item in self.sitemaps if item.scan)


@dataclass(frozen=True)
class ListedPage:
    """One health page from a sitemap copy, ready for the scan."""

    loc: str
    lastmod: str | None
    seed: str


def _strings(path: Path, value: object, where: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ScanError(f"{path}: {where} must list one or more strings.")
    if not all(isinstance(v, str) and v.strip() for v in value):
        raise ScanError(f"{path}: {where} must list one or more strings.")
    return tuple(v.strip() for v in value)


def _hosts(path: Path, value: object, where: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    hosts = _strings(path, value, where, allow_empty=allow_empty)
    if any("/" in h or h != h.lower() for h in hosts):
        raise ScanError(f"{path}: {where} must list lowercase host names.")
    return hosts


def _prefixes(path: Path, value: object) -> tuple[str, ...]:
    prefixes = _strings(path, value, "path_prefixes")
    if any(not p.startswith("/") for p in prefixes):
        raise ScanError(f"{path}: path_prefixes must start with /.")
    return prefixes


def _pace(path: Path, value: object) -> float:
    number = isinstance(value, int | float) and not isinstance(value, bool)
    if not number or not math.isfinite(float(str(value))) or not PACE_S <= float(str(value)) <= MAX_PACE_S:
        raise ScanError(
            f"{path}: pace_s must be a number from {PACE_S:g} to {MAX_PACE_S:g} "
            "(the government-host pace; settings may only slow it)."
        )
    return float(str(value))


def _publishers(path: Path, value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list) or not value:
        raise ScanError(f"{path}: publishers must list one or more host and name pairs.")
    out: list[tuple[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"host", "name"}:
            raise ScanError(f"{path}: each publishers entry needs host and name.")
        host, name = item["host"], item["name"]
        if not isinstance(host, str) or not isinstance(name, str) or not host.strip() or not name.strip():
            raise ScanError(f"{path}: each publishers entry needs host and name.")
        host = host.strip()
        if "/" in host or host != host.lower():
            raise ScanError(f"{path}: publishers hosts must be lowercase host names.")
        out.append((host, name.strip()))
    return tuple(out)


def _publisher_name(path: Path, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScanError(f"{path}: default_publisher must be a name.")
    return value.strip()


def publisher_for(config: Config, url: str) -> str:
    """The publisher the settings name for this dashboard's host: a ``publishers`` entry, else the default for a
    department's own Tableau server (``tableau_hosts``). Any other host, such as a shared dashboard service, is
    left unnamed rather than guessed."""
    host = (urlsplit(url).hostname or "").lower()
    matched = ""
    name = config.default_publisher if host in config.tableau_hosts else ""
    for listed, publisher in config.publishers:
        if (host == listed or host.endswith("." + listed)) and len(listed) > len(matched):
            matched = listed
            name = publisher
    return name


def _cap(path: Path, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PAGES:
        raise ScanError(f"{path}: max_pages_per_run must be a whole number from 1 to {MAX_PAGES}.")
    return value


def _sitemap(path: Path, item: object, number: int, skip: frozenset[str], seen: set[str]) -> Sitemap:
    where = f"{path}: sitemaps entry {number}"
    if not isinstance(item, Mapping) or set(item) != {"name", "url", "scan"}:
        raise ScanError(f"{where} needs name, url and scan.")
    name, url, scan = item["name"], item["url"], item["scan"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
        raise ScanError(f"{where}: its name must be a short label.")
    if name in seen:
        raise ScanError(f"{where}: its name is listed twice.")
    if not isinstance(url, str) or not isinstance(scan, bool):
        raise ScanError(f"{where} needs an https address and scan true or false.")
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        raise ScanError(f"{where} must be an https address.")
    if host in skip or not is_government_host(host):
        raise ScanError(f"{where} is not on a government host this job may open.")
    seen.add(name)
    return Sitemap(name, url.strip(), scan)


def _sitemaps(path: Path, value: object, skip: frozenset[str]) -> tuple[Sitemap, ...]:
    if not isinstance(value, list) or not value:
        raise ScanError(f"{path}: sitemaps must list one or more entries.")
    seen: set[str] = set()
    return tuple(_sitemap(path, item, number, skip, seen) for number, item in enumerate(value, 1))


def _open_hosts(path: Path, config: Config) -> None:
    for where, hosts in (("page_hosts", config.page_hosts), ("tableau_hosts", config.tableau_hosts)):
        if not all(is_government_host(h) for h in hosts):
            raise ScanError(f"{path}: {where} lists a host that is not a government host.")
    if not config.scan_sitemaps:
        raise ScanError(f"{path}: at least one sitemap must have scan true.")


def load_config(path: Path) -> Config:
    """The scan settings, read strictly. A missing or unusable file stops the run with the reason."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise ScanError(f"the scan settings {path} can't be read ({type(e).__name__}).") from e
    try:
        doc = load_yaml(raw.decode("utf-8"))
    except (UnicodeError, ValueError, yaml.YAMLError) as e:
        raise ScanError(f"the scan settings {path} can't be read ({type(e).__name__}).") from e
    if not isinstance(doc, Mapping) or set(doc) != _KEYS or doc.get("version") != 1:
        raise ScanError(f"{path} must be a version 1 file with exactly {', '.join(sorted(_KEYS))}.")
    skip = frozenset(_hosts(path, doc["skip_hosts"], "skip_hosts", allow_empty=True))
    config = Config(
        sitemaps=_sitemaps(path, doc["sitemaps"], skip),
        page_hosts=_hosts(path, doc["page_hosts"], "page_hosts"),
        path_prefixes=_prefixes(path, doc["path_prefixes"]),
        skip_hosts=skip,
        pace_s=_pace(path, doc["pace_s"]),
        max_pages_per_run=_cap(path, doc["max_pages_per_run"]),
        tableau_hosts=_hosts(path, doc["tableau_hosts"], "tableau_hosts"),
        tableau_host_suffixes=_strings(path, doc["tableau_host_suffixes"], "tableau_host_suffixes"),
        powerbi_hosts=_hosts(path, doc["powerbi_hosts"], "powerbi_hosts"),
        arcgis_hosts=_hosts(path, doc["arcgis_hosts"], "arcgis_hosts"),
        arcgis_host_suffixes=_strings(path, doc["arcgis_host_suffixes"], "arcgis_host_suffixes"),
        publishers=_publishers(path, doc["publishers"]),
        default_publisher=_publisher_name(path, doc["default_publisher"]),
    )
    _open_hosts(path, config)
    return config


def sitemap_copy_path(folder: Path, host: str, seed: str) -> Path:
    """Where the weekly sitemap job writes one seed's latest page list, under a local copy of that dataset."""
    return folder / "sitemaps" / host / seed / "latest.json"


def read_sitemap_copy(path: Path, what: str = "the sitemap copy") -> list[Page]:
    """The pages of one sitemap copy. A missing or unreadable file is a ScanError, never an empty list."""
    if not path.is_file():
        raise ScanError(f"{what} is missing; take this week's sitemaps first")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ScanError(f"{what} can't be read ({type(e).__name__})") from e
    pages = doc.get("pages") if isinstance(doc, Mapping) else None
    if not isinstance(pages, list):
        raise ScanError(f"{what} has no pages list")
    out: list[Page] = []
    for item in pages:
        if not isinstance(item, Mapping) or not str(item.get("loc") or "").strip():
            raise ScanError(f"{what} has a page with no address")
        lastmod = item.get("lastmod")
        out.append(Page(str(item["loc"]).strip(), str(lastmod).strip() if lastmod else None))
    return out


def _health_path(path: str, prefixes: Sequence[str]) -> bool:
    for prefix in prefixes:
        stem = prefix.rstrip("/")
        if path == stem or path.startswith(stem + "/"):
            return True
    return False


def is_health_page(url: str, config: Config) -> bool:
    """True when the address is a health page the scan may open: a listed host, a listed path, not skipped."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host in config.skip_hosts or host not in config.page_hosts:
        return False
    return _health_path(parts.path or "/", config.path_prefixes)


def health_pages(copies: Mapping[str, Sequence[Page]], config: Config) -> list[ListedPage]:
    """Health pages from the sitemap copies, in seed then address order, each address once."""
    found: dict[str, ListedPage] = {}
    for seed in config.scan_sitemaps:
        for page in copies.get(seed.name, ()):
            if is_health_page(page.loc, config) and page.loc not in found:
                found[page.loc] = ListedPage(page.loc, page.lastmod, seed.name)
    return [found[k] for k in sorted(found)]


def page_list(folder: Path, config: Config) -> list[ListedPage]:
    """The health-page list from a local copy of the sitemap dataset. A missing seed copy stops the scan."""
    copies: dict[str, list[Page]] = {}
    for number, seed in enumerate(config.scan_sitemaps, 1):
        path = sitemap_copy_path(folder, seed.host, seed.name)
        copies[seed.name] = read_sitemap_copy(path, f"sitemap copy {number} of the scan's list")
    return health_pages(copies, config)


CHECKPOINT: Final = "checkpoint.json"
LINK_TAGS: Final = {"a": "href", "iframe": "src", "tableau-viz": "src"}
REFUSAL_CODES: Final = frozenset({"blocked", "http_error"})
TABLEAU_DATA: Final = "/bootstrapSession/"
FetchPage = Callable[[str, frozenset[str]], bytes]


@dataclass(frozen=True)
class View:
    """A Tableau view as the browser showed it, and the data answers it asked its server for."""

    html: bytes
    data: tuple[bytes, ...]


FetchView = Callable[[str, frozenset[str]], View]


@dataclass
class Checkpoint:
    """Where the last run stopped: pages opened, failures (the longest-failing first) and the day each Tableau
    workbook's tabs were last listed."""

    scanned: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    tabs_listed: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FoundDashboard:
    page_url: str
    page_title: str
    dashboard_url: str
    platform: str
    tabs: str = ""


@dataclass(frozen=True)
class PageFailure:
    page_url: str
    reason: str


@dataclass
class ScanResult:
    opened: list[str]
    found: list[FoundDashboard]
    failures: list[PageFailure]
    checkpoint: Checkpoint
    stopped_hosts: tuple[str, ...]
    loads: int = 0


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _suffix_match(host: str, suffixes: Sequence[str]) -> bool:
    for suffix in suffixes:
        tail = suffix.lower() if suffix.startswith(".") else f".{suffix.lower()}"
        if host == tail[1:] or host.endswith(tail):
            return True
    return False


def platform_of(url: str, config: Config) -> str | None:
    """tableau, powerbi or arcgis when the address is one of those dashboards; else None."""
    host = _host(url)
    if not host or host in config.skip_hosts:
        return None
    if host in config.tableau_hosts or _suffix_match(host, config.tableau_host_suffixes):
        return "tableau"
    if host in config.powerbi_hosts:
        return "powerbi"
    if host in config.arcgis_hosts or _suffix_match(host, config.arcgis_host_suffixes):
        return "arcgis"
    return None


def page_title(html: bytes | str) -> str:
    """The page's own title, or empty when it has none."""
    try:
        root = parse_html(html)
    except PageTooLarge:
        return ""
    for el in root.iter():
        if el.tag == "title":
            return el.text()
    return ""


def _absolute(href: str, base: str) -> str | None:
    try:
        return normalise(href, base)
    except (ScopeRefused, ValueError):
        return None


def _dashboard(tag: str, raw: str, page_url: str, config: Config) -> tuple[str, str] | None:
    """(address, platform) when this link is a dashboard. The host rules hold for every element. An ArcGIS app
    keeps its ``#/...`` route, which is what names the dashboard."""
    url = _absolute(raw, page_url)
    if url is None:
        return None
    platform = platform_of(url, config)
    if platform is None and tag == "tableau-viz" and _host(url) not in config.skip_hosts:
        platform = "tableau"
    if platform is None:
        return None
    clean = redact_url(url)
    if platform == "arcgis":
        route = re.split(r"[?&]", urlsplit(urljoin(page_url, raw.strip())).fragment)[0]
        if route.startswith("/"):
            clean = f"{clean}#{route}"
    return clean, platform


def dashboards_on(html: bytes | str, page_url: str, config: Config) -> list[FoundDashboard]:
    """Tableau, Power BI and ArcGIS addresses from links, iframes and tableau-viz elements."""
    try:
        root = parse_html(html)
    except PageTooLarge as e:
        raise ScanError(str(e)) from e
    title = page_title(html)
    found: dict[str, FoundDashboard] = {}
    for el in root.iter():
        attr = LINK_TAGS.get(el.tag)
        raw = el.attrs.get(attr, "") if attr else ""
        hit = _dashboard(el.tag, raw, page_url, config) if raw else None
        if hit is not None:
            found.setdefault(hit[0], FoundDashboard(page_url, title, hit[0], hit[1]))
    return list(found.values())


def read_checkpoint(folder: Path | None) -> Checkpoint:
    path = folder / CHECKPOINT if folder is not None else None
    if path is None or not path.is_file():
        return Checkpoint()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ScanError(f"the scan checkpoint {path} can't be read ({type(e).__name__})") from e
    if not isinstance(doc, Mapping):
        raise ScanError(f"the scan checkpoint {path} is not an object")
    return Checkpoint(
        scanned=_str_map(doc.get("scanned")),
        failed=_str_map(doc.get("failed")),
        tabs_listed=_str_map(doc.get("tabs_listed")),
    )


def _str_map(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def write_text(path: Path, text: str) -> None:
    """Swapped in whole, so a run that is cut off never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    tmp.replace(path)


def _write_json(path: Path, doc: object) -> None:
    write_text(path, json.dumps(doc, indent=1) + "\n")


def write_checkpoint(folder: Path, checkpoint: Checkpoint) -> None:
    _write_json(folder / CHECKPOINT, checkpoint.__dict__)


def _lastmod(page: ListedPage) -> str:
    return page.lastmod or ""


def pages_to_open(pages: Sequence[ListedPage], checkpoint: Checkpoint) -> list[ListedPage]:
    """The queue: pages never tried, then changed pages, then failed ones (the longest-waiting first), so a page
    that keeps failing only gets what is left of the cap."""
    failed = {loc: place for place, loc in enumerate(checkpoint.failed)}
    fresh = [p for p in pages if p.loc not in failed]
    new = [p for p in fresh if p.loc not in checkpoint.scanned]
    changed = [p for p in fresh if checkpoint.scanned.get(p.loc, _lastmod(p)) != _lastmod(p)]
    again = sorted((p for p in pages if p.loc in failed), key=lambda p: failed[p.loc])
    return [*new, *changed, *again]


def is_refusal(err: BaseException) -> bool:
    if not isinstance(err, FetchRefused):
        return False
    return err.code == "blocked" or (err.code in REFUSAL_CODES and err.status in {401, 403, 429})


def _reason(err: BaseException) -> str:
    if isinstance(err, FetchRefused):
        return err.message
    return f"{type(err).__name__}: {err}"


@dataclass
class PageRun:
    """One run's state: the limits it keeps, what it did, and ``save``, called after every page load."""

    config: Config
    allowed_hosts: frozenset[str]
    paced: Pace
    robots: BrowserRobots | None
    checkpoint: Checkpoint
    save: Callable[[PageRun], None] | None = None
    clock: Callable[[], float] = time.monotonic
    opened: list[str] = field(default_factory=list)
    found: list[FoundDashboard] = field(default_factory=list)
    failures: list[PageFailure] = field(default_factory=list)
    stopped: set[str] = field(default_factory=set)
    loads: int = 0
    tried: int = 0
    last_code: str | None = None  # the last failure's refusal code, when it was a refusal
    last_status: int | None = None
    last_final: bool = False  # the failure will not change however often it is asked
    last_host: str = ""  # who the last failure came from: after a redirect, not always the host asked
    stop_at: float = 0.0
    links: Inventory | None = None
    # An address on another host that may be opened all the same: one in a site's vendor folder.
    in_folder: Callable[[str], bool] = lambda url: False

    def __post_init__(self) -> None:
        self.stop_at = self.clock() + MAX_RUN_S

    def full(self) -> bool:
        return self.loads >= self.config.max_pages_per_run or self.clock() >= self.stop_at

    def saved(self) -> None:
        if self.save is not None:
            self.save(self)

    def may_open(self, url: str) -> bool:
        """True when the page may be opened; else it is recorded as not opened (and keeps its place)."""
        host = _host(url)
        if host in self.stopped:
            reason = "not opened: the host refused an earlier request this run"
        elif (
            urlsplit(url).scheme != "https"
            or host not in self.allowed_hosts
            or host in self.config.skip_hosts
            or not (is_government_host(host) or self.in_folder(url))
        ):
            reason = f"{host} is not a host this scan may open"
        else:
            return True
        self.tried += 1
        self.failures.append(PageFailure(url, reason))
        return False

    def fail(self, url: str, err: BaseException) -> None:
        reason = _reason(err)
        self.last_code = getattr(err, "code", None)
        self.last_status = getattr(err, "status", None)
        self.last_final = bool(getattr(err, "final", False))
        self.last_host = getattr(err, "host", None) or _host(url)
        self.failures.append(PageFailure(url, reason))
        self.checkpoint.failed.pop(url, None)  # to the back of the line
        self.checkpoint.failed[url] = reason
        if is_refusal(err):
            self.stopped.add(self.last_host)
        self.saved()

    def load(self, url: str, ask: str, fetch: Callable[[str, frozenset[str]], Any]) -> Any:
        """One paced page load (robots.txt first, then the host pace), or None with the reason recorded."""
        self.loads += 1
        self.tried += 1
        try:
            if self.robots is not None:
                self.robots.wait_turn(ask)
            self.paced.wait(ask)
            return fetch(ask, frozenset({_host(url)}))
        except Exception as e:  # one page's failure is recorded; the run continues
            self.fail(url, e)
            return None

    def done(self, url: str) -> None:
        self.checkpoint.failed.pop(url, None)
        self.opened.append(url)

    def open_pages(self, pages: Sequence[ListedPage], fetch: FetchPage) -> None:
        for page in pages_to_open(pages, self.checkpoint):
            if self.full():
                break
            if not self.may_open(page.loc):
                continue
            body = self.load(page.loc, page.loc, fetch)
            if body is None:
                continue
            try:
                self.found.extend(dashboards_on(body, page.loc, self.config))
                if self.links is not None:
                    self.saved()  # its dashboards are on disk before the inventory marks it opened
                    self.links.read(page.loc, body, page.lastmod)
            except Exception as e:  # a page too large to read is recorded; the run continues
                self.fail(page.loc, e)
                continue
            self.checkpoint.scanned[page.loc] = _lastmod(page)
            self.done(page.loc)
            self.saved()


def scan(
    pages: Sequence[ListedPage],
    config: Config,
    *,
    fetch: FetchPage,
    allowed_hosts: frozenset[str],
    robots: BrowserRobots | None,
    previous: Checkpoint | None = None,
    pace: Pace | None = None,
) -> ScanResult:
    """Open queued pages with the browser fetcher: pace, cap, resume, and a reason for every failure."""
    checkpoint = previous or Checkpoint()
    run = PageRun(config, allowed_hosts, pace or Pace(config.pace_s), robots, checkpoint)
    run.open_pages(pages, fetch)
    return ScanResult(run.opened, run.found, run.failures, checkpoint, tuple(sorted(run.stopped)), run.loads)


def allowed_scan_hosts(config: Config) -> frozenset[str]:
    """Page hosts and Tableau tab hosts the settings name, when each is a government host and not skipped."""
    wanted = frozenset(config.page_hosts) | frozenset(config.tableau_hosts)
    return frozenset(h for h in wanted if h not in config.skip_hosts and is_government_host(h))


class Landed(bytes):
    """A page's bytes, with the address it was finally read from after any redirect."""

    final_url: str

    def __new__(cls, body: bytes, final_url: str) -> Landed:
        page = super().__new__(cls, body)
        page.final_url = final_url
        return page


def browser_fetch_page(
    allowed_hosts: frozenset[str],
    *,
    rendered: bool = True,
    allow: Callable[[str], bool] | None = None,
    keep_page: bool = False,
    folders: VendorFolders | None = None,
) -> FetchPage:
    """Open one page with browser_fetch: honest user agent, host allowlist, no other client. ``rendered`` gives
    the document after its scripts ran, so a dashboard a script adds is seen; ``allow`` is robots.txt, asked for
    each of the page's own requests; ``folders`` are the link settings' vendor folders, each opened for its own
    site only."""

    from health_data_registry.link_finder import openable

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        from health_data_registry.browser_fetch import browser_fetch

        if (
            allow is not None
        ):  # read now: a robots.txt asked for inside a load would start a browser within one
            for host in sorted(hosts - {_host(url)}):
                allow(f"https://{host}/")
        reach, gate, within = hosts or allowed_hosts, allow, None
        if folders is not None:
            reach, gate, within = folders.narrow(url, reach, gate)
        got = browser_fetch(
            url,
            allowed_hosts=reach,
            rendered=rendered,
            allow=gate,
            keep_page_on_stray=keep_page,
            opens=openable if keep_page else None,
            within=within,
        )
        if keep_page and got.page.final_url != url:  # the link finder reads links against it
            return Landed(got.page.content, got.page.final_url)
        return got.page.content

    return fetch


def browser_fetch_view(
    allowed_hosts: frozenset[str], *, allow: Callable[[str], bool] | None = None
) -> FetchView:
    """Open one Tableau view and keep the data answers it asks its server for, which name its tabs."""

    def fetch(url: str, hosts: frozenset[str]) -> View:
        from health_data_registry.browser_fetch import browser_fetch

        got = browser_fetch(
            url, allowed_hosts=hosts or allowed_hosts, capture=(TABLEAU_DATA,), rendered=True, allow=allow
        )
        return View(got.page.content, tuple(c.content for c in got.captured))

    return fetch


def reviewed_government_hosts(registry: Any) -> frozenset[str]:
    """The hosts a catalog entry records as a reviewed government host, the only ones where ADR 0016 lets a
    robots.txt disallow go unfollowed (as crawl.py reads them)."""
    return frozenset(d.entry.source.host for d in registry if d.entry.source.government_host)


def robots_for(
    allowed_hosts: frozenset[str], reviewed: frozenset[str], fetch: FetchPage, pace: Pace
) -> BrowserRobots:
    """robots.txt read by the same browser as the pages, at the same pace. Obeyed, except on a ``reviewed``
    government host, where a disallow is recorded and not followed. A Crawl-delay is kept, and a refusal stops
    that host."""

    def read(url: str) -> tuple[bytes, datetime]:
        from health_data_registry.crawl import REFUSALS

        pace.wait(url)
        try:
            return fetch(url, allowed_hosts), datetime.now(UTC)
        except FetchRefused as e:
            # A refused robots.txt is for every job to know, like a refused page (crawl.REFUSALS).
            if is_refusal(e) and (told := REFUSALS.get()) is not None:
                told(e.host or _host(url), e.status)
            raise

    return BrowserRobots(
        allowed_hosts,
        read,
        government_hosts=allowed_hosts & reviewed,
        paced_hosts=allowed_hosts,
        sleep=pace.sleep,
        clock=pace.clock,
    )


INDEX_DIR: Final = Path("dashboards")
INDEX_CSV: Final = INDEX_DIR / "latest" / "dashboards.csv"
INDEX_FAILURES: Final = INDEX_DIR / "latest" / "failures.json"
INDEX_CHECKPOINT: Final = INDEX_DIR / CHECKPOINT
INDEX_FIELDS: Final = (
    "page_url",
    "page_title",
    "dashboard_url",
    "platform",
    "first_seen",
    "held_by",
    "publisher",
    "workbook",
    "tabs",
)
SETTINGS_USED: Final = INDEX_DIR / "latest" / "settings.json"
ROBOTS_OVERRIDDEN: Final = INDEX_DIR / "latest" / "robots_overridden.json"
_TABLEAU_BOOK: Final = re.compile(r"^(https://[^/]+(?:/t/[^/]+)?/views/[^/?#]+)", re.I)


@dataclass(frozen=True)
class IndexRecord:
    page_url: str
    page_title: str
    dashboard_url: str
    platform: str
    first_seen: str
    held_by: str
    publisher: str
    tabs: str = ""


def bare_url(url: str) -> str:
    """The address without a query or fragment, for Tableau view identity."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def workbook_of(url: str) -> str | None:
    """The Tableau workbook prefix of a view address, or None."""
    match = _TABLEAU_BOOK.match(bare_url(url))
    return match.group(1) if match else None


def recorded_url(url: str, platform: str) -> str:
    """A dashboard's identity: a Tableau view without its query; any other address whole, since its query or
    route is what names the dashboard."""
    return bare_url(url) if platform == "tableau" else url


def _children(node: object) -> list[object]:
    if isinstance(node, Mapping):
        return list(node.values())
    return node if isinstance(node, list) else []


def _listed_sheets(node: object) -> Iterator[str]:
    """The names in this object's own ``sheetsInfo`` list, if it has one."""
    sheets = node.get("sheetsInfo") if isinstance(node, Mapping) else None
    for sheet in sheets if isinstance(sheets, list) else ():
        name = sheet.get("sheet") if isinstance(sheet, Mapping) else None
        if isinstance(name, str) and name.strip():
            yield name.strip()


def _sheet_names(node: object) -> Iterator[str]:
    """Every sheet name in a data answer, wherever it sits; walked without recursion."""
    stack = [node]
    while stack:
        item = stack.pop()
        yield from _listed_sheets(item)
        stack.extend(_children(item))


def tab_names(data: Sequence[bytes]) -> list[str]:
    """The sheets a Tableau view's own data answer lists (its tabs), as the publisher named them."""
    names = dict.fromkeys(n for body in data for chunk in split_chunks(body) for n in _sheet_names(chunk))
    if not names:
        raise ScanError("the dashboard sent no list of its tabs, so they were not listed")
    return list(names)


def tabs_on(
    html: bytes | str, dashboard_url: str, config: Config, page: FoundDashboard
) -> list[FoundDashboard]:
    """The opened view, and every other view of the same workbook the page links to."""
    book = workbook_of(dashboard_url)
    urls = [recorded_url(dashboard_url, "tableau")]
    if book is not None:
        linked = (f.dashboard_url for f in dashboards_on(html, dashboard_url, config))
        urls += [recorded_url(u, "tableau") for u in linked if workbook_of(u) == book]
    title = page.page_title or page_title(html)
    return [FoundDashboard(page.page_url, title, u, "tableau") for u in dict.fromkeys(urls)]


def catalog_holder(url: str, registry: Any, platform: str = "tableau") -> str:
    """The catalog source id that already holds this dashboard, or empty. Outside Tableau the query or route
    is part of which dashboard it is."""
    target = recorded_url(url, platform).rstrip("/")
    host = _host(url)
    for ds in registry:
        entry = ds.entry
        candidates = (entry.source.api_url, entry.source.landing_url)
        if host not in {_host(c) for c in candidates}:
            continue
        for candidate in candidates:
            base = recorded_url(candidate, platform).rstrip("/")
            plain = "?" not in base and "#" not in base
            if target == base or (plain and target.startswith(base + "/")):
                return str(ds.id)
    return ""


def read_index_csv(path: Path) -> list[IndexRecord]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    names = IndexRecord.__dataclass_fields__
    return [
        IndexRecord(**{k: str(row.get(k) or "") for k in names})
        for row in rows
        if str(row.get("dashboard_url") or "").strip()
    ]


def merge_index(
    previous: Sequence[IndexRecord],
    found: Sequence[FoundDashboard],
    *,
    today: str,
    registry: Any,
    config: Config,
) -> list[IndexRecord]:
    """Keep first_seen from the last run; mark dashboards the catalog already holds; name the publisher."""
    by_url = {r.dashboard_url: r for r in previous}
    for item in found:
        url = recorded_url(item.dashboard_url, item.platform)
        old = by_url.get(url)
        by_url[url] = IndexRecord(
            page_url=item.page_url or (old.page_url if old else ""),
            page_title=item.page_title or (old.page_title if old else ""),
            dashboard_url=url,
            platform=item.platform,
            first_seen=old.first_seen if old and old.first_seen else today,
            held_by="",
            publisher="",
            tabs=item.tabs or (old.tabs if old else ""),
        )
    return [
        replace(
            by_url[url],
            held_by=catalog_holder(url, registry, by_url[url].platform),
            publisher=publisher_for(config, url),
        )
        for url in sorted(by_url)
    ]


def read_failures(path: Path) -> list[PageFailure]:
    """The last recorded page failures, or none."""
    if not path.is_file():
        return []
    return [PageFailure(**item) for item in json.loads(path.read_text(encoding="utf-8"))]


def write_index(folder: Path, records: Sequence[IndexRecord], failures: Sequence[PageFailure]) -> None:
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=list(INDEX_FIELDS))
    writer.writeheader()
    for row in records:
        book = workbook_of(row.dashboard_url) if row.platform == "tableau" else None
        writer.writerow({**row.__dict__, "workbook": book or ""})
    write_text(folder / INDEX_CSV, text.getvalue())
    _write_json(folder / INDEX_FAILURES, [f.__dict__ for f in failures])


def _tab_queue(
    records: Sequence[IndexRecord], config: Config, checkpoint: Checkpoint
) -> list[FoundDashboard]:
    """One view per workbook on a Tableau host the settings name: never listed first, then the longest since
    listed (so a tab added later is found), then those that failed."""
    books: dict[str, FoundDashboard] = {}
    for r in sorted(records, key=lambda r: r.dashboard_url):
        book = workbook_of(r.dashboard_url) if r.platform == "tableau" else None
        if book and _host(r.dashboard_url) in config.tableau_hosts:
            books.setdefault(book, FoundDashboard(r.page_url, r.page_title, r.dashboard_url, r.platform))
    failed = {url: place for place, url in enumerate(checkpoint.failed)}

    def order(item: tuple[str, FoundDashboard]) -> tuple[int, str, int]:
        book, found = item
        if found.dashboard_url in failed:
            return 2, "", failed[found.dashboard_url]
        listed = checkpoint.tabs_listed.get(book, "")
        return int(bool(listed)), listed, 0

    return [found for _, found in sorted(books.items(), key=order)]


def list_tableau_tabs(run: PageRun, queue: Sequence[FoundDashboard], fetch: FetchView, today: str) -> None:
    """Open each Tableau workbook and record its tabs. Each load counts toward the run's cap. A workbook counts
    as listed only once its tabs are on the record."""
    for item in queue:
        if run.full():
            break
        url = item.dashboard_url
        if not run.may_open(url):
            continue
        view = run.load(url, f"{url}?:embed=y&:showVizHome=no", fetch)
        if view is None:
            continue
        try:
            linked = tabs_on(view.html, url, run.config, item)
            run.found.extend(linked)
            tabs = "; ".join(tab_names(view.data))
        except Exception as e:  # a dashboard page that can't be read is recorded
            run.fail(url, e)
            continue
        run.found.extend(replace(found, tabs=tabs) for found in linked)
        run.checkpoint.tabs_listed[workbook_of(url) or url] = today
        run.done(url)
        run.saved()


def record_settings(out: Path, source: private_settings.Settings) -> None:
    """Write which settings the run used: the file's sha256 and, when it was fetched, the dataset commit."""
    _write_json(out / SETTINGS_USED, source.record())
    print(f"settings sha256 {source.sha256}, dataset commit {source.revision}")


@dataclass(frozen=True)
class Report:
    """What one weekly run did. ``records`` is the whole index; the counts are this run's."""

    records: list[IndexRecord]
    listed: int
    tried: int
    opened: int
    refused: bool
    links: int | None = None  # None: links aren't recorded

    def summary(self) -> str:
        said = (
            f"{self.opened} of {self.tried} page(s) tried were loaded; "
            f"{len(self.records)} dashboard(s) on record"
        )
        return said if self.links is None else f"{said}; {self.links} link(s) on record"

    def problem(self) -> str:
        """Why the run needs a person, or empty. Never quotes a settings value: the log is public."""
        if not self.listed:
            why = "no page in the sitemap copies matched the scan settings, so nothing was opened"
        elif self.refused:
            why = "a publisher refused the scan or showed a challenge page, so that site was not asked again"
        elif self.tried and not self.opened:
            why = "no page the scan tried could be loaded"
        else:
            return ""
        return f"{why}. The reasons are in the private source index, {INDEX_FAILURES.as_posix()}."


def weekly_run(
    *,
    root: Path,
    settings: Path,
    sitemaps: Path,
    out: Path,
    robots: BrowserRobots | None,
    previous: Path | None = None,
    fetch: FetchPage | None = None,
    fetch_view: FetchView | None = None,
    today: date | None = None,
    registry: Any = None,
    pace: Pace | None = None,
    clock: Callable[[], float] = time.monotonic,
    inventory: Inventory | None = None,
    backlog: bool = False,
) -> Report:
    """One weekly scan: health pages, Tableau tabs, catalog marks, source-index files. Never loads a dashboard.
    The index and then the checkpoint are written after every page, so a run that stops early keeps what it
    found and marks no page as seen whose dashboards are not on the record."""
    if registry is None:
        from health_data_registry.registry import load_registry

        registry = load_registry(root)
    source = private_settings.read(private_settings.DASHBOARD_SCAN, folder=settings)
    config = load_config(settings / private_settings.DASHBOARD_SCAN)
    pages = page_list(sitemaps, config)
    allowed = allowed_scan_hosts(config)
    checkpoint = read_checkpoint(previous / INDEX_DIR if previous is not None else None)
    listed = len(pages)
    if backlog:  # a day between the weekly scans: nothing already opened or failed is asked again
        pages = [p for p in pages if p.loc not in checkpoint.scanned and p.loc not in checkpoint.failed]
    prior = read_index_csv(previous / INDEX_CSV) if previous is not None else []
    left = _left_over(previous)  # dashboards of crawl parts no merge took in
    day = (today or datetime.now(UTC).date()).isoformat()
    links = inventory or open_inventory(
        settings, config, out=out, previous=previous, sitemaps=sitemaps, day=day
    )

    def records(run: PageRun) -> list[IndexRecord]:
        return merge_index(prior, [*left, *run.found], today=day, registry=registry, config=config)

    def save(run: PageRun) -> None:
        write_index(out, records(run), run.failures)
        if run.robots is not None:
            _write_json(out / ROBOTS_OVERRIDDEN, run.robots.overridden)
        write_checkpoint(out / INDEX_DIR, run.checkpoint)

    record_settings(out, source)
    run = PageRun(config, allowed, pace or Pace(config.pace_s), robots, checkpoint, save, clock, links=links)
    run.open_pages(pages, fetch or browser_fetch_page(allowed))
    queue = [] if backlog else _tab_queue(records(run), config, checkpoint)
    list_tableau_tabs(run, queue, fetch_view or browser_fetch_view(allowed), day)
    save(run)
    count = None
    if links is not None:
        links.write_coverage(out)
        count = links.link_count()
        links.close()
    return Report(records(run), listed, run.tried, len(run.opened), bool(run.stopped), count)


def _left_over(previous: Path | None) -> list[FoundDashboard]:
    from health_data_registry.crawl_jobs import found_in
    from health_data_registry.link_finder import LINKS_DIR

    parts = () if previous is None else sorted((previous / LINKS_DIR / "parts").glob("*/*"))
    return [FoundDashboard(**item) for part in parts for item in found_in(part)]


def open_inventory(
    settings: Path, config: Config, *, out: Path, previous: Path | None, sitemaps: Path, day: str
) -> Inventory | None:
    """The link inventory when the link settings are there, else None."""
    from health_data_registry import link_finder
    from health_data_registry.site_crawl import Inventory

    try:
        links = link_finder.load_settings(settings)
    except ScanError as e:  # quotes no setting; the command fails at its end
        print(f"::warning::{e} The dashboard scan runs without it.", file=sys.stderr)
        return None
    if links is None:
        return None
    inventory = Inventory(links, config, out=out, previous=previous, sitemaps=sitemaps, today=day)
    if previous is not None:
        for part in sorted((previous / link_finder.LINKS_DIR / "parts").glob(f"*/*/{link_finder.INVENTORY}")):
            inventory.merge(part)
        inventory.refresh(sitemaps)
    return inventory


def _links_unusable(settings: Path) -> bool:
    from health_data_registry import link_finder

    try:
        link_finder.load_settings(settings)
    except ScanError:
        return True
    return False


def add_arguments(p: Any) -> None:
    p.add_argument(
        "--settings", type=Path, required=True, help="folder holding the fetched dashboard_scan.yaml"
    )
    p.add_argument("--sitemaps", type=Path, required=True, help="local copy of the private sitemaps dataset")
    p.add_argument("--out", type=Path, required=True, help="folder the source-index files are written to")
    p.add_argument("--previous", type=Path, default=None, help="last run's source-index folder, for resume")
    p.add_argument("--backlog", action="store_true", help="only pages never opened, no Tableau tabs")


def _recording[T](get: Callable[[str, frozenset[str]], T]) -> Callable[[str, frozenset[str]], T]:
    """``get``, with a refusal written where the jobs' shared record of refusals is kept (STOPS_ENV), so the jobs
    after this one, and the next run, leave that host alone."""
    from functools import partial

    from health_data_registry.crawl import REFUSALS
    from health_data_registry.crawl_jobs import keeping_refusals, record_refusal

    root = os.environ.get(STOPS_ENV, "").strip()
    if not root:
        return get
    REFUSALS.set(partial(record_refusal, Path(root)))  # a refused robots.txt too
    return keeping_refusals(get, Path(root))


def command(
    root: Path, settings: Path, sitemaps: Path, out: Path, previous: Path | None, backlog: bool = False
) -> int:
    """0 when the scan did its work; 1, with the reason, when it stopped or needs a person."""
    package = logging.getLogger("health_data_registry")
    level = package.level
    package.setLevel(logging.CRITICAL)  # the fetcher's log lines name hosts, and this job's log is public
    try:
        from health_data_registry.registry import load_registry

        registry = load_registry(root)
        config = load_config(settings / private_settings.DASHBOARD_SCAN)
        day = datetime.now(UTC).date().isoformat()
        inventory = open_inventory(settings, config, out=out, previous=previous, sitemaps=sitemaps, day=day)
        allowed = allowed_scan_hosts(config)
        paced = Pace(config.pace_s)
        robots = robots_for(
            allowed,
            reviewed_government_hosts(registry),
            browser_fetch_page(allowed, rendered=False),
            paced,
        )
        report = weekly_run(
            root=root,
            settings=settings,
            sitemaps=sitemaps,
            out=out,
            previous=previous,
            fetch=_recording(browser_fetch_page(allowed, allow=robots.allowed)),
            fetch_view=_recording(browser_fetch_view(allowed, allow=robots.allowed)),
            backlog=backlog,
            registry=registry,
            robots=robots,
            pace=paced,
            inventory=inventory,
        )
    except (ScanError, private_settings.SettingsUnavailable) as e:  # neither quotes a setting
        print(f"::error::{e}", file=sys.stderr)
        return 1
    except Exception as e:  # its message could quote a settings value: only its type and line are printed
        print(f"::error::the scan stopped on {private_settings.where(e)}.", file=sys.stderr)
        return 1
    finally:
        package.setLevel(level)
    print(report.summary())
    if _links_unusable(settings):
        print(f"::error::{private_settings.LINK_FINDER} can't be used.", file=sys.stderr)
        return 1
    if problem := report.problem():
        print(f"::error::{problem}", file=sys.stderr)
        return 1
    return 0
