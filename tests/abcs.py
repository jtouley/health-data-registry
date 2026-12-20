"""The CDC ABCs exports' contract rules on a hand-made staged table (#1001): the five ABCs sources (group A and B
Streptococcus, Haemophilus influenzae, meningococcal and pneumococcal disease) publish one table shape, so their
tests share this typed table instead of five copies of it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import quality
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]


def typed(records: list[dict[str, Any]]) -> duckdb.DuckDBPyConnection:
    """The records as a staged table typed as the ABCs contracts declare: year a whole number, value a number."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (year BIGINT, bacteria VARCHAR, topic VARCHAR, viewby VARCHAR, viewby2 VARCHAR, "
        "units VARCHAR, value DOUBLE)"
    )
    for r in records:
        con.execute(
            "INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?)",
            [int(r["year"]), r["bacteria"], r["topic"], r["viewby"], r.get("viewby2"), r["units"],
             float(r["value"]) if r.get("value") else None],
        )  # fmt: skip
    return con


def statuses(dataset_id: str, records: list[dict[str, Any]]) -> dict[str, str]:
    """Each of the dataset's contract rules and its status on the records; a rule that couldn't run fails here."""
    contract = load_registry(ROOT).get(dataset_id).contract
    report = quality.run_rules(typed(records), "t", quality.rules_for(contract))
    assert report.rule_errors == (), report.rule_errors
    return {r["test"]: r["status"] for r in report.results}
