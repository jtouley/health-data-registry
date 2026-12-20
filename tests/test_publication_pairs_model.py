"""#926: compare_publications reads its pairs from the dbt model int_cdc_nndss_weekly_publication_pairs, whose SQL
transform_gen renders once for dbt and for the read path. These tests run the hand-written dbt unit tests' own rows
through that SQL in DuckDB, as the read path runs it, so a change to the pairing fails here as well as in dbt (which
runs only in CI). Synthetic rows only (hard rule 5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from health_data_registry import transform_gen as tg
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "transform/models/unit_tests/int_cdc_nndss_weekly_publication_pairs.yml"
DS = "cdc_nndss_weekly"


def _cases() -> list[dict[str, Any]]:
    return list(yaml.safe_load(UNIT.read_text(encoding="utf-8"))["unit_tests"])


def _table(
    con: duckdb.DuckDBPyConnection, name: str, rows: list[dict[str, Any]], columns: dict[str, str]
) -> None:
    """A table with every column the model reads (as dbt fills an input's missing columns with nulls)."""
    con.execute(f"CREATE TABLE {name} ({', '.join(f'{c} {t}' for c, t in columns.items())})")
    for r in rows:
        con.execute(
            f"INSERT INTO {name} VALUES ({', '.join('?' for _ in columns)})", [r.get(c) for c in columns]
        )


def _int_columns() -> dict[str, str]:
    """int_cdc_nndss_weekly's columns, with their dbt types, from its generated schema."""
    doc = yaml.safe_load((ROOT / "transform/models/intermediate/int_cdc_nndss_weekly.yml").read_text())
    return {c["name"]: c.get("data_type", "varchar") for c in doc["models"][0]["columns"]}


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["name"])
def test_the_read_paths_sql_gives_the_dbt_unit_tests_rows(case: dict[str, Any]) -> None:
    ds = load_registry().get(DS)
    con = duckdb.connect()
    for given in case["given"]:
        if "int_cdc_nndss_weekly" in given["input"]:
            _table(con, "rows_in", given["rows"], _int_columns())
        else:
            _table(con, "cal_in", given["rows"], {"mmwr_year": "BIGINT", "mmwr_week": "BIGINT"})
    _cols, sql = tg.publication_pairs(ds, rows="rows_in", reach="rows_in", calendar="cal_in")
    cur = con.execute(sql)
    names = [d[0] for d in cur.description]
    got = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
    want = case["expect"]["rows"]
    keep = sorted({k for r in want for k in r})
    assert sorted((tuple(r.get(k) for k in keep) for r in got), key=repr) == sorted(
        (tuple(r.get(k) for k in keep) for r in want), key=repr
    )


def test_the_model_file_is_the_sql_the_read_path_renders() -> None:
    """The generated model is publication_pairs' own SQL over its dbt refs: one definition (#926)."""
    ds = load_registry().get(DS)
    _cols, sql = tg.publication_pairs(ds)
    text = (ROOT / "transform/models/intermediate/int_cdc_nndss_weekly_publication_pairs.sql").read_text()
    assert text.endswith(sql)
    assert "{{ ref('int_cdc_nndss_weekly') }}" in sql and "{{ ref('mmwr_calendar') }}" in sql


def test_every_status_the_model_writes_is_one_the_tool_words() -> None:
    from health_data_registry.revisions import STATUS_CODES

    assert set(tg.PAIR_STATUSES) == set(STATUS_CODES.values())


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["name"])
def test_each_unit_tests_rows_name_the_same_columns(case: dict[str, Any]) -> None:
    """dbt builds each input and the expected rows as one UNION, so every row of one must name the same columns
    (a2a18d6 failed in CI on this; DuckDB here would not)."""
    for rows in [*(g["rows"] for g in case["given"]), case["expect"]["rows"]]:
        assert len({tuple(sorted(r)) for r in rows}) == 1
