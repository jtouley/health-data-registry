"""cdc_abcs_meningococcal (ABCs Neisseria meningitidis, data.cdc.gov 8bda-nhxv) through the real catalog.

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
DS = "cdc_abcs_meningococcal"
BUG = "Neisseria meningitidis"
EITHER = "the ABCs surveillance areas or the United States (CDC does not say which)"
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
RECORDS = [
    {"year": "2018", "value": "0.12", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2019", "value": "0.11", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2019", "value": "0.40", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "18-22 years old"},
    {"year": "2019", "value": "0.11", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2019", "value": "0.12", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Sex",
     "viewby2": "Female"},
    {"year": "2019", "value": "0.04", "units": RATE, "bacteria": BUG, "topic": "Serogroups", "viewby": "Y"},
    # CDC writes the count view All in every year, but writes ALL on other rows (syndromes, NNDSS Total cases from
    # 2019): a Total cases row under either spelling is read.
    {"year": "2018", "value": "330", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "All", "viewby2": "Total cases"},
    {"year": "2019", "value": "370", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "ALL", "viewby2": "Total cases"},
    {"year": "2018", "value": "38", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "All", "viewby2": "Number of deaths"},
    {"year": "2019", "value": "40", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "All", "viewby2": "Number of deaths"},
    {"year": "2019", "value": "300", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "ALL", "viewby2": "NNDSS Total cases"},
    {"year": "2019", "value": "0.38", "units": PCT, "bacteria": BUG, "topic": "Syndromes", "viewby": "ALL",
     "viewby2": "Meningitis"},
]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/8bda-nhxv.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def test_a_plain_question_about_meningococcal_serogroups_routes_here() -> None:
    reg = load_registry(ROOT)
    rows = _rows(tools.suggest_datasets(reg, "Neisseria meningitidis rates by serogroup"))
    assert rows[0]["source_id"] == DS, rows[:3]
    assert rows[0]["can_answer"] == "unknown", rows[0]
    assert rows[0]["why"] == "this source doesn't declare which places it covers yet", rows[0]


def test_a_state_question_is_told_the_figures_are_for_the_surveillance_areas() -> None:
    reg = load_registry(ROOT)
    out = tools.suggest_datasets(reg, "Neisseria meningitidis in Colorado")
    row = next(r for r in _rows(out) if r["source_id"] == DS)
    assert row["can_answer"] == "no"
    assert (
        "goes down to pooled surveillance sites (such as CDC's Emerging Infections Program) only, not state"
        in row["why"]
    ), row
    assert "surveillance_sites" not in row["why"], row


def test_rate_and_count_are_each_read_from_one_published_cell(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    found = {s.metric: s for _, s in tools.series_for(reg, BUG, source_id=DS)}
    assert {"imd_case_rate", "imd_cases", "imd_deaths"} <= set(found)
    # imd_cases reads Total cases whether the view is written All (2018) or ALL (2019), and never the NNDSS row.
    for metric, want in (
        ("imd_case_rate", [(2018, 0.12), (2019, 0.11)]),
        ("imd_cases", [(2018, 330), (2019, 370)]),
        ("imd_deaths", [(2018, 38), (2019, 40)]),
    ):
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
    assert {r[at["location"]] for r in out["rows"]} == {
        "ABCs surveillance areas (a catchment of selected counties, not the United States)"
    }
    # The overall rate, and beside it each serogroup's own rate as its own series (never added to the overall).
    by_label: dict[str, list[tuple[int, float]]] = {}
    for r in out["rows"]:
        by_label.setdefault(r[at["condition"]], []).append((r[at["year"]], r[at["value"]]))
    overall = next(k for k in by_label if "serogroup" not in k)
    assert sorted(by_label.pop(overall)) == [(2018, 0.12), (2019, 0.11)]
    assert by_label == {
        "Invasive meningococcal disease rate, serogroup Y (ABCs surveillance areas, all ages)": [(2019, 0.04)]
    }
    declined = tools.get_series(
        reg, eng, condition=BUG, locations=["United States"], source_id=DS, fmt="json"
    )
    assert isinstance(declined, dict) and declined["refused"] == "no_place_breakdown"
    assert "rows" not in declined


@pytest.mark.parametrize("measure", ["cases", "deaths"])
def test_the_counts_name_both_places_in_a_noun_phrase(
    real: tuple[Registry, Engine, Path], measure: str
) -> None:
    """Whether the counts are the areas' or a US estimate is not stated; the place reads inside a sentence (#704)."""
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition=BUG, measure=measure, source_id=DS, fmt="json")
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert {r[at["location"]] for r in out["rows"]} == {EITHER}


