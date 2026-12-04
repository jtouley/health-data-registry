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

import csv
import io
import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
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


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


@pytest.fixture
def eng(reg: Registry, tmp_path: Path) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir()
    for ds_id, (url, rows) in URLS.items():
        f = tmp_path / f"{ds_id}.ndjson"
        write_ndjson(f, rows)
        build_snapshot(lake, reg.get(ds_id), [raw_fetch(url, rows)], [f])
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> tuple[list[dict[str, str]], list[str]]:
    text = out if isinstance(out, str) else out.render("csv")
    lines = text.splitlines()
    body = [x for x in lines if not x.startswith("#")]
    return list(csv.DictReader(io.StringIO("\n".join(body)))), [x[2:] for x in lines if x.startswith("# ")]


def _suggest(reg: Registry, question: str, eng: Engine | None = None) -> dict[str, str]:
    rows, _ = _table(tools.suggest_datasets(reg, question, engine=eng))
    return {r["source_id"]: r["can_answer"] for r in rows}


# ------------------------------------------------------------------------------ hepvax F4: coverage beside disease


def test_a_plain_hepatitis_b_question_asks_which_and_never_offers_coverage_as_the_disease(
    reg: Registry, eng: Engine
) -> None:
    out = tools.get_series(
        reg, eng, condition="hepatitis B", locations=["Kentucky"], year_start=2022, year_end=2023, fmt="json"
    )
    assert isinstance(out, dict) and out["refused"] == "ambiguous_condition"
    assert {"Acute Hepatitis B", "Chronic Hepatitis B"} <= set(out["did_you_mean"])
    assert VAX not in str(out["available"])
    # The coverage series is named, with the question that gets it, and never offered as the disease.
    assert any("Kindergarten Hepatitis B vaccination coverage" in x for x in out["nearest_served"])


