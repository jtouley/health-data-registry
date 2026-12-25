"""A dashboard source's figures are read from worksheets named twice: the catalog lists the ones the crawler reads, and
the semantic model's filters choose rows by them. A filter naming a worksheet the catalog never reads matches no
row, so the source answers nothing and no data check fires (#260)."""

from __future__ import annotations

import re
from pathlib import Path

import duckdb
import pytest

from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.registry import load_registry
from tests.fixture_lake_helpers import fixture_records

REGISTRY = load_registry(Path(__file__).resolve().parents[1])
WORKSHEET_FILTER = re.compile(r"\s*worksheet\s*(?:=|IN\b)", re.IGNORECASE)


def _named(dataset_id: str) -> set[str]:
    """The worksheets a source's metrics filter on."""
    filters = [f for m in REGISTRY.get(dataset_id).semantic.metrics for f in m.filters]
    return {name for f in filters if WORKSHEET_FILTER.match(f) for name in re.findall(r"'([^']*)'", f)}


FILTERED = [ds.id for ds in REGISTRY if ds.entry.source.tableau and _named(ds.id)]


@pytest.mark.parametrize("dataset_id", FILTERED)
def test_a_metric_filters_only_on_worksheets_the_catalog_reads(dataset_id: str) -> None:
    tableau = REGISTRY.get(dataset_id).entry.source.tableau
    assert tableau is not None
    assert _named(dataset_id) <= {name for view in tableau.views for name in view.worksheets}


@pytest.mark.parametrize(
    "dataset_id",
    [f"mdhhs_resp_imm_{virus}_state_{what}" for virus in ("covid", "flu") for what in ("coverage", "doses")],
)
def test_the_statewide_weekly_metric_reads_every_week_sent(dataset_id: str) -> None:
    ds, records = REGISTRY.get(dataset_id), fixture_records(dataset_id)
    con = duckdb.connect(":memory:")
    load_live(con, ds, records, provenance=LiveProvenance("test", ("0" * 64,)))
    (metric,) = ds.semantic.metrics
    (read,) = con.execute(
        f"SELECT COUNT(*) FROM {dataset_id} WHERE {' AND '.join(metric.filters)}"
    ).fetchall()
    assert read == (len(records),) != (0,)
