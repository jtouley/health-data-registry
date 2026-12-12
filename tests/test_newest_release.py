"""The semantic model's newest_release option (registry.Metric): where it may be declared."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.registry import (
    RegistryError,
    SemanticModel,
    _cross_check,
    load_registry,
    parse_contract,
)

ROOT = Path(__file__).resolve().parents[1]


def _model(**metric: Any) -> dict[str, Any]:
    return {
        "dataset": "x",
        "version": "0.1.0",
        "dimensions": [
            {"name": "week", "column": "week", "type": "time", "grain": "week"},
            {"name": "release", "column": "release", "type": "categorical"},
        ],
        "measures": [
            {"name": "share", "column": "share", "kind": "estimate"},
            {"name": "cases", "column": "cases", "kind": "count"},
        ],
        "metrics": [
            {"name": "m", "description": "d", "uncertainty": "none", "uncertainty_reason": "r", **metric}
        ],
    }


def test_a_figure_read_as_published_may_name_its_release_dimension() -> None:
    sem = SemanticModel.model_validate(_model(measure="share", aggregation="none", newest_release="release"))
    assert sem.metric("m").newest_release == "release"


def test_a_sum_may_not_pick_a_release() -> None:
    with pytest.raises(ValidationError, match="only applies to a figure read as published"):
        SemanticModel.model_validate(_model(measure="cases", aggregation="sum", newest_release="release"))


def test_the_release_must_be_a_dimension() -> None:
    with pytest.raises(ValidationError, match="newest_release names unknown dimension"):
        SemanticModel.model_validate(_model(measure="share", aggregation="none", newest_release="vintage"))


def test_unset_by_default() -> None:
    assert (
        SemanticModel.model_validate(_model(measure="share", aggregation="none")).metric("m").newest_release
        is None
    )


def test_the_release_is_neither_the_time_nor_a_place_dimension() -> None:
    with pytest.raises(ValidationError, match="names a time or place dimension"):
        SemanticModel.model_validate(_model(measure="share", aggregation="none", newest_release="week"))


def test_newest_release_across_names_other_dimensions_only() -> None:
    sem = SemanticModel.model_validate(
        _model(measure="share", aggregation="none", newest_release="release", newest_release_across=["week"])
    )
    assert sem.metric("m").newest_release_across == ["week"]
    for bad in (["vintage"], ["release"]):
        with pytest.raises(ValidationError, match="newest_release_across names"):
            SemanticModel.model_validate(
                _model(
                    measure="share", aggregation="none", newest_release="release", newest_release_across=bad
                )
            )
    with pytest.raises(ValidationError, match="newest_release_across needs newest_release"):
        SemanticModel.model_validate(
            _model(measure="share", aggregation="none", newest_release_across=["week"])
        )


@pytest.mark.parametrize(("ptype", "required"), [("VARCHAR", True), ("DATE", False)])
def test_the_release_column_orders_by_time_and_is_always_filled(ptype: str, required: bool) -> None:
    """Text would put '9/1/2025' after '10/1/2025', and a row with no release would never be the newest, so it
    would vanish: both are refused when the registry loads."""
    reg = load_registry(ROOT)
    ds = reg.get("cdc_covid_variants")
    contract = dict(ds.contract.raw)
    schema = [dict(contract["schema"][0])]
    schema[0]["properties"] = [
        {**p, "physicalType": ptype, "logicalType": "string" if ptype == "VARCHAR" else p.get("logicalType"),
         "required": required}
        if p["name"] == "release_date"
        else p
        for p in schema[0]["properties"]
    ]  # fmt: skip
    contract["schema"] = schema
    with pytest.raises(RegistryError, match="newest_release column release_date must be required"):
        _cross_check(ds.entry, parse_contract(contract, expected_id=ds.id), ds.semantic)
