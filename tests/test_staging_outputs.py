"""staging.py: what a staged table carries on to the lake, the hub and the live answer is the contract's own."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import duckdb
import pytest

from health_data_registry import staging
from health_data_registry.registry import Contract, Registry


def raw(con: duckdb.DuckDBPyConnection, *rows: tuple[str | None, ...]) -> None:
    con.execute("CREATE TABLE src (states VARCHAR, year VARCHAR, label VARCHAR, m1 VARCHAR, m2 VARCHAR)")
    for row in rows:
        con.execute("INSERT INTO src VALUES (?, ?, ?, ?, ?)", list(row))


def contract_of(registry: Registry) -> Contract:
    return registry.get("toy_cases").contract


def test_a_parquet_copy_carries_the_contracts_own_columns(registry: Registry, tmp_path: Path) -> None:
    contract = contract_of(registry)
    con = duckdb.connect()
    raw(con, ("MICHIGAN", "2024", "Legionellosis", "N", "1.5"))
    staging.stage(con, contract, "src", table="t")
    staging.write_parquet(con, contract, "t", str(tmp_path / "t.parquet"))
    (value,) = con.execute(
        "SELECT value FROM parquet_kv_metadata(?) WHERE decode(key) = ?",
        [str(tmp_path / "t.parquet"), staging.SILVER_METADATA_KEY],
    ).fetchone() or (b"",)
    doc = json.loads(value)
    assert (doc["contract_id"], doc["contract_version"]) == (contract.id, contract.version)
    cases = next(c for c in doc["columns"] if c["name"] == "cases")
    declared = next(c for c in contract.columns if c.name == "cases")
    assert cases == {
        "name": "cases", "physical_type": "BIGINT", "logical_type": "integer",
        "description": declared.description, "source_field": "m1", "unit": declared.unit, "codes": [],
        "missing_codes": ["-", "N"],
    }  # fmt: skip


@pytest.mark.parametrize("temp", [False, True])
def test_only_a_kept_table_is_commented_from_the_contract(registry: Registry, temp: bool) -> None:
    contract = contract_of(registry)
    described = replace(contract, raw={**contract.raw, "schema": [{"description": "Toy's table."}]})
    con = duckdb.connect()
    raw(con)
    staging.stage(con, described, "src", table="t", temp=temp)
    table = con.execute("SELECT temporary, comment FROM duckdb_tables() WHERE table_name = 't'").fetchone()
    assert table == (temp, None if temp else "Toy's table.")
    comments = dict(
        con.execute("SELECT column_name, comment FROM duckdb_columns() WHERE table_name = 't'").fetchall()
    )
    assert comments == {c.name: None if temp else c.description for c in contract.columns}


@pytest.mark.parametrize("required", [True, False])
def test_blank_text_is_emptied_only_where_a_value_is_required(registry: Registry, required: bool) -> None:
    contract = contract_of(registry)
    columns = tuple(replace(c, required=required) if c.name == "condition" else c for c in contract.columns)
    con = duckdb.connect()
    raw(con, ("MICHIGAN", "2024", "  ", "1", "1"))
    staging.stage(con, replace(contract, columns=columns), "src", table="t")
    assert con.execute("SELECT condition FROM t").fetchone() == (None if required else "  ",)


def test_the_live_path_reports_a_missing_field_and_every_unlisted_code(registry: Registry) -> None:
    contract = contract_of(registry)
    columns = tuple(
        replace(c, flag_codes=(("x", "made up"),)) if c.name == "condition" else c for c in contract.columns
    )
    con = duckdb.connect()
    raw(con, ("MICHIGAN", "2024", "b", "1", "1"), ("OHIO", "2024", "a", "1", "1"))
    staged = staging.stage_checked(
        con, replace(contract, columns=columns), "src", table="t", temp=True,
        present={"states", "year", "label", "m1"},
    )  # fmt: skip
    assert con.execute("SELECT temporary FROM duckdb_tables() WHERE table_name = 't'").fetchone() == (True,)
    assert staged.staging.as_dict() == {
        "layout_version": staging.SILVER_LAYOUT_VERSION,
        "row_count": 2,
        "unlisted_codes": {"condition": ["a", "b"]},
        "absent": ["m2"],
    }
    assert staged.quality.expected_checks
