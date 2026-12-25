"""One synthetic lake of one real catalog source, its get_series rows, and one contract rule run on made-up rows:
shared by source tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import quality
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from health_data_registry.tools import get_series
from tests.conftest import raw_fetch
from tests.release_blockers_helpers import rows

ROOT = Path(__file__).resolve().parents[1]
Lake = tuple[Registry, Engine]


def engine_of(tmp_path: Path, source_id: str, records: list[dict[str, str]]) -> tuple[Registry, Engine]:
    """A lake holding the records as one load of the source, at its catalogued API address."""
    reg = load_registry(ROOT)
    root = tmp_path / "lake"
    root.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    url = str(reg.get(source_id).entry.source.api_url)
    build_snapshot(root, reg.get(source_id), [raw_fetch(url, records)], [f])
    return reg, Engine(registry=reg, lake=root, hub=None, fetch_at_run_time=False)


def series_rows(
    lake: tuple[Registry, Engine], source_id: str, condition: str, place: str, **kw: Any
) -> list[dict[str, Any]]:
    reg, eng = lake
    return rows(
        get_series(reg, eng, condition=condition, locations=[place], source_id=source_id, fmt="json", **kw)
    )


def rule_status(source_id: str, rows: list[dict[str, Any]], rule_id: str) -> str:
    """ "pass", "warn" or "fail": one rule of the source's contract run on these typed rows."""
    contract = load_registry(ROOT).get(source_id).contract
    rules = [r for r in quality.rules_for(contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    cols = {c.name: c.physical_type for c in contract.columns}
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in cols.items())})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in cols)})", [r.get(c) for c in cols])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])
