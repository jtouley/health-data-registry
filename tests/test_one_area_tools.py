"""get_rate, get_trend and compare_rates on a one-area published figure, asked about another place (#1376 F2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis
from health_data_registry.query import Engine
from tests.fixture_lake_helpers import built

GAS = "Invasive group A streptococcal disease rate (ABCs surveillance areas, all ages)"


def _answers(engine: Engine, places: list[str]) -> list[Any]:
    common: dict[str, Any] = {"condition": GAS, "source_id": "cdc_abcs_group_a_strep", "fmt": "json"}
    reg = engine.registry
    return [
        analysis.get_rate(reg, engine, year=2020, locations=places, **common),
        *(analysis.get_trend(reg, engine, location=p, **common) for p in places),
        *(
            analysis.compare_rates(reg, engine, location=p, year=2020, other_year=2019, **common)
            for p in places
        ),
    ]


@pytest.mark.parametrize("asked", ["Senate District 23", "HD 23", "SD 23", "Toronto", "the United States"])
def test_the_abcs_rate_is_never_another_places_in_any_tool(tmp_path: Path, asked: str) -> None:
    engine, _ = built(tmp_path, "cdc_abcs_group_a_strep")
    for out in _answers(engine, [asked]):
        assert not out.get("rows") and "ABCs surveillance areas" in str(out), out


def test_the_abcs_own_name_still_reads_its_rate(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, "cdc_abcs_group_a_strep")
    for out in _answers(engine, ["ABCs surveillance areas"]):
        assert out.get("rows"), out
