"""The pairs the abstract-to-paper thresholds are measured on (ADR 0032), and the measuring.

**The draw** reads the candidates table the follow-on build made (dbt's own model). Every candidate is in one group,
by the band of title words and the band of authors it shares with its abstract; up to ``sample_per_group`` are drawn
from each, in an order fixed by ``sample_seed``. Three files go in one dated folder of the private works store:

- ``pairs.jsonl``: what a judge reads (titles, dates, people, links), no score or group, in an order that hides both;
- ``scores.jsonl``: each pair's scores, group, the group's total and the number drawn, joined by ``id``;
- ``frame.jsonl``: when, from which stores and model, and how many authors were still unsettled.

A folder is never written again; another is drawn only when the candidates model changes.

**The measuring** (``estimate``) weights each judged pair by its group. A judgement measures the rule; it is never
stored in the product or shown to anyone as a fact (hard rule 9).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

import duckdb

from health_data_registry import naming, openalex_match, private
from health_data_registry.adapters import openalex
from health_data_registry.openalex_match import MatchRule
from health_data_registry.registry import Dataset, Registry
from health_data_registry.source_config import OpenAlexConfig

# Under the works store's own area, so it comes back with the store; no partition is read from here.
FOLDER: Final = Path("sample")
_NAMES_SHOWN: Final = 12


def _config(ds: Dataset) -> OpenAlexConfig | None:
    cfg = ds.entry.source.config()
    return cfg if isinstance(cfg, OpenAlexConfig) and cfg.sample_per_group else None


def _table(con: duckdb.DuckDBPyConnection, name: str) -> str:
    found = con.execute("SELECT table_schema FROM information_schema.tables WHERE table_name = ?", [name])
    (schema,) = (row[0] for row in found.fetchall())
    return f'"{schema}"."{name}"'


def _band(column: str, cuts: Sequence[float]) -> str:
    edges = [0.0, *cuts, 1.0]
    whens = " ".join(
        f"WHEN {column} < {high!r} THEN '{low:g}-{high:g}'"
        for low, high in zip(edges, edges[1:-1], strict=False)
    )
    last = f"'{edges[-2]:g}-1'"
    return f"CASE {whens} ELSE {last} END" if whens else last


def _abstract_ids(registry: Registry, lake: Path, cfg: OpenAlexConfig) -> tuple[list[tuple[str, str]], int]:
    """((asked id, the abstract source that holds it), how many of those sources have no store here)."""
    out: list[tuple[str, str]] = []
    absent = 0
    for seed in cfg.seeds:
        if not seed.follow_on:
            continue
        ds = registry.get(seed.source)
        partitions = private.partitions(lake, ds)
        absent += not partitions
        for partition in partitions:
            for row in private.stored_rows(lake, ds, partition).values():
                if value := openalex.askable(seed.id, row.get(seed.column)):
                    out.append((f"{seed.id}:{value}", seed.source))
    return out, absent


def _unasked(con: duckdb.DuckDBPyConnection, works: str, lookups: str) -> int:
    """First authors of abstracts whose later works have not been asked for."""
    sql = " ".join((
        "WITH held AS (SELECT unnest(json_extract_string(work_ids, '$[*]')) AS work_id FROM", lookups,
        "WHERE starts_with(asked_id, 'doi:')),",
        "firsts AS (SELECT DISTINCT 'author:' || regexp_extract(list_filter(from_json(w.authorships,",
        "'[{\"author_position\": \"VARCHAR\", \"author\": {\"id\": \"VARCHAR\"}}]'),",
        "lambda a: a.author_position = 'first')[1].author.id, '(A[0-9]+)$', 1)",
        "|| '@' || CAST(w.publication_year AS VARCHAR) AS asked_id FROM held JOIN", works, "AS w USING (work_id))",
        "SELECT count(*) FROM firsts ANTI JOIN", lookups, "AS looked USING (asked_id)",
        "WHERE firsts.asked_id NOT LIKE 'author:@%'",
    ))  # fmt: skip
    return int(con.execute(sql).fetchall()[0][0])


def draw(
    registry: Registry,
    lake: Path,
    ds: Dataset,
    database: Path,
    *,
    pinned: Mapping[str, Any],
    now: datetime,
) -> list[str]:
    """Draw and keep the sample from a built database, once per candidates model. Returns counts only."""
    cfg = _config(ds)
    if cfg is None:
        return []
    model = hashlib.sha256(openalex_match.candidates_sql("works", "lookups").encode()).hexdigest()
    area = private.area(lake, ds.id)
    if any((area / FOLDER).glob(f"*-{model[:8]}/frame.jsonl")):
        return []
    asked, absent = _abstract_ids(registry, lake, cfg)
    if absent:
        return [f"{ds.id}: no pairs drawn: {absent} abstract sources have no store here"]
    con = duckdb.connect(str(database))
    try:
        works, lookups = _table(con, f"int_{ds.id}"), _table(con, f"int_{cfg.lookups}")
        if waiting := _unasked(con, works, lookups):
            return [f"{ds.id}: no pairs drawn yet: {waiting} first authors are still to be asked"]
        _frame(con, _table(con, f"int_{ds.id}_follow_on_candidates"), lookups, asked, cfg)
        groups = con.execute(
            "SELECT title_band, share_band, count(*) FROM framed GROUP BY ALL ORDER BY ALL"
        ).fetchall()
        if not groups:
            return [f"{ds.id}: no candidate pair, so none is drawn"]
        pairs, scores = _drawn(con, works, cfg)
        unsettled = con.execute(
            " ".join(("SELECT count(*) FROM", lookups, "WHERE starts_with(asked_id, 'author:') AND coalesce(not_settled, '') <> ''"))
        ).fetchall()[0][0]  # fmt: skip
    finally:
        con.close()
    frame = {
        "drawn_at": now.isoformat(timespec="seconds"),
        "seed": cfg.sample_seed,
        "per_group": cfg.sample_per_group,
        "bands": cfg.sample_bands,
        "model_sha256": model,
        "stores": {k: v.get("private_store", {}).get("version") for k, v in pinned["inputs"].items()},
        "unsettled_authors": unsettled,
        "pairs": sum(n for _t, _s, n in groups),
        "drawn": len(pairs),
    }
    folder = FOLDER / f"{now:%Y%m%d}-{model[:8]}"
    for name, rows in (("pairs", pairs), ("scores", scores), ("frame", [frame])):
        text = "".join(json.dumps(r, default=str, sort_keys=True) + "\n" for r in rows)
        private.write_text(lake, ds, folder / f"{name}.jsonl", text)
    return [
        f"{ds.id}: {len(pairs)} of {frame['pairs']} candidate pairs drawn to be judged; {unsettled} authors unsettled",
        *(f"{ds.id}: pairs with title words shared {t}, authors shared {s}: {n}" for t, s, n in groups),
    ]


def _frame(
    con: duckdb.DuckDBPyConnection,
    candidates: str,
    lookups: str,
    asked: Sequence[tuple[str, str]],
    cfg: OpenAlexConfig,
) -> None:
    """Every candidate with its group, its place in the draw and the meeting of its abstract."""
    con.execute("CREATE TEMP TABLE seeded (asked_id VARCHAR, meeting VARCHAR)")
    if asked:
        con.executemany("INSERT INTO seeded VALUES (?, ?)", asked)
    sql = " ".join((
        "CREATE TEMP TABLE framed AS WITH meetings AS (SELECT work_id, min(meeting) AS meeting FROM",
        "(SELECT unnest(json_extract_string(work_ids, '$[*]')) AS work_id, meeting FROM", lookups,
        "JOIN seeded USING (asked_id)) GROUP BY work_id)",
        "SELECT c.*, m.meeting,", _band("c.title_overlap", cfg.sample_bands), "AS title_band,",
        _band("c.shared_author_share", cfg.sample_bands), "AS share_band,",
        f"sha256('{int(cfg.sample_seed)} ' || c.abstract_work_id || ' ' || c.work_id) AS id",
        "FROM", candidates, "AS c LEFT JOIN meetings AS m ON m.work_id = c.abstract_work_id",
    ))  # fmt: skip
    con.execute(sql)


def _drawn(
    con: duckdb.DuckDBPyConnection, works: str, cfg: OpenAlexConfig
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    sql = " ".join((
        "WITH drawn AS (SELECT *, count(*) OVER g AS pairs_in_group FROM framed",
        "WINDOW g AS (PARTITION BY title_band, share_band)",
        f"QUALIFY row_number() OVER (PARTITION BY title_band, share_band ORDER BY id) <= {int(cfg.sample_per_group)})",
        "SELECT d.*, count(*) OVER (PARTITION BY title_band, share_band) AS drawn_in_group,",
        "coalesce(a.doi, a.id) AS abstract_link, a.authorships AS abstract_authorships,",
        "coalesce(p.doi, p.id) AS paper_link, p.authorships AS paper_authorships",
        "FROM drawn AS d JOIN", works, "AS a ON a.work_id = d.abstract_work_id",
        "JOIN", works, "AS p ON p.work_id = d.work_id ORDER BY d.id",
    ))  # fmt: skip
    found = con.execute(sql)
    names = [d[0] for d in found.description]
    rows = [dict(zip(names, row, strict=True)) for row in found.fetchall()]
    pairs = [
        {
            "id": r["id"],
            **{
                k: r[k]
                for k in (
                    "abstract_title",
                    "title",
                    "abstract_date",
                    "publication_date",
                    "abstract_link",
                    "paper_link",
                )
            },
            "abstract_people": _people(r["abstract_authorships"]),
            "paper_people": _people(r["paper_authorships"]),
        }
        for r in rows
    ]
    kept = (
        "id", "abstract_work_id", "work_id", "meeting", "title_band", "share_band", "pairs_in_group",
        "drawn_in_group", "title_overlap", "shared_authors", "abstract_authors", "shared_author_share",
        "days_after_abstract", "first_author_same",
    )  # fmt: skip
    return pairs, [{k: r[k] for k in kept} for r in rows]


def _people(authorships: str | None) -> list[str]:
    held = json.loads(authorships or "[]")
    return [str(a.get("raw_author_name") or "") for a in held[:_NAMES_SHOWN]]


def send(api: Any, lake: Path, ds: Dataset) -> None:
    """Send the sample folders to the works store's private dataset."""
    area = private.area(lake, ds.id)
    if not (area / FOLDER).is_dir():
        return
    repo = naming.assert_private(api, naming.private_dataset(ds.id, naming.private_owner()))
    api.upload_folder(
        repo_id=repo,
        repo_type="dataset",
        folder_path=area,
        allow_patterns=[f"{FOLDER}/*"],
        ignore_patterns=["*.tmp"],
        commit_message="pairs to judge",
    )


