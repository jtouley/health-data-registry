"""Place-code reference lists (hard rule 11, ADR 0028): used only to key places, never an answer of their own.

No catalogued reference source is required for these checks: they copy an existing entry and change its research
area, so the guard can land before the lists themselves.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry.registry import RegistryError, _check_reference, load_registry

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_svi_county"


def _reference_entry() -> Any:
    ds = load_registry(ROOT).get(DS)
    return ds.entry.model_copy(update={"research_areas": ["reference"], "id_areas": []}), ds.semantic


def test_a_reference_source_with_only_the_reference_area_is_accepted() -> None:
    entry, semantic = _reference_entry()
    _check_reference(entry, semantic.model_copy(update={"series": [], "generic_series": []}))


@pytest.mark.parametrize(
    "change",
    [
        {"research_areas": ["reference", "infectious_disease"]},
        {"research_areas": ["reference", "covariate"]},
        {"id_areas": ["vector_borne"]},
    ],
)
def test_a_reference_source_that_reaches_for_another_area_is_refused(change: dict[str, Any]) -> None:
    entry, semantic = _reference_entry()
    with pytest.raises(RegistryError, match="hard rule 11"):
        _check_reference(entry.model_copy(update=change), semantic)


def test_a_reference_source_with_a_series_or_conditions_is_refused() -> None:
    reg = load_registry(ROOT)
    entry, semantic = _reference_entry()
    census = reg.get("census_county_pop").semantic
    with pytest.raises(RegistryError, match="no series"):
        _check_reference(entry, semantic.model_copy(update={"series": census.series}))
    labelled = entry.conditions.model_copy(update={"labels": ["FIPS"], "source": "made up for the test"})
    with pytest.raises(RegistryError, match="no conditions"):
        _check_reference(entry.model_copy(update={"conditions": labelled}), semantic)


def test_a_source_that_is_not_a_reference_list_is_left_alone() -> None:
    ds = load_registry(ROOT).get(DS)
    _check_reference(ds.entry, ds.semantic)


REFERENCE_LISTS = (
    "census_ansi_state",
    "census_ansi_county",
    "census_ansi_place",
    "who_gho_country",
)


@pytest.mark.parametrize("dataset_id", REFERENCE_LISTS)
def test_each_catalogued_place_code_list_is_a_reference_source(dataset_id: str) -> None:
    ds = load_registry(ROOT).get(dataset_id)
    _check_reference(ds.entry, ds.semantic)
    assert ds.entry.research_areas == ["reference"]
    assert not ds.semantic.series and not ds.semantic.metrics
    assert ds.contract.conformed is not None and ds.contract.conformed.match != ""


def test_census_place_list_says_iso_has_no_city_codes() -> None:
    ds = load_registry(ROOT).get("census_ansi_place")
    text = " ".join(
        [
            ds.entry.grain,
            *ds.entry.caveats,
            str(ds.contract.raw.get("description") or ""),
        ]
    )
    assert "ISO" in text and "city" in text.lower()
