"""The CDC ABCs exports' contract rules on a hand-made staged table (#1001): the five ABCs sources (group A and B
Streptococcus, Haemophilus influenzae, meningococcal and pneumococcal disease) publish one table shape, so their
tests share this typed table instead of five copies of it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
NATION = "the United States (CDC's national estimate from the ABCs surveillance areas)"


def loaded(
    tmp_path: Path, reg: Registry, ds_id: str, four_by_four: str, records: list[dict[str, Any]]
) -> Engine:
    """An engine over a lake holding these made-up rows as the source's one snapshot."""
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "r.ndjson"
    write_ndjson(f, records)
    url = f"https://data.cdc.gov/resource/{four_by_four}.json"
    build_snapshot(lake, reg.get(ds_id), [raw_fetch(url, records)], [f])
    return Engine(registry=reg, lake=lake)


def places(out: Any) -> set[str]:
    """The places an answered series names; a decline fails here."""
    assert isinstance(out, dict) and out.get("rows"), out
    at = out["columns"].index("location")
    return {r[at] for r in out["rows"]}


def check_us_reads_the_nation(reg: Registry, eng: Engine, ds_id: str, bug: str) -> None:
    """A question for the United States reads CDC's national estimates (the counts), never a surveillance-area
    rate, and a state is still declined."""
    ask = {"condition": bug, "source_id": ds_id, "fmt": "json"}
    assert places(tools.get_series(reg, eng, locations=["United States"], **ask)) == {NATION}
    michigan = tools.get_series(reg, eng, locations=["Michigan"], **ask)
    assert isinstance(michigan, dict) and "rows" not in michigan, michigan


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
