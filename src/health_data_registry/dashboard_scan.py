"""Find dashboards on health pages, every week, from the sitemap copies already kept.

The weekly sitemap job (`sitemaps.py`) copies the sitemaps named in the private settings file. This scan reads
those page lists, keeps the health pages the same file names, opens each kept page in the browser fetcher, and
records Tableau, Power BI and ArcGIS dashboards in the private source-index dataset. Finding a dashboard never
loads it: that still takes a catalog entry and a contract.

The settings file is not stored in this repository. `dashboard-scan` requires `--settings PATH` and reads every
address and publisher name from that file. A missing or unusable file stops the run. The code never falls back
to addresses of its own. The workflow step that supplies the settings file is a separate change.

Nothing here writes publisher page bodies to git. Tests use fake pages.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit

from health_data_registry.access import ScopeRefused, normalise, redact_url
from health_data_registry.adapters.html import PageTooLarge, parse_html
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import is_government_host, load_yaml
from health_data_registry.sitemaps import PACE_S, BrowserRobots, Pace, Page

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
_COMMIT: Final = re.compile(r"^[0-9a-f]{40}$")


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
    if isinstance(value, bool) or not isinstance(value, int | float) or value < PACE_S:
        raise ScanError(
            f"{path}: pace_s must be a number of at least {PACE_S:g} "
            "(the government-host pace; settings may only slow it)."
        )
    return float(value)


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
    """The publisher named in the settings for this dashboard address's host."""
    host = (urlsplit(url).hostname or "").lower()
    matched = ""
    name = config.default_publisher
    for listed, publisher in config.publishers:
        if (host == listed or host.endswith("." + listed)) and len(listed) > len(matched):
            matched = listed
            name = publisher
    return name


