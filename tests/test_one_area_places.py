"""A series with one figure for one area never gives it as another place's (#1376 F2)."""

from __future__ import annotations

import pytest

from health_data_registry import analysis, coverage, published
from health_data_registry.registry import Series
from tests.fixture_lake_helpers import registry

# A district, its short form, places no list holds, and the nation written with "the".
_ELSEWHERE = ["Senate District 23", "HD 23", "Toronto", "Michgan"]


def _one_area() -> list[tuple[str, str]]:
    return [
        (d.id, s.label) for d in registry().served() for s in d.semantic.series if not s.location_dimension
    ]


def _area(source: str, label: str) -> tuple:
    ds = registry().served().get(source)
    (s, *_) = [s for s in ds.semantic.series if s.label == label and not s.location_dimension]
    return ds, s, published._whole_area(ds)


def test_no_one_area_series_answers_for_a_place_that_is_not_its_area() -> None:
    assert len(_one_area()) > 100
    wrong = []
    for source, label in _one_area():
        ds, s, area = _area(source, label)
        for asked in _ELSEWHERE:
            # get_rate's, get_trend's and compare_rates' published figures, then their counts.
            if published._other_places(s, [asked], area) != [asked]:
                wrong.append((source, "published", asked))
            if analysis._not_answered(ds, s, [asked]) != [asked]:
                wrong.append((source, "counts", asked))
    assert wrong == []


def _own_names(s: Series, area: str | None) -> list[str]:
    """How a question may name the series' area: its declared place, or the area and the coverage's own words."""
    if s.place_is:
        return [s.place_is]
    names = [n for n in (area, s.place_coverage) if n and coverage.words(n)]
    return [*names, "US", "USA", "the United States", "the US"] if area == "United States" else names


def test_the_area_its_own_names_and_no_place_still_read_the_figure() -> None:
    wrong = []
    for source, label in _one_area():
        _ds, s, area = _area(source, label)
        wrong += [(source, a) for a in _own_names(s, area) if published._other_places(s, [a], area)]
        assert published._other_places(s, [], area) == []
    assert wrong == []


@pytest.mark.parametrize(
    ("source", "asked"),
    [
        ("cdc_abcs_group_a_strep", "ABCs surveillance areas"),
        ("cdc_foodnet_annual", "FoodNet sites"),
        ("cdc_covidnet_clinical", "COVID-NET surveillance sites"),
    ],
)
def test_a_surveillance_networks_name_is_its_area_and_the_nation_is_not(source: str, asked: str) -> None:
    ds = registry().served().get(source)
    for s in (s for s in ds.semantic.series if not s.location_dimension and not s.place_is):
        assert published._other_places(s, [asked], None) == []
        for nation in ("United States", "the United States", "the US"):
            assert published._other_places(s, [nation], None) == [nation]
