"""What find_prior_work shows from the OpenAlex lookups (ADR 0032): made-up stores, offline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import openalex_match, openalex_shown, private, tools
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.private_store_helpers import a_row

REPO = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(REPO)
WORKS, LOOKUPS = REGISTRY.get("openalex_works"), REGISTRY.get("openalex_lookups")
RULE = "days_before: 180\ndays_after: 1095\nmin_title_overlap: 0.5\nmin_shared_authors: 0.5\n"


def _work(n: int, title: str, date: str, **more: str) -> dict[str, Any]:
    author = {"author_position": "first", "raw_author_name": "Ana Example",
              "author": {"id": "https://openalex.org/A1"}}  # fmt: skip
    return {
        "work_id": f"W{n}", "id": f"https://openalex.org/W{n}", "doi": f"https://doi.org/10.9999/w{n}",
        "title": title, "type": "article", "publication_date": date, "publication_year": date[:4],
        "is_retracted": "false", "cited_by_count": str(n), "authorships": json.dumps([author]),
        "source_url": "https://api.openalex.org/x", "raw_sha256": "a" * 64,
        "retrieved_at": "2026-12-30T00:00:00+00:00", **more,
    }  # fmt: skip


def _lookup(asked: str, ids: list[str], **more: str) -> dict[str, Any]:
    return {
        "asked_id": asked, "works_found": str(len(ids)), "works_unread": "0", "unread": "[]",
        "work_ids": json.dumps(ids), "not_settled": "", "tries": "0", "source_url": "https://api.openalex.org/x",
        "raw_sha256": "a" * 64, "retrieved_at": "2026-12-30T00:00:00+00:00", **more,
    }  # fmt: skip


def _root(tmp_path: Path, rule: str | None) -> Path:
    root = tmp_path / "root"
    (root / "control_plane").mkdir(parents=True)
    if rule:
        (root / openalex_match.CONFIG_PATH).write_text(rule)
    return root


def _lake(tmp_path: Path, works: list[dict[str, Any]], lookups: list[dict[str, Any]]) -> Path:
    lake = tmp_path / "lake"
    for ds, rows in ((WORKS, works), (LOOKUPS, lookups)):
        private.write_rows(lake, ds, "part=00" if ds is WORKS else "part=0", rows, complete=True,
                           keyed_partitions=True)  # fmt: skip
    return lake


def _written(lake: Path) -> dict[str, dict[str, Any]]:
    return {
        r["asked_id"]: r
        for p in private.partitions(lake, LOOKUPS)
        for r in private.stored_rows(lake, LOOKUPS, p).values()
    }


ABSTRACT = _work(1, "Synthetic fever in kidney recipients", "2021-01-10")
LATER = _work(2, "Synthetic fever in kidney recipients", "2022-01-10")
OTHER = _work(3, "Hand washing audit", "2022-03-01")


@pytest.mark.parametrize(
    ("works", "walk", "rule", "status"),
    [
        ([ABSTRACT, LATER], {}, RULE, "found"),
        ([ABSTRACT, OTHER], {}, RULE, "none"),
        ([ABSTRACT, OTHER], {"not_settled": "a page was refused"}, RULE, ""),
        ([ABSTRACT, LATER], {}, None, ""),
    ],
    ids=["a later paper", "none found", "not settled", "no thresholds"],
)
def test_a_later_paper_or_none_is_said_only_when_it_can_be(
    tmp_path: Path, works: list[dict[str, Any]], walk: dict[str, str], rule: str | None, status: str
) -> None:
    lake = _lake(
        tmp_path,
        works,
        [_lookup("doi:10.9999/w1", ["W1"]), _lookup("author:A1@2021", [w["work_id"] for w in works], **walk)],
    )
    root = _root(tmp_path, rule)
    assert openalex_shown.write(root, lake, WORKS, LOOKUPS) == 1
    row = _written(lake)["doi:10.9999/w1"]
    assert (row["cited_by_count"], row["later_status"]) == ("1", status)
    if status == "found":
        assert row["later_url"] == "https://doi.org/10.9999/w2" and row["later_cited_by"] == "2"
        assert "not confirmed" in row["later_basis"] and "365 days after" in row["later_basis"]
    else:
        assert not row["later_title"]
    assert openalex_shown.write(root, lake, WORKS, LOOKUPS) == 0  # nothing changed, nothing rewritten


def test_a_search_shows_the_citation_count_and_the_later_paper(tmp_path: Path) -> None:
    lake = _lake(
        tmp_path,
        [ABSTRACT, OTHER],
        [_lookup("doi:10.9999/w1", ["W1"]), _lookup("author:A1@2021", ["W1", "W3"])],
    )
    openalex_shown.write(_root(tmp_path, RULE), lake, WORKS, LOOKUPS)
    ds = REGISTRY.get("idweek_abstracts")
    rows = [a_row("10.9999/w1", title="Synthetic fever"), a_row("10.9999/unasked", title="Synthetic rash")]
    private.write_rows(lake, ds, "year=2025", rows, complete=True)
    engine = Engine(registry=REGISTRY, lake=lake, hub=None, fetch_at_run_time=False)
    out = tools.find_prior_work(REGISTRY, engine, conference="IDWeek", fmt="json")
    assert isinstance(out, dict)
    got = {r[out["columns"].index("doi")]: dict(zip(out["columns"], r, strict=True)) for r in out["rows"]}
    seen = got["10.9999/w1"]
    assert str(seen["cited_by_openalex"]) == "1" and seen["openalex_checked"] == "2026-12-30"
    assert seen["later_paper"] == "No later paper found in OpenAlex as of 2026-12-30"
    assert got["10.9999/unasked"]["cited_by_openalex"] == "" and got["10.9999/unasked"]["later_paper"] == ""
    assert any("says nothing about whether the work was published" in n for n in out["notes"])


def test_a_search_with_no_lookups_held_is_unchanged(tmp_path: Path) -> None:
    ds = REGISTRY.get("idweek_abstracts")
    private.write_rows(tmp_path, ds, "year=2025", [a_row("10.9999/w1")], complete=True)
    engine = Engine(registry=REGISTRY, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = tools.find_prior_work(REGISTRY, engine, conference="IDWeek", fmt="json")
    assert isinstance(out, dict) and "cited_by_openalex" not in out["columns"]