def _cap(path: Path, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ScanError(f"{path}: max_pages_per_run must be a whole number of at least 1.")
    return value


def _sitemap(path: Path, item: object, skip: frozenset[str], seen: set[str]) -> Sitemap:
    if not isinstance(item, Mapping) or set(item) != {"name", "url", "scan"}:
        raise ScanError(f"{path}: each sitemaps entry needs name, url and scan.")
    name, url, scan = item["name"], item["url"], item["scan"]
    if not isinstance(name, str) or not name.strip() or name.strip() != name or " " in name:
        raise ScanError(f"{path}: each sitemap name must be a short label.")
    if name in seen:
        raise ScanError(f"{path}: sitemap name {name!r} is listed twice.")
    if not isinstance(url, str) or not isinstance(scan, bool):
        raise ScanError(f"{path}: sitemap {name} needs an https address and scan true or false.")
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        raise ScanError(f"{path}: sitemap {name} must be an https address.")
    if host in skip or not is_government_host(host):
        raise ScanError(f"{path}: sitemap {name} is not on a government host this job may open.")
    seen.add(name)
    return Sitemap(name, url.strip(), scan)


def _sitemaps(path: Path, value: object, skip: frozenset[str]) -> tuple[Sitemap, ...]:
    if not isinstance(value, list) or not value:
        raise ScanError(f"{path}: sitemaps must list one or more entries.")
    seen: set[str] = set()
    return tuple(_sitemap(path, item, skip, seen) for item in value)


def _open_hosts(path: Path, config: Config) -> None:
    for where, hosts in (("page_hosts", config.page_hosts), ("tableau_hosts", config.tableau_hosts)):
        bad = [h for h in hosts if not is_government_host(h)]
        if bad:
            raise ScanError(f"{path}: {where} lists {bad[0]}, which is not a government host.")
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
    except (UnicodeError, ValueError) as e:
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


def checked_commit(value: str) -> str:
    """The dataset commit the settings were read from: 40 lowercase hex characters."""
    if not _COMMIT.fullmatch(value):
        raise ScanError("the settings commit must be the dataset's 40-character commit id.")
    return value


def settings_digest(path: Path) -> str:
    """sha256 of the settings file as read."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sitemap_copy_path(folder: Path, host: str, seed: str) -> Path:
    """Where the weekly sitemap job writes one seed's latest page list, under a local copy of that dataset."""
    return folder / "sitemaps" / host / seed / "latest.json"


def read_sitemap_copy(path: Path) -> list[Page]:
    """The pages of one sitemap copy. A missing or unreadable file is a ScanError, never an empty list."""
    if not path.is_file():
        raise ScanError(f"the sitemap copy {path} is missing; take this week's sitemaps first")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ScanError(f"the sitemap copy {path} can't be read ({type(e).__name__})") from e
    pages = doc.get("pages") if isinstance(doc, Mapping) else None
    if not isinstance(pages, list):
        raise ScanError(f"the sitemap copy {path} has no pages list")
    out: list[Page] = []
    for item in pages:
        if not isinstance(item, Mapping) or not str(item.get("loc") or "").strip():
            raise ScanError(f"the sitemap copy {path} has a page with no address")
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
    for seed in config.scan_sitemaps:
        copies[seed.name] = read_sitemap_copy(sitemap_copy_path(folder, seed.host, seed.name))
    return health_pages(copies, config)


CHECKPOINT: Final = "checkpoint.json"
FAILURES: Final = "failures.json"
FOUND: Final = "found.json"
LINK_TAGS: Final = {"a": "href", "iframe": "src", "tableau-viz": "src"}
REFUSAL_CODES: Final = frozenset({"blocked", "http_error"})
FetchPage = Callable[[str, frozenset[str]], bytes]


@dataclass
class Checkpoint:
    """Where the last run stopped: pages opened, Tableau workbooks whose tabs were listed, and failures."""

    first_pass_complete: bool = False
    scanned: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    tabs_listed: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FoundDashboard:
    page_url: str
    page_title: str
    dashboard_url: str
    platform: str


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
        if not raw:
            continue
        url = _absolute(raw, page_url)
        if url is None:
            continue
        platform = "tableau" if el.tag == "tableau-viz" else platform_of(url, config)
        if platform is None:
            continue
        clean = redact_url(url)
        found.setdefault(clean, FoundDashboard(page_url, title, clean, platform))
    return list(found.values())


def read_checkpoint(folder: Path | None) -> Checkpoint:
    path = folder / CHECKPOINT if folder is not None else None
    if path is None or not path.is_file():
        return Checkpoint()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ScanError(f"the scan checkpoint {path} can't be read ({type(e).__name__})") from e
    if not isinstance(doc, Mapping):
        raise ScanError(f"the scan checkpoint {path} is not an object")
    return Checkpoint(
        first_pass_complete=bool(doc.get("first_pass_complete")),
        scanned=_str_map(doc.get("scanned")),
        failed=_str_map(doc.get("failed")),
        tabs_listed=_str_map(doc.get("tabs_listed")),
    )


def _str_map(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def write_checkpoint(folder: Path, checkpoint: Checkpoint) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / CHECKPOINT).write_text(
        json.dumps(
            {
                "first_pass_complete": checkpoint.first_pass_complete,
                "scanned": checkpoint.scanned,
                "failed": checkpoint.failed,
                "tabs_listed": checkpoint.tabs_listed,
            },
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )


def _lastmod(page: ListedPage) -> str:
    return page.lastmod or ""


def pages_to_open(pages: Sequence[ListedPage], checkpoint: Checkpoint) -> list[ListedPage]:
    """The queue: remaining first-pass pages, then new, changed and previously failed pages."""
    if not checkpoint.first_pass_complete:
        return [p for p in pages if p.loc not in checkpoint.scanned]
    out: list[ListedPage] = []
    for page in pages:
        seen = checkpoint.scanned.get(page.loc)
        if seen is None or seen != _lastmod(page) or page.loc in checkpoint.failed:
            out.append(page)
    return out


def _refusal(err: FetchRefused) -> bool:
    return err.code == "blocked" or (err.code in REFUSAL_CODES and err.status in {401, 403, 429})


def _reason(err: BaseException) -> str:
    if isinstance(err, FetchRefused):
        return err.message
    return f"{type(err).__name__}: {err}"


def _note_failure(
    page: ListedPage,
    reason: str,
    checkpoint: Checkpoint,
    failures: list[PageFailure],
    *,
    out: Path | None,
) -> None:
    failures.append(PageFailure(page.loc, reason))
    checkpoint.failed[page.loc] = reason
    if out is not None:
        write_checkpoint(out, checkpoint)


def _may_open(
    page: ListedPage, config: Config, allowed_hosts: frozenset[str], stopped: set[str]
) -> str | None:
    """None when the page may be opened; else the reason it is recorded as not opened."""
    host = _host(page.loc)
    if host in stopped:
        return "not opened: the host refused an earlier request this run"
    if (
        urlsplit(page.loc).scheme != "https"
        or host not in allowed_hosts
        or host in config.skip_hosts
        or not is_government_host(host)
    ):
        return f"{host} is not a host this scan may open"
    return None


def _wait_turn(url: str, *, robots: BrowserRobots | None, paced: Pace) -> None:
    """robots.txt first when a policy is given, then the 10 s host pace (ADR 0013). BrowserRobots does not pace."""
    if robots is not None:
        robots.wait_turn(url)
    paced.wait(url)


@dataclass
class _Run:
    opened: list[str]
    found: list[FoundDashboard]
    failures: list[PageFailure]
    stopped: set[str]
    loads: int
    checkpoint: Checkpoint


def _fail_load(page: ListedPage, host: str, err: BaseException, run: _Run, *, out: Path | None) -> None:
    _note_failure(page, _reason(err), run.checkpoint, run.failures, out=out)
    if isinstance(err, FetchRefused) and _refusal(err):
        run.stopped.add(host)
    run.loads += 1


def _load(
    page: ListedPage,
    host: str,
    run: _Run,
    *,
    fetch: FetchPage,
    robots: BrowserRobots | None,
    paced: Pace,
    out: Path | None,
) -> bytes | None:
    try:
        _wait_turn(page.loc, robots=robots, paced=paced)
        return fetch(page.loc, frozenset({host}))
    except Exception as e:  # one page's failure is recorded; the run continues
        _fail_load(page, host, e, run, out=out)
        return None


def _open_page(
    page: ListedPage,
    config: Config,
    run: _Run,
    *,
    fetch: FetchPage,
    robots: BrowserRobots | None,
    paced: Pace,
    out: Path | None,
) -> None:
    host = _host(page.loc)
    body = _load(page, host, run, fetch=fetch, robots=robots, paced=paced, out=out)
    if body is None:
        return
    try:
        run.found.extend(dashboards_on(body, page.loc, config))
    except Exception as e:  # a page too large to read is recorded; the run continues
        _fail_load(page, host, e, run, out=out)
        return
    run.checkpoint.scanned[page.loc] = _lastmod(page)
    run.checkpoint.failed.pop(page.loc, None)
    run.opened.append(page.loc)
    run.loads += 1
    if out is not None:
        write_checkpoint(out, run.checkpoint)


def scan(
    pages: Sequence[ListedPage],
    config: Config,
    *,
    fetch: FetchPage,
    allowed_hosts: frozenset[str],
    previous: Checkpoint | None = None,
    pace: Pace | None = None,
    robots: BrowserRobots | None = None,
    out: Path | None = None,
) -> ScanResult:
    """Open queued pages with the browser fetcher: pace, cap, resume, and a reason for every failure."""
    checkpoint = previous or Checkpoint()
    run = _Run([], [], [], set(), 0, checkpoint)
    paced = pace or Pace(config.pace_s)
    for page in pages_to_open(pages, checkpoint):
        blocked = _may_open(page, config, allowed_hosts, run.stopped)
        if blocked is not None:
            _note_failure(page, blocked, checkpoint, run.failures, out=out)
        elif run.loads >= config.max_pages_per_run:
            break
        else:
            _open_page(page, config, run, fetch=fetch, robots=robots, paced=paced, out=out)
    checkpoint.first_pass_complete = all(p.loc in checkpoint.scanned for p in pages)
    if out is not None:
        write_checkpoint(out, checkpoint)
        _write_run_files(out, run.found, run.failures)
    return ScanResult(run.opened, run.found, run.failures, checkpoint, tuple(sorted(run.stopped)), run.loads)


def _write_run_files(folder: Path, found: Sequence[FoundDashboard], failures: Sequence[PageFailure]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / FOUND).write_text(json.dumps([f.__dict__ for f in found], indent=1) + "\n", encoding="utf-8")
    (folder / FAILURES).write_text(
        json.dumps([f.__dict__ for f in failures], indent=1) + "\n", encoding="utf-8"
    )


def allowed_scan_hosts(config: Config) -> frozenset[str]:
    """Page hosts and Tableau tab hosts the settings name, when each is a government host and not skipped."""
    wanted = frozenset(config.page_hosts) | frozenset(config.tableau_hosts)
    return frozenset(h for h in wanted if h not in config.skip_hosts and is_government_host(h))


def browser_fetch_page(allowed_hosts: frozenset[str]) -> FetchPage:
    """Open one page with browser_fetch: honest user agent, host allowlist, no other client."""

    def fetch(url: str, hosts: frozenset[str]) -> bytes:
        from health_data_registry.browser_fetch import browser_fetch

        return browser_fetch(url, allowed_hosts=hosts or allowed_hosts).page.content

    return fetch


def robots_for(allowed_hosts: frozenset[str], fetch: FetchPage, pace: Pace) -> BrowserRobots:
    """robots.txt read by the same browser as the pages, at the same pace; a refusal stops that host."""

    def read(url: str) -> tuple[bytes, datetime]:
        pace.wait(url)
        return fetch(url, allowed_hosts), datetime.now(UTC)

    return BrowserRobots(allowed_hosts, read, paced_hosts=allowed_hosts)


INDEX_DIR: Final = Path("dashboards")
INDEX_CSV: Final = INDEX_DIR / "latest" / "dashboards.csv"
INDEX_FAILURES: Final = INDEX_DIR / "latest" / "failures.json"
INDEX_CHECKPOINT: Final = INDEX_DIR / "checkpoint.json"
INDEX_FIELDS: Final = (
    "page_url",
    "page_title",
    "dashboard_url",
    "platform",
    "first_seen",
    "held_by",
    "publisher",
)
SETTINGS_USED: Final = INDEX_DIR / "latest" / "settings.json"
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


def bare_url(url: str) -> str:
    """The address without a query or fragment, for Tableau view identity."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def workbook_of(url: str) -> str | None:
    """The Tableau workbook prefix of a view address, or None."""
    match = _TABLEAU_BOOK.match(bare_url(url))
    return match.group(1) if match else None


def recorded_url(url: str, platform: str) -> str:
    return bare_url(url) if platform == "tableau" else url


def tabs_on(
    html: bytes | str, dashboard_url: str, config: Config, page: FoundDashboard
) -> list[FoundDashboard]:
    """Every Tableau tab of this workbook named on the dashboard page; the opened address if none are listed."""
    book = workbook_of(dashboard_url)
    title = page_title(html) or page.page_title
    tabs: dict[str, FoundDashboard] = {}
    if book is not None:
        for found in dashboards_on(html, dashboard_url, config):
            tab_book = workbook_of(found.dashboard_url)
            if tab_book == book:
                clean = recorded_url(found.dashboard_url, "tableau")
                tabs[clean] = FoundDashboard(page.page_url, title, clean, "tableau")
    opened = recorded_url(dashboard_url, "tableau")
    tabs.setdefault(opened, FoundDashboard(page.page_url, title, opened, "tableau"))
    return list(tabs.values())


def catalog_holder(url: str, registry: Any) -> str:
    """The catalog source id that already holds this dashboard, or empty."""
    target = bare_url(url).rstrip("/")
    host = _host(url)
    for ds in registry:
        entry = ds.entry
        if (urlsplit(entry.source.api_url).hostname or "").lower() != host and (
            urlsplit(entry.source.landing_url).hostname or ""
        ).lower() != host:
            continue
        for candidate in (entry.source.api_url, entry.source.landing_url):
            base = bare_url(candidate).rstrip("/")
            if target == base or target.startswith(base + "/"):
                return str(ds.id)
    return ""


def read_index_csv(path: Path) -> list[IndexRecord]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    out: list[IndexRecord] = []
    for row in rows:
        url = str(row.get("dashboard_url") or "").strip()
        if not url:
            continue
        out.append(
            IndexRecord(
                page_url=str(row.get("page_url") or ""),
                page_title=str(row.get("page_title") or ""),
                dashboard_url=url,
                platform=str(row.get("platform") or ""),
                first_seen=str(row.get("first_seen") or ""),
                held_by=str(row.get("held_by") or ""),
                publisher=str(row.get("publisher") or ""),
            )
        )
    return out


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
            held_by=catalog_holder(url, registry),
            publisher=publisher_for(config, url),
        )
    for url, old in list(by_url.items()):
        by_url[url] = IndexRecord(
            old.page_url,
            old.page_title,
            old.dashboard_url,
            old.platform,
            old.first_seen,
            catalog_holder(url, registry),
            publisher_for(config, url),
        )
    return [by_url[k] for k in sorted(by_url)]


def write_index(folder: Path, records: Sequence[IndexRecord], failures: Sequence[PageFailure]) -> None:
    latest = folder / INDEX_DIR / "latest"
    latest.mkdir(parents=True, exist_ok=True)
    with (folder / INDEX_CSV).open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(INDEX_FIELDS))
        writer.writeheader()
        for row in records:
            writer.writerow({k: getattr(row, k) for k in INDEX_FIELDS})
    (folder / INDEX_FAILURES).write_text(
        json.dumps([{"page_url": f.page_url, "reason": f.reason} for f in failures], indent=1) + "\n",
        encoding="utf-8",
    )


def _tab_queue(
    found: Sequence[FoundDashboard], previous: Sequence[IndexRecord], config: Config, checkpoint: Checkpoint
) -> list[FoundDashboard]:
    seen: dict[str, FoundDashboard] = {}
    for item in list(found) + [
        FoundDashboard(r.page_url, r.page_title, r.dashboard_url, r.platform) for r in previous
    ]:
        if item.platform != "tableau":
            continue
        host = _host(item.dashboard_url)
        book = workbook_of(item.dashboard_url)
        if book is None or host not in config.tableau_hosts or book in checkpoint.tabs_listed:
            continue
        seen.setdefault(book, item)
    return [seen[k] for k in sorted(seen)]


def list_tableau_tabs(
    queue: Sequence[FoundDashboard],
    config: Config,
    run: _Run,
    *,
    fetch: FetchPage,
    allowed_hosts: frozenset[str],
    robots: BrowserRobots | None,
    paced: Pace,
    remaining: int,
    out: Path | None,
) -> list[FoundDashboard]:
    """Open each Tableau workbook on a catalogued host and record every tab. Counts toward the run cap."""
    extra: list[FoundDashboard] = []
    for item in queue:
        if run.loads >= remaining:
            break
        url = item.dashboard_url
        page = ListedPage(url, None, "tableau")
        blocked = _may_open(page, config, allowed_hosts, run.stopped)
        if blocked is not None:
            _note_failure(page, blocked, run.checkpoint, run.failures, out=out)
            continue
        host = _host(url)
        body = _load(page, host, run, fetch=fetch, robots=robots, paced=paced, out=out)
        if body is None:
            continue
        try:
            extra.extend(tabs_on(body, url, config, item))
        except Exception as e:  # a dashboard page that can't be read is recorded
            _fail_load(page, host, e, run, out=out)
            continue
        book = workbook_of(url) or url
        run.checkpoint.tabs_listed[book] = "1"
        run.loads += 1
        if out is not None:
            write_checkpoint(out / INDEX_DIR, run.checkpoint)
    return extra


def record_settings(out: Path, settings: Path, commit: str) -> str:
    """Write and return the settings identity: the dataset commit and the file's sha256."""
    digest = settings_digest(settings)
    folder = out / INDEX_DIR / "latest"
    folder.mkdir(parents=True, exist_ok=True)
    (out / SETTINGS_USED).write_text(
        json.dumps({"dataset_commit": commit, "sha256": digest}, indent=1) + "\n", encoding="utf-8"
    )
    print(f"settings commit {commit}")
    print(f"settings sha256 {digest}")
    return digest


def weekly_run(
    *,
    root: Path,
    settings: Path,
    settings_commit: str,
    sitemaps: Path,
    out: Path,
    previous: Path | None = None,
    fetch: FetchPage | None = None,
    today: date | None = None,
    registry: Any = None,
    robots: BrowserRobots | None = None,
    pace: Pace | None = None,
) -> list[IndexRecord]:
    """One weekly scan: health pages, Tableau tabs, catalog marks, source-index files. Never loads a dashboard."""
    if registry is None:
        from health_data_registry.registry import load_registry

        registry = load_registry(root)
    commit = checked_commit(settings_commit)
    config = load_config(settings)
    pages = page_list(sitemaps, config)
    allowed = allowed_scan_hosts(config)
    paced = pace or Pace(config.pace_s)
    opener = fetch or browser_fetch_page(allowed)
    policy = robots
    prev_dir = previous
    checkpoint = read_checkpoint(prev_dir / INDEX_DIR if prev_dir is not None else None)
    prior = read_index_csv(prev_dir / INDEX_CSV) if prev_dir is not None else []
    result = scan(
        pages,
        config,
        fetch=opener,
        allowed_hosts=allowed,
        previous=checkpoint,
        pace=paced,
        robots=policy,
        out=out / INDEX_DIR,
    )
    run = _Run(
        result.opened,
        list(result.found),
        list(result.failures),
        set(result.stopped_hosts),
        result.loads,
        result.checkpoint,
    )
    tabs = list_tableau_tabs(
        _tab_queue(result.found, prior, config, result.checkpoint),
        config,
        run,
        fetch=opener,
        allowed_hosts=allowed,
        robots=policy,
        paced=paced,
        remaining=config.max_pages_per_run,
        out=out,
    )
    day = (today or datetime.now(UTC).date()).isoformat()
    records = merge_index(prior, [*result.found, *tabs], today=day, registry=registry, config=config)
    write_checkpoint(out / INDEX_DIR, result.checkpoint)
    write_index(out, records, run.failures)
    record_settings(out, settings, commit)
    return records


def add_arguments(p: Any) -> None:
    p.add_argument(
        "--settings", type=Path, required=True, help="scan settings downloaded from the private dataset"
    )
    p.add_argument("--settings-commit", required=True, help="dataset commit the settings file was read from")
    p.add_argument("--sitemaps", type=Path, required=True, help="local copy of the private sitemaps dataset")
    p.add_argument("--out", type=Path, required=True, help="folder the source-index files are written to")
    p.add_argument("--previous", type=Path, default=None, help="last run's source-index folder, for resume")


def command(
    root: Path,
    settings: Path,
    settings_commit: str,
    sitemaps: Path,
    out: Path,
    previous: Path | None,
    error: Callable[[str], None],
) -> int:
    try:
        from health_data_registry.registry import load_registry

        registry = load_registry(root)
        commit = checked_commit(settings_commit)
        config = load_config(settings)
        allowed = allowed_scan_hosts(config)
        paced = Pace(config.pace_s)
        fetch = browser_fetch_page(allowed)
        weekly_run(
            root=root,
            settings=settings,
            settings_commit=commit,
            sitemaps=sitemaps,
            out=out,
            previous=previous,
            fetch=fetch,
            registry=registry,
            robots=robots_for(allowed, fetch, paced),
            pace=paced,
        )
    except ScanError as e:
        error(str(e))
        return 1
    return 0
