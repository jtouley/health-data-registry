"""Shared by tests/test_michigan_models.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import dataclasses
import time
from pathlib import Path
from typing import Any

from health_data_registry.live import LiveTable
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry
from health_data_registry.staging import raw_fields
from health_data_registry.store import Manifest

ROOT = Path(__file__).resolve().parents[1]


def read_live(reg: Registry, dataset: str) -> Registry:
    """The registry with one dashboard read live, as its models run when its private store can't be read."""
    ds: Dataset = reg.get(dataset)
    entry = ds.entry.model_copy(update={"private_store": None, "history": None})
    return dataclasses.replace(reg, datasets={**reg.datasets, dataset: dataclasses.replace(ds, entry=entry)})


def engine(reg: Registry, tmp_path: Path, dataset: str, records: list[dict[str, Any]]) -> Engine:
    reg = read_live(reg, dataset)
    ds = reg.get(dataset)
    m = Manifest(
        dataset=dataset, snapshot_id="live-20261124T000000Z-000000000000", contract_version=ds.contract.version,
        semantic_version=ds.semantic.version, catalog_status=ds.entry.status, retrieved_at="2026-11-24T00:00:00+00:00",
        source_urls=["https://example.gov/view"], raw_sha256=["0" * 64], row_count=len(records), licence="x",
        redistribution=False, partial=False, origin="publisher", notes=["Data from the publisher (synthetic)."],
    )  # fmt: skip
    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    read = {"hdr_read_date": "2026-11-24"}  # the date the live read adds (history.serve)
    rows = [
        {f: (None if v is None else str(v)) for f in fields for v in [{**read, **r}.get(f)]} for r in records
    ]
    eng = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    eng._live[dataset] = LiveTable(records=rows, manifest=m, fetched=time.monotonic())
    return eng


CASES = "AGG(Confirmed & Probable Case Count)"


DAY = "Confirmed & Probably Disease Date"


def covid(
    day: str, cases: int | None, *, flag: str | None = None, layer: str | None = "Confirmed"
) -> dict[str, Any]:
    return {"view": "TimelineCasesDashboard", "worksheet": "Epi Curve Cases by Combined", DAY: day,
            "Case Status (alias)": layer, CASES: cases, f"{CASES} flag": flag}  # fmt: skip


COVID_ROWS = [
    *(covid(f"2021-01-0{d}", 20 + d) for d in range(3, 10)),  # a clean week: 23 ... 29
    covid("2021-01-10", 30),
    covid("2021-01-11", None, flag="<16"),  # a day the dashboard shows as "<16"
    covid("2021-01-12", 40),
    # the chart's 7-day average line: no case status, never added
    *(covid(f"2021-01-{d:02d}", 1000, layer=None) for d in range(3, 13)),
]
