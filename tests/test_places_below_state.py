"""A county or city asked for is never answered as another place without saying so (#656, #879).

Every case builds a source that holds rows below state level, from a few made-up records in the publisher's own field
names, and asks get_series for a place it holds. The rows must be that place's own, or the answer must say they are
not and where the table holds the place.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import geo, tools
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

REG = load_registry(Path(__file__).resolve().parents[1])


def _census(state: str, fips: str, county: str, name: str) -> dict[str, str]:
    return {
        "SUMLEV": "040" if county == "000" else "050", "REGION": "2", "DIVISION": "3", "STATE": fips,
        "COUNTY": county, "STNAME": state, "CTYNAME": name, "YEAR": "2023", "POPESTIMATE": "1000",
    }  # fmt: skip


def _survey(kind: str, place: str, fips: str, **more: str) -> dict[str, str]:
    return {"geography_type": kind, "geography": place, "fips": fips, "year_season": "2022",
            "coverage_estimate": "50.0", **more}  # fmt: skip


FLU = {"vaccine": "Seasonal Influenza", "month": "5", "dimension_type": "Age", "dimension": ">=18 Years"}
ADULT = {"vaccine": "Pneumococcal", "dose": "", "dimension_type": ">=65 Years", "dimension": "Overall"}
CHILD = {"vaccine": "≥1 Dose MMR", "dose": "", "dimension_type": "Age", "dimension": "24 Months"}


def _ed(county: str, fips: str) -> dict[str, str]:
    return {"week_end": "2026-12-19T00:00:00.000", "geography": "Michigan", "county": county, "fips": fips,
            "percent_visits_influenza": "2.0"}  # fmt: skip


def _covid(name: str) -> dict[str, str]:
    return {
        "vaccine": "COVID", "geographic_level": "State", "geographic_name": name, "demographic_level": "Overall",
        "demographic_name": "18+ years", "indicator_label": "Up-to-date", "indicator_category_label": "Yes",
        "week_ending": "2025-11-01T00:00:00.000", "estimate": "11.0", "suppression_flag": "0",
    }  # fmt: skip


CASES: list[tuple[str, str, str, str, list[dict[str, str]]]] = [
    ("census_county_pop", "population", "Washtenaw County, Michigan", "Washtenaw County",
     [_census("Michigan", "26", "000", "Michigan"), _census("Michigan", "26", "161", "Washtenaw County")]),
    ("cdc_fluvaxview_coverage", "Influenza vaccination", "Washtenaw County, Michigan", "Washtenaw",
     [_survey("States/Local Areas", "Michigan", "26", **FLU), _survey("Counties", "Washtenaw", "26161", **FLU)]),
    ("cdc_adult_vax_coverage", "Pneumococcal vaccination", "Washtenaw County, Michigan", "Washtenaw",
     [_survey("States/Local Areas", "Michigan", "26", **ADULT), _survey("Counties", "Washtenaw", "26161", **ADULT)]),
    ("cdc_adult_vax_coverage", "Pneumococcal vaccination", "Chicago", "IL-City of Chicago",
     [_survey("States/Local Areas", "IL-City of Chicago", "176", **ADULT)]),
    ("cdc_nis_child_coverage", "MMR vaccination", "Chicago", "IL-City of Chicago",
     [_survey("States/Local Areas", "IL-City of Chicago", "176", **CHILD)]),
    ("cdc_nssp_ed_trajectories", "Influenza", "Washtenaw County, Michigan", "Washtenaw",
     [_ed("All", "26000"), _ed("Washtenaw", "26161")]),
    ("cdc_covid_adult_coverage", "COVID-19 vaccination", "New York City", "New York-New York City",
     [_covid("New York"), _covid("New York-New York City")]),
]  # fmt: skip


@pytest.mark.parametrize(
    ("ds", "condition", "asked", "held", "records"), CASES, ids=[f"{c[0]}-{c[2]}" for c in CASES]
)
def test_a_place_below_state_level_is_never_answered_as_another_without_saying(
    tmp_path: Path, ds: str, condition: str, asked: str, held: str, records: list[dict[str, str]]
) -> None:
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, REG.get(ds), [raw_fetch("https://data.cdc.gov/resource/x.json", records)], [f])
    out: Any = tools.get_series(
        REG, Engine(registry=REG, lake=lake), condition=condition, locations=[asked], source_id=ds, fmt="json"
    )
    said = " ".join([*out.get("notes", []), str(out.get("nearest_served", "")), str(out.get("message", ""))])
    assert "reports by state, not by county or city" not in said
    places = {r[out["columns"].index("location")] for r in out.get("rows", [])}
    if places - {asked, held}:
        assert "not the smaller place asked" in said, said
    if not places & {asked, held}:
        assert f"does hold rows labelled '{held}'" in said, said


@pytest.mark.parametrize(
    "asked", ["Washtenaw County, Michigan", "Travis County TX", "Wayne County, Michigan"]
)
def test_a_county_is_not_the_same_place_as_its_state(asked: str) -> None:
    # A statewide figure was given for a county without saying so.
    state = geo.containing_state(asked)
    assert state is not None and not geo.same_place(asked, state.name)


@pytest.mark.parametrize(
    "asked", ["U.S. Virgin Islands", "US Virgin Islands", "United States Virgin Islands", "U.S. Guam", "Guam"]
)
def test_a_territory_is_never_read_as_the_nation(asked: str) -> None:
    # #879: "U.S. Virgin Islands" was read as the United States.
    found, _ = geo.places_named(f"gonorrhea cases in the {asked}")
    assert [key for _, key in found] in (["US-78"], ["US-66"]), found


def test_the_nation_is_still_read_from_its_marks() -> None:
    assert geo.places_named("syphilis in the U.S.")[0] == [("United States", "USA")]
