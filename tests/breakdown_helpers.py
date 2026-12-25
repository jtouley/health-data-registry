"""Shared by the subgroup tests: a lake of synthetic records on the real catalog, and an answer's rows."""

from pathlib import Path
from typing import Any

from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

REG: Registry = load_registry(Path(__file__).resolve().parents[1])


def _engine(tmp_path: Path, records: dict[str, list[dict[str, Any]]]) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir(parents=True)
    for ds, rows in records.items():
        f = tmp_path / f"{ds}.ndjson"
        write_ndjson(f, rows)
        build_snapshot(lake, REG.get(ds), [raw_fetch(f"https://data.cdc.gov/resource/{ds}.json", rows)], [f])
    return Engine(registry=REG, lake=lake)


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
