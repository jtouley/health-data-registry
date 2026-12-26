"""Live checks shared by the nursing home and health care personnel vaccination coverage tables."""

from __future__ import annotations

from collections import Counter
from typing import Any, NamedTuple

from tests.integration import _live

LIMIT = 50000


class Table(NamedTuple):
    cat: dict[str, Any]
    con: dict[str, Any]
    sem: dict[str, Any]
    rows: list[dict[str, Any]]
    meta: dict[str, Any]
    key: tuple[str, ...]


def read(dataset_id: str, key: tuple[str, ...]) -> Table:
    """The whole table, the publisher's metadata, and the catalog, contract and semantic model."""
    cat, con, sem = _live.load(dataset_id)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = {"$limit": str(LIMIT), "$order": ", ".join(key)}
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))
    assert 0 < len(rows) < LIMIT, "the table is empty or outgrew one page; page through it first"
    return Table(cat, con, sem, rows, meta, key)


def check_table(table: Table) -> None:
    """Every contract field is served, one row per cell, listed labels only, and still no licence named (the
    catalog's public-domain reading is the contract's open question)."""
    _live.check_structure(table.con, table.rows, [c["fieldName"] for c in table.meta["columns"]])
    assert max(Counter(tuple(r.get(k) for k in table.key) for r in table.rows).values()) == 1
    assert table.meta.get("license") is None
    for p in _live.properties(table.con):
        for q in p.get("quality") or []:
            if q.get("metric") == "invalidValues" and _live.custom(p).get("flagFor") is None:
                seen = {r.get(_live.custom(p)["sourceField"]) for r in table.rows}
                assert seen <= set(q["arguments"]["validValues"]), p["name"]


def check_latest_michigan(table: Table, metric: str, slice_: dict[str, str]) -> None:
    """The latest period's Michigan estimate, read from the rows and computed the semantic model's way."""
    cell = {**slice_, "vaccine": "Seasonal Influenza", "geography": "Michigan"}
    mine = [r for r in table.rows if all(r.get(k) == v for k, v in cell.items())]
    assert mine
    last = max(mine, key=lambda r: r["year_season"])
    got = _live.duckdb_metric(
        table.con,
        table.sem,
        table.rows,
        metric,
        {**cell, "geography_type": "States", "year_season": last["year_season"]},
    )
    assert got == _live.plain_number(last["coverage_estimate"], ",")
