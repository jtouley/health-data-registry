"""Routing and tool wording found by the MCP tests of 2 Dec 2026 (hepvax, resp, DEV, hosted, HAI, live, NNDSS).

Each test asks the question a physician asked there, with the same tool call, on the real catalog, contracts and
semantic models and hand-written rows (hard rule 5). What each pins:
- a plain disease question never gets vaccination coverage named like the disease;
- a modelled measure (DALYs, YLLs) goes to the IHME GBD connector with the call to run, never to a local source;
- a subgroup the publisher declares (sex, age group) is read from its own rows, never refused as missing;
- suggest_datasets says "yes, fits" only for a source whose declarations hold the condition, place and years;
- declines name what is true: no echo of the words asked, no note about rows that weren't returned.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.hub import NOT_ON_HUB_PHRASE, HubError, not_on_hub_message
from health_data_registry.query import Engine
from health_data_registry.registry import Breakdown, Dataset, Registry
from health_data_registry.store import build_snapshot, write_ndjson
from health_data_registry.tools import csv_records
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
HEP = "cdc_heptracker"
VAX = "cdc_schoolvaxview_kindergarten"
NHANES = "cdc_nhanes_id_prevalence"


def _hep(event: str, year: str, ch: str, value: str, typ: str, count: str, rate: str) -> dict[str, str]:
    return {
        "event": event,
        "year": year,
        "character": ch,
        "value": value,
        "type": typ,
        "count": count,
        "rate": rate,
    }


HEP_ROWS = [
    _hep("Acute Hepatitis B", "2022", "Area", "Kentucky", "Case", "80", "1.8"),
    _hep("Acute Hepatitis B", "2022", "Area", "Michigan", "Case", "35", "0.3"),
    _hep("Acute Hepatitis B", "2022", "Area", "Total", "Case", "2,126", "0.6"),
    _hep("Chronic Hepatitis B", "2022", "Area", "Kentucky", "Case", "N", "N"),
    _hep("Acute Hepatitis C", "2022", "Area", "Total", "Case", "4,966", "1.5"),
    _hep("Acute Hepatitis C", "2022", "Sex", "Female", "Case", "2,000", "1.2"),
    _hep("Acute Hepatitis C", "2022", "Sex", "Male", "Case", "2,900", "1.8"),
    _hep("Acute Hepatitis C", "2022", "AgeGroups", "20-29", "Case", "1,100", "2.4"),
]
VAX_ROWS = [
    {"vaccine": "Hepatitis B", "dose": "", "geography_type": "States", "geography": "Kentucky",
     "year_season": "2022-23", "coverage_estimate": "90.7", "survey_type": "Census", "foot_notes": "",
     "number_of_exemptions": "", "percent_surveyed": "100", "population_sample_size": "54000"},
    {"vaccine": "MMR", "dose": "", "geography_type": "States", "geography": "Idaho",
     "year_season": "2024-25", "coverage_estimate": "78.5", "survey_type": "Census", "foot_notes": "",
     "number_of_exemptions": "", "percent_surveyed": "100", "population_sample_size": "23000"},
]  # fmt: skip
_NH = {"taxonomy": "Infectious diseases", "estimate_type": "Percent of population, crude", "footnote_id_list": "FN", "nesting_label": "",
       "topic": "Herpes simplex virus type 1", "classification": "Demographic Characteristic", "time_period": "2015-2016"}  # fmt: skip
NHANES_ROWS = [
    {**_NH, "classification": "Total", "group": "Total", "subgroup": "20-49 years",
     "estimate": "48.1", "estimate_lci": "45.0", "estimate_uci": "51.2", "standard_error": "1.0"},
    {**_NH, "group": "Sex", "subgroup": "Female",
     "estimate": "50.2", "estimate_lci": "47.0", "estimate_uci": "53.4", "standard_error": "1.0"},
    {**_NH, "group": "Sex", "subgroup": "Male",
     "estimate": "46.0", "estimate_lci": "43.1", "estimate_uci": "49.0", "standard_error": "1.0"},
    {**_NH, "group": "Age group", "subgroup": "20-29 years",
     "estimate": "40.0", "estimate_lci": "36.0", "estimate_uci": "44.0", "standard_error": "1.0"},
]  # fmt: skip
URLS = {
    HEP: ("https://data.cdc.gov/resource/jkcx-ndu8.json", HEP_ROWS),
    VAX: ("https://data.cdc.gov/resource/ijqb-a7ye.json", VAX_ROWS),
    NHANES: ("https://data.cdc.gov/resource/v7tk-n6v3.json", NHANES_ROWS),
}


@pytest.fixture
def eng(catalogue: Registry, tmp_path: Path) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir()
    for ds_id, (url, rows) in URLS.items():
        f = tmp_path / f"{ds_id}.ndjson"
        write_ndjson(f, rows)
        build_snapshot(lake, catalogue.get(ds_id), [raw_fetch(url, rows)], [f])
    return Engine(registry=catalogue, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> tuple[list[dict[str, str]], list[str]]:
    text = out if isinstance(out, str) else out.render("csv")
    lines = text.splitlines()
    return csv_records(text), [x[2:] for x in lines if x.startswith("# ")]


def _suggest(catalogue: Registry, question: str, eng: Engine | None = None) -> dict[str, str]:
    rows, _ = _table(tools.suggest_datasets(catalogue, question, engine=eng))
    return {r["source_id"]: r["can_answer"] for r in rows}


# ------------------------------------------------------------------------------ hepvax F4: coverage beside disease


def test_a_plain_hepatitis_b_question_shows_each_condition_and_never_offers_coverage_as_the_disease(
    catalogue: Registry, eng: Engine
) -> None:
    # Hard rule 2: a term naming two conditions returns the rows of both, each labelled, never a question alone.
    out = tools.get_series(
        catalogue, eng, condition="hepatitis B", locations=["Kentucky"], year_start=2022, year_end=2023
    )
    rows, notes = _table(out)
    assert {r["source_id"] for r in rows} == {HEP}
    assert ("Acute hepatitis B cases reported to CDC (NNDSS), by state", "80", "") in {
        (r["condition"], r["value"], r["flag"]) for r in rows
    }
    assert ("Chronic hepatitis B cases reported to CDC (NNDSS), by state", "", "N") in {
        (r["condition"], r["value"], r["flag"]) for r in rows
    }
    named = next(n for n in notes if "different conditions here" in n)
    assert "Acute Hepatitis B" in named and "Chronic Hepatitis B" in named and VAX not in named
    # The coverage series is named, with the question that gets it, and never offered as the disease.
    assert any("Kindergarten Hepatitis B vaccination coverage" in n for n in notes)


def test_acute_hepatitis_b_gets_the_disease_rows_only(catalogue: Registry, eng: Engine) -> None:
    out = tools.get_series(
        catalogue, eng, condition="Acute Hepatitis B", locations=["Kentucky"], year_start=2022, year_end=2023
    )
    rows, notes = _table(out)
    assert rows and {r["source_id"] for r in rows} == {HEP}
    # Notes speak only about rows returned: no spelling note for a source that returned none, and a source that
    # couldn't be read says so as itself, never as a bare error under these rows.
    assert not any("spells this condition" in n or n.startswith(VAX) for n in notes)
    assert all(
        "also reports this, but couldn't be read" in n for n in notes if n.startswith("cdc_nndss_weekly")
    )


@pytest.mark.parametrize("term", ["hepatitis", "Hepatitis"])
def test_a_broad_term_names_each_condition_beside_its_rows(
    catalogue: Registry, eng: Engine, term: str
) -> None:
    out = tools.get_series(catalogue, eng, condition=term, year_start=2022, year_end=2022)
    rows, notes = _table(out)
    labels = {r["condition"] for r in rows}
    assert "Acute hepatitis B cases reported to CDC (NNDSS), by state" in labels
    assert "Acute hepatitis C cases reported to CDC (NNDSS), nationwide" in labels
    assert any("different conditions here" in n and "ask again with its name" in n for n in notes)


def test_one_disease_from_a_source_with_a_crosswalk_and_one_without_is_one_condition(
    catalogue: Registry,
) -> None:
    # HepTracker's "Hepatitis A" has a GBD crosswalk and NNDSS's "Hepatitis A, acute" may not: still one condition.
    matches = tools.series_for(catalogue, "hepatitis A")
    assert len({ds.id for ds, _ in matches}) > 1
    assert len(set(tools.condition_groups(matches))) == 1
    assert tools._conditions_named("hepatitis A", matches) == []


def test_hepatitis_b_vaccination_coverage_is_labelled_as_coverage(catalogue: Registry, eng: Engine) -> None:
    rows, _ = _table(
        tools.get_series(catalogue, eng, condition="Hepatitis B vaccination coverage", locations=["Kentucky"])
    )
    assert [(r["value"], r["condition"]) for r in rows] == [
        ("90.7", "Kindergarten Hepatitis B vaccination coverage")
    ]


def test_a_question_pinned_to_the_coverage_source_gets_it(catalogue: Registry, eng: Engine) -> None:
    rows, _ = _table(
        tools.get_series(catalogue, eng, condition="Hepatitis B", locations=["Kentucky"], source_id=VAX)
    )
    assert [r["value"] for r in rows] == ["90.7"]


# ------------------------------------------------------------------------------ hepvax F8: notes under the rows


def test_a_nationwide_series_is_never_said_to_show_nothing_under_the_state_rows(
    catalogue: Registry, eng: Engine
) -> None:
    out = tools.get_series(
        catalogue, eng, condition="Acute Hepatitis B", locations=["Michigan"], year_start=2022
    )
    rows, notes = _table(out)
    assert {r["location"] for r in rows} == {"Michigan"}
    assert not any("nothing is shown for Michigan" in n for n in notes)
    assert any(n.startswith("Also served, as one figure for a whole area") for n in notes)
    assert all(n.strip() not in (f"{HEP}:", f"{HEP}: ") for n in notes)


def test_a_place_outside_a_source_gives_no_blank_source_line(catalogue: Registry, eng: Engine) -> None:
    # Pinned to HepTracker: NNDSS, which also reports acute hepatitis B, is unreadable in this fixture.
    out = tools.get_series(
        catalogue, eng, condition="Acute Hepatitis B", locations=["Puerto Rico"], source_id=HEP
    )
    assert isinstance(out, str)
    assert f"{HEP}: \n" not in out and not out.rstrip().endswith(f"{HEP}:")
    assert "What to do next: " in out and "refused: " not in out


# ------------------------------------------------------------------------------ hepvax F5, resp F6: subgroups


@pytest.mark.parametrize("asked", ["Female", "women"])
def test_a_sex_question_reads_the_publishers_own_rows(catalogue: Registry, eng: Engine, asked: str) -> None:
    out = tools.get_series(
        catalogue, eng, condition="HSV-1", sex=asked, year_start=2015, year_end=2018, fmt="json"
    )
    assert isinstance(out, dict) and "rows" in out, out
    at = {c: i for i, c in enumerate(out["columns"])}
    got = [(r[at["value"]], r[at["lower"]], r[at["upper"]], r[at["condition"]]) for r in out["rows"]]
    assert got == [
        (50.2, 47.0, 53.4, "HSV-1 antibody seroprevalence, adults 20-49 (NHANES, percent), Female")
    ]


def test_a_sex_question_reaches_heptrackers_nationwide_rows(catalogue: Registry, eng: Engine) -> None:
    rows, _ = _table(
        tools.get_series(catalogue, eng, condition="Acute Hepatitis C", sex="Male", measure="cases")
    )
    assert [(r["value"], r["source_id"]) for r in rows] == [("2900", HEP)]


def test_an_age_group_question_reads_the_publishers_own_rows(catalogue: Registry, eng: Engine) -> None:
    rows, _ = _table(tools.get_series(catalogue, eng, condition="HSV-1", age_group="20-29"))
    assert [r["value"] for r in rows] == ["40.0"]


def test_a_source_with_no_sex_split_says_so_with_the_groups_that_exist(
    catalogue: Registry, eng: Engine
) -> None:
    out = tools.get_series(catalogue, eng, condition="MMR", sex="Female", fmt="json")
    assert isinstance(out, dict) and out["rows"]
    assert "publishes it for sex 'Female'" in out["notes"][0] and "for everyone" in out["notes"][0]
    assert "None of the loaded sources split this by sex" not in out["notes"][0]
    # A group no source has: everyone's figures, still naming the groups there are.
    out = tools.get_series(catalogue, eng, condition="HSV-1", sex="unknown sex", fmt="json")
    assert isinstance(out, dict) and out["rows"] and "for everyone" in out["notes"][0]
    assert any("Female" in n for n in out["notes"])


def test_age_adjust_names_the_age_groups_the_publisher_gives(catalogue: Registry, eng: Engine) -> None:
    out = analysis.age_adjust(
        catalogue, eng, condition="Acute Hepatitis C", location="West Virginia", year=2022, fmt="json"
    )
    # The publisher's own rates answer (#404), and the age groups it publishes are still named beside them.
    assert isinstance(out, dict)
    assert any("by age group" in n and HEP in n and "age_group" in n for n in out["notes"])


# ------------------------------------------------------------------------------ GBD hand-off (hepvax F6, F11; DEV)


def test_a_daly_question_goes_to_the_gbd_connector_with_the_call(catalogue: Registry, eng: Engine) -> None:
    out = tools.get_series(
        catalogue, eng, condition="hepatitis B DALYs", locations=["United States"], fmt="json"
    )
    assert isinstance(out, dict) and out["refused"] == "modelled_measure"
    calls = out["outside_registry"]
    assert calls and all("measure='dalys'" in c and "'United States'" in c for c in calls)
    assert "GBD" in out["next_step"]


def test_aligned_gives_the_gbd_call_when_no_row_is_keyed(catalogue: Registry, eng: Engine) -> None:
    out = tools.get_aligned_with_gbd(
        catalogue,
        eng,
        condition="Acute Hepatitis B",
        locations=["Kentucky"],
        year_start=2022,
        year_end=2022,
        fmt="json",
    )
    assert isinstance(out, dict)
    assert out["gbd_context"] and "Kentucky" in out["gbd_context"][0]


def test_aligned_for_an_unknown_condition_in_a_country_still_hands_off(
    catalogue: Registry, eng: Engine
) -> None:
    out = tools.get_aligned_with_gbd(catalogue, eng, condition="years of life lost to diarrhoeal disease",
                                     locations=["Pakistan"], fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "modelled_measure"
    assert any("measure='ylls'" in c and "Pakistan" in c for c in out["outside_registry"])


# ------------------------------------------------------------------------------ suggest_datasets (every report)


@pytest.mark.parametrize(
    "question",
    [
        "Hepatitis B DALYs in China",
        "years of life lost to diarrhoeal disease in Pakistan",
        "How many people died of influenza in the US in 2023, and how many DALYs?",
        "What is the DALY burden of tuberculosis in Nigeria according to GBD?",
        "MRSA deaths and DALYs",
    ],
)
def test_no_source_fits_a_modelled_measure(catalogue: Registry, question: str) -> None:
    assert "yes" not in _suggest(catalogue, question).values()
    out = tools.suggest_datasets(catalogue, question, fmt="json")
    assert isinstance(out, dict) and out["outside_registry"], question


@pytest.mark.parametrize(
    ("question", "only"),
    [
        ("Lyme disease cases by county in Michigan", set()),
        ("Which dataset gives the weekly flu hospitalisation rate in the US this season?", set()),
        ("MPX cases in Nigeria in 2024", set()),
        ("HSV-2 in women aged 20-49 by race", {NHANES}),
        ("C. auris cases in Michigan in 2024", {"cdc_nndss_weekly"}),
        ("C. diff rates nationally", {"cdc_haicviz_cdi"}),
        ("HPV vaccination coverage among teens in Utah", set()),
    ],
)
def test_suggest_fits_only_sources_that_declare_the_condition(
    catalogue: Registry, question: str, only: set[str]
) -> None:
    got = {k for k, v in _suggest(catalogue, question).items() if v == "yes"}
    assert got <= only, (question, got)


def test_a_country_outside_the_us_rules_out_us_sources(catalogue: Registry) -> None:
    rows, _ = _table(tools.suggest_datasets(catalogue, "tuberculosis in Brazil"))
    why = {r["source_id"]: (r["can_answer"], r["why"]) for r in rows}
    # A place this server can't look up is never a fit, and a source's places come only from its declaration
    # (#185): until NNDSS declares them, Brazil is "unknown" for it, never "yes".
    assert why["cdc_nndss_weekly"][0] != "yes" and "Brazil" in why["cdc_nndss_weekly"][1]
    assert "not state" not in why["nchs_resp_deaths_pct"][1]


def test_the_united_states_is_not_read_as_a_state_question(catalogue: Registry) -> None:
    rows, _ = _table(
        tools.suggest_datasets(
            catalogue, "percent of United States deaths from COVID-19 in people 65 and older"
        )
    )
    assert "not state" not in {r["source_id"]: r["why"] for r in rows}["nchs_resp_deaths_pct"]


class _Release:
    """A hub that serves only NNDSS, as a hosted server's release may."""

    def release(self) -> dict[str, Any]:
        return {"sources": {"cdc_nndss_weekly": {"hosted": True}}}

    def why_unreadable(self, ds: Dataset) -> HubError | None:
        """As Hub.why_unreadable answers for a source the release doesn't hold."""
        if ds.id == "cdc_nndss_weekly":
            return None
        return HubError("not_on_hub", not_on_hub_message(ds), phrase=NOT_ON_HUB_PHRASE)


