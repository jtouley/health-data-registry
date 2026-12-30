"""The pairs the abstract-to-paper thresholds are measured on (ADR 0032): counts of every candidate by score, and
one fixed sample of pairs, kept in the private works store for judging.

The candidates are the dbt model's own SQL (openalex_match.candidates_sql) run over the two stores, of those whose
first author is the abstract's, which any rule requires. The job's log gets counts only. A judgement of a pair
measures the rule and is never stored here or shown to anyone as a fact (hard rule 9).
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import duckdb

from health_data_registry import openalex_match, private
from health_data_registry.adapters import openalex
from health_data_registry.registry import Dataset, Registry
from health_data_registry.source_config import OpenAlexConfig

# Under the works store's own area, so it goes home and comes back with the store; no partition is read from here.
SAMPLE: Final = Path("sample/match-pairs.jsonl")
_NAMES_SHOWN: Final = 12
_WORKS: Final = (
    "work_id",
    "id",
    "doi",
    "title",
    "type",
    "publication_date",
    "publication_year",
    "is_retracted",
    "authorships",
    "raw_sha256",
    "retrieved_at",
)
_LOOKUPS: Final = ("asked_id", "work_ids", "retrieved_at")


def _load(
    con: duckdb.DuckDBPyConnection, name: str, lake: Path, ds: Dataset, columns: tuple[str, ...]
) -> bool:
    """The store's partitions as a table of text, as stored; False when there are none."""
    files = [str(private.area(lake, ds.id) / f"{p}.jsonl") for p in private.partitions(lake, ds)]
    if not files:
        return False
    wanted = ", ".join(f"'{c}': 'VARCHAR'" for c in columns)
    read = " ".join(("read_json(?, format='newline_delimited', columns={", wanted, "})"))
    con.execute(" ".join(("CREATE TABLE", name, "AS SELECT * FROM", read)), [files])
    return True


def _candidates(con: duckdb.DuckDBPyConnection, root: Path) -> list[dict[str, Any]]:
    """Every later work of an abstract's first author that they also lead, with its scores."""
    con.execute(
        "CREATE VIEW candidate_works AS SELECT work_id, title, type, "
        "TRY_CAST(publication_date AS DATE) AS publication_date, "
        "TRY_CAST(publication_year AS BIGINT) AS publication_year, "
        "TRY_CAST(is_retracted AS BOOLEAN) AS is_retracted, raw_sha256, retrieved_at, authorships FROM works"
    )
    sql = openalex_match.candidates_sql("candidate_works", "lookups")
    for name in ("candidate_works", "lookups"):
        sql = sql.replace("{{ ref('" + name + "') }}", name)
    sql = sql.replace("{{ source('control_plane', 'openalex_match') }}", f"({openalex_match.sql(root)})")
    found = con.execute(" ".join(("SELECT * FROM (", sql, ") WHERE first_author_same")))
    names = [d[0] for d in found.description]
    return [dict(zip(names, row, strict=True)) for row in found.fetchall()]


def _band(value: float, cuts: Sequence[float]) -> str:
    at = bisect_right(cuts, value)
    low, high = ([0.0, *cuts][at], [*cuts, 1.0][at])
    return f"{low:g}-{high:g}"


def _meetings(registry: Registry, lake: Path, cfg: OpenAlexConfig) -> dict[str, str]:
    """{asked id: the abstract source that holds it}."""
    out: dict[str, str] = {}
    for seed in cfg.seeds:
        if not seed.follow_on:
            continue
        ds = registry.get(seed.source)
        for partition in private.partitions(lake, ds):
            for row in private.stored_rows(lake, ds, partition).values():
                if value := openalex.askable(seed.id, row.get(seed.column)):
                    out[f"{seed.id}:{value}"] = seed.source
    return out


