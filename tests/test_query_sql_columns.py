"""query_sql names the real columns when a query names one the tables don't have."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def test_query_sql_lists_the_real_columns_on_an_unknown_one(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.query_sql(eng, sql="SELECT state_name FROM toy_cases", fmt="json"))
    assert out["refused"] == "unknown_column"
    columns = out["available"]["toy_cases columns"]
    assert columns.split(", ") == [c.name for c in registry.get("toy_cases").contract.columns]
