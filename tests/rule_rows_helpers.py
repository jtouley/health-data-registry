"""Run one source's contract quality rules over made-up rows, to show each rule passing and failing."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import duckdb

from health_data_registry import quality
from tests.fixture_lake_helpers import registry


def rule_statuses(dataset_id: str, columns: str, rows: Sequence[tuple[Any, ...]]) -> dict[str, str]:
    """Each rule's status over `rows`, held in a table with the given column declarations."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({columns})")
    con.executemany(f"INSERT INTO t VALUES ({', '.join('?' for _ in rows[0])})", [list(r) for r in rows])
    report = quality.run_rules(con, "t", quality.rules_for(registry().get(dataset_id).contract))
    assert not report.rule_errors, report.rule_errors
    return {r["test"]: r["status"] for r in report.results}
