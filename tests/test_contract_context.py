"""The contracts' `context` (ODCS v3.2.0; ADR 0007): guidance for readers and AI tools, never a new fact."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry.editions import definitions
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "raw_records"
REGISTRY = load_registry(REPO)


def _contexts(ds: Dataset) -> list[dict[str, Any]]:
    raw = ds.contract.raw
    return [c for c in (raw.get("context"), raw["schema"][0].get("context")) if c]


def _without_context(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _without_context(v) for k, v in node.items() if k != "context"}
    return [_without_context(v) for v in node] if isinstance(node, list) else node


WITH_CONTEXT = [ds.id for ds in REGISTRY if _contexts(ds)]
ANSWERS = [
    (ds.id, s["question"], s["answer"])
    for ds in REGISTRY
    for c in _contexts(ds)
    for s in c.get("verifiedStatements") or []
    if "answer" in s
]


@pytest.mark.parametrize("dataset_id", WITH_CONTEXT)
def test_context_cites_only_what_the_contract_already_cites(dataset_id: str) -> None:
    ds = REGISTRY.get(dataset_id)
    cited = set(definitions(_without_context(ds.contract.raw)))
    constraints = [c for level in _contexts(ds) for c in level.get("constraints") or []]
    assert set(definitions(constraints)) <= cited
    assert all(c["constraint"].startswith("Do not ") for c in constraints)
    ids = [c["id"] for c in constraints]
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize(("dataset_id", "question", "sql"), ANSWERS)
def test_each_stored_query_still_runs(dataset_id: str, question: str, sql: str, tmp_path: Path) -> None:
    """A stored answer is a query a tool may run as it stands, so it has to pass the server's own guard and run."""
    ds = REGISTRY.get(dataset_id)
    fixture = sorted((FIXTURES / dataset_id).glob("*.ndjson"))[-1]
    rows = [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines()]
    records = tmp_path / "records.ndjson"
    write_ndjson(records, rows)
    lake = tmp_path / "lake"
    lake.mkdir()
    build_snapshot(lake, ds, [raw_fetch("https://example.org/data", rows)], [records])
    engine = Engine(registry=REGISTRY, lake=lake, hub=None, fetch_at_run_time=False)
    assert engine.query_sql(sql)["columns"], question