def _likely(row: Mapping[str, Any], rule: MatchRule) -> bool:
    days = row["days_after_abstract"]
    return bool(
        row["first_author_same"]
        and days is not None
        and -rule.days_before <= days <= rule.days_after
        and row["title_overlap"] >= rule.min_title_overlap
        and row["shared_author_share"] >= rule.min_shared_authors
    )


def estimate(
    scores: Sequence[Mapping[str, Any]],
    verdicts: Mapping[str, bool],
    rule: MatchRule,
    *,
    same_first_author_only: bool = False,
) -> dict[str, tuple[float, float, float]]:
    """{"error_rate" and "miss_rate": (estimate, low, high)}, the interval 95%.

    The error rate is the share of pairs the rule marks likely that are not the same study; the miss rate the share
    of same-study pairs it does not mark, with ``same_first_author_only`` counting only those the abstract's first
    author still leads. Neither covers a paper the walks never found. Every drawn pair must be judged.

    Within each group the pairs the rule marks and those it doesn't are weighted apart. The interval is the widest
    of two: one taking nothing for true that wasn't seen true, one allowing for some in every part of a group not
    drawn whole, so a part with none seen still leaves room. A group drawn whole is exact."""
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in scores:
        groups.setdefault((row["title_band"], row["share_band"]), []).append(row)
    cells: list[_Cell] = []
    for rows in groups.values():
        total, n = int(rows[0]["pairs_in_group"]), len(rows)
        parts: dict[tuple[bool, bool], list[bool]] = {}
        for r in rows:
            part = (_likely(r, rule), bool(r["first_author_same"]) or not same_first_author_only)
            parts.setdefault(part, []).append(verdicts[r["id"]])
        cells += [
            _Cell(total * len(seen) / n, len(seen), sum(seen), marked, counted, n == total)
            for (marked, counted), seen in parts.items()
        ]
    point = _rates(cells, [c.true / c.judged for c in cells])
    out = {}
    for name in ("error_rate", "miss_rate"):
        ends = [_interval(cells, name, extra) for extra in ((0, 1), (1, 0))]
        out[name] = (
            point[name],
            max(0.0, min(low for low, _high in ends)),
            min(1.0, max(high for _low, high in ends)),
        )
    return out


