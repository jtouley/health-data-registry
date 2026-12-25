"""export-public's leak check: no private abstract text, whole or as an excerpt, and no link into the private area,
reaches a staged release (#300 PR C). Synthetic text only; nothing is downloaded."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import duckdb
import pytest

from health_data_registry import private, publish
from health_data_registry.registry import Registry, load_registry

SOURCE = "idweek_abstracts"  # a private-tier abstract store of the real catalog
TEXT = (
    "Background: we followed a synthetic cohort of adults with recurrent urinary infections across three "
    "clinics and report how often   carbapenem-resistant isolates (β-lactamase) appeared over two years."
)
SHORT = "A synthetic finding of forty-odd characters"  # between MIN_LEAK_CHARS and LEAK_WINDOW
CC0 = "https://creativecommons.org/publicdomain/zero/1.0/"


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


def leak(name: str) -> str:
    return (
        f"{name} holds abstract text from {SOURCE}, a private-tier source, so the release was stopped. Find the "
        "step that wrote it into the staged file, then run export-public again"
    )


def test_a_whole_text_or_an_excerpt_is_a_leak_whatever_its_case_punctuation_or_spacing(
    tmp_path: Path, registry: Registry
) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(private.area(lake, SOURCE), [{"abstract_text": TEXT}, {"abstract_text": SHORT}])
    staged(out, "README.md", "An unrelated card about syphilis rates in counties.")
    assert publish.private_leaks(registry, lake, out) == []
    excerpt = " ".join(TEXT.split()[3:20])
    staged(out, "quoted.md", f'Notes: "{excerpt.upper()}" (quoted)\n')  # quoted, upper case, a quote first
    staged(out, "short.md", f"Finding: {SHORT}.")
    staged(out, "near.md", f"Finding: {SHORT}ish and more")  # not the whole text: no word boundary
    assert publish.private_leaks(registry, lake, out) == [leak("quoted.md"), leak("short.md")]


def test_text_stored_with_its_markup_is_found_with_or_without_it(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    marked = "<jats:p>We found <b>12</b> cases of <jats:italic>C. auris</jats:italic>, p &amp;lt;0.05, in 2023.</jats:p>"
    hold(private.area(lake, SOURCE), [{"abstract_text": marked}])
    staged(out, "read.md", "Notes: We found 12 cases of C. auris, p <0.05, in 2023.")
    staged(out, "sent.md", marked)
    assert publish.private_leaks(registry, lake, out) == [leak("read.md"), leak("sent.md")]


def test_only_the_abstract_text_column_is_searched_so_shared_metadata_never_blocks_a_release(
    tmp_path: Path, registry: Registry
) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(
        private.area(lake, SOURCE),
        [{"abstract_text": None, "abstract_licence": CC0, "journal": "Open Forum Infectious Diseases" * 3}],
    )
    staged(out, "toy/README.md", f"Licence: CC0 ([terms]({CC0})). Open Forum Infectious Diseases" * 3)
    assert publish.private_leaks(registry, lake, out) == []


def test_text_in_json_is_read_decoded(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(private.area(lake, SOURCE), [{"abstract_text": TEXT}])
    out.mkdir()
    (out / "manifest.json").write_text(json.dumps({"sources": {"x": {"note": [TEXT]}}}), encoding="utf-8")
    assert "\\u03b2" in (out / "manifest.json").read_text()  # escaped on disk
    assert publish.private_leaks(registry, lake, out) == [leak("manifest.json")]


def test_text_inside_a_parquet_file_is_read_from_its_cells_nested_ones_too(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(private.area(lake, SOURCE), [{"abstract_text": TEXT}])
    data = out / "toy" / "data" / "toy.parquet"
    data.parent.mkdir(parents=True)
    monkeypatch.setattr(publish, "PARQUET_BATCH", 2)  # read a few rows at a time
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TABLE t AS SELECT range AS n, CASE WHEN range = 4 THEN [?] ELSE ['x'] END AS notes "
            "FROM range(5)",
            [TEXT],
        )
        con.execute("COPY t TO ? (FORMAT parquet, COMPRESSION zstd)", [str(data)])
    finally:
        con.close()
    assert publish.private_leaks(registry, lake, out) == [leak("toy/data/toy.parquet")]


def test_the_hub_cache_counts_as_held_and_nested_private_values_are_searched(
    tmp_path: Path, registry: Registry
) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    hold(private.hub_cache(lake, SOURCE), [{"abstract_text": [TEXT]}])
    staged(out, "README.md", TEXT)
    assert publish.private_leaks(registry, lake, out) == [leak("README.md")]


def test_a_link_into_the_private_area_is_a_leak(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    folder = private.area(lake, SOURCE)
    hold(folder, [{"abstract_text": None}])
    out.mkdir()
    (out / "rows.jsonl").symlink_to(folder / "year=2025.jsonl")
    [problem] = publish.private_leaks(registry, lake, out)
    assert problem.startswith("rows.jsonl links into the private area of the lake (")
    assert problem.endswith("Stage a copy of the public file instead, then run export-public again")


def test_a_damaged_private_store_is_named_not_a_crash(tmp_path: Path, registry: Registry) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    folder = private.area(lake, SOURCE)
    folder.mkdir(parents=True)
    (folder / "year=2025.jsonl").write_text("{not json\n", encoding="utf-8")
    staged(out, "README.md", "card")
    [problem] = publish.private_leaks(registry, lake, out)
    assert problem.startswith(f"{SOURCE}: its private store on this machine couldn't be read")


def test_with_nothing_private_held_it_says_so_and_still_checks_links(
    tmp_path: Path, registry: Registry, caplog: pytest.LogCaptureFixture
) -> None:
    lake, out = tmp_path / "lake", tmp_path / "out"
    staged(out, "README.md", TEXT)
    with caplog.at_level(logging.WARNING, logger="health_data_registry.publish"):
        assert publish.private_leaks(registry, lake, out) == []
    assert "checked only for links into the private area, not for private text" in caplog.text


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
