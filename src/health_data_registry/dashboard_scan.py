"""Find dashboards on michigan.gov health pages, every week, from the sitemap copies already kept.

The weekly sitemap job (`sitemaps.py`) copies michigan.gov's sitemaps into the private sitemaps dataset. This
scan reads those page lists, keeps the health pages named in `control_plane/dashboard_scan.yaml`, opens each
kept page in the browser fetcher, and records Tableau, Power BI and ArcGIS dashboards in the private
source-index dataset. Finding a dashboard never loads it: that still takes a catalog entry and a contract.

Nothing here writes publisher page bodies to git. Tests use fake pages.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from health_data_registry.registry import load_yaml
from health_data_registry.sitemaps import PACE_S, Page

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
