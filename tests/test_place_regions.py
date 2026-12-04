"""Regions, countries and misspellings: places read from the place reference contract (go-live baselines of 4 Dec).

- WHO sources: a country or WHO region by name ("South Africa", "Eswatini" or "Swaziland", "African Region") matches
  WHO's own code; a country with no row (WHO has no United States row for HIV) points to its region, the globe and
  the region's other countries; "Georgia" is a US state and a country, so the answer asks which.
- HHS regions: a source whose regions are HHS regions names each region's states, and a state with no row of its
  own points to its region.
- A misspelt place ("Michgan") is read as the one place it is close to, and the answer says so.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import geo, tools
from tests.conftest import CONTRACT, SEMANTIC
from tests.test_place_matching import _engine, _json, _rows

PLACE_DIM = "{name: state, column: reporting_area, type: categorical, non_additive: false,"
WHO_SEMANTIC = SEMANTIC.replace(PLACE_DIM, PLACE_DIM + " place_codes: who_spatial_dim,")
HHS_SEMANTIC = SEMANTIC.replace(PLACE_DIM, PLACE_DIM + " regions: hhs,")


def _rec(place: str, rate: str) -> dict[str, str]:
    return {"states": place, "year": "2023", "label": "Legionellosis", "m1": "1", "m2": rate}


WHO_RECORDS = [_rec(p, r) for p, r in (("ZAF", "1.0"), ("SWZ", "2.0"), ("NGA", "3.0"), ("KEN", "4.0"),
                                       ("IND", "5.0"), ("BRA", "6.0"), ("CAN", "7.0"), ("GEO", "8.0"),
                                       ("AFR", "9.0"), ("AMR", "10.0"), ("GLOBAL", "11.0"))]  # fmt: skip


@pytest.fixture
def who(tmp_path: Path) -> tuple[Any, Any]:
    return _engine(tmp_path, CONTRACT, WHO_SEMANTIC, WHO_RECORDS)


def _series(reg: Any, eng: Any, *places: str) -> dict[str, Any]:
    return _json(
        tools.get_series(
            reg, eng, condition="legionellosis", locations=list(places), measure="rate", fmt="json"
        )
    )


def test_countries_and_regions_match_whos_codes_by_name(who: tuple[Any, Any]) -> None:
    reg, eng = who
    out = _series(reg, eng, "South Africa", "Swaziland", "Nigeria", "Kenya", "India", "Brazil", "Canada",
                  "African Region", "world")  # fmt: skip
    got = {r["location"]: r["value"] for r in _rows(out)}
    assert got == {"South Africa": 1.0, "Eswatini": 2.0, "Nigeria": 3.0, "Kenya": 4.0, "India": 5.0, "Brazil": 6.0,
                   "Canada": 7.0, "African Region": 9.0, "Global": 11.0}  # fmt: skip
    # A region row says what it is: WHO's own estimate, never the sum of its countries.
    assert any("'African Region'" in n and "never their sum" in n for n in out["notes"])


def test_a_country_with_no_row_points_to_its_region_the_world_and_its_neighbours(
    who: tuple[Any, Any],
) -> None:
    reg, eng = who
    for asked in ("United States", "USA"):
        out = _series(reg, eng, asked)
        assert out["refused"] == "filter_matched_nothing", asked
        near = " ".join(out["nearest_served"])
        assert "Region of the Americas" in near and "Global" in near and "Canada" in near, near
        assert "Brazil" in near and "Kenya" not in near, near  # only countries of the same region


def test_a_us_state_asked_of_a_country_source_points_to_the_united_states(tmp_path: Path) -> None:
    reg, eng = _engine(tmp_path, CONTRACT, WHO_SEMANTIC, [*WHO_RECORDS, _rec("USA", "12.0")])
    out = _series(reg, eng, "Ohio")
    assert any(n.startswith("United States:") and "Ohio" in n for n in out["nearest_served"]), out


def test_georgia_asks_which_one_is_meant(who: tuple[Any, Any]) -> None:
    reg, eng = who
    out = _series(reg, eng, "Georgia")
    assert out["refused"] == "ambiguous_place"
    assert "US state" in out["message"] and "country" in out["message"]
    assert {r["location"] for r in _rows(_series(reg, eng, "GEO"))} == {"Georgia"}


def test_georgia_is_the_state_for_a_source_that_reports_only_us_places(tmp_path: Path) -> None:
    reg, eng = _engine(tmp_path, CONTRACT, SEMANTIC, [_rec("GEORGIA", "1.5")])
    assert [r["location"] for r in _rows(_series(reg, eng, "Georgia"))] == ["Georgia"]


HHS_RECORDS = [_rec("National", "1.0"), _rec("Region 5", "2.0"), _rec("Region 9", "3.0")]


def test_hhs_regions_list_their_states_and_a_state_points_to_its_region(tmp_path: Path) -> None:
    reg, eng = _engine(tmp_path, CONTRACT, HHS_SEMANTIC, HHS_RECORDS)
    out = _series(reg, eng, "HHS Region 5", "United States")
    assert {r["location"]: r["value"] for r in _rows(out)} == {"HHS Region 5": 2.0, "United States": 1.0}
    assert any(
        "HHS Region 5 is Illinois, Indiana, Michigan, Minnesota, Ohio and Wisconsin" in n
        for n in out["notes"]
    )
    state = _series(reg, eng, "Michigan")
    assert any(n.startswith("HHS Region 5:") and "Michigan" in n for n in state["nearest_served"]), state


def test_region_labels_are_hhs_regions_only_where_the_source_says_so(tmp_path: Path) -> None:
    reg, eng = _engine(tmp_path, CONTRACT, SEMANTIC, HHS_RECORDS)
    out = _series(reg, eng, "Region 5")
    assert [r["location"] for r in _rows(out)] == ["Region 5"]
    assert not any("HHS Region" in n for n in out["notes"])


def test_a_misspelt_place_is_read_and_the_answer_says_so(tmp_path: Path) -> None:
    reg, eng = _engine(tmp_path, CONTRACT, SEMANTIC, [_rec("MICHIGAN", "3.1")])
    out = _series(reg, eng, "Michgan")
    assert [r["location"] for r in _rows(out)] == ["Michigan"]
    assert any("Read 'Michgan' as Michigan" in n for n in out["notes"])


@pytest.mark.parametrize(
    ("text", "meant"),
    [("Michgan", "Michigan"), ("Calfornia", "California"), ("South Afrca", "South Africa"),
     ("Swazilnd", "Eswatini"), ("Nigera", None), ("Lagos", None), ("Ohio", None), ("Wayne County, Michigan", None)],
)  # fmt: skip
def test_misspelt_reads_only_one_close_place(text: str, meant: str | None) -> None:
    assert geo.misspelt(text) == meant


def test_reference_regions() -> None:
    assert geo.who_region_of("USA") is not None and geo.who_region_of("USA").name == "Region of the Americas"  # type: ignore[union-attr]
    assert geo.who_area("Africa") == geo.who_area("AFR")
    assert geo.hhs_region_of(geo.place("MI")).name == "HHS Region 5"  # type: ignore[arg-type,union-attr]
    assert geo.ambiguous("GA") == [] and len(geo.ambiguous("Georgia")) == 2
    assert geo.iso3_of("Swaziland") == "SWZ" and geo.iso3_of("United States") == "USA"
