"""The pairs the match thresholds are measured on (ADR 0032): made-up stores, offline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from health_data_registry import openalex_sample, private
from health_data_registry.registry import load_registry
from tests.private_store_helpers import a_row

REGISTRY = load_registry(Path(__file__).resolve().parents[1])
WORKS, LOOKUPS = REGISTRY.get("openalex_works"), REGISTRY.get("openalex_lookups")
READ = {"source_url": "https://api.openalex.org/x", "raw_sha256": "a" * 64,
        "retrieved_at": "2026-12-30T00:00:00+00:00"}  # fmt: skip


def _work(n: int, title: str, date: str, author: str = "A1") -> dict[str, Any]:
    who = {"author_position": "first", "raw_author_name": "Ana Example",
           "author": {"id": f"https://openalex.org/{author}"}}  # fmt: skip
    return {"work_id": f"W{n}", "id": f"https://openalex.org/W{n}", "doi": f"https://doi.org/10.9999/w{n}",
            "title": title, "type": "article", "publication_date": date, "publication_year": date[:4],
            "is_retracted": "false", "authorships": json.dumps([who]), **READ}  # fmt: skip


def _lookup(asked: str, ids: list[str]) -> dict[str, Any]:
    return {"asked_id": asked, "works_found": str(len(ids)), "works_unread": "0", "unread": "[]",
            "work_ids": json.dumps(ids), "not_settled": "", **READ}  # fmt: skip


def test_the_candidates_are_counted_and_one_sample_is_kept(tmp_path: Path) -> None:
    works = [
        _work(1, "Synthetic fever in kidney recipients", "2021-01-10"),
        _work(2, "Synthetic fever in kidney recipients", "2022-01-10"),
        _work(3, "Hand washing audit", "2022-03-01"),
    ]
    private.write_rows(tmp_path, WORKS, "part=00", works, complete=True, keyed_partitions=True)
    lookups = [_lookup("doi:10.9999/w1", ["W1"]), _lookup("author:A1@2021", ["W1", "W2", "W3"])]
    private.write_rows(tmp_path, LOOKUPS, "part=0", lookups, complete=True, keyed_partitions=True)
    seed = REGISTRY.get("idweek_abstracts")
    private.write_rows(tmp_path, seed, "year=2025", [a_row("10.9999/w1")], complete=True)
    for empty in ("apic", "bashh", "hivglasgow", "icid", "ipasc", "shea", "stihiv", "stjude"):
        assert not private.partitions(tmp_path, REGISTRY.get(f"{empty}_abstracts"))

    said = openalex_sample.measure(REGISTRY, tmp_path, WORKS, LOOKUPS)
    assert "openalex_works: 1 abstracts have a candidate, 2 candidate pairs" in said
    assert any("title words shared 0.75-1, authors shared 0.75-1: 1" in line for line in said)
    assert any(line.endswith("2 pairs kept to be judged") for line in said)
    assert not any(word in line for line in said for word in ("Synthetic", "Example", "10.9999", "W1"))

    path = private.area(tmp_path, WORKS.id) / openalex_sample.SAMPLE
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert {r["work_id"] for r in rows} == {"W2", "W3"}
    best = next(r for r in rows if r["work_id"] == "W2")
    assert best["meeting"] == "idweek_abstracts" and best["pairs_in_band"] == 1
    assert best["paper_link"] == "https://doi.org/10.9999/w2" and best["paper_people"] == ["Ana Example"]
    assert path.stat().st_mode & 0o077 == 0
    assert (
        "part=" in str(private.partitions(tmp_path, WORKS)) and len(private.partitions(tmp_path, WORKS)) == 1
    )
    before = path.read_bytes()
    again = openalex_sample.measure(REGISTRY, tmp_path, WORKS, LOOKUPS)
    assert path.read_bytes() == before and not any("kept" in line for line in again)
