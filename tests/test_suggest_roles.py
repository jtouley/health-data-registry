"""suggest_datasets' role column (#904): what each source contributes to the question asked.

On the real catalog, contracts and semantic models (no rows are read). A source is the direct answer only when it
holds the requested measure for the requested condition in people, read from declarations: the condition labels the
question names, the label words that tell them apart (clinical against screening), the catalog's
not_a_human_case_count and the contract's notIncidence. A population is a supporting denominator for a rate, never a
direct answer; a source that reports the condition only at a coarser level, or counts something other than what
was asked, is context. Hosted 0.0.1 (release 2026-11-25) marked HAI resistance, RESP-NET hospitalisations and Census
population "yes" for the README's C. auris question; main had already stopped that before this change (deployment
drift), and these tests pin it with the role as well.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.registry import Registry, load_registry

ROOT = Path(__file__).resolve().parents[1]
NNDSS = "cdc_nndss_weekly"
ARLN = "cdc_arln_cauris"
CENSUS = ("census_county_pop", "census_state_pop_age")
NOT_CASE_COUNTS = ("cdc_nhsn_ar_hai", "cdc_respnet", "cdc_nhsn_hrd", *CENSUS)

README_PROMPT = "How many clinical C. auris cases did Michigan and Ohio report each year from 2022 to 2025?"
PARAPHRASES = [
    README_PROMPT,
    "Number of clinical Candida auris cases reported in Michigan and Ohio by year, 2022-2025",
    "Yearly counts of clinical C. auris infections in Michigan and Ohio 2022 through 2025",
    "C auris clinical case counts for Ohio and Michigan, 2022 to 2025",
]


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


def _answer(reg: Registry, question: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    out = tools.suggest_datasets(reg, question, fmt="json")
    assert isinstance(out, dict)
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    return {r["source_id"]: r for r in rows}, out["notes"]


def test_role_is_a_column_with_plain_values(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, README_PROMPT, fmt="json")
    assert isinstance(out, dict)
    assert out["columns"][:5] == ["source_id", "can_answer", "why", "what_it_supports", "role"]
    assert {r[4] for r in out["rows"]} <= set(tools.ROLES)


@pytest.mark.parametrize("question", PARAPHRASES)
def test_the_clinical_series_is_the_only_direct_answer(reg: Registry, question: str) -> None:
    rows, _ = _answer(reg, question)
    direct = {sid for sid, r in rows.items() if r["role"] == "direct"}
    assert direct == {NNDSS}, (question, direct)
    assert rows[NNDSS]["can_answer"] == "yes"
    assert "C. auris (clinical cases)" in rows[NNDSS]["why"]
    # The screening series is never offered as the clinical count.
    assert "screening" not in rows[NNDSS]["why"].split(";")[0]
    for sid in NOT_CASE_COUNTS:
        assert rows[sid]["role"] != "direct" and rows[sid]["can_answer"] != "yes", (question, sid)


def test_a_screening_question_gets_the_screening_series_labelled_as_not_incidence(reg: Registry) -> None:
    """Negative control: screening (colonisation) counts answer a screening question, named as what they are, with
    the clinical series beside them; never the other way round."""
    rows, _ = _answer(reg, "How many C. auris screening cases did Michigan report in 2024?")
    nndss = rows[NNDSS]
    assert nndss["role"] == "direct"
    assert "C. auris (screening, colonisation)" in nndss["why"]
    assert "screening detections, not incidence" in nndss["why"]
    assert "C. auris (clinical cases)" in nndss["why"]  # named beside it, as the incidence counterpart


def test_a_question_about_isolates_is_not_answered_by_case_counts(reg: Registry) -> None:
    """Negative control: susceptibility testing of isolates is not a count of cases in people, so NNDSS is context,
    never a direct answer; the AR Lab Network, which declares its figures are isolates, is never ruled out."""
    rows, _ = _answer(reg, "C. auris isolates tested for antifungal susceptibility in Michigan 2024")
    assert rows[NNDSS]["role"] == "context"
    assert rows[NNDSS]["can_answer"] == "no"
    assert "isolates" in rows[NNDSS]["why"] and "people" in rows[NNDSS]["why"]
    assert rows[ARLN]["role"] in ("direct", "unknown") and rows[ARLN]["can_answer"] != "no"


def test_a_case_question_never_takes_isolates_as_cases(reg: Registry) -> None:
    rows, _ = _answer(reg, "How many C. auris cases were there in the United States in 2023?")
    assert rows[ARLN]["role"] != "direct"
    assert rows[NNDSS]["role"] == "direct"


def test_a_crude_rate_names_census_as_a_supporting_denominator(reg: Registry) -> None:
    rows, _ = _answer(
        reg, "What was the crude rate of clinical C. auris cases per 100,000 in Michigan in 2024?"
    )
    assert rows[NNDSS]["role"] == "direct"
    pop = rows["census_county_pop"]
    assert pop["role"] == "supporting" and pop["can_answer"] != "yes"
    assert "denominator" in pop["why"] and NNDSS in pop["why"]
    # NNDSS declares no ages for its counts: compatible age coverage is never implied.
    assert "doesn't declare which ages" in pop["why"] and "isn't known" in pop["why"]
    # A population only of some ages (13 and over) or only by age group is no denominator for counts of every age.
    assert rows["census_state_pop_age"]["role"] == "none"


def test_a_count_question_names_no_denominator(reg: Registry) -> None:
    rows, _ = _answer(reg, README_PROMPT)
    assert all(rows[sid]["role"] == "none" for sid in CENSUS)


def test_a_county_question_keeps_the_state_context_and_names_the_missing_county(reg: Registry) -> None:
    rows, notes = _answer(
        reg, "How many clinical C. auris cases were reported in Wayne County, Michigan in 2024?"
    )
    nndss = rows[NNDSS]
    assert nndss["role"] == "context" and nndss["can_answer"] == "no"
    assert "not county" in nndss["why"]
    assert not any(r["role"] == "direct" for r in rows.values())
    said = " ".join(notes)
    assert "county" in said and "CDC NNDSS Weekly Data" in said and "Michigan" in said


def test_hospital_admissions_are_never_a_direct_clinical_case_count(reg: Registry) -> None:
    rows, _ = _answer(reg, "How many clinical C. auris cases were in Michigan hospitals in 2024?")
    for sid in ("cdc_respnet", "cdc_nhsn_hrd", "cdc_nhsn_ar_hai"):
        assert rows[sid]["role"] != "direct", sid


def test_naming_a_source_is_not_asking_about_isolates(reg: Registry) -> None:
    """ "AR Lab Network" routes to that source but says nothing about what is counted: NNDSS's case counts stay the
    direct answer (the smoke journey's step 7)."""
    rows, _ = _answer(reg, "C. auris in Michigan in 2024 from the AR Lab Network")
    assert rows[NNDSS]["role"] == "direct" and rows[NNDSS]["can_answer"] == "yes"


# Fix round (#922): each test below reproduces a posted finding.


def test_an_ar_lab_network_question_keeps_the_ar_lab_network(reg: Registry) -> None:
    """Not asking for cases, so a source whose figures are isolates is never ruled out for being isolates."""
    for question in (
        "C. auris in Michigan in 2024 from the AR Lab Network",
        "C. auris antifungal testing in Michigan 2024",
    ):
        rows, _ = _answer(reg, question)
        assert rows[ARLN]["can_answer"] != "no" and rows[ARLN]["role"] != "context", question


def test_a_condition_read_through_generic_series_gets_its_denominator(reg: Registry) -> None:
    rows, _ = _answer(reg, "Crude rate of salmonellosis per 100,000 in Michigan 2024")
    assert rows[NNDSS]["role"] == "direct"
    assert rows["census_county_pop"]["role"] == "supporting"


def test_an_age_banded_count_is_divided_by_the_population_get_rate_reads(reg: Registry) -> None:
    """get_rate always reads the population of every age, and the counts' own band where a series declares one
    (analysis._population_series). No age-banded source is a direct answer in today's catalog (their places are
    undeclared), so the selection is checked on the declared HIV series (people aged 13 and over) directly."""
    hiv = reg.get("ahead_ehe_indicators")
    picked = {hiv.id: ["HIV"]}
    for pop in ("census_county_pop", "census_state_pop_age"):  # every age; and 13 and over
        assert tools._divided_by(reg, reg.get(pop), [hiv], picked) == [hiv], pop
    words = tools._age_words([hiv], picked)
    assert "people aged 13 and over" in words and "else by the population of every age" in words


def test_a_finer_source_is_never_context_for_a_wider_place(reg: Registry) -> None:
    """A national question: state-only and county-only sources are not "a figure for the wider place"."""
    rows, notes = _answer(reg, "How many HIV diagnoses in the United States in 2022?")
    for sid in ("ahead_ehe_indicators", "ahead_ehe_jurisdictions"):
        assert rows[sid]["role"] != "context", sid
    assert not any("as a whole" in n for n in notes)


def test_a_nation_only_source_is_not_context_for_a_county(reg: Registry) -> None:
    rows, notes = _answer(reg, "Syphilis cases in Wayne County, Michigan 2023")
    assert rows["cdc_sti_annual"]["role"] != "context"
    said = " ".join(notes)
    assert "county or county" not in said


def test_the_county_note_names_the_series_once_and_points_forward(reg: Registry) -> None:
    _, notes = _answer(
        reg, "How many clinical C. auris cases were reported in Wayne County, Michigan in 2024?"
    )
    note = next(n for n in notes if "as a whole" in n)
    assert "C. auris (clinical cases)" in note and "Candida auris, clinical" not in note
    assert "role context" not in note and "get_series for Michigan" in note


def test_a_literature_question_has_the_role_column(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, "C. auris isolates published in IDWeek abstracts", fmt="json")
    assert isinstance(out, dict) and out["columns"][4] == "role"
    assert {r[4] for r in out["rows"]} <= set(tools.ROLES)


def test_every_not_people_word_is_a_declared_gate_word(reg: Registry) -> None:
    """A word in not_people_words acts only as an asked_with word of a series the catalog declares is not a
    count of people; none is listed without effect."""
    gates = {
        w.lower()
        for d in reg
        for s in d.semantic.series
        if d.not_a_human_case_count(s.condition)
        for w in s.asked_with
    }
    assert set(reg.words.not_people_words) <= gates, set(reg.words.not_people_words) - gates


# A vaccine named with a population and coverage, or alone (#449).


@pytest.mark.parametrize(
    "question",
    ["Tdap coverage among adolescents", "Tdap coverage among teens", "Tdap coverage in adolescents"],
)
def test_a_population_word_does_not_stop_the_series_being_named(reg: Registry, question: str) -> None:
    found = tools.series_for(reg, question)
    # The teens' series first; the adults' is still shown, after it, and Michigan's report cards hold both.
    assert [ds.id for ds, _ in found][0] == "cdc_nis_teen_coverage"
    assert {ds.id for ds, _ in found} == {
        "cdc_nis_teen_coverage", "cdc_adult_vax_coverage", "mdhhs_imm_report_cards"
    }  # fmt: skip
    assert all("Tdap" in s.label for _, s in found)


@pytest.mark.parametrize(
    ("question", "first"),
    [
        ("Tdap coverage among adolescents in Ohio", "cdc_nis_teen_coverage"),
        ("Tdap coverage among adolescents in Michigan", "mdhhs_imm_report_cards"),
        ("Tdap coverage among adults in Ohio", "cdc_adult_vax_coverage"),
        ("MMR coverage among kindergartners in Ohio", "cdc_schoolvaxview_kindergarten"),
        ("MMR vaccination coverage in children", "cdc_nis_child_coverage"),
    ],
)
def test_the_source_for_the_population_ranks_first(reg: Registry, question: str, first: str) -> None:
    assert next(iter(_answer(reg, question)[0])) == first


def test_a_bare_vaccine_name_is_declined_with_the_wording_to_ask(reg: Registry) -> None:
    assert tools.series_for(reg, "Tdap") == []
    said = str(tools.unknown_condition(reg, "Tdap", "csv"))
    assert "'Tdap' alone doesn't say which figure you want." in said
    assert "For the percent of people vaccinated, ask for 'Tdap vaccination coverage'." in said
    rows = _answer(reg, "Tdap in Michigan")[0]
    why = rows["cdc_nis_teen_coverage"]["why"]
    assert "Tdap vaccination, at least one dose, teens 13-17" in why
    assert "ask for 'Tdap vaccination coverage'" in why


@pytest.mark.parametrize("vaccine", ["Tdap", "HPV", "MenACWY", "Varicella", "Shingles"])
def test_the_suggested_wording_reads_only_vaccination_coverage(reg: Registry, vaccine: str) -> None:
    found = tools.series_for(reg, f"{vaccine} vaccination coverage")
    assert found
    assert all(s.metric in ds.semantic.vaccination_coverage for ds, s in found)


def test_a_hepatitis_a_question_is_never_offered_hepatitis_b_coverage(reg: Registry) -> None:
    said = " ".join(str(row["why"]) for row in _answer(reg, "hepatitis A in Michigan")[0].values())
    assert "Hepatitis B vaccination coverage" not in said


def test_up_to_date_is_read_as_one_phrase_and_names_no_condition(reg: Registry) -> None:
    rows, notes = _answer(reg, "COVID up to date adults")
    assert notes[0].startswith("Read as: condition words covid,")
    assert next(iter(rows)) == "cdc_covid_adult_coverage"
    # Case and death counts are never offered as the answer to a vaccination question.
    assert rows["cdc_nndss_weekly"]["role"] == "context"
