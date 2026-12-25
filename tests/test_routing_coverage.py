"""Routing by declared coverage (#111, #112 items 2 and 3): a source fits a question only when what is declared
about it holds the question's place, condition and years; anything that can't be read is "unknown", never a fit.

The questions are synthetic, written here in the shape of the issue's examples (never eval items). They run against
the real catalog, contracts and semantic models; nothing is fetched.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import coverage, geo, tools
from health_data_registry.live import load_live
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry, load_registry, parse_contract
from tests.conftest import CATALOG, write_registry

ROOT = Path(__file__).resolve().parents[1]
LOCAL = (
    "detroit_dhd_epi_annual",
    "detroit_dhd_covid_archive_daily",
    "detroit_dhd_resp_ed_weekly",
    "detroit_dhd_resp_ed_demographics",
    "detroit_dhd_resp_immunization",
    "detroit_dhd_measles_cases",
    "detroit_dhd_measles_vaccination",
    "detroit_dhd_covid_zip",
    "detroit_dhd_covid_vax_places",
    "detroit_dhd_covid_vax_michigan",
    "detroit_dhd_covid_vax_age",
    "detroit_dhd_covid_vax_sex",
    "detroit_dhd_covid_hospital",
    "detroit_dhd_ehe",
    "detroit_dhd_ryan_white",
    "mdhhs_measles_county",
    "mdhhs_resp_imm_summary",
    "mdhhs_resp_imm_summary_places",
    "mdhhs_resp_imm_covid_state_coverage",
    "mdhhs_resp_imm_flu_state_coverage",
    "mdhhs_resp_imm_covid_state_doses",
    "mdhhs_resp_imm_flu_state_doses",
    "mdhhs_resp_imm_state_age",
    "mdhhs_resp_imm_rsv_older",
    "mdhhs_resp_imm_rsv_infant",
    "mdhhs_resp_admissions",
    "mdhhs_resp_ed_overall",
)  # fmt: skip
WHOLE_MEETINGS = (
    "idweek_abstracts", "shea_abstracts", "apic_abstracts", "icid_abstracts", "stjude_abstracts", "ipasc_abstracts",
    "stihiv_abstracts", "bashh_abstracts", "hivglasgow_abstracts",
)  # fmt: skip
# Served by infection tag, a selection of each meeting, so never a plain "yes".
SELECTIONS = ("aha_abstracts", "acc_abstracts", "asn_abstracts", "ats_abstracts", "chest_abstracts")
ABSTRACTS = (*WHOLE_MEETINGS, *SELECTIONS)
PAPERS = "pubmed_case_reports"  # a narrow selection of reports, so never a plain "yes"

# The provenance a live read's rows carry (live.live_provenance): a snapshot id and the raw sha256s.
TEST_PROVENANCE = (
    "live-20260101T000000Z-test",
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
)


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict)
    return out


def verdicts(registry: Registry, question: str) -> dict[str, tuple[str, str]]:
    out = _json(tools.suggest_datasets(registry, question, fmt="json"))
    return {r[0]: (r[1], r[2]) for r in out["rows"]}


# --------------------------------------------------------------------------------------------- suggest_datasets


@pytest.mark.parametrize(
    "question",
    [
        "Mpox cases in Nigeria since 2022",
        "Pediatric influenza deaths in the US, 2022 to 2024",
        "Brazil tuberculosis incidence 2015 to 2022",
        "Rubeola in NYC in 2025",
        "Chlamydia in California 2023",
        "Hepatitis C in Colorado, 2021-2023",
        "Tuberculosis in Ohio since 2020",
        "Syphilis rates in Illinois 2022",
        "COVID-19 hospitalisations in Ohio 2024",
        "Measles cases in Illinois 2026",
    ],
)
def test_a_local_source_never_fits_a_place_it_does_not_cover(catalogue: Registry, question: str) -> None:
    got = verdicts(catalogue, question)
    for ds_id in LOCAL:
        assert got[ds_id][0] != "yes", (ds_id, got[ds_id])


@pytest.mark.parametrize(
    ("question", "place"),
    [
        ("Mpox cases in Lagos since 2022", "Lagos"),
        ("Tuberculosis incidence in Mordor, 2015 to 2022", "Mordor"),
    ],
)
def test_a_place_that_cant_be_read_is_unknown_never_a_fit(
    catalogue: Registry, question: str, place: str
) -> None:
    out = _json(tools.suggest_datasets(catalogue, question, fmt="json"))
    assert not [r for r in out["rows"] if r[1] == "yes"]
    assert any(
        n.startswith(f"'{place}' isn't a place this server can look up") and "What to do next:" in n
        for n in out["notes"]
    )
    nndss = verdicts(catalogue, question)["cdc_nndss_weekly"]
    assert nndss[0] != "yes" and f"'{place}'" in nndss[1]


@pytest.mark.parametrize(
    "question",
    [
        "Did syphilis rise in Ohio in 2023?",  # a sentence's first word
        "I'm studying syphilis among Black women in Michigan",  # a contraction, a population group
        "Lyme disease in Ohio",  # a condition no source serves
    ],
)
def test_a_capitalised_word_is_a_place_only_where_a_place_goes(catalogue: Registry, question: str) -> None:
    out = _json(tools.suggest_datasets(catalogue, question, fmt="json"))
    assert not any("look up" in r[2] for r in out["rows"]), out["rows"][:3]


def test_lyme_is_a_condition_not_an_unreadable_place(catalogue: Registry) -> None:
    out = _json(tools.suggest_datasets(catalogue, "Lyme disease in Ohio", fmt="json"))
    assert out["notes"][0] == "Read as: condition words lyme, places Ohio, years any."
    assert verdicts(catalogue, "Lyme disease in Ohio")["cdc_nndss_weekly"] == (
        "no",
        "doesn't cover this condition",
    )


def test_two_unreadable_places_are_named_in_plain_words(catalogue: Registry) -> None:
    out = _json(tools.suggest_datasets(catalogue, "Compare legionellosis in Lagos and Mordor", fmt="json"))
    assert verdicts(catalogue, "Compare legionellosis in Lagos and Mordor")["cdc_nndss_weekly"][1].startswith(
        "'Lagos' and 'Mordor' aren't places this server can look up"
    )
    steps = [n for n in out["notes"] if "What to do next:" in n]
    assert len(steps) == 1 and "US places and countries only" in steps[0]


def test_a_question_that_names_no_condition_says_so(catalogue: Registry) -> None:
    out = _json(tools.suggest_datasets(catalogue, "How many cases in Michigan?", fmt="json"))
    assert out["notes"][0] == "Read as: condition words none, places Michigan, years any."
    assert not any(r[2].startswith("doesn't cover this condition") for r in out["rows"])
    assert [n for n in out["notes"] if "What to do next:" in n] == [
        "No condition was named. What to do next: Name the condition (a disease or pathogen) and ask again."
    ]


def test_tb_reaches_the_who_tuberculosis_source(catalogue: Registry) -> None:
    got = verdicts(catalogue, "TB in Nigeria 2020")
    assert got["who_gho_tb_incidence"][0] == "unknown"
    for ds_id in (*ABSTRACTS, "census_county_pop"):
        assert got[ds_id][0] == "no", (ds_id, got[ds_id])
    assert got["census_county_pop"][1].startswith(
        "counts people, not cases: use it as the denominator of a rate (get_rate)"
    )
    assert got["idweek_abstracts"][1].startswith("lists abstracts or published reports, not counts or rates")
    # Nigeria is a country the server knows, so a US source is a plain no, never "can't look it up".
    assert got["cdc_nndss_weekly"][0] == "no" and "Nigeria" in got["cdc_nndss_weekly"][1]


def test_sti_and_hiv_is_a_data_question_not_the_world_congress(catalogue: Registry) -> None:
    out = _json(tools.suggest_datasets(catalogue, "STI & HIV in Michigan 2023", fmt="json"))
    assert "hand_off_to" not in out
    lit = _json(
        tools.suggest_datasets(catalogue, "STI & HIV World Congress abstracts on doxy-PEP", fmt="json")
    )
    assert lit["hand_off_to"] == ["pubmed", "openalex"]


def test_a_hepatitis_b_label_is_no_hit_for_hepatitis_c() -> None:
    assert coverage.words("Hepatitis B, acute") == {"hepatitis b", "hepatitis", "acute"}
    hep_b = frozenset(coverage.words("Hepatitis B, acute"))
    assert coverage.condition_hits(coverage.words("hepatitis c in ohio"), hep_b) == set()
    assert coverage.condition_hits(coverage.words("hepatitis"), hep_b) == {"hepatitis"}
    assert coverage.condition_hits(coverage.words("hepatitis c"), frozenset(coverage.words("Hepatitis C"))) == {
        "hepatitis", "hepatitis c"
    }  # fmt: skip


def test_a_long_question_is_read_in_linear_time(catalogue: Registry) -> None:
    """No question is refused for its length (the maintainer's decision of 12 Dec 2026), so its patterns must stay
    linear: every earlier attack shape, at 50,000 and at 200,000 characters, takes about 4 times as long, never the
    16 times a quadratic pattern would (the "A'" shape took 37 s at 100,000 before coverage.words was anchored)."""
    import time

    def seconds(q: str) -> float:
        t = time.perf_counter()
        out = _json(tools.suggest_datasets(catalogue, q, fmt="json"))
        assert out.get("refused") != "question_too_long"
        return time.perf_counter() - t

    for unit in ("A'", "in A'", "abstract became ", "a-", "-"):
        short, long = ((unit * (n // len(unit) + 1))[:n] for n in (50_000, 200_000))
        small, big = seconds(short), seconds(long)
        assert big < 10 and big < max(8 * small, 0.5), (unit, small, big)


def test_word_pairs_are_the_same_as_before_the_anchor() -> None:
    """coverage.words' "hepatitis b" pattern now starts only where a run of letters and hyphens starts; its pairs are unchanged."""
    import itertools
    import re as re_mod

    old = re_mod.compile(r"([a-z][a-z\-]*)\s+([b-hj-z])(?![a-z0-9\-])")
    new = re_mod.compile(r"(?<![a-z\-])-*([a-z][a-z\-]*)\s+([b-hj-z])(?![a-z0-9\-])")
    for n in range(7):  # every text of up to 6 characters over letters, a hyphen, a digit and a space
        for chars in itertools.product("ab-1 z", repeat=n):
            text = "".join(chars)
            assert old.findall(text) == new.findall(text), text
    assert coverage.words("Hepatitis B, acute") >= {"hepatitis b"}
    assert coverage.words("x-ray b") >= {"x-ray b"}


def test_a_gbd_measure_is_handed_to_the_gbd_connector(catalogue: Registry) -> None:
    out = _json(
        tools.suggest_datasets(catalogue, "Years of life lost to tuberculosis in Pakistan", fmt="json")
    )
    rows = {r[0]: r for r in out["rows"]}
    assert {r[1] for r in rows.values()} == {"no"}
    for ds_id in ABSTRACTS:
        assert "years of life lost is a modelled GBD estimate" in rows[ds_id][2]
    # The IHME call is the first next step, then one line on what this registry holds (#185, 4 Dec baselines).
    assert out["notes"][0].startswith("YLLs come from the Global Burden of Disease study")
    assert out["notes"][1].startswith("This registry holds observed figures only")
    assert any("measure='ylls'" in c for c in out["outside_registry"])


# --------------------------------------------------------------------------------------------- literature (#106)


def _data_sources(registry: Registry) -> list[str]:
    return [ds.id for ds in registry if ds.id not in (*ABSTRACTS, PAPERS)]


@pytest.mark.parametrize(
    "question",
    [
        "Has anyone presented abstracts on doxycycline post-exposure prophylaxis for STI prevention?",
        "Prior work on C. auris in Michigan",
        "Published papers on antimicrobial stewardship in nursing homes",
        "Case reports of melioidosis after a hurricane",
        "Is there literature on syphilis screening in emergency departments?",
    ],
)
def test_a_literature_question_goes_to_the_abstracts_and_the_hand_off(
    catalogue: Registry, question: str
) -> None:
    out = _json(tools.suggest_datasets(catalogue, question, fmt="json"))
    got = {r[0]: (r[1], r[2]) for r in out["rows"]}
    assert {ds_id for ds_id, v in got.items() if v[0] == "yes"} == set(WHOLE_MEETINGS)
    assert {got[ds_id][0] for ds_id in SELECTIONS} == {"unknown"}
    for ds_id in _data_sources(catalogue):
        assert got[ds_id] == ("no", "holds numbers (counts, rates or populations), not papers or abstracts")
    assert out["hand_off_to"] == ["pubmed", "openalex"]
    assert any(n.startswith("For published papers beyond those, search your PubMed") for n in out["notes"])
    assert out["notes"][0].startswith("Read as: a literature question")
    for row in out["rows"]:
        if row[0] in ABSTRACTS:
            assert row[3].endswith("the title, DOI and link of each")
    assert any(n.startswith("Run find_prior_work(condition=") for n in out["notes"])
    assert got[PAPERS][0] == "unknown"


def test_the_hand_off_carries_the_topic_not_the_question_words(catalogue: Registry) -> None:
    question = "Has anyone presented abstracts on doxycycline post-exposure prophylaxis at IDWeek 2024?"
    out = _json(tools.suggest_datasets(catalogue, question, fmt="json"))
    assert out["notes"][0] == (
        "Read as: a literature question (papers, abstracts or prior work) about 'doxycycline post-exposure "
        "prophylaxis', meetings IDWeek, years 2024."
    )
    assert out["notes"][1] == (
        "Run find_prior_work(condition='doxycycline post-exposure prophylaxis', years='2024', conference='IDWeek'): "
        "it searches the conference abstracts and published case reports held here."
    )
    assert out["notes"][2] == (
        "For published papers beyond those, search your PubMed connector (or OpenAlex, if you have it) for "
        "'doxycycline post-exposure prophylaxis'."
    )
    c_auris = _json(tools.suggest_datasets(catalogue, "Prior work on C. auris in Michigan", fmt="json"))
    assert "about 'C. auris Michigan'" in c_auris["notes"][0]


def test_a_named_meeting_narrows_to_its_own_abstracts(catalogue: Registry) -> None:
    got = verdicts(catalogue, "SHEA Spring abstracts on CLABSI in 2022")
    assert got["shea_abstracts"] == ("yes", "fits")
    assert got["idweek_abstracts"] == ("no", "holds IDWeek abstracts only, not SHEA Spring")
    assert got["apic_abstracts"][0] == "no" and got["icid_abstracts"][0] == "no"
    # Naming the meeting alone makes it a literature question.
    at_idweek = verdicts(catalogue, "C. auris at IDWeek")
    assert at_idweek["idweek_abstracts"] == ("yes", "fits") and at_idweek["cdc_nndss_weekly"][0] == "no"


def test_abstract_years_outside_the_table_are_a_no(catalogue: Registry) -> None:
    got = verdicts(catalogue, "SHEA abstracts on CLABSI in 2019")
    assert got["shea_abstracts"] == ("no", "holds SHEA Spring Conference abstracts for 2020-present only")


def test_a_meeting_with_no_table_here_goes_to_the_hand_off(catalogue: Registry) -> None:
    out = _json(tools.suggest_datasets(catalogue, "CROI abstracts on long-acting cabotegravir", fmt="json"))
    assert "yes" not in {r[1] for r in out["rows"]}
    assert (
        "No abstract table here holds CROI: for its abstracts and papers, search your PubMed connector (or "
        "OpenAlex, if you have it)." in out["notes"]
    )
    assert out["hand_off_to"] == ["pubmed", "openalex"]


def test_how_often_abstracts_became_papers_points_to_the_outlook(catalogue: Registry) -> None:
    out = _json(
        tools.suggest_datasets(catalogue, "How often do IDWeek abstracts become full papers?", fmt="json")
    )
    assert out["notes"][1] == (
        "For how often a meeting's presented abstracts became full papers, use get_publication_outlook with "
        "conference 'IDWeek': it answers from reviewed published base rates."
    )


def test_the_hand_off_shows_in_csv_too(catalogue: Registry) -> None:
    out = tools.suggest_datasets(catalogue, "Prior work on C. auris", fmt="csv")
    assert (
        isinstance(out, str)
        and "# Literature connectors to search:\n#   PubMed\n" in out
        and "hand_off_to" not in out
    )
    assert "#   OpenAlex\n" in out


@pytest.mark.parametrize(
    "question",
    [
        "Patients presented to the ED with influenza in Detroit",  # "presented to", not "presented at"
        "AIDS cases in Ohio 2022",  # a condition, never the International AIDS Conference
        "Chlamydia in California 2023",
    ],
)
def test_a_data_question_is_not_read_as_literature(catalogue: Registry, question: str) -> None:
    out = _json(tools.suggest_datasets(catalogue, question, fmt="json"))
    assert "hand_off_to" not in out
    assert not out["notes"][0].startswith("Read as: a literature question")


def test_generic_words_alone_never_fit(catalogue: Registry) -> None:
    got = verdicts(catalogue, "Cases and deaths per year in Ohio")
    assert "yes" not in {v[0] for v in got.values()}
    assert got["cdc_nndss_weekly"] == (  # it declares Ohio (#223): only the condition is missing
        "unknown",
        "the question names no specific condition (a disease or pathogen)",
    )


def _declaring(registry: Registry, ds_id: str, place: dict[str, Any]) -> Registry:
    """The registry with one source's contract declaring its conformed places (as stage c's contracts will)."""
    from dataclasses import replace

    return replace(registry, datasets={**registry.datasets, ds_id: _conforming(registry.get(ds_id), place)})


def _undeclaring(registry: Registry, ds_id: str) -> Registry:
    """The registry with one source's contract declaring no places."""
    from dataclasses import replace

    ds = registry.get(ds_id)
    schema = dict(ds.contract.raw["schema"][0])
    schema["customProperties"] = [
        p for p in schema["customProperties"] if p["property"] != "conformedDimensions"
    ]
    bare = replace(ds, contract=parse_contract({**ds.contract.raw, "schema": [schema]}, expected_id=ds.id))
    return replace(registry, datasets={**registry.datasets, ds_id: bare})


def _conforming(ds: Dataset, place: dict[str, Any]) -> Dataset:
    """The source with its contract also declaring conformedDimensions.place, parsed by the registry (#247): the
    same checks a contract file gets when the registry loads, never a patched `raw`."""
    from dataclasses import replace

    schema = dict(ds.contract.raw["schema"][0])
    schema["customProperties"] = [
        *schema.get("customProperties", []),
        {"property": "conformedDimensions", "value": {"place": place}},
    ]
    return replace(ds, contract=parse_contract({**ds.contract.raw, "schema": [schema]}, expected_id=ds.id))


def test_a_question_fits_only_a_source_that_declares_its_place(catalogue: Registry) -> None:
    got = verdicts(catalogue, "Tuberculosis in Detroit 2023")
    assert got["detroit_dhd_epi_annual"] == ("yes", "fits")
    assert verdicts(catalogue, "Tuberculosis in Ohio 2023")["detroit_dhd_epi_annual"] == (
        "no",
        "covers Detroit and Michigan only, not Ohio",
    )
    # The same question against a contract that declares no places: unknown, never a fit.
    assert verdicts(_undeclaring(catalogue, "detroit_dhd_epi_annual"), "Tuberculosis in Detroit 2023")[
        "detroit_dhd_epi_annual"
    ] == (
        "unknown",
        "this source doesn't declare which places it covers yet, so it isn't known whether it covers Detroit",
    )


# Sources whose contracts declare their places from an exact structural fact (#223): NNDSS's reporting areas, the
# Census file's states and counties, the MDHHS dashboard's 83 Michigan counties, and the city of the Detroit dashboards.
DECLARES_PLACES = frozenset(LOCAL) | {
    "cdc_nndss_weekly",
    "census_county_pop",
    "detroit_dhd_covid_deaths_daily",
    "detroit_dhd_covid_demographics",
}


@pytest.mark.parametrize(
    ("question", "source", "place"),
    [
        ("Chlamydia in California 2023", "cdc_nndss_weekly", "California"),
        ("C. difficile infections 2020", "cdc_haicviz_cdi", None),
        ("Carbapenem-resistant Enterobacterales in Michigan 2021", "cdc_nhsn_ar_hai", "Michigan"),
        (
            "RSV hospitalizations in Michigan 2024",
            "cdc_respnet",
            "Michigan",
        ),  # "RSV" is in the publisher's name
        ("Tuberculosis incidence by country 2020", "who_gho_tb_incidence", None),
        ("Population of Michigan in 2022", "census_county_pop", "Michigan"),
        ("Tuberculosis in Detroit 2023", "detroit_dhd_epi_annual", "Detroit"),
        ("COVID-19 cases in Detroit 2021", "detroit_dhd_covid_archive_daily", "Detroit"),
        ("COVID-19 deaths in Detroit 2021", "detroit_dhd_covid_deaths_daily", "Detroit"),
        ("COVID-19 deaths in Detroit by race", "detroit_dhd_covid_demographics", "Detroit"),
        ("COVID-19 cases in Detroit by age group", "detroit_dhd_covid_demographics", "Detroit"),
        ("Influenza emergency department visits in Detroit 2026", "detroit_dhd_resp_ed_weekly", "Detroit"),
        ("Measles cases in Detroit 2025", "detroit_dhd_measles_cases", "Detroit"),
        ("Influenza immunization coverage in Detroit 2026", "detroit_dhd_resp_immunization", "Detroit"),
        ("Measles in Michigan 2026", "mdhhs_measles_county", "Michigan"),
        ("Influenza immunization coverage in Michigan 2026", "mdhhs_resp_imm_flu_state_coverage", "Michigan"),
    ],
)
def test_a_question_reaches_its_source(
    catalogue: Registry, question: str, source: str, place: str | None
) -> None:
    """A source whose contract declares the place fits ("yes"); any other is "unknown" for the place alone: offered,
    with the one open question named, and never ranked under a source that can't answer."""
    rows = _json(tools.suggest_datasets(catalogue, question, fmt="json"))["rows"]
    at = [r[0] for r in rows].index(source)
    why = "this source doesn't declare which places it covers yet"
    if source in DECLARES_PLACES:
        assert rows[at][1:3] == ["yes", "fits"]
        assert all(r[1] == "yes" for r in rows[:at])
        return
    assert rows[at][1:3] == [
        "unknown",
        f"{why}, so it isn't known whether it covers {place}" if place else why,
    ]
    assert all(r[1] != "no" for r in rows[:at])


def test_a_federal_catchment_source_is_never_a_fit_for_a_state_it_may_not_cover(catalogue: Registry) -> None:
    """RESP-NET is a CDC network of selected counties in some states: being federal says nothing about Texas."""
    out = _json(tools.suggest_datasets(catalogue, "RSV hospitalizations in Texas 2024", fmt="json"))
    got = {r[0]: (r[1], r[2]) for r in out["rows"]}
    assert got["cdc_respnet"] == (
        "unknown",
        "this source doesn't declare which places it covers yet, so it isn't known whether it covers Texas",
    )
    assert "yes" not in {v[0] for v in got.values()}
    # The next step, in plain words (#904): which source may have it, and how to find out for Texas.
    assert any(
        "may have" in n and "get_series for Texas shows whether it has rows" in n for n in out["notes"]
    ), out["notes"]
    # The EIP sites pooled into one figure are not the whole country either: the catalog declares its geography as
    # surveillance sites, so a national question is told so, and the row is still shown.
    cdi = verdicts(catalogue, "C. difficile infections in the United States 2020")["cdc_haicviz_cdi"]
    # In plain words, never the catalog's token (hard rule 12).
    assert cdi[0] == "no" and "pooled surveillance sites" in cdi[1] and "not nation" in cdi[1], cdi
    assert "surveillance_sites" not in cdi[1], cdi


def test_a_nationwide_declaration_is_unknown_for_a_city(catalogue: Registry) -> None:
    """A country declaration says nothing about which cities a source reports apart from their states."""
    declared = _declaring(
        catalogue, "cdc_nhsn_ar_hai", {"match": "fixed", "fixed": {"name": "United States", "key": "USA"}}
    )
    cov = coverage.declared_coverage(declared.get("cdc_nhsn_ar_hai"))
    assert cov.nationwide and cov.holds("US-36") and cov.holds("US-36/nyc") is None
    # NNDSS declares New York City itself (a reporting area), never Detroit.
    nndss = coverage.declared_coverage(catalogue.get("cdc_nndss_weekly"))
    assert nndss.holds("US-36/nyc") and nndss.holds("US-26163/detroit") is None
    got = verdicts(catalogue, "Tuberculosis in Detroit 2023")
    assert got["cdc_nndss_weekly"][0] == "unknown" and got["cdc_nndss_weekly"][1].endswith(
        "but doesn't declare which cities it reports apart from their states, so not whether it reports Detroit; "
        "the nearest place it reports is Michigan"
    )
    assert got["cdc_respnet"][0] == "no" and "cities" not in got["cdc_respnet"][1]  # its levels stop at state


@pytest.mark.parametrize("level", ["city", "federal", "international"])
def test_level_never_declares_places(tmp_path: Path, level: str) -> None:
    """The publisher's jurisdiction is not the dataset's coverage: whatever the level, no places are declared."""
    catalog = CATALOG.replace("level: federal", f"level: {level}").replace(
        "[nation, state]", "[nation, state, city]"
    )
    registry = load_registry(write_registry(tmp_path / level, catalog=catalog))
    assert verdicts(registry, "syphilis in Ohio 2023")["toy_cases"] == (
        "unknown",
        "this source doesn't declare which places it covers yet, so it isn't known whether it covers Ohio",
    )
    assert verdicts(registry, "syphilis 2023")["toy_cases"] == (
        "unknown",
        "this source doesn't declare which places it covers yet",
    )


# --------------------------------------------------------------------------------------------- coverage


CONFORMED = {
    "property": "conformedDimensions",
    "value": {
        "place": {
            "match": "state_name",
            "column": "location_label",
            "places": {
                "Detroit Case Rate": {"key": "US-26163/detroit", "level": "city"},
                "Michigan Case Rate": {"key": "US-26", "level": "state"},
                "Pooled sites": {"parent": "USA"},  # a part of a place, with no key of its own: not coverage
            },
        }
    },
}


def test_declared_coverage_reads_the_contracts_conformed_places(catalogue: Registry) -> None:

    ds = catalogue.get("detroit_dhd_epi_annual")
    undeclared = coverage.declared_coverage(_undeclaring(catalogue, ds.id).get(ds.id))
    assert undeclared.place_keys is None and undeclared.place_words == "no places declared yet"
    assert undeclared.holds("US-26") is None and not undeclared.nationwide
    cov = coverage.declared_coverage(_conforming(ds, CONFORMED["value"]["place"]))
    assert cov.place_keys == {"US-26163/detroit", "US-26"}
    assert cov.place_words == "Detroit and Michigan" and not cov.nationwide
    assert cov.holds("US-26") and cov.holds("US-26163/detroit")
    assert cov.holds("US-26163") is None  # a county: this source's rows don't go down to counties
    assert cov.holds("US-06") is False and cov.holds("USA") is False
    assert {"tuberculosis", "chlamydia", "syphilis"} <= cov.condition_words
    assert not {"detroit", "health", "cases", "rate"} & cov.condition_words


def test_a_fixed_place_is_declared_coverage(catalogue: Registry) -> None:

    ds = catalogue.get("detroit_dhd_covid_archive_daily")
    place = {"match": "fixed", "fixed": {"name": "City of Detroit", "key": "US-26163/detroit"}}
    cov = coverage.declared_coverage(_conforming(ds, place))
    assert cov.place_keys == {"US-26163/detroit"} and cov.place_words == "Detroit"
    assert cov.holds("US-26") is False


def test_declared_coverage_from_the_catalog(catalogue: Registry) -> None:
    nndss = coverage.declared_coverage(catalogue.get("cdc_nndss_weekly"))
    # Declared in the contract's coverage block (#223), never read from level: federal.
    assert nndss.place_keys is not None and nndss.nationwide and nndss.holds("US-36")
    assert nndss.partial_note("US-36") is not None and nndss.partial_note("US-39") is None
    assert {"legionella", "candida", "syphilis"} <= nndss.condition_words  # GBD crosswalk pathogens count too
    assert nndss.holds_years(2020, 2023) and nndss.holds_years(2030, None) and nndss.holds_years(2022, 2022)
    assert not nndss.holds_years(None, 2021) and not nndss.holds_years(2010, 2021)
    cdi = coverage.declared_coverage(catalogue.get("cdc_haicviz_cdi"))
    assert cdi.holds_years(2022, None) and not cdi.holds_years(2023, None)
    assert coverage.words("a TB e-x") == {"tb", "e-x"}  # single letters dropped
    who = coverage.declared_coverage(catalogue.get("who_gho_tb_incidence"))
    assert who.place_keys is None and who.holds("NGA") is None  # level: international names no country
    assert coverage.declared_coverage(catalogue.get("idweek_abstracts")).place_keys is None
    assert coverage.declared_coverage(catalogue.get("census_county_pop")).condition_words == frozenset()
    assert coverage.declared_coverage(catalogue.get("idweek_abstracts")).condition_words == frozenset()
    assert {"q fever", "c auris", "influenza", "associated"} & coverage.words(
        "Q fever; C. auris; influenza-associated"
    ) == {"q fever", "c auris", "influenza", "associated"}


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Rubeola in NYC", [("New York City", "US-36/nyc")]),
        ("measles in New York City and New York", [("New York City", "US-36/nyc"), ("New York", "US-36")]),
        ("TB in West Virginia", [("West Virginia", "US-54")]),
        ("flu in Washington, DC", [("District of Columbia", "US-11")]),
        ("deaths in the U.S. and Detroit", [("Detroit", "US-26163/detroit"), ("United States", "USA")]),
        ("tell us about USA flu", [("United States", "USA")]),
        ("tell us about flu", []),
    ],
)
def test_places_named(text: str, found: list[tuple[str, str]]) -> None:
    assert geo.places_named(text)[0] == found