def test_acute_hepatitis_b_gets_the_disease_rows_only(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(
        reg, eng, condition="Acute Hepatitis B", locations=["Kentucky"], year_start=2022, year_end=2023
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
def test_a_broad_term_is_asked_back_before_any_number(reg: Registry, eng: Engine, term: str) -> None:
    out = tools.get_series(reg, eng, condition=term, locations=["Ohio"], fmt="json")
    assert isinstance(out, dict) and out["refused"] == "ambiguous_condition"
    assert len(out["did_you_mean"]) > 2 and "rows" not in out


def test_hepatitis_b_vaccination_coverage_is_labelled_as_coverage(reg: Registry, eng: Engine) -> None:
    rows, _ = _table(
        tools.get_series(reg, eng, condition="Hepatitis B vaccination coverage", locations=["Kentucky"])
    )
    assert [(r["value"], r["condition"]) for r in rows] == [
        ("90.7", "Kindergarten Hepatitis B vaccination coverage")
    ]


def test_a_question_pinned_to_the_coverage_source_gets_it(reg: Registry, eng: Engine) -> None:
    rows, _ = _table(
        tools.get_series(reg, eng, condition="Hepatitis B", locations=["Kentucky"], source_id=VAX)
    )
    assert [r["value"] for r in rows] == ["90.7"]


# ------------------------------------------------------------------------------ hepvax F8: notes under the rows


def test_a_nationwide_series_is_never_said_to_show_nothing_under_the_state_rows(
    reg: Registry, eng: Engine
) -> None:
    out = tools.get_series(reg, eng, condition="Acute Hepatitis B", locations=["Michigan"], year_start=2022)
    rows, notes = _table(out)
    assert {r["location"] for r in rows} == {"Michigan"}
    assert not any("nothing is shown for Michigan" in n for n in notes)
    assert any(n.startswith("Also served, as one figure for a whole area") for n in notes)
    assert all(n.strip() not in (f"{HEP}:", f"{HEP}: ") for n in notes)


def test_a_place_outside_a_source_gives_no_blank_source_line(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(reg, eng, condition="Acute Hepatitis B", locations=["Puerto Rico"])
    assert isinstance(out, str)
    assert f"{HEP}: \n" not in out and not out.rstrip().endswith(f"{HEP}:")
    assert "next_step: " in out and "refused: " in out


# ------------------------------------------------------------------------------ hepvax F5, resp F6: subgroups


@pytest.mark.parametrize("asked", ["Female", "women"])
def test_a_sex_question_reads_the_publishers_own_rows(reg: Registry, eng: Engine, asked: str) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", sex=asked, year_start=2015, year_end=2018, fmt="json")
    assert isinstance(out, dict) and "rows" in out, out
    at = {c: i for i, c in enumerate(out["columns"])}
    got = [(r[at["value"]], r[at["lower"]], r[at["upper"]], r[at["condition"]]) for r in out["rows"]]
    assert got == [
        (50.2, 47.0, 53.4, "HSV-1 antibody seroprevalence, adults 20-49 (NHANES, percent), Female")
    ]


def test_a_sex_question_reaches_heptrackers_nationwide_rows(reg: Registry, eng: Engine) -> None:
    rows, _ = _table(tools.get_series(reg, eng, condition="Acute Hepatitis C", sex="Male", measure="cases"))
    assert [(r["value"], r["source_id"]) for r in rows] == [("2900", HEP)]


def test_an_age_group_question_reads_the_publishers_own_rows(reg: Registry, eng: Engine) -> None:
    rows, _ = _table(tools.get_series(reg, eng, condition="HSV-1", age_group="20-29"))
    assert [r["value"] for r in rows] == ["40.0"]


def test_a_source_with_no_sex_split_says_so_with_the_groups_that_exist(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(reg, eng, condition="MMR", sex="Female", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "no_breakdown"
    assert "None of the loaded sources split this by sex" not in out["message"]
    out = tools.get_series(reg, eng, condition="HSV-1", sex="unknown sex", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "no_breakdown"
    assert "Female" in str(out["available"])


def test_age_adjust_names_the_age_groups_the_publisher_gives(reg: Registry, eng: Engine) -> None:
    out = analysis.age_adjust(
        reg, eng, condition="Acute Hepatitis C", location="West Virginia", year=2022, fmt="json"
    )
    assert isinstance(out, dict) and out["refused"] == "no_age_groups"
    assert any(HEP in x and "age_group" in x for x in out["nearest_served"])


# ------------------------------------------------------------------------------ GBD hand-off (hepvax F6, F11; DEV)


def test_a_daly_question_goes_to_the_gbd_connector_with_the_call(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(reg, eng, condition="hepatitis B DALYs", locations=["United States"], fmt="json")
    assert isinstance(out, dict) and out["refused"] == "modelled_measure"
    calls = out["outside_registry"]
    assert calls and all("measure='dalys'" in c and "'United States'" in c for c in calls)
    assert "GBD" in out["next_step"]


def test_aligned_gives_the_gbd_call_when_no_row_is_keyed(reg: Registry, eng: Engine) -> None:
    out = tools.get_aligned_with_gbd(
        reg,
        eng,
        condition="Acute Hepatitis B",
        locations=["Kentucky"],
        year_start=2022,
        year_end=2022,
        fmt="json",
    )
    assert isinstance(out, dict)
    assert out["suggested_gbd_call"] and "Kentucky" in out["suggested_gbd_call"][0]


def test_aligned_for_an_unknown_condition_in_a_country_still_hands_off(reg: Registry, eng: Engine) -> None:
    out = tools.get_aligned_with_gbd(reg, eng, condition="years of life lost to diarrhoeal disease",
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
def test_no_source_fits_a_modelled_measure(reg: Registry, question: str) -> None:
    assert "yes" not in _suggest(reg, question).values()
    out = tools.suggest_datasets(reg, question, fmt="json")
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
    reg: Registry, question: str, only: set[str]
) -> None:
    got = {k for k, v in _suggest(reg, question).items() if v == "yes"}
    assert got <= only, (question, got)


def test_a_country_outside_the_us_rules_out_us_sources(reg: Registry) -> None:
    rows, _ = _table(tools.suggest_datasets(reg, "tuberculosis in Brazil"))
    why = {r["source_id"]: (r["can_answer"], r["why"]) for r in rows}
    # A place this server can't look up is never a fit, and a source's places come only from its declaration
    # (#185): until NNDSS declares them, Brazil is "unknown" for it, never "yes".
    assert why["cdc_nndss_weekly"][0] != "yes" and "Brazil" in why["cdc_nndss_weekly"][1]
    assert "not state" not in why["nchs_resp_deaths_pct"][1]


def test_the_united_states_is_not_read_as_a_state_question(reg: Registry) -> None:
    rows, _ = _table(
        tools.suggest_datasets(reg, "percent of United States deaths from COVID-19 in people 65 and older")
    )
    assert "not state" not in {r["source_id"]: r["why"] for r in rows}["nchs_resp_deaths_pct"]


class _Release:
    """A hub that serves only NNDSS, as a hosted server's release may."""

    def release(self) -> dict[str, Any]:
        return {"sources": {"cdc_nndss_weekly": {"hosted": True}}}


def test_a_hosted_server_offers_only_what_its_release_serves(reg: Registry, tmp_path: Path) -> None:
    hosted = Engine(registry=reg, lake=tmp_path / "empty", hub=_Release(), fetch_at_run_time=False)
    rows, notes = _table(
        tools.suggest_datasets(reg, "kindergarten vaccine exemptions in Michigan", engine=hosted)
    )
    row = next(r for r in rows if r["source_id"] == VAX)
    assert row["can_answer"] == "no" and "isn't served by this server" in row["why"]
    assert any("your own computer" in n for n in notes)


# ------------------------------------------------------------------------------ wording (hepvax F8, F10; resp; HAI)


def test_a_label_served_as_another_measure_is_never_suggested_back(reg: Registry) -> None:
    out = tools.unknown_condition(reg, "MMR", "json", "case counts")
    assert isinstance(out, dict) and out["refused"] == "served_as_other_measure"
    assert "MMR" not in out.get("did_you_mean", [])
    assert "percent" in out["message"]


def test_list_caveats_for_one_source_has_no_other_sources_caveats(reg: Registry) -> None:
    rows, _ = _table(tools.list_caveats(reg, source_id="cdc_haicviz_mugsi"))
    assert {r["source_id"] for r in rows} == {"cdc_haicviz_mugsi"}
    assert not any("Detroit" in r["caveat"] or "C. auris" in r["caveat"] for r in rows)


def test_prior_work_and_query_sql_agree_about_the_abstracts(reg: Registry, tmp_path: Path) -> None:
    pw = tools.find_prior_work(reg, condition="HSV-2", fmt="json")
    assert isinstance(pw, dict) and any("idweek_abstracts" in x for x in pw["served_elsewhere"])
    assert "private store" in pw["message"]
    eng = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    sql = tools.query_sql(eng, "SELECT doi FROM idweek_abstracts", fmt="json")
    assert isinstance(sql, dict) and sql["refused"] == "private_store_unavailable"
    assert "get_series" not in sql["message"] and "get_series" not in sql["next_step"]


# ------------------------------------------------------------------------------ question sets (NNDSS, RESP-NET)


def test_a_cause_ranking_goes_to_get_top_causes(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, "What are the leading causes of death in Nigeria?", fmt="json")
    assert isinstance(out, dict) and "yes" not in {r[1] for r in out["rows"]}
    assert any(c.startswith("get_top_causes(location_name='Nigeria'") for c in out["outside_registry"])


def test_a_burden_question_with_no_mapped_cause_says_so(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, "years of life lost to diarrhoeal disease in Pakistan", fmt="json")
    assert isinstance(out, dict)
    assert any("No GBD cause is mapped here" in c and "measure='ylls'" in c for c in out["outside_registry"])


def test_a_network_name_describes_its_source(reg: Registry) -> None:
    out = tools.describe_dataset(reg, "FluSurv-NET", fmt="json")
    assert isinstance(out, dict) and out["source_id"] == "cdc_respnet"


def test_query_sql_names_the_close_column(reg: Registry, eng: Engine) -> None:
    out = tools.query_sql(eng, "SELECT mmwr_year FROM cdc_heptracker", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "unknown_column"
    assert "year" in out["message"].split("Columns with a close name:")[1]


def test_query_sql_says_when_the_publisher_gives_no_interval(reg: Registry, eng: Engine) -> None:
    out = tools.query_sql(eng, "SELECT year, reported_count FROM cdc_heptracker", fmt="json")
    assert isinstance(out, dict)
    assert any("no confidence interval" in n for n in out["notes"])


def test_describe_lists_each_condition_once_by_the_name_get_series_takes(reg: Registry) -> None:
    out = tools.describe_dataset(reg, HEP)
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


def test_every_catalog_entry_yields_an_apa_citation(reg: Registry) -> None:
    for ds in reg:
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
def test_apa_citations_golden(reg: Registry, ds_id: str, expected: str) -> None:
    ds = reg.get(ds_id)
    assert tools.apa_citation(ds, "2026-12-02T01:40:47") == expected.replace(
        "*RESP-NET Rates and Clinical Data*", f"*{ds.entry.title}*"
    )


def test_an_answer_names_the_source_and_keeps_the_audit_record_apart(reg: Registry, eng: Engine) -> None:
    _, notes = _table(tools.get_series(reg, eng, condition="Acute Hepatitis B", locations=["Kentucky"]))
    name = [n for n in notes if n.startswith(tools.NAME_LABEL)]
    cite = [n for n in notes if n.startswith(tools.CITE_LABEL)]
    audit = [n for n in notes if n.startswith("Provenance for") and tools.AUDIT_LABEL in n]
    assert name and cite and audit
    assert "sha256" not in cite[0] and "snapshot" not in cite[0] and "https://" in cite[0]
    assert "sha256" in audit[0] and "snapshot" in audit[0]
    # The reply-facing line: publisher and data set, URL, retrieved date and licence; never an id of the record.
    assert "https://" in name[0] and "retrieved " in name[0] and "licence: " in name[0]
    assert "sha256" not in name[0] and "snapshot" not in name[0] and "contract version" not in name[0]
