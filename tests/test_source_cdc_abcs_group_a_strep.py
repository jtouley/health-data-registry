"""cdc_abcs_group_a_strep (ABCs group A Streptococcus, data.cdc.gov 9y49-tura) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_abcs_group_a_strep"
BUG = "group A Streptococcus"
BUG_2019 = "Group A Streptococcus"  # CDC's other spelling, on some rows of 2019 to 2022
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
AREAS = "ABCs surveillance areas (a catchment of selected counties, not the United States)"
EITHER = "the ABCs surveillance areas or the United States (CDC does not say which)"
RECORDS = [
    {"year": "2021", "value": "6.5", "units": RATE, "bacteria": BUG_2019, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2022", "value": "7.5", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2022", "value": "20.0", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "≥65 years old"},
    {"year": "2022", "value": "7.5", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2022", "value": "7.0", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Sex",
     "viewby2": "Female"},
    {"year": "2022", "value": "1.5", "units": RATE, "bacteria": BUG, "topic": "Syndromes",
     "viewby": "Necrotizing fasciitis"},
    {"year": "2022", "value": "25000", "units": COUNT, "bacteria": BUG, "topic": "Number of cases and deaths",
     "viewby": "ALL", "viewby2": "Total cases"},
    {"year": "2022", "value": "2500", "units": COUNT, "bacteria": BUG, "topic": "Number of cases and deaths",
     "viewby": "ALL", "viewby2": "Number of deaths"},
    {"year": "2022", "value": "0.25", "units": PCT, "bacteria": BUG, "topic": "emm 1", "viewby": "375"},
    {"year": "2022", "value": "0.75", "units": PCT, "bacteria": BUG, "topic": "Other", "viewby": "1125"},
    {"year": "2022", "value": "0.2", "units": PCT, "bacteria": BUG, "topic": "Antibiotic resistance",
     "viewby": "Clindamycin**"},
    {"year": "2022", "units": PCT, "bacteria": BUG, "topic": "Antibiotic resistance", "viewby": "Linezolid"},
]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/9y49-tura.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def test_a_plain_question_about_group_a_strep_routes_here() -> None:
    reg = load_registry(ROOT)
    rows = _rows(tools.suggest_datasets(reg, "invasive group A Streptococcus rates by emm type"))
    assert rows[0]["source_id"] == DS, rows[:3]


def test_a_state_question_is_told_the_figures_are_for_the_surveillance_areas() -> None:
    reg = load_registry(ROOT)
    out = tools.suggest_datasets(reg, "group A Streptococcus in Colorado")
    row = next(r for r in _rows(out) if r["source_id"] == DS)
    assert row["can_answer"] == "no"
    assert (
        "goes down to pooled surveillance sites (such as CDC's Emerging Infections Program) only, not state"
        in row["why"]
    ), row
    assert "surveillance_sites" not in row["why"], row


def test_both_spellings_of_the_bacterium_are_one_condition() -> None:
    """CDC writes the bacterium two ways in different years; a question in either reads both."""
    reg = load_registry(ROOT)
    assert set(reg.conditions.exact(DS, "group a streptococcus")[0]) == {BUG, BUG_2019}


def test_rate_and_count_are_each_read_from_one_published_cell(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    found = {s.metric: s for _, s in tools.series_for(reg, BUG, source_id=DS)}
    assert {"igas_case_rate", "igas_cases", "igas_deaths"} <= set(found)
    for metric, want in (("igas_case_rate", [(2021, 6.5), (2022, 7.5)]), ("igas_cases", [(2022, 25000)])):
        out = eng.query_metric(DS, metric, group_by=["year"])
        assert "sum(" not in out["sql"], metric
        at = {c: i for i, c in enumerate(out["columns"])}
        assert sorted((r[at["year"]], r[at[metric]]) for r in out["rows"]) == want, metric


def test_get_series_names_the_surveillance_areas_and_never_a_state(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition=BUG, measure="rate", source_id=DS, fmt="json")
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert {r[at["location"]] for r in out["rows"]} == {AREAS}
    # The 2021 row carries CDC's other spelling and is still read.
    assert sorted((r[at["year"]], r[at["value"]]) for r in out["rows"]) == [(2021, 6.5), (2022, 7.5)]
    declined = tools.get_series(
        reg, eng, condition=BUG, locations=["United States"], source_id=DS, fmt="json"
    )
    assert isinstance(declined, dict) and declined["refused"] == "no_place_breakdown"
    assert "rows" not in declined


@pytest.mark.parametrize("measure", ["cases", "deaths"])
def test_the_rounded_counts_never_claim_the_surveillance_areas(
    real: tuple[Registry, Engine, Path], measure: str
) -> None:
    """Whether the counts are the areas' or an estimate for the nation is not stated, so each count series names
    both places in the noun phrase pneumococcal and meningococcal use, which reads inside a sentence (#704). That the
    counts are rounded stays beside each number, in the row's condition (the series label)."""
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition=BUG, measure=measure, source_id=DS, fmt="json")
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert {r[at["location"]] for r in out["rows"]} == {EITHER}
    assert all("rounded" in r[at["condition"]] for r in out["rows"]), out["rows"]


