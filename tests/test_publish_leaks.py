"""export-public's leak check: no private-tier text, whole or as an excerpt, and no link into the private area,
reaches a staged release (#300 PR C). Synthetic text only; nothing is downloaded."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import duckdb
import pytest

from health_data_registry import private, publish
from health_data_registry.registry import Registry, load_registry

SOURCE = "idweek_abstracts"  # a private-tier source of the real catalog
TEXT = (
    "Background: we followed a synthetic cohort of adults with recurrent urinary infections across three "
    "clinics and report how often   carbapenem-resistant isolates appeared over two years."
)
MID = "A synthetic session title of forty characters"  # between MIN_LEAK_CHARS and LEAK_WINDOW


@pytest.fixture(scope="module")
def registry() -> Registry:
    return load_registry()


def hold(folder: Path, rows: list[dict[str, object]]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "year=2025.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def staged(out: Path, name: str, text: str) -> Path:
    p = out / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_a_whole_value_or_any_excerpt_of_private_text_is_a_leak(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(
        private.area(lake, SOURCE),
        [{"abstract_text": TEXT, "session_title": MID, "year": 2025, "doi": "10.1/x"}],
    )
    staged(out, "README.md", "An unrelated card about syphilis rates in counties.")
    assert publish.private_leaks(registry, lake, out) == []

    # 64 characters from a word start, with the whitespace changed, is still the text.
    words = TEXT.split()
    excerpt = "\n".join(words[3:16])
    assert len(" ".join(words[3:16])) >= publish.LEAK_WINDOW
    staged(out, "toy/README.md", f"Notes\n{excerpt}\nmore")
    staged(out, "card.md", f"Session: {MID}.")
    assert publish.private_leaks(registry, lake, out) == [
        "card.md holds text from a private-tier source; nothing private is published",
        "toy/README.md holds text from a private-tier source; nothing private is published",
    ]


def test_a_short_value_is_never_searched_for(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(private.area(lake, SOURCE), [{"conference": "IDWeek", "year": 2025, "abstract_number": "577"}])
    staged(out, "README.md", "IDWeek 2025, abstract 577")
    assert publish.private_leaks(registry, lake, out) == []


def test_text_inside_a_parquet_file_is_read_from_its_cells(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(private.area(lake, SOURCE), [{"abstract_text": TEXT}])
    data = out / "toy" / "data" / "toy.parquet"
    data.parent.mkdir(parents=True)
    con = duckdb.connect(":memory:")
    try:
        con.execute("CREATE TABLE t AS SELECT ? AS note, 3 AS n", [TEXT * 20])
        con.execute(f"COPY t TO '{data}' (FORMAT parquet, COMPRESSION zstd)")
    finally:
        con.close()
    assert publish.private_leaks(registry, lake, out) == [
        "toy/data/toy.parquet holds text from a private-tier source; nothing private is published"
    ]


def test_the_hub_cache_counts_as_held_and_nothing_is_downloaded(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(private.hub_cache(lake, SOURCE), [{"abstract_text": TEXT}])
    staged(out, "README.md", TEXT)
    assert publish.private_leaks(registry, lake, out) == [
        "README.md holds text from a private-tier source; nothing private is published"
    ]


def test_a_link_into_the_private_area_is_a_leak(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    folder = private.area(lake, SOURCE)
    hold(folder, [{"year": 2025}])
    out.mkdir()
    (out / "rows.jsonl").symlink_to(folder / "year=2025.jsonl")
    assert publish.private_leaks(registry, lake, out) == [
        "rows.jsonl points into the private area of the lake"
    ]


def test_with_nothing_private_held_it_says_so_and_still_checks_links(
    tmp_path: Path, registry: Registry, caplog: pytest.LogCaptureFixture
) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    staged(out, "README.md", TEXT)
    with caplog.at_level(logging.WARNING, logger="health_data_registry.publish"):
        assert publish.private_leaks(registry, lake, out) == []
    assert "could not be checked against private text" in caplog.text


def test_the_pre_publish_check_runs_it(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Path, Path]] = []
    monkeypatch.setattr(publish, "private_leaks", lambda reg, lake, out: seen.append((lake, out)) or ["leak"])
    out = tmp_path / "out"
    out.mkdir()
    (out / "manifest.json").write_text(json.dumps({"sources": {}}), encoding="utf-8")
    (out / "README.md").write_text("---\ntags: []\n---\n", encoding="utf-8")
    monkeypatch.setattr(publish, "public_sources", lambda reg: [])
    assert publish.check_release(registry, tmp_path / "lake", out) == ["leak"]
    assert seen == [(tmp_path / "lake", out)]
