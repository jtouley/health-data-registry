"""What the tests of live-only sources check the same way."""

from __future__ import annotations

import csv
from typing import Any

from health_data_registry import transform_gen
from health_data_registry.registry import load_registry


def csv_rows(out: Any) -> list[dict[str, str]]:
    """A tool's CSV answer as rows, its # notes left out."""
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(filter(lambda line: not line.startswith("#"), text.splitlines(keepends=True))))


def assert_read_live_never_stored(dataset_id: str) -> None:
    """Its staging, intermediate and mart models are generated but switched off on the lake: they run in memory on
    each live read, from live_models.yml."""
    reg = load_registry()
    ds = reg.get(dataset_id)
    assert ds.entry.tier == "live" and not ds.entry.licence.redistribution and not ds.entry.hosted
    names = {f"stg_{dataset_id}", f"int_{dataset_id}", f"fct_{dataset_id}"}
    assert {p.stem for p in transform_gen.generate(reg) if p.suffix == ".sql"} >= names
    assert transform_gen.live_model_names(reg) >= names
    assert dataset_id not in {d.id for d in transform_gen.stored(reg)}
