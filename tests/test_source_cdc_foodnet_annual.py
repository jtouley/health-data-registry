"""cdc_foodnet_annual (FoodNet Fast annual summaries, wwwn.cdc.gov) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names, table names and labels are
the publisher's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_foodnet_annual"
API = "https://wwwn.cdc.gov/FoodNetFast/api/annualsummary/Results"


def _doc(year: int) -> dict[str, str]:
    return {"Year": str(year), "document_url": f"{API}?year={year}", "document_sha256": "ab" * 32,
            "document_retrieved_at": "2026-12-11T00:00:00+00:00"}  # fmt: skip


def _total(pathogen: str, year: int, cases: int, rate: str) -> dict[str, str]:
    return {"summary_table": "PathogenCaseCounts", "Pathogen": pathogen, "NumberOfCases": str(cases),
            "Population": "1000000", "Incidence": rate, "NumberHospitalized": "1", "NumberDeaths": "2",
            "NumberOutbreak": "0", "NumberTravel": "0", **_doc(year)}  # fmt: skip


def _age(pathogen: str, year: int, age: str, rate: str) -> dict[str, str]:
    return {"summary_table": "PathogenByAge", "Pathogen": pathogen, "DemographicId": "14", "Demographic": age,
            "NumberOfCases": "5", "Population": "100000", "Incidence": rate, **_doc(year)}  # fmt: skip


def _site(pathogen: str, year: int, site: str, rate: str) -> dict[str, str]:
    return {"summary_table": "PathogenBySite", "Pathogen": pathogen, "StateFipsCode": "6", "StateName": site,
            "NumberOfCases": "3", "Population": "100000", "Incidence": rate, **_doc(year)}  # fmt: skip


CAMPY = "<i>Campylobacter</i>"
RECORDS = [
    *(_total(CAMPY, y, 200 + y - 2019, f"{20 + y - 2019}.00") for y in range(2019, 2024)),
    _total(CAMPY, 2024, 90, "9.00"),
    _total("STEC", 2023, 50, "5.00"),
    _age("Campylobacter", 2023, "65+ years", "30.00"),
    _age("Campylobacter", 2023, "<5 years", "25.00"),
    _site(CAMPY, 2023, "CA", "40.00"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "f.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(API, RECORDS)], [f])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_a_plain_pathogen_question_is_left_to_the_sources_that_report_by_place() -> None:
    """Every FoodNet series is gated: a bare 'Campylobacter' or 'salmonellosis' never gets the FoodNet sites."""
    reg = load_registry(ROOT)
    for q in ("Campylobacter", "Salmonella", "salmonellosis", "STEC", "Campylobacter outbreaks"):
        assert all(ds.id != DS for ds, _ in tools.series_for(reg, q)), q
    for q in ("Campylobacter incidence", "Campylobacter rate", "FoodNet Campylobacter"):
        found = {(ds.id, s.metric) for ds, s in tools.series_for(reg, q, "rate")}
        assert found == {(DS, "incidence_all_sites")}, q


def test_incidence_is_read_as_published_for_the_sites_only(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(reg, eng, condition="Campylobacter incidence", measure="rate", fmt="json")
    rows = _table(out)
    assert {(r["year"], r["value"]) for r in rows} == {(y, 20.0 + y - 2019) for y in range(2019, 2024)} | {
        (2024, 9.0)
    }
    assert all("FoodNet surveillance sites" in r["location"] and "not a state" in r["location"] for r in rows)
    notes = " ".join(out.get("notes", []))
    assert "what it is not" in notes and "not comparable" in notes


@pytest.mark.parametrize(
    "question",
    [
        "Campylobacter hospitalizations",
        "FoodNet Campylobacter hospitalized",
        "Campylobacter hospitalisations",
        "Campylobacter inpatients",
    ],
)
def test_a_hospitalization_question_reaches_the_hospitalized_series(question: str) -> None:
    """#604: patients hospitalized among the infections, CDC's published count, gated by a hospitalization word."""
    found = {(ds.id, s.metric) for ds, s in tools.series_for(load_registry(ROOT), question, "hospitalized")}
    assert found == {(DS, "hospitalized_all_sites")}, question


