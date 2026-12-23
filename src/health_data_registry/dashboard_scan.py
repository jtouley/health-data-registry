"""Find dashboards on michigan.gov health pages, every week, from the sitemap copies already kept.

The weekly sitemap job (`sitemaps.py`) copies michigan.gov's sitemaps into the private sitemaps dataset. This
scan reads those page lists, keeps the health pages named in `control_plane/dashboard_scan.yaml`, opens each
kept page in the browser fetcher, and records Tableau, Power BI and ArcGIS dashboards in the private
source-index dataset. Finding a dashboard never loads it: that still takes a catalog entry and a contract.

Nothing here writes publisher page bodies to git. Tests use fake pages.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from health_data_registry.access import ScopeRefused, normalise, redact_url
from health_data_registry.adapters.html import PageTooLarge, parse_html
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import load_yaml
from health_data_registry.sitemaps import PACE_S, BrowserRobots, Pace, Page

CONFIG_PATH: Final = Path("control_plane/dashboard_scan.yaml")
_KEYS: Final = frozenset(
    {
        "version",
        "sitemap_seeds",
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
    }
)


class ScanError(ValueError):
    """The scan config can't be used, or a sitemap copy it needs is missing."""


@dataclass(frozen=True)
class Config:
    sitemap_seeds: tuple[str, ...]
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


@dataclass(frozen=True)
class ListedPage:
    """One health page from a sitemap copy, ready for the scan."""

    loc: str
    lastmod: str | None
    seed: str


def _strings(value: object, where: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ScanError(f"{CONFIG_PATH}: {where} must list one or more strings.")
    if not all(isinstance(v, str) and v.strip() for v in value):
        raise ScanError(f"{CONFIG_PATH}: {where} must list one or more strings.")
    return tuple(v.strip() for v in value)


def _hosts(value: object, where: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    hosts = _strings(value, where, allow_empty=allow_empty)
    if any("/" in h or h != h.lower() for h in hosts):
        raise ScanError(f"{CONFIG_PATH}: {where} must list lowercase host names.")
    return hosts


def _prefixes(value: object) -> tuple[str, ...]:
    prefixes = _strings(value, "path_prefixes")
    if any(not p.startswith("/") for p in prefixes):
        raise ScanError(f"{CONFIG_PATH}: path_prefixes must start with /.")
    return prefixes


def _pace(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < PACE_S:
        raise ScanError(
            f"{CONFIG_PATH}: pace_s must be a number of at least {PACE_S:g} "
            "(the government-host pace; config may only slow it)."
        )
    return float(value)


def _cap(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ScanError(f"{CONFIG_PATH}: max_pages_per_run must be a whole number of at least 1.")
    return value


def load_config(root: Path) -> Config:
    """The dashboard-scan config, read strictly: a file it can't use stops the run with the reason."""
    try:
        doc = load_yaml((root / CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ScanError(f"{CONFIG_PATH} can't be read ({type(e).__name__}); restore it from main.") from e
    if not isinstance(doc, Mapping) or set(doc) != _KEYS or doc.get("version") != 1:
        raise ScanError(f"{CONFIG_PATH} must be a version 1 file with exactly {', '.join(sorted(_KEYS))}.")
    skip = _hosts(doc["skip_hosts"], "skip_hosts", allow_empty=True)
    return Config(
        sitemap_seeds=_strings(doc["sitemap_seeds"], "sitemap_seeds"),
        page_hosts=_hosts(doc["page_hosts"], "page_hosts"),
        path_prefixes=_prefixes(doc["path_prefixes"]),
        skip_hosts=frozenset(skip),
        pace_s=_pace(doc["pace_s"]),
        max_pages_per_run=_cap(doc["max_pages_per_run"]),
        tableau_hosts=_hosts(doc["tableau_hosts"], "tableau_hosts"),
        tableau_host_suffixes=_strings(doc["tableau_host_suffixes"], "tableau_host_suffixes"),
        powerbi_hosts=_hosts(doc["powerbi_hosts"], "powerbi_hosts"),
        arcgis_hosts=_hosts(doc["arcgis_hosts"], "arcgis_hosts"),
        arcgis_host_suffixes=_strings(doc["arcgis_host_suffixes"], "arcgis_host_suffixes"),
    )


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
    for seed in config.sitemap_seeds:
        for page in copies.get(seed, ()):
            if is_health_page(page.loc, config) and page.loc not in found:
                found[page.loc] = ListedPage(page.loc, page.lastmod, seed)
    return [found[k] for k in sorted(found)]


def page_list(folder: Path, config: Config) -> list[ListedPage]:
    """The health-page list from a local copy of the sitemap dataset. A missing seed copy stops the scan."""
    from health_data_registry.sitemaps import SEEDS

    by_name = {s.name: s for s in SEEDS}
    copies: dict[str, list[Page]] = {}
    for seed in config.sitemap_seeds:
        known = by_name.get(seed)
        if known is None:
            raise ScanError(
                f"{CONFIG_PATH}: sitemap_seeds names {seed!r}, which the sitemap job does not copy"
            )
        copies[seed] = read_sitemap_copy(sitemap_copy_path(folder, known.host, seed))
    return health_pages(copies, config)


CHECKPOINT: Final = "checkpoint.json"
FAILURES: Final = "failures.json"
FOUND: Final = "found.json"
LINK_TAGS: Final = {"a": "href", "iframe": "src", "tableau-viz": "src"}
REFUSAL_CODES: Final = frozenset({"blocked", "http_error"})
FetchPage = Callable[[str, frozenset[str]], bytes]


@dataclass
class Checkpoint:
    """Where the last run stopped: pages opened, and pages that failed with their reason."""

    first_pass_complete: bool = False
    scanned: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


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
    if host not in allowed_hosts or host in config.skip_hosts:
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
    try:
        _wait_turn(page.loc, robots=robots, paced=paced)
        body = fetch(page.loc, frozenset({host}))
        run.found.extend(dashboards_on(body, page.loc, config))
    except Exception as e:  # noqa: BLE001 - one page's failure is recorded; the run continues
        _note_failure(page, _reason(e), run.checkpoint, run.failures, out=out)
        if isinstance(e, FetchRefused) and _refusal(e):
            run.stopped.add(host)
        run.loads += 1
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
    return ScanResult(run.opened, run.found, run.failures, checkpoint, tuple(sorted(run.stopped)))


def _write_run_files(folder: Path, found: Sequence[FoundDashboard], failures: Sequence[PageFailure]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / FOUND).write_text(json.dumps([f.__dict__ for f in found], indent=1) + "\n", encoding="utf-8")
    (folder / FAILURES).write_text(
        json.dumps([f.__dict__ for f in failures], indent=1) + "\n", encoding="utf-8"
    )


def allowed_scan_hosts(config: Config, *, registry: Any = None) -> frozenset[str]:
    """Page hosts and Tableau tab hosts that a catalog entry or ADR 0013 already allows."""
    from health_data_registry.sitemaps import ADR_0013_HOSTS, catalogued_hosts

    allowed = catalogued_hosts(registry) | ADR_0013_HOSTS
    wanted = frozenset(config.page_hosts) | frozenset(config.tableau_hosts)
    return frozenset(h for h in wanted if h in allowed)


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
