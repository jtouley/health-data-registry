"""get_rate, get_trend and compare_rates on a one-area published figure, by how the place is written (#1376)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published
from health_data_registry.query import Engine
from tests.fixture_lake_helpers import built, registry

GAS = "Invasive group A streptococcal disease rate (ABCs surveillance areas, all ages)"
HEP = "cdc_heptracker"
HEP_RATE = "Acute hepatitis C case rate per 100,000 (NNDSS), nationwide"
_DISTRICTS = ["Senate District 23", "House District 12", "HD 23", "SD 23", "Congressional District 23"]


def _answers(engine: Engine, source: str, condition: str, place: str, year: int) -> list[Any]:
    reg = engine.registry
    common: dict[str, Any] = {"condition": condition, "source_id": source, "fmt": "json"}
    return [
        analysis.get_rate(reg, engine, year=year, locations=[place], **common),
        analysis.get_trend(reg, engine, location=place, **common),
        analysis.compare_rates(reg, engine, location=place, year=year, other_year=year - 1, **common),
    ]


def _figures(out: dict[str, Any]) -> list[Any]:
    rows = [dict(zip(out.get("columns", []), r, strict=False)) for r in out.get("rows") or []]
    return [v for r in rows for k, v in r.items() if k in ("value", "estimate") and v not in (None, "")]


@pytest.mark.parametrize("district", _DISTRICTS)
def test_a_district_never_gets_a_one_area_figure(tmp_path: Path, district: str) -> None:
    engine, _ = built(tmp_path, "cdc_abcs_group_a_strep")
    for out in _answers(engine, "cdc_abcs_group_a_strep", GAS, district, 2020):
        assert not _figures(out) and "ABCs surveillance areas" in str(out), out


def test_no_one_area_series_counts_a_district_as_its_area() -> None:
    wrong = []
    for ds in registry().served():
        for s in (s for s in ds.semantic.series if not s.location_dimension):
            wrong += [
                (ds.id, s.label, d)
                for d in _DISTRICTS
                if published._other_places(s, [d], published._whole_area(ds)) != [d]
            ]
    assert wrong == []


def test_the_networks_own_wording_still_reads_its_rate(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, "cdc_abcs_group_a_strep")
    out = analysis.get_rate(
        engine.registry, engine, condition=GAS, year=2020, locations=["ABCs sites"], fmt="json"
    )
    assert isinstance(out, dict) and _figures(out), out


@pytest.mark.parametrize("nation", ["the United States", "the US", "nationwide"])
def test_the_nations_wordings_read_heptrackers_national_rate(tmp_path: Path, nation: str) -> None:
    engine, _ = built(tmp_path, HEP)
    out = analysis.get_rate(
        engine.registry, engine, condition=HEP_RATE, year=None, locations=[nation], source_id=HEP, fmt="json"
    )
    assert isinstance(out, dict) and _figures(out), out
