"""Questions the live 0.1.6 server answered wrongly, each pinned on the registry's own declarations."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import analysis, live, published, query, tools
from health_data_registry.query import breakdown_notes
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(ROOT)


def _sources(condition: str) -> set[str]:
    return {ds.id for ds, _ in tools.series_for(REGISTRY, condition)}


def test_tb_reaches_the_detroit_figures_as_tuberculosis_does() -> None:
    assert "detroit_dhd_epi_annual" in _sources("tuberculosis") & _sources("TB")


def test_detroit_coverage_is_never_called_a_fraction() -> None:
    # Its values run past 1, and both contracts declare percent (0 to 100).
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


@pytest.mark.parametrize("asked", ["Toronto", "Michgan", "Wayne County", "Flint"])
def test_a_place_no_list_knows_never_gets_the_sites_figure(asked: str) -> None:
    s = next(s for s in REGISTRY.get("cdc_foodnet_annual").semantic.series if s.measure == "cases")
    assert analysis._not_answered(REGISTRY.get("cdc_foodnet_annual"), s, [asked]) == [asked]
    assert analysis._not_answered(REGISTRY.get("cdc_foodnet_annual"), s, ["FoodNet sites"]) == []


def test_states_are_listed_as_states_not_anonymous_sites() -> None:
    ds = REGISTRY.get("cdc_nwss_mpox")
    said = tools._places_said(ds, ds.contract.column("state_territory"), ["mi", "oh"])
    assert "sampling sites" not in said, said


def test_a_flu_admission_level_does_not_carry_the_other_viruses_levels() -> None:
    columns = ["week", "value", f"{query.BREAKDOWN_PREFIX}c19_level"]
    assert query.breakdown_notes([("w", 1, "Low")], columns, 1) == [""]
    said = [d.name for d in REGISTRY.get("cdc_nhsn_admission_levels").semantic.dimensions if d.said_always]
    assert not said


def test_a_county_rate_from_a_state_source_says_to_ask_for_the_state() -> None:
    said = published._no_rows_for(REGISTRY.get("cdc_nwss_mpox"), "Wayne County, Michigan")
    assert "ask for Michigan" in said, said


def test_a_question_naming_no_condition_never_says_a_source_does_not_cover_it() -> None:
    out = tools.suggest_datasets(REGISTRY, "Which sources have data for Michigan counties?", fmt="json")
    assert isinstance(out, dict)
    at = {c: i for i, c in enumerate(out["columns"])}
    assert all(r[at["licence"]] for r in out["rows"])
    assert "doesn't cover the condition" not in " ".join(out["notes"])