@pytest.mark.parametrize(
    ("outer", "inner", "held"),
    [
        ("USA", "US-26163/detroit", True), ("US-26", "US-26163", True), ("US-26163", "US-26", False),
        ("US-26163/detroit", "US-26163", False), ("USA", "NGA", False), ("US-36", "US-36/nyc", True),
    ],
)  # fmt: skip
def test_within(outer: str, inner: str, held: bool) -> None:
    assert geo.within(outer, inner) is held


def test_key_for() -> None:
    assert [geo.key_for(x) for x in ("Ohio", "OH", "United States", "nyc", "Detroit", "Travis County, Texas")] == [
        "US-39", "US-39", "USA", "US-36/nyc", "US-26163/detroit", "US-48"
    ]  # fmt: skip
    assert geo.key_for("Lagos") is None


# --------------------------------------------------------------------------------------------- live sources


class Getter:
    """Counts publisher reads; every read fails, as an unreachable host would."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, url: str, *a: Any, **kw: Any) -> Any:
        self.calls.append(url)
        raise ConnectionResetError("the host closed the connection")


def live_engine(catalogue: Registry, tmp_path: Path) -> tuple[Engine, Getter]:
    get = Getter()
    eng = Engine(registry=catalogue, lake=tmp_path / "lake", hub=None, fetch_at_run_time=True, getter=get)
    return eng, get


def test_a_live_source_is_not_read_for_a_place_its_declaration_leaves_out(
    catalogue: Registry, tmp_path: Path
) -> None:
    declared = _declaring(catalogue, "detroit_dhd_epi_annual", CONFORMED["value"]["place"])
    eng, get = live_engine(declared, tmp_path)
    out = _json(tools.get_series(declared, eng, condition="Tuberculosis", locations=["California"],
                                 source_id="detroit_dhd_epi_annual", fmt="json"))  # fmt: skip
    assert get.calls == []  # never read: its declared coverage doesn't hold California
    assert out["refused"] == "place_not_covered"
    assert out["message"] == (
        "The sources that report 'Tuberculosis' don't cover California, so no numbers are shown. "
        "detroit_dhd_epi_annual was not read for California: it covers Detroit and Michigan only."
    )
    assert out["next_step"] == "Ask again for a place one of these sources covers, as named above."


@pytest.mark.parametrize("places", [["Detroit"], ["California"], ["Lagos"]])
def test_a_live_source_with_no_declared_places_is_read(
    catalogue: Registry, tmp_path: Path, places: list[str]
) -> None:
    """Undeclared coverage is unknown, never "not covered": the source is read (#185 review)."""
    catalogue = _undeclaring(catalogue, "detroit_dhd_epi_annual")
    assert tools.not_read_live(catalogue.get("detroit_dhd_epi_annual"), places) is None
    assert tools.not_read_live(catalogue.get("who_gho_tb_incidence"), ["United States"]) is None
    eng, get = live_engine(catalogue, tmp_path)
    tools.get_series(catalogue, eng, condition="Tuberculosis", locations=places, source_id="detroit_dhd_epi_annual",
                     fmt="json")  # fmt: skip
    assert len(get.calls) == 1


def test_an_unnamed_place_never_unlocks_a_place_the_declaration_leaves_out(catalogue: Registry) -> None:
    declared = _declaring(catalogue, "detroit_dhd_epi_annual", CONFORMED["value"]["place"]).get(
        "detroit_dhd_epi_annual"
    )
    assert tools.not_read_live(declared, ["Texas", "zzz"]) is not None
    assert tools.not_read_live(declared, ["Texas", "Detroit"]) is None
    assert tools.not_read_live(declared, ["zzz"]) is None  # nothing it can check: read


def test_a_live_source_that_fails_gives_one_refusal(catalogue: Registry, tmp_path: Path) -> None:
    eng, get = live_engine(catalogue, tmp_path)
    out = _json(tools.get_series(catalogue, eng, condition="Tuberculosis", source_id="detroit_dhd_epi_annual",
                                 fmt="json"))  # fmt: skip
    mentions = [n for n in out["notes"] if n.startswith("detroit_dhd_epi_annual: ")]
    assert len(mentions) == 1 and "could not be reached" in mentions[0]  # one read, one refusal
    assert len(get.calls) == 1 and out["rows"] == []


def test_a_detroit_read_with_no_suppressed_count_loads(catalogue: Registry) -> None:
    """The dashboard writes 'SUM(Cases) flag' only on a suppressed mark, so a clean read carries none of it."""
    ds = catalogue.get("detroit_dhd_epi_annual")
    rows = [
        {"view": "TB", "worksheet": "TByear", "Location (alias)": place, "YEAR(Year)": "2024",
         "hdr_read_date": "2026-11-24",
         "SUM(Cases) (alias)": cases, "SUM(Rate)": rate}
        for place, cases, rate in (("Detroit Case Rate", "44", "6.8"), ("Michigan Case Rate", "150", "1.5"))
    ]  # fmt: skip
    con = duckdb.connect(":memory:")
    staged = load_live(con, ds, rows, provenance=TEST_PROVENANCE)
    assert staged.staging.row_count == 2
    _rules_ran_clean(staged, con, ds.id, ["cases_flag"])


# --------------------------------------------------------------------------------------------- source_id


def test_get_series_honours_source_id(catalogue: Registry, tmp_path: Path) -> None:
    eng = Engine(registry=catalogue, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    abstracts = _json(
        tools.get_series(catalogue, eng, condition="Candida auris", source_id="idweek_abstracts", fmt="json")
    )
    assert abstracts["refused"] == "source_has_no_series"
    assert abstracts["message"].startswith("IDWeek abstracts (Open Forum Infectious Diseases supplement) "
                                           "(idweek_abstracts) is a list of abstracts or published reports")  # fmt: skip
    assert abstracts["next_step"].startswith(
        "To search these now, use find_prior_work, or browse them at https://academic.oup.com/ofid"
    )
    missing = _json(tools.get_series(catalogue, eng, condition="Candida auris", source_id="nope", fmt="json"))
    assert missing["refused"] == "unknown_dataset" and "There's no source called 'nope'" in missing["message"]
    census = _json(
        tools.get_series(catalogue, eng, condition="Candida auris", source_id="census_county_pop", fmt="json")
    )
    assert census["refused"] == "unknown_condition"
    # The whole catalog is checked first: the sources that do report it are named (served_elsewhere).
    assert (
        census["message"]
        == "census_county_pop doesn't report 'Candida auris', but other sources here do, listed below."
    )
    assert any("cdc_nndss_weekly" in x for x in census["served_elsewhere"])
    assert not census.get("nearest_served")  # never another source's labels
    assert (
        census["next_step"]
        == "Ask again without source_id to get the other sources that report it, listed below."
    )


def test_query_sql_on_a_private_source_offers_no_other_tool(catalogue: Registry, tmp_path: Path) -> None:
    eng = Engine(registry=catalogue, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    out = _json(tools.query_sql(eng, "SELECT doi FROM idweek_abstracts", fmt="json"))
    assert out["refused"] in ("private_store_unavailable", "private_store_refused")
    assert "No other tool reads idweek_abstracts yet. A tool" in out["message"]
    assert "other tools (get_series" not in out["message"]
    assert out["next_step"].startswith("For now, browse the abstracts at https://")
    # A refusal that has nothing to do with the private store keeps the general guidance.
    other = _json(tools.query_sql(eng, "DELETE FROM idweek_abstracts", fmt="json"))
    assert "No other tool reads" not in other["message"]


def _rules_ran_clean(staged: Any, con: duckdb.DuckDBPyConnection, table: str, flags: list[str],
                     expected_fail: frozenset[str] = frozenset()) -> None:  # fmt: skip
    """Every contract rule ran on the flagless read (no rule error), the count-flag rule passed, only the named
    rules failed, and each flag column is there and empty."""
    assert staged.quality.rule_errors == ()
    status = {r["test"]: r["status"] for r in staged.quality.results}
    assert status["empty_count_only_where_flagged"] == "pass"
    assert {t for t, s in status.items() if s != "pass"} == expected_fail
    got = con.execute(f"SELECT {', '.join(flags)} FROM {table}").fetchall()
    assert got and all(v is None for row in got for v in row)


def test_detroit_contract_reads_the_flag_only_when_shown(catalogue: Registry) -> None:
    col = catalogue.get("detroit_dhd_epi_annual").contract.column("cases_flag")
    assert col.may_be_empty  # exercised by test_a_detroit_read_with_no_suppressed_count_loads


def test_an_mdhhs_read_with_no_suppressed_county_loads(catalogue: Registry) -> None:
    """The Case Map writes its count flags only on a suppressed county, so a clean read carries neither."""
    ds = catalogue.get("mdhhs_measles_county")
    rows = [
        {"view": "CaseMap", "worksheet": "Case By Cty Map", "County (alias)": county,
         "c_Case Indicator (alias)": "Reported Case(s)", "SUM(c_Total Cases Reported) (alias)": total,
         "hdr_read_date": "2026-11-24",
         "SUM(c_Outbreak Cases) (alias)": outbreak}
        for county, total, outbreak in (("Wayne", "3", "2"), ("Kent", "1", "0"))
    ]  # fmt: skip
    con = duckdb.connect(":memory:")
    staged = load_live(con, ds, rows, provenance=TEST_PROVENANCE)
    assert staged.staging.row_count == 2
    # Two synthetic counties, not Michigan's 83: every_county_once fails on purpose, and nothing else does.
    _rules_ran_clean(
        staged, con, ds.id, ["total_cases_flag", "outbreak_cases_flag"], frozenset({"every_county_once"})
    )


def test_a_live_state_source_is_read_for_a_city_inside_it(catalogue: Registry) -> None:
    """A state declaration says nothing about a city reported apart from it: unknown, so it is read."""

    ds = catalogue.get("detroit_dhd_epi_annual")
    place = {"match": "fixed", "fixed": {"name": "Michigan", "key": "US-26"}}
    state_only = _conforming(ds, place)
    assert tools.not_read_live(state_only, ["Michigan"]) is None
    assert tools.not_read_live(state_only, ["Detroit"]) is None
    assert tools.not_read_live(state_only, ["Ohio"]) == (
        "detroit_dhd_epi_annual was not read for Ohio: it covers Michigan only."
    )


def test_a_city_source_is_not_ruled_out_by_a_county_named_beside_its_city(catalogue: Registry) -> None:
    """Lead's reproduction, 11 Dec 2026: "Legionella, syphilis and hepatitis C cases in Detroit and Wayne County,
    2014-2024" marked the Detroit Health Department's source "no: not county" because Wayne County was named too. A
    source that reports at one level the question names stays in the answer, saying which level it lacks."""
    q = "Legionella, syphilis and hepatitis C cases in Detroit and Wayne County, 2014-2024"
    can, why = verdicts(catalogue, q)["detroit_dhd_epi_annual"]
    assert (
        can == "yes"
        and "goes down to city, state only, not county, so it answers for Detroit and not for Wayne County"
        in why
    )
    # A source holding none of the levels asked is still a no.
    assert verdicts(catalogue, "syphilis in Wayne County")["detroit_dhd_epi_annual"][0] == "no"
    # Review of #725: a breakdown of a named place ("Michigan counties") still rules out a source without it.
    got = verdicts(catalogue, "syphilis in Michigan counties")
    for source in ("cdc_nndss_weekly", "cdc_nndss_annual_tables", "detroit_dhd_epi_annual"):
        assert got[source][0] == "no" and "not county" in got[source][1], (source, got[source])
    assert (
        "some of the places asked"
        not in verdicts(catalogue, "syphilis by state nationally")["cdc_sti_annual"][1]
    )
    # A state after "County," only says which county (#681): a state-only source stays a no.
    got = verdicts(catalogue, "syphilis in Wayne County, Michigan")
    assert got["cdc_nndss_weekly"][0] == "no" and "not county" in got["cdc_nndss_weekly"][1]


def test_years_a_source_holds_only_in_part_are_named() -> None:
    """A source that holds only part of the asked years says which years it lacks (a clinician asking for a
    2014-2024 history was told nothing of NNDSS weekly starting in 2022)."""
    from health_data_registry.coverage import Coverage

    def cov(start: int, end: int | None) -> Coverage:
        return Coverage(place_keys=None, place_words="", condition_words=frozenset(), year_start=start,
                        year_end=end, label_words=frozenset())  # fmt: skip

    assert cov(2022, None).years_outside(2014, 2024) == ["2014 to 2021"]
    assert cov(2023, 2023).years_outside(2014, 2024) == ["2014 to 2022", "2024"]
    assert cov(2019, 2023).years_outside(2018, 2025) == ["2018", "2024 to 2025"]
    assert cov(2022, None).years_outside(2022, 2030) == []  # an open end holds every later year asked
    assert cov(2022, 2024).years_outside(None, 2023) == []  # an open start asked is not a gap
    assert cov(2022, 2024).years_outside(2023, None) == []
    assert cov(2022, 2024).years_outside(2021, None) == ["2021"]


def test_suggest_names_the_years_a_fitting_or_unknown_source_lacks(catalogue: Registry) -> None:
    got = verdicts(catalogue, "legionellosis in Michigan 2014-2024")
    can, why = got["cdc_nndss_weekly"]
    assert can != "no" and why.endswith("holds 2022 onward only, so nothing for 2014 to 2021")
    assert got["cdc_nndss_annual_tables"][1].endswith("holds 2023 only, so nothing for 2014 to 2022 or 2024")
    assert (
        "nothing for" not in verdicts(catalogue, "legionellosis in Michigan 2022-2024")["cdc_nndss_weekly"][1]
    )


def test_a_covariates_reason_says_each_thing_once_and_its_own_missing_years(catalogue: Registry) -> None:
    """Review of #696: the partner's missing years leaked into the covariate's reason, sentences repeated, and an
    unknown covariate read "fits". The missing years are said last, each source's own."""
    got = verdicts(catalogue, "measles counties 2022-2026")
    can, why = got["cdc_svi_county"]
    assert can == "unknown" and "fits;" not in why
    parts = [p.strip() for p in why.split(";")]
    assert len(parts) == len(set(parts)), why
    assert why.endswith("holds 2022 only, so nothing for 2023 to 2026")
    assert "nothing for 2022 to 2025" not in why  # the measles source's gap is said on its own row only
    assert got["mdhhs_measles_county"][1].endswith("holds 2026 onward only, so nothing for 2022 to 2025")


def test_a_source_holding_more_of_the_asked_years_ranks_first_among_equals(catalogue: Registry) -> None:
    out = _json(tools.suggest_datasets(catalogue, "legionellosis in Michigan 2014-2024", fmt="json"))
    ids = [r[0] for r in out["rows"]]
    assert ids.index("cdc_nndss_weekly") < ids.index("cdc_nndss_annual_tables")  # 3 years held before 1


def test_a_fitting_source_that_lacks_years_reads_as_one_verdict() -> None:
    """better-writing review of #696: "fits; covers ..." read as two verdicts."""
    from health_data_registry.coverage import Coverage

    c = Coverage(place_keys=None, place_words="", condition_words=frozenset(), year_start=2022, year_end=None,
                 label_words=frozenset())  # fmt: skip
    assert c.held_words == "2022 onward"
    assert (
        tools._year_span([2014, 2024]) == "2014 to 2024"
    )  # the notes read the asked years in the same words


def test_condition_names_by_source_on_the_catalog(catalogue: Registry) -> None:
    """The fallback over the real catalog: "auris" names the Candida auris names by the one word they share, and
    "vaccination", a word some names hold but that only gates a series, names nothing."""
    named = tools.condition_names_by_source(catalogue, tools.read_question(catalogue, "auris"))
    assert named["cdc_nndss_weekly"] == ["Candida auris, clinical", "Candida auris, screening"]
    assert {k for k, v in named.items() if v} == {
        "cdc_arln_cauris",
        "cdc_nndss_annual_tables",
        "cdc_nndss_weekly",
    }
    vaccination = tools.condition_names_by_source(catalogue, tools.read_question(catalogue, "vaccination"))
    assert not any(vaccination.values())


def test_an_empty_gbd_aligned_table_says_the_place_is_not_covered(
    catalogue: Registry, tmp_path: Path
) -> None:
    # #795: it showed an empty table with only a "not read" note, which reads as "no cases".
    declared = _declaring(catalogue, "detroit_dhd_epi_annual", CONFORMED["value"]["place"])
    from dataclasses import replace

    ds = declared.get("detroit_dhd_epi_annual")
    only = replace(declared, datasets={ds.id: ds})
    eng, get = live_engine(only, tmp_path)
    out = _json(tools.get_aligned_with_gbd(only, eng, condition="Tuberculosis", locations=["California"],
                                           fmt="json"))  # fmt: skip
    assert get.calls == [] and out["rows"] == []
    assert out["refused"] == ["place_not_covered"]
    assert out["notes"][0].startswith("The sources that report 'Tuberculosis' don't cover California")
