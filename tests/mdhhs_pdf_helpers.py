"""What the tests of MDHHS's PDF tables (HIV trends, STI trends) share: each source's made-up records in a private
store, as a fill leaves them, and the reads of them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from health_data_registry import private, tools
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.adapters.helpers import fetch_of

ROOT = Path(__file__).resolve().parents[1]


def fixture_records(source: str) -> list[dict[str, Any]]:
    (path,) = (ROOT / "tests/fixtures/transform/raw_records" / source).glob("*.ndjson")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def private_engine(lake: Path, *sources: str) -> Engine:
    """The server's engine over a private store holding each source's made-up records."""
    reg = load_registry(ROOT)
    for source in sources:
        records = fixture_records(source)
        private.write_records(
            lake, reg.get(source), "all", records, [fetch_of(records[0]["document_url"], source.encode())]
        )
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def suggested(eng: Engine, question: str) -> dict[str, str]:
    """suggest_datasets' verdict on each source for a question."""
    out = tools.suggest_datasets(eng.registry, question, engine=eng, fmt="json")
    assert isinstance(out, dict)
    return {r[0]: r[1] for r in out["rows"]}