@pytest.mark.parametrize("question", ["Salmonella admissions", "Campylobacter admitted to hospital"])
def test_an_admission_question_does_not_reach_the_hospitalized_series(question: str) -> None:
    """#752 review: a count of admissions is not a count of hospitalized patients, so the admission words open
    neither the measure nor these series."""
    reg = load_registry(ROOT)
    assert not [
        m for m, words in reg.words.measures.items() if {"admission", "admissions", "admitted"} & set(words)
    ]
    assert not [s for ds, s in tools.series_for(reg, question, None) if ds.id == DS], question


def test_a_foodnet_cases_question_gets_the_infections_only() -> None:
    found = {
        (ds.id, s.metric) for ds, s in tools.series_for(load_registry(ROOT), "FoodNet Campylobacter", "cases")
    }
    assert found == {(DS, "infections_all_sites")}


@pytest.mark.parametrize("question", ["FoodNet Campylobacter", "Campylobacter incidence"])
def test_a_foodnet_question_with_no_measure_opens_every_series_of_the_pathogen(question: str) -> None:
    """Show everything (hard rule 2): a FoodNet or incidence question opens the hospitalized series beside the
    infections, incidence and deaths, each named by its measure, through the same gate as the deaths (#699)."""
    found = {
        (s.metric, s.measure)
        for ds, s in tools.series_for(load_registry(ROOT), question, None)
        if ds.id == DS
    }
    assert found == {
        ("incidence_all_sites", "rate"),
        ("infections_all_sites", "cases"),
        ("deaths_all_sites", "deaths"),
        ("hospitalized_all_sites", "hospitalized"),
    }, question


def test_every_pathogen_with_deaths_has_its_hospitalizations_beside_them() -> None:
    """#699: a hospitalized count is its own series measure, under the pathogen's condition as the deaths are, and
    no GBD measure is declared for it (hard rule 1)."""
    reg = load_registry(ROOT)
    ds = reg.get(DS)
    deaths = {s.condition: s for s in ds.semantic.series if s.metric == "deaths_all_sites"}
    hosp = {s.condition: s for s in ds.semantic.series if s.metric == "hospitalized_all_sites"}
    assert set(hosp) == set(deaths)
    for cond, s in hosp.items():
        assert s.measure == "hospitalized" and s.filters == deaths[cond].filters, cond
        assert s.place_coverage == deaths[cond].place_coverage and "not a state" in s.place_coverage, cond
        assert "hospitalized patients among laboratory-diagnosed infections" in s.label, s.label
        assert s.no_gbd_measure is None and s.gbd_measure(reg.words.gbd_measure_for_series_measure) is None, (
            cond
        )
        why = s.why_no_gbd_measure(reg.words.no_gbd_measure_for_series_measure)
        assert why and "GBD has no measure for that" in why, cond
    for s in deaths.values():
        assert s.gbd_measure(reg.words.gbd_measure_for_series_measure) == "deaths", s.condition


