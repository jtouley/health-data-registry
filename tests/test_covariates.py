"""What every covariate (hard rule 11, ADR 0019) holds: read beside an infectious-disease answer, never a topic of
its own, with no series, no conditions and no sum."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.registry import COVARIATE, RegistryError, _check_covariate, load_registry

# dataset, what it measures, a condition label to try giving it, a topic that finds it
COVARIATES = [
    ("cdc_svi_county", "estimate", "SVI", "social vulnerability"),
    ("cdc_outpatient_antibiotic_rx", "rate", "Antibiotic use", "antibiotic prescribing"),
]
IDS = [c[0] for c in COVARIATES]


def test_every_covariate_is_listed_here() -> None:
    assert sorted(d.id for d in load_registry() if COVARIATE in d.entry.research_areas) == sorted(IDS)


@pytest.mark.parametrize(("dataset_id", "kind"), [c[:2] for c in COVARIATES], ids=IDS)
def test_the_catalog_entry_is_a_covariate_with_no_series_and_no_conditions(
    dataset_id: str, kind: str
) -> None:
    ds = load_registry().get(dataset_id)
    assert ds.entry.research_areas == ["covariate"]
    assert not ds.entry.id_areas and not ds.entry.conditions.labels and not ds.entry.gbd.causes
    assert not ds.semantic.series and not ds.semantic.generic_series
    assert {m.kind for m in ds.semantic.measures} == {kind}
    assert {m.aggregation for m in ds.semantic.metrics} == {"none"}  # read as published, never summed


@pytest.mark.parametrize("dataset_id", IDS)
@pytest.mark.parametrize(
    "change", [{"research_areas": ["covariate", "infectious_disease"]}, {"id_areas": ["vector_borne"]}]
)
def test_a_covariate_that_reaches_for_a_disease_area_is_refused(
    dataset_id: str, change: dict[str, Any]
) -> None:
    ds = load_registry().get(dataset_id)
    with pytest.raises(RegistryError, match="hard rule 11"):
        _check_covariate(ds.entry.model_copy(update=change), ds.semantic)


@pytest.mark.parametrize(("dataset_id", "label"), [(c[0], c[2]) for c in COVARIATES], ids=IDS)
def test_a_covariate_with_a_series_or_conditions_is_refused(dataset_id: str, label: str) -> None:
    reg = load_registry()
    ds = reg.get(dataset_id)
    census = reg.get("census_county_pop").semantic
    with pytest.raises(RegistryError, match="no series"):
        _check_covariate(ds.entry, ds.semantic.model_copy(update={"series": census.series}))
    labelled = ds.entry.conditions.model_copy(update={"labels": [label], "source": "made up for the test"})
    with pytest.raises(RegistryError, match="no conditions"):
        _check_covariate(ds.entry.model_copy(update={"conditions": labelled}), ds.semantic)


@pytest.mark.parametrize(("dataset_id", "topic"), [(c[0], c[3]) for c in COVARIATES], ids=IDS)
def test_search_datasets_qualifies_a_covariate_as_never_its_own_topic(dataset_id: str, topic: str) -> None:
    out = tools.search_datasets(load_registry(), topic=topic, fmt="json")
    assert isinstance(out, dict)
    row = next(r for r in out["rows"] if r[0] == dataset_id)
    assert row[5].startswith("a covariate, read beside an infectious-disease rate for the same places")
    assert any("answers no question on its own" in n for n in out["notes"])
