"""cdc_abcs_group_b_strep (ABCs group B Streptococcus, data.cdc.gov 95m5-agj4) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's,
both spellings of the bacterium and both death-rate topic labels included.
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
DS = "cdc_abcs_group_b_strep"
LABEL = "group B Streptococcus"
OLD, NEW = "group B Streptococcus", "Group B Streptococcus"  # CDC's two spellings in the bacteria column
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
CASES = "Number of cases and deaths"
RECORDS = [
    {"year": "2018", "value": "8.0", "units": RATE, "bacteria": OLD, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2020", "value": "8.1", "units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2020", "value": "22.0", "units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Age",
     "viewby2": "≥65 years old"},
    {"year": "2020", "value": "8.1", "units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2020", "value": "0.2", "units": RATE, "bacteria": NEW, "topic": "Case rates",
     "viewby": "Infants, early and late-onset", "viewby2": "Early-onset"},
    {"year": "2018", "value": "0.6", "units": RATE, "bacteria": OLD, "topic": "Death Rates", "viewby": "Overall"},
    {"year": "2020", "value": "0.5", "units": RATE, "bacteria": NEW, "topic": "Death rates", "viewby": "Overall"},
    {"year": "2018", "value": "32000", "units": COUNT, "bacteria": OLD, "topic": CASES, "viewby": "Overall",
     "viewby2": "Total cases"},
    {"year": "2018", "value": "1800", "units": COUNT, "bacteria": OLD, "topic": CASES, "viewby": "Overall",
     "viewby2": "Number of deaths"},
    {"year": "2020", "value": "29000", "units": COUNT, "bacteria": NEW, "topic": CASES, "viewby": "ALL",
     "viewby2": "Total cases"},
    {"year": "2020", "value": "0.25", "units": PCT, "bacteria": NEW, "topic": "Syndromes", "viewby": "Overall",
     "viewby2": "Bacteremia without focus"},
    {"year": "2020", "value": "0.3", "units": PCT, "bacteria": NEW, "topic": "ALPH", "viewby": "Overall",
     "viewby2": "RIB"},
    {"year": "2020", "value": "2000", "units": COUNT, "bacteria": NEW, "topic": "ALPH", "viewby": "Overall",
     "viewby2": "Number of isolates"},
    {"year": "2020", "units": PCT, "bacteria": NEW, "topic": "Antibiotic resistance", "viewby": "Overall",
     "viewby2": "Penicillin"},
    {"year": "2020", "value": "2000", "units": COUNT, "bacteria": NEW, "topic": "Antibiotic resistance",
     "viewby": "Number of isolates"},
]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/95m5-agj4.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def test_a_plain_question_about_group_b_strep_routes_here() -> None:
    reg = load_registry(ROOT)
    rows = _rows(tools.suggest_datasets(reg, "invasive group B Streptococcus rates"))
    assert rows[0]["source_id"] == DS, rows[:3]


def test_a_state_question_is_told_the_figures_are_for_the_surveillance_areas() -> None:
    reg = load_registry(ROOT)
    out = tools.suggest_datasets(reg, "group B Streptococcus in Colorado")
    row = next(r for r in _rows(out) if r["source_id"] == DS)
    assert row["can_answer"] == "no"
    assert (
        "goes down to pooled surveillance sites (such as CDC's Emerging Infections Program) only, not state"
        in row["why"]
    ), row


def test_the_case_rate_reads_both_spellings_of_the_bacterium(real: tuple[Registry, Engine, Path]) -> None:
    """CDC writes the bacterium two ways across years; the one-condition series never filters on it, so no year
    is dropped (2018 is spelled group B, 2020 Group B)."""
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition=LABEL, measure="rate", source_id=DS, fmt="json")
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert sorted((r[at["year"]], r[at["value"]]) for r in out["rows"]) == [(2018, 8.0), (2020, 8.1)]
    assert {r[at["location"]] for r in out["rows"]} == {
        "ABCs surveillance areas (a catchment of selected counties, not the United States)"
    }
    declined = tools.get_series(
        reg, eng, condition=LABEL, locations=["United States"], source_id=DS, fmt="json"
    )
    assert isinstance(declined, dict) and declined["refused"] == "no_place_breakdown"
    assert "rows" not in declined


def test_each_figure_is_read_from_one_published_cell(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    want = {
        "gbs_case_rate": [(2018, 8.0), (2020, 8.1)],
        # One Total cases cell a year, its view labelled Overall to 2019 and ALL from 2020.
        "gbs_cases": [(2018, 32000), (2020, 29000)],
        "gbs_deaths": [(2018, 1800)],
        # The two death-rate labels are never joined.
        "gbs_death_rate_to_2018": [(2018, 0.6)],
        "gbs_death_rate_from_2019": [(2020, 0.5)],
        # Shares are read as published, 0 to 1, never rescaled.
        "gbs_alph_share": [(2020, 0.3)],
    }
    for metric, rows in want.items():
        out = eng.query_metric(DS, metric, group_by=["year"])
        assert "sum(" not in out["sql"], metric
        at = {c: i for i, c in enumerate(out["columns"])}
        assert sorted((r[at["year"]], r[at[metric]]) for r in out["rows"]) == rows, metric


def test_a_by_age_rate_leaves_out_the_publishers_overall_row(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    out = eng.query_metric(DS, "gbs_case_rate_by_age", group_by=["year", "stratum"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["stratum"]], r[at["gbs_case_rate_by_age"]]) for r in out["rows"]] == [
        ("≥65 years old", 22.0)
    ]


def test_counts_offer_no_series_until_their_place_is_confirmed() -> None:
    """The counts may be CDC's national estimates (an open question), so no series names them as the surveillance
    areas' cases; the overall case rate is the only series."""
    reg = load_registry(ROOT)
    found = {s.metric for _, s in tools.series_for(reg, LABEL, source_id=DS)}
    assert found == {"gbs_case_rate"}


