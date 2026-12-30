"""What a search for prior work shows from OpenAlex (ADR 0032), written by the lookup job onto each record's lookup
row: the citation count and, for an abstract, the likely follow-on paper.

The match is the dbt candidates model's own SQL (openalex_match.candidates_sql), run here over the two stores. "none"
(no later paper found) is written only when the maintainer's thresholds exist and the walk of every first author of
the abstract is settled; anything less is left empty, so it is never read as "nothing was published".
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import duckdb

from health_data_registry import openalex_match, private
from health_data_registry.adapters import openalex
from health_data_registry.registry import Dataset

# The columns this adds to a record's lookup row, each text and empty where it has nothing to say.
COLUMNS: Final = (
    "cited_by_count",
    "later_status",  # "found", "none", or empty
    "later_title",
    "later_url",
    "later_date",
    "later_cited_by",
    "later_basis",
    "later_checked_at",
)
_WORKS: Final = (
    "work_id",
    "id",
    "doi",
    "title",
    "type",
    "publication_date",
    "publication_year",
    "is_retracted",
    "cited_by_count",
    "authorships",
    "raw_sha256",
    "retrieved_at",
)
_LOOKUPS: Final = ("asked_id", "work_ids", "retrieved_at", "not_settled")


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
    """Every candidate the rule marks likely, the best first."""
    con.execute(
        "CREATE VIEW candidate_works AS SELECT work_id, title, type, "
        "TRY_CAST(publication_date AS DATE) AS publication_date, "
        "TRY_CAST(publication_year AS BIGINT) AS publication_year, "
        "TRY_CAST(is_retracted AS BOOLEAN) AS is_retracted, raw_sha256, retrieved_at, authorships FROM works"
    )
    sql = openalex_match.candidates_sql("candidate_works", "lookups")
    for name in ("candidate_works", "lookups"):
        sql = sql.replace("{{ ref('" + name + "') }}", name)
    settings = "(" + openalex_match.sql(root) + ")"
    sql = sql.replace("{{ source('control_plane', 'openalex_match') }}", settings)
    best = "ORDER BY coalesce(is_retracted, false), title_overlap DESC, shared_author_share DESC, work_id"
    found = con.execute(" ".join(("SELECT * FROM (", sql, ") WHERE likely", best)))
    names = [d[0] for d in found.description]
    return [dict(zip(names, row, strict=True)) for row in found.fetchall()]


def _basis(c: Mapping[str, Any]) -> str:
    """Why the rule took it for the later paper, in plain words."""
    days = int(c["days_after_abstract"])
    when = f"{days} days after" if days >= 0 else f"{-days} days before"
    said = (
        "Likely follow-on paper, matched by rule and not confirmed: same first author; "
        f"{c['shared_authors']} of the abstract's {c['abstract_authors']} authors; "
        f"{round(float(c['title_overlap']) * 100)}% of title words in common; dated {when} the abstract's record."
    )
    return said + (" OpenAlex marks this paper retracted." if c["is_retracted"] else "")


def _count(values: list[Any]) -> str:
    known = [int(v) for v in values if str(v or "").isdigit()]
    return str(max(known)) if known else ""


def shown(
    root: Path,
    lake: Path,
    works_store: Dataset,
    lookups_store: Dataset,
    lookups: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    """{asked id: the COLUMNS' values} for every record in ``lookups``."""
    con = duckdb.connect(":memory:")
    try:
        if not _load(con, "works", lake, works_store, _WORKS):
            return {}
        _load(con, "lookups", lake, lookups_store, _LOOKUPS)
        rule = openalex_match.load(root)
        likely: dict[str, Mapping[str, Any]] = {}
        for c in _candidates(con, root) if rule else []:
            likely.setdefault(c["abstract_work_id"], c)
        cited: dict[str, Any] = {}
        meta: dict[str, tuple[Any, ...]] = {}
        for work, count, *rest in con.execute(
            "SELECT work_id, cited_by_count, doi, id, publication_year, authorships FROM works"
        ).fetchall():
            cited[work] = count
            meta[work] = tuple(rest)
    finally:
        con.close()
    out = {}
    for asked, row in lookups.items():
        if asked.startswith("author:"):
            continue
        ids = openalex.work_ids(row["work_ids"])
        values = dict.fromkeys(COLUMNS, "")
        values["cited_by_count"] = _count([cited.get(i) for i in ids])
        if rule and asked.startswith("doi:"):
            _later(values, ids, likely, cited, meta, lookups)
        out[asked] = values
    return out


def _later(
    values: dict[str, str],
    ids: list[str],
    likely: Mapping[str, Mapping[str, Any]],
    cited: Mapping[str, Any],
    meta: Mapping[str, tuple[Any, ...]],
    lookups: Mapping[str, Mapping[str, Any]],
) -> None:
    """The likely follow-on paper of an abstract's works, or "none" when every walk that could find one is
    settled."""
    for work in ids:
        if best := likely.get(work):
            doi, address, _year, _authors = meta[best["work_id"]]
            values.update(
                later_status="found",
                later_title=best["title"] or "",
                later_url=doi or address or "",
                later_date=str(best["publication_date"] or ""),
                later_cited_by=_count([cited.get(best["work_id"])]),
                later_basis=_basis(best),
                later_checked_at=best["looked_up_at"],
            )
            return
    if checked := _walks_read(ids, meta, lookups):
        values.update(later_status="none", later_checked_at=min(checked))


def _walks_read(
    ids: list[str], meta: Mapping[str, tuple[Any, ...]], lookups: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """When each of an abstract's first-author walks was read; nothing unless every one is settled."""
    checked: list[str] = []
    for work in ids:
        if work not in meta:
            return []
        _doi, _address, year, authorships = meta[work]
        first = [
            a for position, a in openalex.authors_of({"authorships": authorships}) if position == "first"
        ]
        walk = lookups.get(f"author:{first[0]}@{year}") if first and year else None
        if walk is None or walk.get("not_settled"):
            return []
        checked.append(walk["retrieved_at"])
    return checked


def write(root: Path, lake: Path, works_store: Dataset, lookups_store: Dataset) -> int:
    """Bring every record's lookup row up to date; how many changed."""
    rows: dict[str, dict[str, Any]] = {}
    for partition in private.partitions(lake, lookups_store):
        for row in private.stored_rows(lake, lookups_store, partition).values():
            rows[row["asked_id"]] = row
    parts: dict[str, list[dict[str, Any]]] = {}
    for asked, values in shown(root, lake, works_store, lookups_store, rows).items():
        if any((rows[asked].get(c) or "") != v for c, v in values.items()):
            partition = f"part={hashlib.sha256(asked.encode()).hexdigest()[0]}"
            parts.setdefault(partition, []).append({**rows[asked], **values})
    for partition, changed in sorted(parts.items()):
        private.write_rows(lake, lookups_store, partition, changed, complete=True, keyed_partitions=True)
    return sum(map(len, parts.values()))
