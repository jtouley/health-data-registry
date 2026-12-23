"""Michigan dashboard scan: the health-page list from sitemap copies. Synthetic sitemaps only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import dashboard_scan as ds
from health_data_registry.sitemaps import Page

ROOT = Path(__file__).resolve().parents[1]

# A synthetic config, so a later config-only pull request that changes a value in
# control_plane/dashboard_scan.yaml never has to change these tests. Only
# test_the_committed_config_loads reads the real file.
SYNTHETIC: dict[str, Any] = {
    "version": 1,
    "sitemap_seeds": ["mdhhs", "emergingdiseases"],
    "page_hosts": ["www.michigan.gov"],
    "path_prefixes": ["/mdhhs/", "/emergingdiseases/"],
    "skip_hosts": ["detroitmi.gov", "www.detroitmi.gov"],
    "pace_s": 10,
    "max_pages_per_run": 3,
    "tableau_hosts": ["mdhhstableau-public.michigan.gov"],
    "powerbi_hosts": ["app.powerbigov.us"],
    "arcgis_hosts": ["www.arcgis.com"],
    "arcgis_host_suffixes": [".maps.arcgis.com"],
}


def _write_config(root: Path, doc: dict[str, Any] | None = None) -> ds.Config:
    path = root / ds.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc or SYNTHETIC), encoding="utf-8")
    return ds.load_config(root)


def _write_copy(
    folder: Path, seed: str, pages: list[tuple[str, str | None]], *, host: str = "www.michigan.gov"
) -> None:
    path = ds.sitemap_copy_path(folder, host, seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"seed": seed, "pages": [{"loc": loc, "lastmod": mod} for loc, mod in pages]}),
        encoding="utf-8",
    )


def test_the_committed_config_loads() -> None:
    config = ds.load_config(ROOT)
    assert "/mdhhs/" in config.path_prefixes and "/emergingdiseases/" in config.path_prefixes
    assert "detroitmi.gov" in config.skip_hosts
    assert "codtableau.detroitmi.gov" in config.tableau_hosts
    assert config.pace_s >= 10


def test_health_pages_keeps_only_the_listed_paths(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    copies = {
        "mdhhs": [
            Page("https://www.michigan.gov/mdhhs/adult-child-immunizations", "2026-12-01"),
            Page("https://www.michigan.gov/som/about", "2026-12-01"),
            Page("https://www.kentcountymi.gov/health", "2026-12-01"),
            Page("https://detroitmi.gov/health", "2026-12-01"),
        ],
        "emergingdiseases": [
            Page("https://www.michigan.gov/emergingdiseases/home", "2026-12-02"),
            Page("https://www.michigan.gov/mdhhs/adult-child-immunizations", "2026-12-03"),
        ],
    }
    pages = ds.health_pages(copies, config)
    assert [p.loc for p in pages] == [
        "https://www.michigan.gov/emergingdiseases/home",
        "https://www.michigan.gov/mdhhs/adult-child-immunizations",
    ]


def test_page_list_reads_the_sitemap_copy_layout(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    folder = tmp_path / "sitemaps-copy"
    _write_copy(
        folder,
        "mdhhs",
        [
            ("https://www.michigan.gov/mdhhs/keep", "a"),
            ("https://www.michigan.gov/budget", "a"),
        ],
    )
    _write_copy(folder, "emergingdiseases", [("https://www.michigan.gov/emergingdiseases/keep", "b")])
    pages = ds.page_list(folder, config)
    assert [p.loc for p in pages] == [
        "https://www.michigan.gov/emergingdiseases/keep",
        "https://www.michigan.gov/mdhhs/keep",
    ]


def test_a_missing_sitemap_copy_stops_with_the_reason(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    with pytest.raises(ds.ScanError, match="missing"):
        ds.page_list(tmp_path / "empty", config)


def test_config_refuses_a_pace_below_the_government_host_floor(tmp_path: Path) -> None:
    bad = dict(SYNTHETIC, pace_s=9)
    with pytest.raises(ds.ScanError, match="pace_s"):
        _write_config(tmp_path, bad)
