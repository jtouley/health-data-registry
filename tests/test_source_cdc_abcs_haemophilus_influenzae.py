"""cdc_abcs_haemophilus_influenzae (ABCs Haemophilus influenzae, data.cdc.gov uxwq-vny5) through the real catalog.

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
DS = "cdc_abcs_haemophilus_influenzae"
BUG = "Haemophilus influenzae"
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
RECORDS = [
    {"year": "2022", "value": "1.8", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2023", "value": "2.4", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2023", "value": "6.0", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": ">=65 years old"},
    {"year": "2023", "value": "2.4", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2023", "value": "2.3", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Sex",
     "viewby2": "Female"},
    {"year": "2023", "value": "0.1", "units": RATE, "bacteria": BUG, "topic": "Serotypes", "viewby": "Overall",
     "viewby2": "Hib"},
    {"year": "2023", "value": "0.1", "units": RATE, "bacteria": BUG, "topic": "Serotypes", "viewby": "a through f",
     "viewby2": "Hib"},
    {"year": "2023", "value": "8000", "units": COUNT, "bacteria": BUG, "topic": "Number of cases and deaths",
     "viewby": "ALL", "viewby2": "Total cases"},
    {"year": "2023", "value": "850", "units": COUNT, "bacteria": BUG, "topic": "Number of cases and deaths",
     "viewby": "ALL", "viewby2": "Number of deaths"},
    {"year": "2023", "value": "0.431", "units": PCT, "bacteria": BUG, "topic": "Syndromes", "viewby": "ALL",
     "viewby2": "Bacteremia with pneumonia"},
    {"year": "2023", "units": RATE, "bacteria": BUG, "topic": "Age and Serotypes", "viewby": "<1 year old",
     "viewby2": "Hic"},
]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/uxwq-vny5.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def test_a_plain_question_about_haemophilus_serotypes_routes_here() -> None:
    reg = load_registry(ROOT)
    # No source declares its places yet (#111), so the best a question gets is "unknown" for the place alone. Asked
    # about ABCs, it is offered first; asked about Hi serotypes alone, NNDSS's tables (which publish serotype b,
    # non-b and nontypeable counts) are offered beside it, and it is never ruled out.
    rows = _rows(
        tools.suggest_datasets(reg, "invasive Haemophilus influenzae serotype rates in ABCs surveillance")
    )
    assert rows[0]["source_id"] == DS
    assert rows[0]["can_answer"] == "unknown", rows[0]
    assert rows[0]["why"] == "this source doesn't declare which places it covers yet", rows[0]
    plain = _rows(tools.suggest_datasets(reg, "Haemophilus influenzae rates by serotype"))
    row = next(r for r in plain[:3] if r["source_id"] == DS)
    assert row["can_answer"] == "unknown", row


def test_a_state_question_is_told_the_figures_are_for_the_surveillance_areas() -> None:
    reg = load_registry(ROOT)
    out = tools.suggest_datasets(reg, "Haemophilus influenzae in Colorado")
    row = next(r for r in _rows(out) if r["source_id"] == DS)
    assert row["can_answer"] == "no"
    # The catalog's geography is pooled surveillance sites (CDC's EIP sites for ABCs), in plain words, never its token.
    assert (
        "goes down to pooled surveillance sites (such as CDC's Emerging Infections Program) only, not state"
        in row["why"]
    ), row
    assert "surveillance_sites" not in row["why"], row


def test_rate_and_count_are_each_read_from_one_published_cell(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    found = {s.metric: s for _, s in tools.series_for(reg, BUG, source_id=DS)}
    # The counts have no series: whether they are counted in the surveillance areas or estimated for the United
    # States is an open question, and a series must name its place.
    assert "hi_case_rate" in found
    assert not {"hi_cases", "hi_deaths"} & set(found)
    for metric, want in (("hi_case_rate", [(2022, 1.8), (2023, 2.4)]), ("hi_cases", [(2023, 8000)])):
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
    assert sorted((r[at["year"]], r[at["value"]]) for r in out["rows"]) == [(2022, 1.8), (2023, 2.4)]
    declined = tools.get_series(
        reg, eng, condition=BUG, locations=["United States"], source_id=DS, fmt="json"
    )
    # One figure for the whole catchment is never shown as the nation's: a decline that names it (#424).
    assert isinstance(declined, dict) and declined["refused"] == "no_place_breakdown"
    assert "rows" not in declined


def test_raw_layer_keeps_the_publisher_values_as_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Hard rule 15: the raw records dbt reads hold every value exactly as the publisher sent it: the syndrome
    share as the proportion CDC sends (never rescaled to a percent) and an absent value absent, never a zero."""
    _, _, lake = real
    files = list((lake / "raw_records" / DS).glob("*.ndjson"))
    assert len(files) == 1
    kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    for sent, row in zip(RECORDS, kept, strict=True):
        assert {k: row[k] for k in sent} == sent
    assert kept[-1].get("value") in (None, "")
    assert next(r for r in kept if r["topic"] == "Syndromes")["value"] == "0.431"


