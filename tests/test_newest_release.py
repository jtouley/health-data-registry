"""The semantic model's newest_release option (registry.Metric): where it may be declared."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.registry import SemanticModel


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