def test_an_emm_share_is_shown_as_cdc_sent_it_never_rescaled(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    out = eng.query_metric(DS, "emm_type_share", group_by=["year", "topic"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert sorted((r[at["topic"]], r[at["emm_type_share"]]) for r in out["rows"]) == [
        ("Other", 0.75),
        ("emm 1", 0.25),
    ]


def test_raw_layer_keeps_the_publisher_values_as_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Hard rule 15: the raw records dbt reads hold every value exactly as the publisher sent it, an absent value
    included (absent, never a zero) and both spellings of the bacterium."""
    _, _, lake = real
    files = list((lake / "raw_records" / DS).glob("*.ndjson"))
    assert len(files) == 1
    kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    for sent, row in zip(RECORDS, kept, strict=True):
        assert {k: row[k] for k in sent} == sent
    assert kept[-1].get("value") in (None, "")


def test_a_by_age_rate_leaves_out_the_publishers_overall_row(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    out = eng.query_metric(DS, "igas_case_rate_by_age", group_by=["year", "stratum"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["stratum"]], r[at["igas_case_rate_by_age"]]) for r in out["rows"]] == [
        ("≥65 years old", 20.0)
    ]


def test_get_aligned_with_gbd_says_no_cause_is_mapped(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_aligned_with_gbd(reg, eng, condition=BUG, fmt="json")
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert out["rows"]
    assert all(r[at["gbd_cause"]] == "" and r[at["suggested_gbd_call"]] == "" for r in out["rows"])
    assert any(f"{DS}:" in n and "has no GBD cause here" in n for n in out["notes"]), out["notes"]


def _typed(records: list[dict[str, Any]]) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (year BIGINT, bacteria VARCHAR, topic VARCHAR, viewby VARCHAR, viewby2 VARCHAR, "
        "units VARCHAR, value DOUBLE)"
    )
    for r in records:
        con.execute(
            "INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?)",
            [int(r["year"]), r["bacteria"], r["topic"], r["viewby"], r.get("viewby2"), r["units"],
             float(r["value"]) if r.get("value") else None],
        )  # fmt: skip
    return con


def _statuses(records: list[dict[str, Any]]) -> dict[str, str]:
    contract = load_registry(ROOT).get(DS).contract
    report = quality.run_rules(_typed(records), "t", quality.rules_for(contract))
    assert report.rule_errors == (), report.rule_errors
    return {r["test"]: r["status"] for r in report.results}


def test_every_contract_rule_passes_on_publisher_shaped_records() -> None:
    assert set(_statuses(RECORDS).values()) == {"pass"}


@pytest.mark.parametrize(
    ("bad", "rule"),
    [
        ({"value": "120", "units": PCT, "topic": "emm 3", "viewby": "10"}, "percents_between_0_and_100"),
        ({"value": "-1", "units": RATE, "topic": "Death rates", "viewby": "Overall"}, "rates_and_counts_not_negative"),
        ({"value": "1.5", "units": COUNT, "topic": "Antibiotic resistance", "viewby": "Number of isolates"},
         "counts_are_whole_numbers"),
        ({"value": "7.0", "units": RATE, "topic": "Case rates", "viewby": "Overall"}, "one_row_per_year_and_stratum"),
        ({"value": "7.0", "units": "Percentage", "topic": "Syndromes", "viewby": "Cellulitis"},
         "units_is_a_known_unit"),
        ({"value": "7.0", "units": RATE, "topic": "Case Rates", "viewby": "Overall"}, "topic_is_a_known_topic"),
        ({"value": "7.0", "units": RATE, "topic": "Case rates", "viewby": "Race", "bacteria": "Group B Streptococcus"},
         "bacteria_is_group_a_strep"),
    ],
)  # fmt: skip
def test_each_value_rule_fails_on_the_record_it_exists_to_catch(bad: dict[str, str], rule: str) -> None:
    """A rule is only reassurance if it has been seen to fail: each bad record trips its own rule, as a data
    failure, never as a rule that could not run."""
    record = {"year": "2022", "bacteria": BUG, **bad}
    assert _statuses([*RECORDS, record])[rule] == "fail"


def test_a_percent_above_1_warns_that_cdc_changed_the_scale() -> None:
    """Every Percent value was published between 0 and 1, and the notes rest on that: a value rescaled to 0 to 100
    still passes the label's own bound but trips the warning, so the answer says a data check failed."""
    record = {
        "year": "2022",
        "bacteria": BUG,
        "value": "16.89",
        "units": PCT,
        "topic": "emm 3",
        "viewby": "10",
    }
    got = _statuses([*RECORDS, record])
    assert got["percents_between_0_and_100"] == "pass"
    assert got["percents_still_published_0_to_1"] == "warn"


def test_an_all_empty_unit_fails_its_fill_rate_rule() -> None:
    """A range check passes on a unit with no values, so each unit's fill-rate rule must fail instead."""
    blanked = [{k: v for k, v in r.items() if not (k == "value" and r["units"] == PCT)} for r in RECORDS]
    got = _statuses(blanked)
    assert got["percents_between_0_and_100"] == "pass"
    assert got["percent_values_present"] == "fail"
