"""Every source with a mart answers with the same rows and flags from its mart as from its snapshot (`make transform`,
after the build; ADR 0020, decision 1, and hard rule 2).

For each source with a primary mart, this stages the records the fixture build read (its LATEST load in
tests/fixtures/transform/raw_records) exactly as the lake and a live read do (live.load_live, in memory), then reads
the mart from the build's DuckDB file through the view the server reads it with (marts.view_sql: the source's own
column names). The two must have the same number of rows, the same values in every column both show, compared as
multisets, and every flag column of the source must be in the mart.

Exit 1, naming each source and what differs; 0 when every mart matches its snapshot.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import duckdb

from health_data_registry import marts
from health_data_registry.live import load_live
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parent.parent
BUILD_DB = ROOT / "transform" / "target" / "ci.duckdb"
LAKE = ROOT / "tests" / "fixtures" / "transform"


def records(dataset_id: str) -> list[dict[str, object]] | None:
    latest = LAKE / "datasets" / dataset_id / "LATEST"
    if not latest.is_file():
        return None
    path = LAKE / "raw_records" / dataset_id / f"{latest.read_text(encoding='utf-8').strip()}.ndjson"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    registry = load_registry(ROOT)
    problems: list[str] = []
    checked = 0
    for source in marts.sources_with_marts(registry):
        ds = registry.get(source)
        rows = records(source)
        if rows is None:
            problems.append(
                f"{source}: no fixture load in {LAKE}, so its mart can't be compared with a snapshot"
            )
            continue
        mart = marts.primary_mart(registry, source)
        if mart is None:
            continue
        con = duckdb.connect(":memory:")
        try:
            load_live(con, ds, rows)
            con.execute(f"ATTACH '{BUILD_DB}' AS build (READ_ONLY)")
            problems += marts.parity_problems(
                con, ds, mart.contract, f'build.{marts.SCHEMA}."{mart.name}"', f'"{source}"'
            )
        finally:
            con.close()
        checked += 1
    for p in problems:
        print(f"FAIL {p}")
    if problems:
        return 1
    print(f"mart parity: {checked} source(s), each mart has its snapshot's rows and flags")
    return 0


if __name__ == "__main__":
    sys.exit(main())