def test_a_hosted_server_offers_only_what_its_release_serves(catalogue: Registry, tmp_path: Path) -> None:
    hosted = Engine(registry=catalogue, lake=tmp_path / "empty", hub=_Release(), fetch_at_run_time=False)
    rows, notes = _table(
        tools.suggest_datasets(catalogue, "kindergarten vaccine exemptions in Michigan", engine=hosted)
    )
    row = next(r for r in rows if r["source_id"] == VAX)
    assert row["can_answer"] == "no" and "isn't served by this server" in row["why"]
    assert any("your own computer" in n for n in notes)


# ------------------------------------------------------------------------------ wording (hepvax F8, F10; resp; HAI)


def test_a_label_served_as_another_measure_is_never_suggested_back(catalogue: Registry) -> None:
    out = tools.unknown_condition(catalogue, "MMR", "json", "case counts")
    assert isinstance(out, dict) and out["refused"] == "served_as_other_measure"
    assert "MMR" not in out.get("did_you_mean", [])
    assert "percent" in out["message"]


def test_list_caveats_for_one_source_has_no_other_sources_caveats(catalogue: Registry) -> None:
    rows, _ = _table(tools.list_caveats(catalogue, source_id="cdc_haicviz_mugsi"))
    assert {r["source_id"] for r in rows} == {"cdc_haicviz_mugsi"}
    assert not any("Detroit" in r["caveat"] or "C. auris" in r["caveat"] for r in rows)


