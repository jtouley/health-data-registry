"""One source's synthetic transform-fixture load, built into a throwaway lake and read through the real catalog.

The fixture records are made up (hard rule 5); the field names and labels are the publisher's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import Manifest, RawFetch, build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.registry_cache import REPO
from tests.release_blockers_helpers import rows

FIXTURES = REPO / "tests" / "fixtures" / "transform" / "raw_records"


def registry() -> Registry:
    """The checkout's catalog (tests/registry_cache.py keeps the load cheap)."""
    return load_registry(REPO)


def fixture_records(dataset_id: str) -> list[dict[str, Any]]:
    files = sorted((FIXTURES / dataset_id).glob("*.ndjson"))
    return [json.loads(line) for f in files for line in f.read_text(encoding="utf-8").splitlines()]


def built(
    tmp_path: Path, dataset_id: str, records: list[dict[str, Any]] | None = None
) -> tuple[Engine, Manifest]:
    """An engine over a lake holding one snapshot of the source's fixture records (or of `records`)."""
    rows_sent = fixture_records(dataset_id) if records is None else records
    part = tmp_path / f"{dataset_id}.ndjson"
    write_ndjson(part, rows_sent)
    fetched = raw_fetch(f"https://data.cdc.gov/resource/{dataset_id}.json", rows_sent)
    manifest = build_snapshot(tmp_path / "held", registry().get(dataset_id), [fetched], [part])
    return Engine(registry=registry(), lake=tmp_path / "held", hub=None, fetch_at_run_time=False), manifest


def passing(tmp_path: Path, dataset_id: str) -> Engine:
    """An engine over the source's fixture load, every one of its contract's quality rules passing on it."""
    engine, manifest = built(tmp_path, dataset_id)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    assert {r["status"] for r in manifest.quality["results"]} == {"pass"}
    return engine


def live_engine(
    tmp_path: Path,
    dataset_id: str,
    records: list[dict[str, Any]] | None = None,
    asked: list[str] | None = None,
) -> Engine:
    """An engine for a source read live: the publisher's answer is the fixture records (or `records`), never stored.
    `asked` collects the addresses requested."""
    rows_sent = fixture_records(dataset_id) if records is None else records
    url = f"https://data.cdc.gov/resource/{dataset_id}.json"

    def get(requested: str) -> RawFetch:
        assert requested.startswith("https://data.cdc.gov/resource/"), requested
        if asked is not None:
            asked.append(requested)
        return raw_fetch(url, rows_sent)

    return Engine(registry=registry(), lake=tmp_path / "none", hub=None, fetch_at_run_time=True, getter=get)


def series(engine: Engine, **ask: Any) -> list[dict[str, Any]]:
    return rows(tools.get_series(engine.registry, engine, fmt="json", **ask))


def suggested(question: str, dataset_id: str) -> dict[str, str] | None:
    """The row suggest_datasets gives this source for a question in plain words, if any."""
    found = tools.suggest_datasets(registry(), question, fmt="json")
    assert isinstance(found, dict), found
    return next((r for r in rows(found) if r["source_id"] == dataset_id), None)


def rule_statuses(tmp_path: Path, dataset: str, records: list[dict[str, Any]]) -> dict[str, str]:
    """Each quality rule's status on these records, none of them a rule that could not run."""
    _engine, manifest = built(tmp_path, dataset, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    return {r["test"]: r["status"] for r in manifest.quality["results"]}