def test_a_hospitalization_answer_names_the_gbd_cause_but_suggests_no_incidence_call(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    out = tools.get_aligned_with_gbd(reg, eng, condition="Campylobacter hospitalizations", fmt="json")
    rows = _table(out)
    assert rows and all(r["gbd_cause"] == "Diarrheal diseases" for r in rows)
    assert "suggested_gbd_call" not in out and not any(r["suggested_gbd_call"] for r in rows)
    notes = " ".join(out.get("notes", []))
    # The reason is the declared one (GBD has no hospitalization measure), never "isn't declared" (#752 review).
    assert "No IHME GBD connector call is given: no GBD measure counts what these figures count" in notes
    assert "GBD has no measure for that" in notes and "not stays in hospital" in notes
    assert "isn't declared" not in notes
    assert "measure='incidence'" not in str(out)


def test_the_infections_get_gbds_pathogen_lookup_as_background(
    real: tuple[Registry, Engine],
) -> None:
    """In an answer that mixes them, the call is said to be for the infection and death rows only, and the
    hospitalized rows keep their own reason (#752 review)."""
    reg, eng = real
    out = tools.get_aligned_with_gbd(reg, eng, condition="FoodNet Campylobacter", fmt="json")
    # GBD's whole Diarrheal diseases cause covers far more than Campylobacter: its figure is never offered. GBD's
    # pathogen lookup is, as background (#902, #1302).
    assert "suggested_gbd_call" not in out
    context = " ".join(out.get("gbd_context", []))
    assert "get_etiology(pathogen_name='Campylobacter'" in context, out
    assert "Background only: not a counterpart" in context and "get_multi_location_trend(" not in context
    notes = " ".join(out.get("notes", []))
    assert "The calls below are for the rows whose measure is cases or deaths" in notes
    assert "rows whose measure is hospitalized have no GBD counterpart" in notes
    assert "GBD has no measure for that" in notes


def test_a_campylobacter_hospitalization_trend_is_split_at_cdcs_2024_change() -> None:
    """The 2024 culture-only change counts different patients; the hospitalized series is of the same condition as
    the infections, so the one dated footnote splits it too."""
    from health_data_registry.analysis import case_definition_years

    ds = load_registry(ROOT).get(DS)
    [hosp] = [
        s
        for s in ds.semantic.series
        if s.metric == "hospitalized_all_sites" and s.condition.startswith("Campy")
    ]
    assert [y for y, _ in case_definition_years(ds, hosp.condition)] == [2024]


def test_hospitalizations_are_read_as_published_for_the_sites_only(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(
        reg, eng, condition="Campylobacter hospitalizations", measure="hospitalized", fmt="json"
    )
    rows = _table(out)
    # The synthetic total rows publish 1 hospitalized patient each year (2 deaths, never read here).
    assert {(r["year"], r["value"]) for r in rows} == {(y, 1) for y in range(2019, 2025)}
    assert all("FoodNet surveillance sites" in r["location"] and "not a state" in r["location"] for r in rows)
    assert all("hospitalized patients" in r["condition"] and r["measure"] == "hospitalized" for r in rows)


def test_age_groups_are_cdcs_own_rows(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(
        tools.get_series(
            reg, eng, condition="Campylobacter incidence", measure="rate", age_group="65+", fmt="json"
        )
    )
    assert [(r["year"], r["value"]) for r in rows] == [(2023, 30.0)]


def test_the_age_breakdown_names_one_age_group_only(real: tuple[Registry, Engine]) -> None:
    """The series label says where (the FoodNet sites), and the age breakdown adds the one age group, so an age
    answer is never titled both "all ages" and an age group."""
    ds = load_registry(ROOT).get(DS)
    [age] = [b for b in ds.semantic.breakdowns if b.by == "age_group"]
    for s in ds.semantic.series:
        assert "all ages" not in s.label, s.label
        if age.applies_to(s):
            bound = age.bind(s, "65+ years")
            assert bound.label.endswith("(FoodNet surveillance sites), ages 65+ years"), bound.label
    reg, eng = real
    out = tools.get_series(
        reg, eng, condition="Campylobacter incidence", measure="rate", age_group="65+", fmt="json"
    )
    assert "all ages" not in str(out)


def test_a_site_never_answers_for_its_state(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(
        reg, eng, condition="Campylobacter incidence", locations=["California"], measure="rate", fmt="json"
    )
    assert isinstance(out, dict), out
    values = [r["value"] for r in _table(out)] if "rows" in out else []
    assert 40.0 not in values
    # California is not a FoodNet place: the answer either has no California row, or names the FoodNet sites.
    text = str(out)
    assert values or "FoodNet" in text or "California" in text, out


def test_the_trend_is_split_at_cdcs_2024_campylobacter_change(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.get_trend(
        reg, eng, condition="Campylobacter incidence", location="FoodNet surveillance sites", source_id=DS,
        fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    text = " ".join(str(x) for x in out.get("notes", []))
    assert "case definition changed in 2024" in text
    assert "caseDefinitions" not in text  # a schema word never reaches a clinician (hard rule 12)
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    periods = {str(r["period"]) for r in rows}
    assert any(p.startswith("2019") and p.endswith("2023") for p in periods), periods
    assert not any(p.endswith("2024") and p.startswith("2019") for p in periods), periods
    # The from-2024 part is one year: it reads as not fitted, never as a fitted 0% change.
    [last] = [r for r in rows if str(r["period"]) == "2024 to 2024"]
    assert last["change"] is None and str(last["change_is"]).startswith("not fitted"), last


def test_a_trend_that_never_reaches_the_change_is_not_called_split(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.get_trend(
        reg, eng, condition="Campylobacter incidence", location="FoodNet surveillance sites", source_id=DS,
        year_start=2019, year_end=2023, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    assert len(out["rows"]) == 1
    assert "case definition changed" not in " ".join(str(x) for x in out.get("notes", []))


def test_each_trend_part_lists_only_its_own_points_left_out(tmp_path: Path) -> None:
    """A 2020 of 0 (no logarithm), left out of the 2019-2023 part, is never listed against the from-2024 part."""
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    recs = [
        {**r, "Incidence": "0.00"}
        if r["summary_table"] == "PathogenCaseCounts" and r["Year"] == "2020" and r["Pathogen"] == CAMPY
        else dict(r)
        for r in RECORDS
    ]
    f = tmp_path / "f.ndjson"
    write_ndjson(f, recs)
    build_snapshot(lake, reg.get(DS), [raw_fetch(API, recs)], [f])
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    out = analysis.get_trend(
        reg, eng, condition="Campylobacter incidence", location="FoodNet surveillance sites", source_id=DS,
        year_start=2019, year_end=2025, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert len(rows) == 2, rows
    before, after = sorted(rows, key=lambda r: str(r["period"]))
    assert "2020" in str(before["left_out"]), before
    assert "2020" not in str(after["left_out"] or ""), after


def test_compare_rates_across_the_2024_change_says_so(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.compare_rates(
        reg, eng, condition="Campylobacter incidence", location="FoodNet surveillance sites", year=2024,
        other_year=2023, source_id=DS, fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict), out
    notes = " ".join(str(x) for x in out.get("notes", []))
    assert "case definition changed in 2024, between the two years compared" in notes
    same_side = analysis.compare_rates(
        reg, eng, condition="Campylobacter incidence", location="FoodNet surveillance sites", year=2023,
        other_year=2020, source_id=DS, fmt="json",
    )  # fmt: skip
    assert isinstance(same_side, dict), same_side
    assert "case definition changed" not in " ".join(str(x) for x in same_side.get("notes", []))


def test_every_dated_case_definition_is_qualified_in_the_fact() -> None:
    """The mart's comparability_note and get_trend's split read the same publisher fact: every caseDefinitions
    entry of the source contract has a derivedBy case in the fact's comparability_note for its pathogen and year,
    so a new dated definition can't be split by get_trend while the fact still says "as published"."""
    import yaml

    from health_data_registry.analysis import case_definition_years

    ds = load_registry(ROOT).get(DS)
    fact = yaml.safe_load((ROOT / "contracts/models/fct_cdc_foodnet_annual.odcs.yaml").read_text())
    [note] = [c for c in fact["schema"][0]["properties"] if c["name"] == "comparability_note"]
    [derived] = [p["value"] for p in note["customProperties"] if p["property"] == "derivedBy"]
    cases = derived["cases"]
    conditions = {s.condition for s in ds.semantic.series}
    dated = [(c, y) for c in conditions for y, _ in case_definition_years(ds, c)]
    assert dated, "the contract dates at least Campylobacter's 2024 change"
    for condition, year in dated:
        genus = condition.split(" (")[0]
        hits = [c for c in cases if genus in str(c["when"]) and str(year) in str(c["when"]) + str(c["then"])]
        assert hits, f"{condition} {year}: the fact's comparability_note has no case for it"


def test_gbd_keys_only_where_gbd_models_the_pathogen() -> None:
    entry = load_registry(ROOT).get(DS).entry
    assert entry.gbd.location_column is None
    assert {c.condition: c.pathogen for c in entry.gbd.causes} == {
        "Campylobacter (FoodNet)": "Campylobacter",
        "Salmonella (FoodNet)": "Non-typhoidal Salmonella",
        "Shigella (FoodNet)": "Shigella",
        "Cryptosporidium (FoodNet)": "Cryptosporidium",
    }


@pytest.mark.parametrize("location", ["FoodNet surveillance sites", "FoodNet sites"])
def test_a_counts_trend_reads_the_sites_counts_when_asked_by_their_name(
    real: tuple[Registry, Engine], location: str
) -> None:
    reg, eng = real
    out = analysis.get_trend(
        reg, eng, condition="Campylobacter, laboratory-diagnosed infections (FoodNet surveillance sites)",
        location=location, source_id=DS, fit_on="counts", fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict) and not out.get("refused"), out
    assert out["rows"], out