def _spread(pairs: Sequence[Mapping[str, Any]], count: int) -> list[Mapping[str, Any]]:
    """Up to ``count`` pairs, taken in turn from each meeting, in an order fixed by the pair's ids."""
    queues: dict[str, list[Mapping[str, Any]]] = {}
    for pair in sorted(
        pairs, key=lambda p: hashlib.sha256(f"{p['abstract_work_id']} {p['work_id']}".encode()).hexdigest()
    ):
        queues.setdefault(str(pair["meeting"]), []).append(pair)
    out: list[Mapping[str, Any]] = []
    while len(out) < count and any(queues.values()):
        for meeting in sorted(queues):
            if queues[meeting] and len(out) < count:
                out.append(queues[meeting].pop(0))
    return out


def _people(authorships: str | None) -> list[str]:
    held = json.loads(authorships or "[]")
    return [str(a.get("raw_author_name") or "") for a in held[:_NAMES_SHOWN]]


def measure(registry: Registry, lake: Path, works_store: Dataset, lookups_store: Dataset) -> list[str]:
    """Count the candidates by score and, the first time, keep the sample. Returns what to say: counts only."""
    cfg = works_store.entry.source.config()
    if not isinstance(cfg, OpenAlexConfig) or not cfg.sample_per_band:
        return []
    con = duckdb.connect(":memory:")
    try:
        if not _load(con, "works", lake, works_store, _WORKS):
            return []
        _load(con, "lookups", lake, lookups_store, _LOOKUPS)
        pairs = _candidates(con, registry.root)
        meeting_of = _meetings(registry, lake, cfg)
        meetings: dict[str, str] = {}
        for asked, ids in con.execute("SELECT asked_id, work_ids FROM lookups").fetchall():
            if asked in meeting_of:
                meetings.update(dict.fromkeys(openalex.work_ids(ids), meeting_of[asked]))
        cuts = cfg.sample_bands
        for pair in pairs:
            pair["meeting"] = meetings.get(pair["abstract_work_id"], "")
            pair["title_band"] = _band(float(pair["title_overlap"]), cuts)
        cells = Counter((p["title_band"], _band(float(p["shared_author_share"]), cuts)) for p in pairs)
        out = [
            f"{works_store.id}: {len({p['abstract_work_id'] for p in pairs})} abstracts have a candidate, "
            f"{len(pairs)} candidate pairs",
            *(
                f"{works_store.id}: pairs with title words shared {title}, authors shared {authors}: {n}"
                for (title, authors), n in sorted(cells.items())
            ),
        ]
        if pairs and not (private.area(lake, works_store.id) / SAMPLE).is_file():
            kept = _keep(con, lake, works_store, pairs, cfg.sample_per_band)
            out.append(f"{works_store.id}: {kept} pairs kept to be judged")
        return out
    finally:
        con.close()


def _keep(
    con: duckdb.DuckDBPyConnection,
    lake: Path,
    works_store: Dataset,
    pairs: Sequence[Mapping[str, Any]],
    per_band: int,
) -> int:
    in_band = Counter(p["title_band"] for p in pairs)
    chosen = [
        p
        for band in sorted(in_band)
        for p in _spread([x for x in pairs if x["title_band"] == band], per_band)
    ]
    wanted = sorted({p[k] for p in chosen for k in ("abstract_work_id", "work_id")})
    held = {
        work: (doi or address, authorships)
        for work, doi, address, authorships in con.execute(
            "SELECT work_id, doi, id, authorships FROM works WHERE list_contains(?, work_id)", [wanted]
        ).fetchall()
    }
    columns = (
        "meeting", "title_band", "abstract_work_id", "work_id", "abstract_title", "title", "abstract_date",
        "publication_date", "days_after_abstract", "title_overlap", "shared_authors", "abstract_authors",
        "shared_author_share",
    )  # fmt: skip
    lines = []
    for pair in chosen:
        row = {c: pair[c] for c in columns}
        row["pairs_in_band"] = in_band[pair["title_band"]]
        for side, key in (("abstract", "abstract_work_id"), ("paper", "work_id")):
            link, authorships = held[pair[key]]
            row[f"{side}_link"], row[f"{side}_people"] = link, _people(authorships)
        lines.append(json.dumps(row, default=str, sort_keys=True))
    private.write_text(lake, works_store, SAMPLE, "".join(f"{line}\n" for line in lines))
    return len(lines)