def test_raw_layer_keeps_the_publisher_values_as_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Hard rule 15: the raw records hold every value exactly as CDC sent it, both spellings and the empty
    resistance value included (absent, never a zero), and the shares as 0 to 1."""
    _, _, lake = real
    files = list((lake / "raw_records" / DS).glob("*.ndjson"))
    assert len(files) == 1
    kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    for sent, row in zip(RECORDS, kept, strict=True):
        assert {k: row[k] for k in sent} == sent
    assert kept[-2].get("value") in (None, "")


def test_get_aligned_with_gbd_says_no_cause_is_mapped(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_aligned_with_gbd(reg, eng, condition=LABEL, fmt="json")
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
        ({"value": "120", "units": PCT, "topic": "Syndromes", "viewby": "Overall", "viewby2": "Meningitis"},
         "percents_between_0_and_100"),
        ({"value": "-1", "units": RATE, "topic": "Death Rates", "viewby": "Age", "viewby2": "1 year old"},
         "rates_and_counts_not_negative"),
        ({"value": "1.5", "units": COUNT, "topic": "Serotypes", "viewby": "Overall", "viewby2": "Number of isolates"},
         "counts_are_whole_numbers"),
        ({"value": "7.0", "units": RATE, "topic": "Case rates", "viewby": "Overall"}, "one_row_per_year_and_stratum"),
        ({"value": "30000", "units": COUNT, "topic": CASES, "viewby": "Overall", "viewby2": "Total cases",
          "year": "2020"}, "one_total_case_count_per_year"),
        ({"value": "0.2", "units": "Percentage", "topic": "Syndromes", "viewby": "Overall", "viewby2": "Meningitis"},
         "units_is_a_known_unit"),
        ({"value": "7.0", "units": RATE, "topic": "Case Rates", "viewby": "Overall"}, "topic_is_a_known_topic"),
        ({"value": "7.0", "units": RATE, "topic": "Case rates", "viewby": "Overall", "bacteria": "GBS"},
         "bacteria_is_group_b_strep"),
    ],
)  # fmt: skip
def test_each_value_rule_fails_on_the_record_it_exists_to_catch(bad: dict[str, str], rule: str) -> None:
    """A rule is only reassurance if it has been seen to fail: each bad record trips its own rule, as a data
    failure, never as a rule that could not run."""
    record = {"year": "2018", "bacteria": NEW, **bad}
    assert _statuses([*RECORDS, record])[rule] == "fail"


def test_a_percent_above_1_warns_that_cdc_changed_the_scale() -> None:
    """Every Percent value was published between 0 and 1, and the notes rest on that: a value rescaled to 0 to 100
    still passes the label's own bound but trips the warning, so the answer says a data check failed."""
    record = {
        "year": "2018",
        "bacteria": NEW,
        "value": "24.5",
        "units": PCT,
        "topic": "Syndromes",
        "viewby": "Overall",
        "viewby2": "Meningitis",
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