def test_a_by_age_rate_leaves_out_the_publishers_overall_row(real: tuple[Registry, Engine, Path]) -> None:
    """The Age view's Overall row is a total (totalRows), so a by-age answer holds age groups only."""
    _, eng, _ = real
    out = eng.query_metric(DS, "hi_case_rate_by_age", group_by=["year", "stratum"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["stratum"]], r[at["hi_case_rate_by_age"]]) for r in out["rows"]] == [
        (">=65 years old", 6.0)
    ]


def test_a_question_in_women_reads_cdcs_own_female_row(real: tuple[Registry, Engine, Path]) -> None:
    """The Sex view is a declared breakdown: "in women" reads CDC's Female row, never a figure worked out here."""
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition=BUG, measure="rate", source_id=DS, sex="women", fmt="json")
    assert isinstance(out, dict) and "rows" in out, out
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["year"]], r[at["value"]]) for r in out["rows"]] == [(2023, 2.3)]
    assert all(r[at["condition"]].endswith(", Female") for r in out["rows"])


def test_hib_is_read_in_each_of_its_two_views_and_never_added(real: tuple[Registry, Engine, Path]) -> None:
    """Hib is published under both 'a through f' and Overall; each view gives its own row, and neither the
    serotype groups nor the two views are summed."""
    _, eng, _ = real
    out = eng.query_metric(DS, "hi_rate_by_serotype", group_by=["year", "view", "stratum"])
    assert "sum(" not in out["sql"]
    at = {c: i for i, c in enumerate(out["columns"])}
    assert sorted((r[at["view"]], r[at["stratum"]], r[at["hi_rate_by_serotype"]]) for r in out["rows"]) == [
        ("Overall", "Hib", 0.1),
        ("a through f", "Hib", 0.1),
    ]


def test_the_syndrome_share_is_the_proportion_cdc_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Labelled Percent but published as a proportion (0 to 1): read exactly as sent, never multiplied by 100."""
    _, eng, _ = real
    out = eng.query_metric(DS, "hi_syndrome_share", group_by=["year", "stratum"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert [(r[at["stratum"]], r[at["hi_syndrome_share"]]) for r in out["rows"]] == [
        ("Bacteremia with pneumonia", 0.431)
    ]


def test_get_aligned_with_gbd_says_no_cause_is_mapped_rather_than_calling_it_lri(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    out = tools.get_aligned_with_gbd(reg, eng, condition=BUG, fmt="json")
    assert isinstance(out, dict), out
    # The observed rows are shown without a GBD location or call (#424), and nothing names LRI as their cause.
    at = {c: i for i, c in enumerate(out["columns"])}
    assert out["rows"]
    assert all(r[at["gbd_cause"]] == "" and r[at["suggested_gbd_call"]] == "" for r in out["rows"])
    assert any(f"{DS}:" in n and "has no GBD cause here" in n for n in out["notes"]), out["notes"]
    assert "Lower respiratory infections" not in str(out)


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
        ({"value": "120", "units": PCT, "topic": "Syndromes", "viewby": "ALL", "viewby2": "Meningitis"},
         "percents_between_0_and_100"),
        ({"value": "-1", "units": RATE, "topic": "Death rates", "viewby": "Overall"}, "rates_and_counts_not_negative"),
        ({"value": "1.5", "units": COUNT, "topic": "Number of cases and deaths", "viewby": "ALL",
          "viewby2": "Number of survivals"}, "counts_are_whole_numbers"),
        ({"value": "7.0", "units": RATE, "topic": "Case rates", "viewby": "Overall"}, "one_row_per_year_and_stratum"),
        ({"value": "0.2", "units": "Percentage", "topic": "Syndromes", "viewby": "ALL", "viewby2": "Meningitis"},
         "units_is_a_known_unit"),
        ({"value": "7.0", "units": RATE, "topic": "Case Rates", "viewby": "Overall"}, "topic_is_a_known_topic"),
        ({"value": "7.0", "units": RATE, "bacteria": "Neisseria meningitidis", "topic": "Case rates",
          "viewby": "Age", "viewby2": "1 year old"}, "bacteria_is_haemophilus_influenzae"),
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
        "value": "43.0",
        "units": PCT,
        "topic": "Syndromes",
        "viewby": "ALL",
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