def test_prior_work_and_query_sql_agree_about_the_abstracts(catalogue: Registry, tmp_path: Path) -> None:
    eng = Engine(registry=catalogue, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    pw = tools.find_prior_work(catalogue, eng, condition="HSV-2", fmt="json")
    assert isinstance(pw, dict) and pw["refused"] == "private_store_unavailable"
    assert any(x.startswith("IDWeek: https://academic.oup.com/ofid") for x in pw["served_elsewhere"])
    assert "private store" in pw["message"]
    sql = tools.query_sql(eng, "SELECT doi FROM idweek_abstracts", fmt="json")
    assert isinstance(sql, dict) and sql["refused"] == "private_store_unavailable"
    assert "get_series" not in sql["message"] and "get_series" not in sql["next_step"]


# ------------------------------------------------------------------------------ question sets (NNDSS, RESP-NET)


def test_a_cause_ranking_goes_to_get_top_causes(catalogue: Registry) -> None:
    out = tools.suggest_datasets(catalogue, "What are the leading causes of death in Nigeria?", fmt="json")
    assert isinstance(out, dict) and "yes" not in {r[1] for r in out["rows"]}
    assert any(c.startswith("get_top_causes(location_name='Nigeria'") for c in out["outside_registry"])


def test_a_burden_question_with_no_mapped_cause_says_so(catalogue: Registry) -> None:
    out = tools.suggest_datasets(
        catalogue, "years of life lost to diarrhoeal disease in Pakistan", fmt="json"
    )
    assert isinstance(out, dict)
    assert any("No GBD cause is mapped here" in c and "measure='ylls'" in c for c in out["outside_registry"])


def test_a_network_name_describes_its_source(catalogue: Registry) -> None:
    out = tools.describe_dataset(catalogue, "FluSurv-NET", fmt="json")
    assert isinstance(out, dict) and out["source_id"] == "cdc_respnet"


def test_query_sql_names_the_close_column(catalogue: Registry, eng: Engine) -> None:
    out = tools.query_sql(eng, "SELECT mmwr_year FROM cdc_heptracker", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "unknown_column"
    assert "year" in out["message"].split("Columns with a close name:")[1]


def test_query_sql_says_when_the_publisher_gives_no_interval(catalogue: Registry, eng: Engine) -> None:
    out = tools.query_sql(eng, "SELECT year, reported_count FROM cdc_heptracker", fmt="json")
    assert isinstance(out, dict)
    assert any("no confidence interval" in n for n in out["notes"])


def test_describe_lists_each_condition_once_by_the_name_get_series_takes(catalogue: Registry) -> None:
    out = tools.describe_dataset(catalogue, HEP)
    assert isinstance(out, str)
    lines = [x for x in out.splitlines() if x.startswith("- condition=") and "GBD cause" not in x]
    assert len(lines) == len({x.split(":")[0] for x in lines})
    assert any(x.startswith("- condition='Acute Hepatitis B':") for x in lines)


# ------------------------------------------------------------------------------ citations and the audit record

APA = re.compile(
    r"^(?P<author>.+?)\. \((?P<year>n\.d\.|\d{4})\)\. \*(?P<title>[^*]+)\* \[Data set\]\."
    r"(?: (?P<publisher>.+?)\.)? (?:Retrieved (?P<when>[A-Z][a-z]+ \d{1,2}, \d{4}), from )?"
    r"(?P<url>https://\S+)$"
)


def test_every_catalog_entry_yields_an_apa_citation(catalogue: Registry) -> None:
    for ds in catalogue:
        assert ds.entry.apa is not None, ds.id
        got = tools.apa_citation(ds, "2026-12-02T01:40:47")
        m = APA.match(got)
        assert m, (ds.id, got)
        assert m["when"] == "December 2, 2026" and "<" not in m["url"], (ds.id, got)
        assert m["publisher"] != m["author"]


@pytest.mark.parametrize(
    ("ds_id", "expected"),
    [
        (
            "cdc_respnet",
            "Centers for Disease Control and Prevention. (n.d.). *RESP-NET Rates and Clinical Data* [Data set]. "
            "U.S. Department of Health and Human Services. Retrieved December 2, 2026, from "
            "https://data.cdc.gov/d/kvib-3txy",
        ),
        (
            "who_gho_tb_incidence",
            "World Health Organization. (n.d.). *Incidence of tuberculosis (per 100 000 population per year)* "
            "[Data set]. Retrieved December 2, 2026, from https://ghoapi.azureedge.net/api/MDG_0000000020",
        ),
        (
            "idweek_abstracts",
            "IDWeek. (n.d.). *IDWeek abstracts (Open Forum Infectious Diseases supplement)* [Data set]. Oxford "
            "University Press. Retrieved December 2, 2026, from https://academic.oup.com/ofid",
        ),
    ],
)
def test_apa_citations_golden(catalogue: Registry, ds_id: str, expected: str) -> None:
    ds = catalogue.get(ds_id)
    assert tools.apa_citation(ds, "2026-12-02T01:40:47") == expected.replace(
        "*RESP-NET Rates and Clinical Data*", f"*{ds.entry.title}*"
    )


def test_an_answer_names_the_source_and_keeps_the_audit_record_apart(
    catalogue: Registry, eng: Engine
) -> None:
    _, notes = _table(tools.get_series(catalogue, eng, condition="Acute Hepatitis B", locations=["Kentucky"]))
    name = [n for n in notes if n.startswith(tools.NAME_LABEL)]
    cite = [n for n in notes if n.startswith(tools.CITE_LABEL)]
    audit = [n for n in notes if n.startswith("Provenance for") and tools.AUDIT_LABEL in n]
    assert name and cite and audit
    assert "sha256" not in cite[0] and "snapshot" not in cite[0] and "https://" in cite[0]
    assert "sha256" in audit[0] and "snapshot" in audit[0]
    assert "https://" not in name[0]


# ------------------------------------------------------------------------------ fix round of #424


@pytest.mark.parametrize(
    ("asked", "matches", "never"),
    [
        ("18+", ["18+ yr", "≥18 years", "18 and over"], ["<18 yr", "18-49 yr"]),
        ("under 18", ["<18 yr"], ["18+ yr"]),
        ("65 and older", ["65+ yr", "≥65 years"], ["<65 yr", "50-64 yr"]),
        ("20-29", ["20-29", "20-29 years"], ["20+ yr"]),
    ],
)
def test_an_age_bands_open_end_is_kept_when_matching(
    catalogue: Registry, asked: str, matches: list[str], never: list[str]
) -> None:
    keys = tools._subgroup_keys(catalogue, "age_group", asked)
    assert all(tools._value_key(catalogue, "age_group", v) in keys for v in matches)
    assert not any(tools._value_key(catalogue, "age_group", v) in keys for v in never)


@pytest.mark.parametrize("both", ["both", "Both sexes", "all"])
def test_sex_both_asks_for_no_subgroup(catalogue: Registry, eng: Engine, both: str) -> None:
    plain, _ = _table(tools.get_series(catalogue, eng, condition="Acute Hepatitis C"))
    rows, _ = _table(tools.get_series(catalogue, eng, condition="Acute Hepatitis C", sex=both))
    assert rows == plain and rows


@pytest.mark.parametrize("question", ["burden of syphilis in Michigan", "syphilis burden in Michigan 2023"])
def test_burden_alone_is_not_a_daly_question(catalogue: Registry, question: str) -> None:
    assert tools.read_question(catalogue, question).modelled is None


def test_burden_of_disease_still_asks_for_dalys(catalogue: Registry) -> None:
    assert tools.read_question(catalogue, "burden of disease from syphilis in Michigan").modelled == "dalys"


def test_only_measures_that_mean_one_gbd_measure_are_mapped(catalogue: Registry) -> None:
    # A rate or a percent can be a death rate, test positivity or a share of isolates: never mapped (hard rule 1).
    assert catalogue.words.gbd_measure_for_series_measure == {"cases": "incidence", "deaths": "deaths"}


@pytest.mark.parametrize("condition", ["COVID-19", "hepatitis B"])
def test_a_measure_note_never_says_gbd_has_no_cause_for_the_condition(
    catalogue: Registry, condition: str
) -> None:
    assert tools.no_gbd_cause(catalogue, condition) == []
    out = tools.suggest_datasets(catalogue, f"how many people died of {condition} in Michigan", fmt="json")
    assert isinstance(out, dict)
    assert not any("GBD has no cause for this condition" in n for n in out["notes"])
    assert not any(c.startswith("No IHME GBD call") for c in out["outside_registry"])


def test_lyme_has_no_gbd_cause_and_no_call_is_made_up(catalogue: Registry, eng: Engine) -> None:
    assert tools.no_gbd_cause(catalogue, "Lyme disease")
    out = tools.get_aligned_with_gbd(
        catalogue, eng, condition="Lyme disease", locations=["Michigan"], fmt="json"
    )
    assert isinstance(out, dict) and "suggested_gbd_call" not in out
    assert any("no Lyme disease cause" in n for n in out["notes"])


def test_a_pathogen_hand_off_keeps_the_measure_and_names_no_empty_places(catalogue: Registry) -> None:
    calls = tools.gbd_burden_calls(catalogue, "rsv", [], None, "dalys")
    assert calls and all("measure='dalys'" in c and "locations=[]" not in c for c in calls)
    assert all(c.startswith("get_etiology(") for c in calls)


def test_a_cause_named_gets_the_cause_level_call(catalogue: Registry) -> None:
    calls = tools._gbd_causes_named(catalogue, "lower respiratory infections")
    assert len(calls) == 1 and "get_cause_burden(cause_name='Lower respiratory infections'" in calls[0]
    assert "get_etiology" not in calls[0]


def test_who_hiv_answers_name_the_licence_in_plain_words(catalogue: Registry) -> None:
    licence = catalogue.get("who_gho_hiv_incidence").entry.licence
    assert licence.plain_name == "WHO's Terms and Conditions for datasets"


def test_an_analysis_decline_keeps_to_the_source_asked_for(catalogue: Registry, eng: Engine) -> None:
    out = analysis.get_rate(
        catalogue, eng, condition="legionellosis", year=2023, source_id="cdc_nrevss_positivity", fmt="json"
    )
    assert isinstance(out, dict) and out["refused"] == "unknown_condition"
    # The source asked for is the one said not to report it; the source that does is named as elsewhere, and a
    # count series is never called "not counts".
    assert out["message"].startswith("cdc_nrevss_positivity doesn't report 'legionellosis'")
    assert "cases figures" not in out["message"]
    assert out["served_elsewhere"] == [
        f"Legionellosis ({source})"
        for source in (
            "cdc_nndss_annual_tables",
            "cdc_nndss_weekly",
            "gtraverse_chd_cd_report",
            "ionia_chd_cd_report",
            "jackson_chd_cd_report",
            "muskegon_ph_cd_report",
            "stclair_chd_cd_report",
        )
    ]


def test_the_close_column_hint_names_only_the_querys_tables() -> None:
    from health_data_registry.sql_guard import SqlRefused, guard_sql

    tables = {"a": frozenset({"year", "value"}), "b": frozenset({"mmwr_year"})}
    with pytest.raises(SqlRefused) as e:
        guard_sql("SELECT mmwr_yr FROM a", allowed_tables=tables)
    assert "mmwr_year" not in str(e.value)


def test_a_plain_varicella_question_gets_the_disease_not_kindergarten_coverage(catalogue: Registry) -> None:
    assert {ds.id for ds, _ in tools.series_for(catalogue, "varicella")} == {
        "mdhhs_vpd_annual",  # Michigan's own yearly counts
        "cdc_nndss_weekly",
        "cdc_nndss_annual_tables",
        # county health departments' own yearly counts
        "gtraverse_chd_cd_report",
        "ionia_chd_cd_report",
        "jackson_chd_cd_report",
        "lapeer_chd_cd_report",
        "muskegon_ph_cd_report",
        "stclair_chd_cd_report",
    }
    # A vaccination question gets every catalogued varicella coverage series (kindergarten, young children), and
    # only gated coverage series: never the disease's case counts.
    asked = tools.series_for(catalogue, "varicella vaccination coverage")
    assert VAX in {ds.id for ds, _ in asked} and all(s.asked_with for _, s in asked)


# ------------------------------------------------------------- DEV routing regression after #424: subgroups, ranking


def _why(catalogue: Registry, question: str) -> dict[str, tuple[str, str]]:
    rows, _ = _table(tools.suggest_datasets(catalogue, question))
    return {r["source_id"]: (r["can_answer"], r["why"]) for r in rows}


def test_series_pinned_to_age_groups_are_offered_but_never_as_a_split_get_series_can_pick(
    catalogue: Registry,
) -> None:
    # NCHS has one series per age band (pinned to its "Age Group" rows). Since nchs_resp_deaths_pct 0.5.0 an age
    # breakdown declares them too, so get_series' age_group picks one band, and the source is no longer said to
    # hold a split get_series can't pick; it stays "unknown" only for its undeclared place coverage.
    can, why = _why(catalogue, "share of deaths involving influenza in the US by age group")[
        "nchs_resp_deaths_pct"
    ]
    assert can == "unknown"
    assert why == (
        "this source doesn't declare which places it covers yet, so it isn't known whether it covers United States"
    )


def test_a_sex_column_with_no_breakdown_is_offered_with_what_get_series_cant_do(catalogue: Registry) -> None:
    # A source that holds a sex dimension but declares no breakdown: get_series can't split it by sex.
    who = catalogue.get("who_gho_hiv_incidence")
    bare = replace(who, semantic=who.semantic.model_copy(update={"breakdowns": []}))
    catalogue = replace(catalogue, datasets={**catalogue.datasets, who.id: bare})
    can, why = _why(catalogue, "new HIV infections in Kenya, women and men")["who_gho_hiv_incidence"]
    assert can == "unknown"
    assert "get_series can't split them by sex yet" in why


def test_a_series_pinned_to_one_band_is_not_an_age_split(catalogue: Registry) -> None:
    # COVID vaccine coverage has one series for all adults and one for 65+: the groups are named, never offered as a
    # split of every age.
    can, why = _why(catalogue, "COVID-19 vaccination coverage by age group")["cdc_covid_adult_coverage"]
    assert can != "yes" and "has series by age group for '18+ years', '65+ years' only" in why


def test_only_a_declared_breakdown_lets_a_subgroup_question_fit(catalogue: Registry) -> None:
    # suggest_datasets offers a subgroup as a fit exactly when get_series can split by it (with_breakdowns reads
    # only declared breakdowns), so the two tools never disagree.
    for ds in catalogue:
        for kind in ("sex", "age_group"):
            why, _ = tools._subgroup_reason(catalogue, ds, kind)
            # A split printed only inside another (sex within race) is none on its own.
            split = any(
                b.by == kind and not b.own_groups and b.printed_within is None for b in ds.semantic.breakdowns
            )
            assert (why == "") == split, (ds.id, kind, why)


def test_a_source_with_no_subgroup_declared_still_says_so(catalogue: Registry) -> None:
    # NREVSS declares no sex anywhere in its model, so the check still answers no for it.
    why = _why(catalogue, "RSV test positivity in women")
    assert why["cdc_nrevss_positivity"] == ("no", "doesn't publish its figures by sex")


def test_the_questions_other_words_rank_sources_that_fit_as_well(catalogue: Registry) -> None:
    # "season" never makes a fit, but among sources that match RSV equally, the one whose labels also hold it is
    # offered first.
    rows, _ = _table(tools.suggest_datasets(catalogue, "RSV rates for this season"))
    unknown = [r["source_id"] for r in rows if r["can_answer"] == "unknown"]
    assert unknown[0] == "cdc_respnet", unknown


def test_a_generic_word_ranks_sources_that_fit_as_well(catalogue: Registry) -> None:
    # A generic word ("hospitalisations", routing_vocabulary.yaml) never makes a fit, but it still ranks: RESP-NET's
    # labels say hospitalisations and the other RSV sources' don't.
    rows, _ = _table(tools.suggest_datasets(catalogue, "RSV hospitalisations"))
    unknown = [r["source_id"] for r in rows if r["can_answer"] == "unknown"]
    assert unknown[0] == "cdc_respnet", unknown


def test_describe_resolves_ili_weighting_and_scope_from_the_model(catalogue: Registry) -> None:
    """Each ILINet series names the metric, column, unit and filters it reads, so a comparison can check that the
    weighted national and unweighted state percents are different figures; the text gives what each is and isn't."""
    out = tools.describe_dataset(catalogue, "cdc_fluview_ilinet", fmt="json")
    assert isinstance(out, dict)
    rows = {row["metric"]: row for row in out["conditions"]}
    for variant, scope in (("weighted", "National"), ("unweighted", ["States", "HHS Regions"])):
        name = f"weekly_{variant}_ili_percent"
        row = rows[name]
        assert row["query_condition"] == "Influenza-like illness"
        assert row["series_filters"] == {"place_type": scope}
        assert (row["time_column"], row["time_grain"]) == ("week_end", "week")
        metric = out["series_metrics"][name]
        assert metric["column"] == f"{variant}_ili_percent"
        assert metric["aggregation"] == "none"
        assert metric["unit"] == "% of outpatient visits"
        assert "laboratory-confirmed" in metric["measure_meaning"]["is_not"]
    text = tools.describe_dataset(catalogue, "cdc_fluview_ilinet")
    assert isinstance(text, str)
    assert (
        f"Limits of weighted_ili_percent: {out['series_metrics']['weekly_weighted_ili_percent']['measure_meaning']['is_not']}"
        in text
    )
    assert "series_metrics" not in text and "query_condition" not in text


def test_describe_preserves_generic_condition_binding(catalogue: Registry) -> None:
    """A generic series names the condition dimension it binds a publisher label on, and its metric is resolved."""
    out = tools.describe_dataset(catalogue, HEP, fmt="json")
    assert isinstance(out, dict)
    row = out["generic_series"][0]
    assert row["condition_dimension"] == catalogue.get(HEP).entry.conditions.dimension
    assert row["metric"] == "national_case_count"
    assert row["metric"] in out["series_metrics"]


def test_describe_lists_the_group_and_subgroup_metrics_a_series_is_answered_through(
    catalogue: Registry,
) -> None:
    """A subgroup or group answer reads another metric than the series' own; each is listed with what reads it, so
    a comparison of women-only figures checks the metric that answer used."""
    out = tools.describe_dataset(catalogue, "cdc_haicviz_candidemia", fmt="json")
    assert isinstance(out, dict)
    metrics = out["series_metrics"]
    assert metrics["candidemia_incidence"]["used_for"] == ["series"]
    assert metrics["candidemia_incidence_by_group"]["used_for"] == ["group comparison"]
    assert metrics["candidemia_incidence_by_age"]["used_for"] == ["by age_group"]
    assert metrics["candidemia_incidence_by_sex"]["used_for"] == ["by sex"]
    row = next(r for r in out["conditions"] if r["metric"] == "candidemia_incidence")
    assert row["group_metric"] == "candidemia_incidence_by_group"


def test_a_rate_unit_is_no_topic_word_and_a_number_is_one_word() -> None:
    """'per 100,000' is one number: a question's rate unit doesn't match every source that prints a rate on the
    words '100' and '000' (the #1072 routing check)."""
    words = tools._tokens("Lyme incidence per 100,000 in 2022, 1,250 cases")
    assert {"lyme", "incidence", "1250", "2022"} <= words
    assert not {"per", "100", "000", "100000", "250"} & words  # the rate's unit matches no source (#858)


def test_an_age_written_into_the_condition_gets_a_next_step_that_works(catalogue: Registry) -> None:
    out = tools.unknown_condition(catalogue, "RSV vaccination adults 65 and older", "json")
    assert "Ask get_series for 'RSV vaccination' with age_group '65+'" in str(out["next_step"])
    other = tools.unknown_condition(catalogue, "gremlin fever adults 65 and older", "json")
    assert "age_group" not in str(other.get("next_step"))


@pytest.mark.parametrize(
    ("question", "label"),
    [
        ("Td or Tdap vaccination", "Tetanus vaccination coverage (Td or Tdap)"),
        ("Zoster (Shingles) vaccination", "Shingles (zoster) vaccination coverage"),
        ("Tdap vaccination", "Tdap vaccination coverage"),
    ],
)
def test_the_publishers_own_vaccine_names_reach_their_series(
    catalogue: Registry, question: str, label: str
) -> None:
    found = [s.label for d, s in tools.series_for(catalogue, question) if d.id == "cdc_adult_vax_coverage"]
    assert len(found) == 1 and found[0].startswith(label), found


@pytest.mark.parametrize("extra", [{"metrics": {"a": "b"}}, {"filters": {"a": "b"}}])
def test_own_groups_re_reads_nothing(extra: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="own_groups takes no metrics or filters"):
        Breakdown(by="age_group", dimension="age", own_groups=True, source="x", **extra)


def test_own_groups_needs_a_series_that_is_one_group(catalogue: Registry) -> None:
    semantic = catalogue.get("cdc_rsv_adult_coverage").semantic
    sem = semantic.model_dump()
    sem["breakdowns"][0]["dimension"] = "place"
    with pytest.raises(ValueError, match="applies to no series"):
        type(semantic).model_validate(sem)


@pytest.mark.parametrize("source", ["cdc_nis_child_coverage", "cdc_nis_teen_coverage"])
def test_child_and_teen_coverage_declare_their_age(catalogue: Registry, source: str) -> None:
    assert any(b.by == "age_group" and b.own_groups for b in catalogue.get(source).semantic.breakdowns)


@pytest.mark.parametrize(("asked", "reads"), [("65+", True), ("75+", False)])
def test_another_source_counts_only_when_it_holds_the_group_asked(
    catalogue: Registry, asked: str, reads: bool
) -> None:
    ds = catalogue.get("cdc_fluvaxview_coverage")
    kind = tools.BREAKDOWN_KIND["age_group"]
    assert any(tools._reads_group(catalogue, ds, s, kind, asked) for s in ds.semantic.series) is reads
