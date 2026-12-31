"""A load's page files are written inside the lake, not the system's temporary folder, and are gone when it ends (#37).
Synthetic data only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import crawl, handoff
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import Registry
from health_data_registry.store import PAGES_SCRATCH
from tests.conftest import RECORDS, raw_fetch


def _publisher(url: str) -> Any:
    return raw_fetch(url, RECORDS if "offset=0" in url else [])


def _watched(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Each load's page folder, as the reader of its pages is given it."""
    folders: list[Path] = []
    take = crawl._Read.take

    def watched(self: Any, ds: Any, lake: Path, got: Any, tmp: Path) -> None:
        folders.append(tmp)
        take(self, ds, lake, got, tmp)

    monkeypatch.setattr(crawl._Read, "take", watched)
    return folders


@pytest.mark.parametrize("fails", [False, True])
def test_page_files_are_written_in_the_lake_and_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registry: Registry, fails: bool
) -> None:
    folders, lake = _watched(monkeypatch), tmp_path / "new" / "lake"

    def get(url: str) -> Any:
        if fails:
            raise FetchRefused("unreachable", "the publisher did not answer")
        return _publisher(url)

    if fails:
        with pytest.raises(FetchRefused):
            crawl.refresh_dataset(registry.get("toy_cases"), lake, get)
    else:
        crawl.refresh_dataset(registry.get("toy_cases"), lake, get)
    (folder,) = folders
    assert folder.relative_to(lake).parts[0].startswith(PAGES_SCRATCH)
    assert not folder.exists() and not list(lake.glob(f"{PAGES_SCRATCH}*"))


def test_a_folder_a_killed_load_left_is_not_one_of_the_lake_s_files(tmp_path: Path) -> None:
    left = tmp_path / f"{PAGES_SCRATCH}toy_cases-abc" / "page0.ndjson"
    kept = tmp_path / "raw" / "f00"
    for path in (left, kept):
        path.parent.mkdir(parents=True)
        path.write_text("{}\n", encoding="utf-8")
    assert handoff.lake_files(tmp_path) == [kept]
