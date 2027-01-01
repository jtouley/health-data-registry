"""Faults in main found by the spike for #1373. Each test here FAILS until the product is fixed.

The file isn't named test_*.py, so pytest doesn't collect it in CI or the hooks (no skip or xfail mark needed).
Run it by name: uv run pytest -p no:xdist tests/spike1373_faults.py
"""

from __future__ import annotations

import re

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from tests.district_helpers import HOUSE, MMR, SENATE, district_engine
from tests.fixture_lake_helpers import registry


@pytest.fixture(scope="module")
def loaded_districts(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    return district_engine(tmp_path_factory.mktemp("lake"))


@pytest.mark.parametrize(("source", "chamber", "districts"), [(SENATE, "Senate", 38), (HOUSE, "House", 110)])
@pytest.mark.parametrize("written", ["{c} District {n}", "Michigan {c} District {n}"])
def test_no_district_number_is_read_as_another_state(
    source: str, chamber: str, districts: int, written: str
) -> None:
    ds = registry().get(source)
    asked = [written.format(c=chamber, n=n) for n in range(1, districts + 1)]
    assert [a for a in asked if tools.not_read_live(ds, [a])] == []


@pytest.mark.parametrize(
    "places",
    [
        ["Michigan Senate District 23"],
        ["Senate District 23"],
        ["House District 12"],
        ["Senate District 3", "Senate District 23"],
    ],
)
def test_a_district_in_the_store_is_answered(loaded_districts: Engine, places: list[str]) -> None:
    out = tools.get_series(
        loaded_districts.registry, loaded_districts, condition=MMR, locations=places, fmt="json"
    )
    assert isinstance(out, dict)
    assert len(out.get("rows", [])) == len(places), out.get("message")


def _reads(words: str) -> list[tuple[str, str]]:
    reg = registry().served()
    return [(d.id, s.label) for d, s in tools._series_asked(reg, words, {}, None, None)[0]]


@pytest.mark.parametrize(
    "name",
    ["Zoster (Shingles)", "<i>Salmonella</i>", "\u22651 Dose MenACWY", "fluav a h5", "hmpxv"],
)
def test_a_name_the_server_offers_can_be_asked(name: str) -> None:
    assert _reads(name)


def test_no_offered_name_carries_markup() -> None:
    names = tools._all_labels(registry().served()).values()
    assert [x for x in names if re.search(r"</?\w+>", x)] == []


@pytest.mark.parametrize(
    ("source", "ask"),
    [
        ("cdc_hcp_flu_vax_coverage", "Influenza of health care personnel vaccination coverage"),
        ("cdc_iis_flu_doses", "Influenza vaccination coverage"),
        ("cdc_nursing_home_vax_coverage", "Influenza of nursing home residents vaccination coverage"),
        ("cdc_vsd_pregnancy_flu_vax", "Influenza in pregnancy vaccination coverage"),
    ],
)
def test_the_coverage_words_suggest_datasets_gives_reach_that_source(source: str, ask: str) -> None:
    assert source in {sid for sid, _ in _reads(ask)}


def test_a_pointer_to_a_series_by_age_group_reaches_it() -> None:
    reg = registry().served()
    ds = reg.get("nchs_covid_deaths_age_state")
    s = next(x for x in ds.semantic.series if x.age_dimension and x.condition == "COVID-19 deaths")
    ask = tools._pointer(reg, ds, s, "deaths", None, None)
    assert ask and (ds.id, s.label) in _reads(ask)