class _Cell(NamedTuple):
    weight: float  # candidate pairs it stands for
    judged: int
    true: int
    marked: bool  # the rule marks its pairs likely
    counted: bool  # its true pairs count towards the miss rate
    whole: bool  # every pair of its group was drawn


def _rates(cells: Sequence[_Cell], share: Sequence[float]) -> dict[str, float]:
    """The two rates, given each cell's share of true pairs."""
    marked = sum(c.weight for c in cells if c.marked)
    wrong = sum(c.weight * (1 - q) for c, q in zip(cells, share, strict=True) if c.marked)
    true = sum(c.weight * q for c, q in zip(cells, share, strict=True) if c.counted)
    missed = sum(c.weight * q for c, q in zip(cells, share, strict=True) if c.counted and not c.marked)
    return {"error_rate": wrong / marked if marked else 0.0, "miss_rate": missed / true if true else 0.0}


def _interval(cells: Sequence[_Cell], name: str, extra: tuple[int, int]) -> tuple[float, float]:
    """A 95% interval of one rate with each cell's share Beta(true + extra[0], false + extra[1]): (0, 1) takes
    nothing unseen for true, (1, 0) allows for it (the two ends of the Clopper-Pearson interval)."""
    means, variances = [], []
    for c in cells:
        a, b = c.true + extra[0], c.judged - c.true + extra[1]
        if c.whole or not a or not b:
            means.append(c.true / c.judged if c.whole else float(bool(a)))
            variances.append(0.0)
            continue
        means.append(a / (a + b))
        variances.append(a * b / ((a + b) ** 2 * (a + b + 1)))
    rate = _rates(cells, means)[name]
    if name == "error_rate":
        marked = sum(c.weight for c in cells if c.marked)
        slopes = [c.weight / marked if c.marked and marked else 0.0 for c in cells]
    else:
        true = sum(c.weight * q for c, q in zip(cells, means, strict=True) if c.counted)
        slopes = [c.weight * ((not c.marked) - rate) / true if c.counted and true else 0.0 for c in cells]
    spread = 1.96 * sum(s * s * v for s, v in zip(slopes, variances, strict=True)) ** 0.5
    return rate - spread, rate + spread
