"""Questions the live 0.1.6 server answered wrongly, each pinned on the registry's own declarations."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import geo, live, tools
from health_data_registry.query import breakdown_notes
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(ROOT)


def _sources(condition: str) -> set[str]:
    return {ds.id for ds, _ in tools.series_for(REGISTRY, condition)}


def test_tb_reaches_the_detroit_figures_as_tuberculosis_does() -> None:
    assert "detroit_dhd_epi_annual" in _sources("tuberculosis") & _sources("TB")


def test_detroit_coverage_is_never_called_a_fraction() -> None:
    # Its values run past 1 (73.6 for MMR), and both contracts declare percent (0 to 100).
    for ds_id in ("detroit_dhd_resp_immunization", "detroit_dhd_measles_vaccination"):
        ds = REGISTRY.get(ds_id)
        said = [*ds.entry.caveats, *(c.meaning[0] for c in ds.contract.columns if c.meaning)]
        assert not [t for t in said if "fraction" in t], ds_id


def test_a_day_with_one_sample_still_says_its_site_and_units() -> None:
    columns = ["place", "sample_date", "value", "breakdown_sewershed", "breakdown_units", "breakdown_sample"]
    rows = [["ut", "2026-01-02", 0.0, 1935, "copies/g dry sludge", "a"]]
    [told] = breakdown_notes(rows, columns, 2, ["detected", "sample"])
    assert "sewershed: 1935" in told and "units: copies/g dry sludge" in told
    assert breakdown_notes(rows, columns, 2) == [
        ""
    ]  # no fact of one figure: a lone row needs no telling apart


def test_group_a_streptococcus_never_brings_group_b() -> None:
    assert _sources("Group A Streptococcus") == {"cdc_abcs_group_a_strep"}


def test_arboviral_abbreviations_reach_their_source() -> None:
    assert "cdc_arbonet_eee" in _sources("EEE")
    assert "cdc_arbonet_lac" in _sources("LAC")


def test_a_national_row_labelled_all_us_is_the_united_states() -> None:
    assert geo.same_place("All US", "United States")


def test_a_county_written_with_its_state_reads_that_states_wastewater_rows() -> None:
    scope = live.page_scope(REGISTRY.get("cdc_nwss_h5"), ["Washtenaw County, Michigan"], str)
    assert scope is not None and scope["state_territory"] == frozenset({"mi"})


def test_anonymous_sampling_sites_are_not_listed_but_found_by_county() -> None:
    ds = REGISTRY.get("cdc_nwss_wval")
    said = tools._places_said(ds, ds.contract.column("site"), ["ID:10", "ID:100"])
    assert "ID:10" not in said and "counties_served" in said and "2 sampling sites" in said


@pytest.mark.parametrize(
    "question",
    [
        "Detroit COVID vaccine by age and sex compared with Wayne County",
        "Is COVID going up in the sewage in Washtenaw County",
    ],
)
def test_suggest_datasets_fits_in_what_a_client_can_read(question: str) -> None:
    out = tools.suggest_datasets(REGISTRY, question)
    assert isinstance(out, str) and len(out) < 100_000, len(out)
    listed = tools.suggest_datasets(REGISTRY, question, fmt="json")
    assert isinstance(listed, dict)
    assert {r[0] for r in listed["rows"]} == {ds.id for ds in REGISTRY}  # every source is still listed
    assert tools.BRIEF_NO_ROWS in listed["notes"]


def test_suggest_datasets_never_shows_only_another_conditions_series() -> None:
    out = tools.suggest_datasets(REGISTRY, "how common is legionella in Michigan", fmt="json")
    assert isinstance(out, dict)
    (row,) = [r for r in out["rows"] if r[0] == "cdc_nndss_weekly"]
    assert "Legionell" in row[3] and "C. auris" not in row[3], row[3]