def test_raw_layer_keeps_the_publisher_values_as_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Hard rule 15: the raw records dbt reads hold every value exactly as the publisher sent it, the All/ALL
    spellings and the Syndromes share labelled Percent included (never rescaled)."""
    _, _, lake = real
    files = list((lake / "raw_records" / DS).glob("*.ndjson"))
    assert len(files) == 1
    kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    for sent, row in zip(RECORDS, kept, strict=True):
        assert {k: row[k] for k in sent} == sent


def test_by_age_and_by_sex_rates_leave_out_the_publishers_overall_row(
    real: tuple[Registry, Engine, Path],
) -> None:
    """The Age view's Overall row is a total (totalRows), so a by-age answer holds age groups only."""
    _, eng, _ = real
    out = eng.query_metric(DS, "imd_case_rate_by_age", group_by=["year", "stratum"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["stratum"]], r[at["imd_case_rate_by_age"]]) for r in out["rows"]] == [
        ("18-22 years old", 0.40)
    ]
    out = eng.query_metric(DS, "imd_case_rate_by_sex", group_by=["year", "stratum"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["stratum"]], r[at["imd_case_rate_by_sex"]]) for r in out["rows"]] == [("Female", 0.12)]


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
        ({"value": "120", "units": PCT, "topic": "Syndromes", "viewby": "ALL", "viewby2": "Bacteremia"},
         "percents_between_0_and_100"),
        ({"value": "-1", "units": RATE, "topic": "Death rates", "viewby": "Overall"}, "rates_and_counts_not_negative"),
        ({"value": "1.5", "units": COUNT, "topic": "Number of Cases and Deaths", "viewby": "ALL",
          "viewby2": "Number of survivals"}, "counts_are_whole_numbers"),
        ({"value": "7.0", "units": RATE, "topic": "Case rates", "viewby": "Overall"}, "one_row_per_year_and_stratum"),
        ({"value": "7.0", "units": "Percentage", "topic": "Syndromes", "viewby": "ALL", "viewby2": "Bacteremia"},
         "units_is_a_known_unit"),
        ({"value": "7.0", "units": RATE, "topic": "Case Rates", "viewby": "Overall"}, "topic_is_a_known_topic"),
        # The grain key is case-sensitive, so a second Total cases or death count under the other spelling of the
        # view passes it; the per-year guards catch it.
        ({"value": "331", "units": COUNT, "topic": "Number of Cases and Deaths", "viewby": "ALL",
          "viewby2": "Total cases"}, "one_total_case_count_per_year"),
        ({"value": "41", "units": COUNT, "topic": "Number of Cases and Deaths", "viewby": "ALL",
          "viewby2": "Number of deaths"}, "one_death_count_per_year"),
    ],
)  # fmt: skip
def test_each_value_rule_fails_on_the_record_it_exists_to_catch(bad: dict[str, str], rule: str) -> None:
    """A rule is only reassurance if it has been seen to fail: each bad record trips its own rule, as a data
    failure, never as a rule that could not run."""
    record = {"year": "2018", "bacteria": BUG, **bad}
    assert _statuses([*RECORDS, record])[rule] == "fail"


def test_a_percent_above_1_warns_that_cdc_changed_the_scale() -> None:
    """Every Percent value was published between 0 and 1, and the notes rest on that: a value rescaled to 0 to 100
    still passes the label's own bound but trips the warning, so the answer says a data check failed."""
    record = {
        "year": "2018",
        "bacteria": BUG,
        "value": "38.0",
        "units": PCT,
        "topic": "Syndromes",
        "viewby": "ALL",
        "viewby2": "Bacteremia",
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
