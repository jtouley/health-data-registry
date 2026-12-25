"""The contract's projection is the only SQL the ordinary staging path runs (#504, #510).

`stage` and `stage_entry` build every table from the contract's typed projection and take no other SQL. The live
read's compiled dbt staging model (live_models.yml, checked by live.models_for) has its own entry point,
`stage_compiled`, called only by live.run_models, and every staging check runs on its result all the same.
Synthetic records only (hard rule 5).
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Callable
from pathlib import Path

import duckdb
import pytest

from health_data_registry import live, staging
from health_data_registry.registry import load_registry
from health_data_registry.staging import (
    StagingReport,
    stage,
    stage_compiled,
    typed_select,
)
from tests.conftest import write_registry

SRC = Path(staging.__file__).resolve().parent


@pytest.mark.parametrize("fn", [staging.stage, staging.stage_entry, staging.stage_checked])
def test_the_ordinary_staging_path_takes_no_sql_of_its_own(fn: Callable[..., object]) -> None:
    params = inspect.signature(fn).parameters
    assert "query" not in params and "compiled" not in params


def _called(node: ast.AST) -> str | None:
    """The name a call node calls, or None."""
    if not isinstance(node, ast.Call):
        return None
    return getattr(node.func, "id", getattr(node.func, "attr", None))


def _calls(name: str) -> list[tuple[str, str]]:
    """(module file, enclosing function) of every call to `name` in the package's source."""
    return [
        (path.name, fn.name)
        for path in sorted(SRC.rglob("*.py"))
        for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(fn, ast.FunctionDef)
        for node in ast.walk(fn)
        if _called(node) == name
    ]


def test_compiled_staging_sql_is_run_only_by_the_live_read() -> None:
    """Its SQL comes from live_models.yml through live.models_for, which run_models calls first."""
    assert _calls("stage_compiled") == [("live.py", "run_models")]
    body = inspect.getsource(live.run_models)
    assert body.index("models_for(ds)") < body.index("stage_compiled(")


def test_compiled_staging_runs_every_staging_check(tmp_path: Path) -> None:
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE raw AS SELECT * FROM (VALUES ('MICHIGAN', '2023', 'L', '1', '1'), ('OHIO', '2023', 'L', '2', '1')) "
        "t(states, year, label, m1, m2)"
    )
    compiled = f"SELECT\n  {typed_select(ds.contract)}, 'live-x' AS _snapshot_id\nFROM raw"
    fields = {"states", "year", "label", "m1", "m2"}
    report = stage_compiled(
        con, ds.entry, ds.contract, "raw", compiled, table="stg", temp=True, present=fields
    )
    assert report == StagingReport(row_count=2, unlisted_codes={})
    assert con.execute("SELECT DISTINCT _snapshot_id FROM stg").fetchall() == [("live-x",)]
    assert report == stage(con, ds.contract, "raw", table="plain", present=fields)
    con.execute("DROP TABLE stg")

    # Nothing is refused (ELT): an absent field and an empty required value are reported, as stage reports them.
    absent = stage_compiled(
        con, ds.entry, ds.contract, "raw", compiled, table="absent", temp=True, present=fields - {"m2"}
    )
    assert absent.absent == ("m2",)
    con.execute("UPDATE raw SET states = NULL WHERE m1 = '2'")
    got = stage_compiled(
        con, ds.entry, ds.contract, "raw", compiled, table="empty", temp=True, present=fields
    )
    assert any(p[0] == "reporting_area" and p[2] == 1 for p in got.problems)
    assert got == stage(con, ds.contract, "raw", table="plain_empty", present=fields)
