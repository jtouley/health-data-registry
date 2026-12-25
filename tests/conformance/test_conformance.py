"""The go-live conformance tests (golive.REQUIRED_CHECKS "conformance"; eval/golive_run.run_checks runs them with
`-k <dataset id>`): one case per catalogued dataset, so a go-live run counts only when its dataset's catalog
entry, ODCS contract and semantic model agree and every metric compiles to SQL.

Offline and on the real registry (catalog/, contracts/, semantic/): no data is read (hard rule 5).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry.query import compile_metric
from health_data_registry.registry import Dataset, load_registry

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = load_registry(ROOT)


@pytest.mark.parametrize("dataset", list(REGISTRY), ids=[ds.id for ds in REGISTRY])
def test_dataset_conforms(dataset: Dataset) -> None:
    ds = dataset
    # One id across the catalog entry, the contract and the semantic model.
    assert ds.entry.id == ds.id
    assert ds.semantic.dataset == ds.id, f"{ds.id}: the semantic model is for {ds.semantic.dataset}"
    # Every metric the semantic model declares compiles to SQL over the contract's own columns, grouped by every
    # dimension (so nothing is added across groups, which compile_metric refuses on purpose). A model with no
    # metric (a private store's text, read through find_prior_work) has nothing to compile.
    dims = [d.name for d in ds.semantic.dimensions]
    for metric in ds.semantic.metrics:
        compiled = compile_metric(ds, metric.name, group_by=dims)
        assert compiled.sql.strip(), f"{ds.id}: {metric.name} compiles to no SQL"
    # Every series names a metric the model declares.
    names = {m.name for m in ds.semantic.metrics}
    assert not [s.metric for s in ds.semantic.series if s.metric not in names]
