"""Made-up scan settings for the sitemap and dashboard-scan tests. No real host or page."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

COMMIT = "a" * 40

SETTINGS: dict[str, Any] = {
    "version": 1,
    "sitemaps": [
        {"name": "health", "url": "https://www.example.gov/health/sitemap.xml", "scan": True},
        {"name": "outbreaks", "url": "https://www.example.gov/outbreaks/sitemap.xml", "scan": True},
        {"name": "county", "url": "https://county.example.gov/sitemap.xml", "scan": False},
    ],
    "page_hosts": ["www.example.gov"],
    "path_prefixes": ["/health/", "/outbreaks/"],
    "skip_hosts": ["blocked.example.gov"],
    "pace_s": 10,
    "max_pages_per_run": 3,
    "tableau_hosts": ["tableau.example.gov"],
    "tableau_host_suffixes": [".tableau.example"],
    "powerbi_hosts": ["bi.example.gov"],
    "arcgis_hosts": ["maps.example.gov"],
    "arcgis_host_suffixes": [".maps.example.gov"],
    "publishers": [{"host": "city.example.gov", "name": "Example city health department"}],
    "default_publisher": "Example state health department",
}


def write_settings(folder: Path, doc: dict[str, Any] | None = None) -> Path:
    path = folder / "dashboard_scan.yaml"
    path.write_text(yaml.safe_dump(doc or SETTINGS), encoding="utf-8")
    return path
