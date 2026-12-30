"""The pairs the match thresholds are measured on (ADR 0032): the draw, the totals and the weighting, on made-up
candidates whose truth is known."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import openalex_sample, private
from health_data_registry.openalex_match import MatchRule
from health_data_registry.registry import load_registry
from health_data_registry.source_config import OpenAlexConfig
from tests.private_store_helpers import a_row

REGISTRY = load_registry(Path(__file__).resolve().parents[1])
WORKS = REGISTRY.get("openalex_works")
NOW = datetime(2026, 12, 30, tzinfo=UTC)
PINNED = {"inputs": {"openalex_works": {"private_store": {"version": "private-synthetic"}}}}
RULE = MatchRule(days_before=180, days_after=1095, min_title_overlap=0.5, min_shared_authors=0.5)
ABSTRACTS = ("apic", "bashh", "hivglasgow", "icid", "idweek", "ipasc", "shea", "stihiv", "stjude")


class _Draws:
    """Numbers that look random and come out the same every time."""

    def __init__(self, n: int) -> None:
        self.bytes, self.at = hashlib.sha512(f"pair {n}".encode()).digest(), 0

    def random(self) -> float:
        self.at += 4
        return int.from_bytes(self.bytes[self.at - 4 : self.at], "big") / 2**32

    def uniform(self, low: float, high: float) -> float:
        return low + (high - low) * self.random()


def _odds(close: bool, share: float) -> float:
    """How likely a made-up pair of this kind is the same study."""
    if close:
        return 0.85 if share >= 0.5 else 0.4
    return 0.01 if share >= 0.5 else 0.001


def _population() -> list[dict[str, Any]]:
    """Candidates mostly unrelated, with the true follow-ons more often where titles and authors are shared."""
    out = []
    for n in range(20_000):
        rng = _Draws(n)
        close = rng.random() < 0.05
        title = rng.uniform(0.4, 1.0) if close else rng.uniform(0.0, 0.4)
        share = rng.uniform(0.3, 1.0) if close or rng.random() < 0.2 else rng.uniform(0.0, 0.5)
        same = rng.random() < 0.8
        true = rng.random() < _odds(close, share)
        out.append({"work_id": f"W{n + 10}", "title_overlap": title, "shared_author_share": share,
                    "first_author_same": same, "days_after_abstract": int(rng.uniform(0, 900)), "true": true})  # fmt: skip
    return out


def _database(path: Path, population: list[dict[str, Any]], walked: bool = True) -> None:
    """What the follow-on build leaves, cut to what the draw reads."""
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE int_openalex_works (work_id VARCHAR, doi VARCHAR, id VARCHAR, authorships VARCHAR, "
                "publication_year BIGINT)")  # fmt: skip
    who = json.dumps([{"author_position": "first", "raw_author_name": "Ana Example",
                       "author": {"id": "https://openalex.org/A1"}}])  # fmt: skip
    works = [("W1", None, "https://openalex.org/W1", who, 2021)]
    works += [(p["work_id"], None, f"https://openalex.org/{p['work_id']}", who, 2022) for p in population]
    con.executemany("INSERT INTO int_openalex_works VALUES (?, ?, ?, ?, ?)", works)
    con.execute("CREATE TABLE int_openalex_lookups (asked_id VARCHAR, work_ids VARCHAR, not_settled VARCHAR)")
    con.execute("INSERT INTO int_openalex_lookups VALUES ('doi:10.9999/w1', '[\"W1\"]', '')")
    if walked:
        con.execute("INSERT INTO int_openalex_lookups VALUES ('author:A1@2021', '[]', 'a page was refused')")
    con.execute(
        "CREATE TABLE int_openalex_works_follow_on_candidates (abstract_work_id VARCHAR, work_id VARCHAR, "
        "abstract_title VARCHAR, title VARCHAR, abstract_date DATE, publication_date DATE, days_after_abstract BIGINT, "
        "title_overlap DOUBLE, shared_authors BIGINT, abstract_authors BIGINT, shared_author_share DOUBLE, "
        "first_author_same BOOLEAN)"
    )
    con.executemany(
        "INSERT INTO int_openalex_works_follow_on_candidates VALUES "
        "('W1', ?, 'Abstract', 'Paper', NULL, NULL, ?, ?, 1, 2, ?, ?)",
        [(p["work_id"], p["days_after_abstract"], p["title_overlap"], p["shared_author_share"],
          p["first_author_same"]) for p in population],
    )  # fmt: skip
    con.close()


def _lake(tmp_path: Path, sources: tuple[str, ...] = ABSTRACTS) -> Path:
    for name in sources:
        ds = REGISTRY.get(f"{name}_abstracts")
        doi = "10.9999/w1" if name == "idweek" else f"10.9999/{name}"
        private.write_rows(tmp_path / "lake", ds, "year=2025", [a_row(doi)], complete=True)
    return tmp_path / "lake"


def _draw(lake: Path, database: Path, now: datetime = NOW) -> list[str]:
    return openalex_sample.draw(REGISTRY, lake, WORKS, database, pinned=PINNED, now=now)


def _read(lake: Path, name: str) -> list[dict[str, Any]]:
    (folder,) = (private.area(lake, WORKS.id) / openalex_sample.FOLDER).iterdir()
    return [json.loads(line) for line in (folder / f"{name}.jsonl").read_text().splitlines()]


def test_the_draw_is_blind_weighted_and_recovers_the_rates(tmp_path: Path) -> None:
    population = _population()
    lake = _lake(tmp_path)
    _database(tmp_path / "db.duckdb", population)
    said = _draw(lake, tmp_path / "db.duckdb")
    pairs, scores, (frame,) = _read(lake, "pairs"), _read(lake, "scores"), _read(lake, "frame")
    cfg = WORKS.entry.source.config()
    assert isinstance(cfg, OpenAlexConfig)

    assert [p["id"] for p in pairs] == [s["id"] for s in scores] == sorted(p["id"] for p in pairs)
    assert not {"title_overlap", "title_band", "share_band", "shared_author_share"} & set(pairs[0])
    groups = {(s["title_band"], s["share_band"]): s for s in scores}
    assert sum(s["pairs_in_group"] for s in groups.values()) == frame["pairs"] == len(population)
    for key, one in groups.items():
        mine = [s for s in scores if (s["title_band"], s["share_band"]) == key]
        assert len(mine) == one["drawn_in_group"] == min(cfg.sample_per_group, one["pairs_in_group"])
    assert frame["unsettled_authors"] == 1 and frame["stores"] == {"openalex_works": "private-synthetic"}
    assert {s["meeting"] for s in scores} == {"idweek_abstracts"}
    assert not any(word in line for line in said for word in ("W1", "Example", "Abstract title", "10.9999"))

    truth = {p["work_id"]: p["true"] for p in population}
    verdicts = {s["id"]: truth[s["work_id"]] for s in scores}
    for same_only in (False, True):
        got = openalex_sample.estimate(scores, verdicts, RULE, same_first_author_only=same_only)
        marked = [p for p in population if openalex_sample._likely(p, RULE)]
        counted = [p for p in population if p["true"] and (p["first_author_same"] or not same_only)]
        actual = {
            "error_rate": sum(not p["true"] for p in marked) / len(marked),
            "miss_rate": sum(not openalex_sample._likely(p, RULE) for p in counted) / len(counted),
        }
        for name, (estimate, low, high) in got.items():
            assert low <= actual[name] <= high, (name, same_only, actual[name], estimate, low, high)
            assert high - low < 0.6
            assert low <= estimate <= high


def test_a_sample_is_never_written_over_and_needs_every_store_and_walk(tmp_path: Path) -> None:
    population = _population()[:50]
    _database(tmp_path / "db.duckdb", population)
    assert "no store here" in _draw(_lake(tmp_path / "some", ABSTRACTS[:3]), tmp_path / "db.duckdb")[0]
    lake = _lake(tmp_path / "all")
    _database(tmp_path / "unwalked.duckdb", population, walked=False)
    assert "still to be asked" in _draw(lake, tmp_path / "unwalked.duckdb")[0]
    assert _draw(lake, tmp_path / "db.duckdb")
    before = _read(lake, "scores")
    assert _draw(lake, tmp_path / "db.duckdb", datetime(2027, 1, 5, tzinfo=UTC)) == []
    assert _read(lake, "scores") == before


@pytest.mark.parametrize("bands", [[0.5, 0.25], [0.0, 0.5], [0.5, 0.5], [1.5]])
def test_bands_that_are_not_cuts_are_refused(bands: list[float]) -> None:
    cfg = WORKS.entry.source.config()
    with pytest.raises(ValueError, match="sample_bands"):
        OpenAlexConfig.model_validate({**cfg.model_dump(), "sample_bands": bands})
