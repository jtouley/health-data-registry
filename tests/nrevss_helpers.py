"""Shared setup for the NREVSS sources' tests: a live slice from the publisher, and contract rules on made-up rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import quality, tools
from tests.fixture_lake_helpers import built, registry
from tests.integration import _live


def live_slice(dataset_id: str, order: str) -> tuple[Any, Any, Any, Any, Any]:
    """(catalog, contract, semantic model, the first 60 rows in `order`, the publisher's metadata)."""
    cat, con, sem = _live.load(dataset_id)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = {"$query": f"SELECT * ORDER BY {order} LIMIT 60"}
    return cat, con, sem, _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query)), meta


def check_rule_fails(
    dataset_id: str,
    columns: str,
    good: list[tuple[object, ...]],
    bad: list[tuple[object, ...]],
    rule: str,
    status: str,
) -> None:
    """Every rule passes on the good rows, and `rule` gives `status` once the bad rows are added."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({columns})")
    rules = quality.rules_for(registry().get(dataset_id).contract)
    insert = f"INSERT INTO t VALUES ({', '.join('?' for _ in good[0])})"
    con.executemany(insert, good)
    before = quality.run_rules(con, "t", rules)
    assert not before.rule_errors
    assert {r["status"] for r in before.results} == {"pass"}, before.results
    con.executemany(insert, bad)
    after = quality.run_rules(con, "t", rules)
    assert not after.rule_errors
    assert {r["test"]: r["status"] for r in after.results}[rule] == status


def series_values(
    tmp_path: Path,
    dataset_id: str,
    records: list[dict[str, str]],
    condition: str,
    places: list[str],
) -> tuple[list[tuple[str, str, float]], str]:
    """What get_series reads from a lake of `records`, as sorted (place, week, value), and the whole answer."""
    engine, _manifest = built(tmp_path, dataset_id, records)
    out = tools.get_series(
        registry(), engine, condition=condition, locations=places, source_id=dataset_id, fmt="json"
    )
    assert isinstance(out, dict), out
    at = {name: n for n, name in enumerate(out["columns"])}
    rows = [(r[at["location"]], str(r[at["year"]]), r[at["value"]]) for r in out["rows"]]
    return sorted(rows), str(out)


def enteric_record(pathogen: str, level: str, pct: str) -> dict[str, str]:
    """One made-up row of the enteric table (yewv-3x24), by the publisher's field names."""
    return {
        "surveillance_year": "2023-24",
        "pathogen": pathogen,
        "mmwrweek_end": "2024-01-06T00:00:00.000",
        "level": level,
        "tests": "100",
        "percent_positive_3wma": pct,
        "posted": "2024-01-19T00:00:00.000",
    }
