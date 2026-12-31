"""Shared by the nursing home and health care personnel vaccination coverage source tests: one synthetic load."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from health_data_registry import query, registry, store, tools
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]

# Changes to a good row that the same rule of either contract catches.
BAD_IN_EITHER = [
    ({"coverage_estimate": "101.0"}, "percents_between_0_and_100"),
    ({"coverage_estimate": "-1.0"}, "percents_between_0_and_100"),
    ({"coverage_estimate": "S"}, "estimate_codes_known"),
    ({"coverage_estimate": ""}, "an_estimate_or_a_text"),
    ({"geography_type": "Counties"}, "place_types_known"),
    ({"geography": "Guam"}, "places_known"),
]


def loaded(
    tmp_path: Path, dataset_id: str, records: list[dict[str, str]]
) -> tuple[registry.Registry, query.Engine]:
    """The real registry and an engine over one snapshot of `records` for a data.cdc.gov source."""
    reg = registry.load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    sent = tmp_path / "p.ndjson"
    store.write_ndjson(sent, records)
    ds = reg.get(dataset_id)
    url = f"https://data.cdc.gov/resource/{ds.entry.source.dataset}.json"
    store.build_snapshot(lake, ds, [raw_fetch(url, records)], [sent])
    return reg, query.Engine(registry=reg, lake=lake)


def series_rows(
    reg: registry.Registry, eng: query.Engine, dataset_id: str, condition: str, place: str
) -> list[dict[str, Any]]:
    """get_series pinned to one source and place, as one dict per row."""
    out = tools.get_series(reg, eng, condition=condition, source_id=dataset_id, locations=[place], fmt="json")
    assert isinstance(out, dict) and "rows" in out, out
    names = out["columns"]
    return [{name: row[i] for i, name in enumerate(names)} for row in out["rows"]]


def sources_named(question: str) -> set[str]:
    """The sources with a series that a question's words name, on the real catalog."""
    return {d.id for d, _ in tools.series_for(registry.load_registry(ROOT), question)}


def sql_rows(eng: query.Engine, sql: str) -> list[list[Any]]:
    """query_sql's rows for one SELECT."""
    out = tools.query_sql(eng, sql, fmt="json")
    assert isinstance(out, dict), out
    return [list(r) for r in out["rows"]]


def checks_not_passed(tmp_path: Path, dataset_id: str, records: list[dict[str, str]]) -> set[str]:
    """The ids of the contract's quality rules that did not pass on one load of `records`."""
    loaded(tmp_path, dataset_id, records)
    (manifest,) = (tmp_path / "lake" / "datasets" / dataset_id).glob("*/*/manifest.json")
    quality = json.loads(manifest.read_text(encoding="utf-8"))["quality"]
    assert not quality["rule_errors"], quality["rule_errors"]
    return {
        r["test"]
        for r in quality["results"]
        if r["status"] not in ("pass", "not_evaluated") and not r["test"].startswith("fill")
    }
