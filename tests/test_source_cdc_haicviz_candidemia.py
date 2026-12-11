"""cdc_haicviz_candidemia (HAICViz - Candidemia, data.cdc.gov 34p9-h4us) through the real catalog.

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
DS = "cdc_haicviz_candidemia"


def _row(year: str, topic: str, viewby: str, series: str, value: str) -> dict[str, str]:
    return {"yearname": year, "topic": topic, "viewby": viewby, "series": series, "value": value}


RECORDS = [
    _row("2018", "Incidence", "All cases", "All cases", "8.1"),
    _row("2019", "Incidence", "All cases", "All cases", "7.5"),
    _row("2019", "Incidence", "Age", "All cases", "7.5"),
    _row("2019", "Incidence", "Age", "> 65 years", "20.1"),
    _row("2019", "Incidence", "Sex", "Female", "6.6"),
    _row("2019", "Incidence", "Area", "Georgia", "8.2"),
    _row("2019", "Mortality", "At hospital discharge", "All cases", "2.4"),
    _row("2019", "Species", "Area: All", "C. albicans", "0.4"),
    _row("2019", "Drug resistance", "Candida glabrata", "Fluconazole", "0.08"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/34p9-h4us.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


@pytest.mark.parametrize("question", ["candidemia rates", "Candida bloodstream infection incidence"])
def test_a_plain_candidemia_question_routes_here(question: str) -> None:
    rows = _rows(tools.suggest_datasets(load_registry(ROOT), question))
    assert rows[0]["source_id"] == DS, rows[:3]


def test_a_candida_auris_question_does_not_route_here() -> None:
    """CDC covers C. auris separately (a notifiable condition); this table has no C. auris rows."""
    rows = _rows(tools.suggest_datasets(load_registry(ROOT), "Candida auris cases"))
    assert rows and rows[0]["source_id"] != DS, rows[:3]


def test_a_state_question_is_told_there_are_no_state_values() -> None:
    out = tools.suggest_datasets(load_registry(ROOT), "candidemia in Georgia")
    row = next(r for r in _rows(out) if r["source_id"] == DS)
    assert row["can_answer"] == "no", row


def test_the_series_is_the_overall_incidence_cell_only(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    assert {s.metric for _, s in tools.series_for(reg, "Candidemia", source_id=DS)} == {
        "candidemia_incidence"
    }
    out = eng.query_metric(DS, "candidemia_incidence", group_by=["year"])
    assert "sum(" not in out["sql"]
    at = {c: i for i, c in enumerate(out["columns"])}
    # The overall row only: never the Age view's 'All cases' row, mortality, species or drug resistance.
    assert sorted((r[at["year"]], r[at["candidemia_incidence"]]) for r in out["rows"]) == [
        (2018, 8.1),
        (2019, 7.5),
    ]


def test_get_series_names_the_eip_sites_and_never_a_state(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition="candidemia", measure="rate", source_id=DS, fmt="json")
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    places = {r[at["location"]] for r in out["rows"]}
    assert len(places) == 1 and "not a state" in next(iter(places)), places
    assert sorted((r[at["year"]], r[at["value"]]) for r in out["rows"]) == [(2018, 8.1), (2019, 7.5)]
    declined = tools.get_series(
        reg, eng, condition="candidemia", locations=["Georgia"], source_id=DS, fmt="json"
    )
    assert isinstance(declined, dict) and declined.get("refused"), declined


def test_age_and_sex_groups_leave_the_total_out(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    for metric, want in [("candidemia_incidence_by_age", [("> 65 years", 20.1)]),
                         ("candidemia_incidence_by_sex", [("Female", 6.6)])]:  # fmt: skip
        out = eng.query_metric(DS, metric, filters={"year": 2019}, group_by=["stratum"])
        at = {c: i for i, c in enumerate(out["columns"])}
        assert sorted((r[at["stratum"]], r[at[metric]]) for r in out["rows"]) == want, out["rows"]


def test_the_group_metric_reads_age_sex_and_race_never_a_site(real: tuple[Registry, Engine, Path]) -> None:
    """A site (the Area view) is one state's catchment, a different place: compare_rates never sets it beside a
    demographic group under the pooled sites' place coverage."""
    _, eng, _ = real
    out = eng.query_metric(DS, "candidemia_incidence_by_group", filters={"year": 2019}, group_by=["stratum"])
    at = {c: i for i, c in enumerate(out["columns"])}
    assert sorted(r[at["stratum"]] for r in out["rows"]) == ["> 65 years", "Female"], out["rows"]


def test_raw_layer_keeps_the_publisher_values_as_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Hard rule 15: every row, mortality, species and drug resistance included, is kept exactly as sent."""
    _, _, lake = real
    files = list((lake / "raw_records" / DS).glob("*.ndjson"))
    assert len(files) == 1
    kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    for sent, row in zip(RECORDS, kept, strict=True):
        assert {k: row[k] for k in sent} == sent


Cell = tuple[int, str, str, str, float]
GOOD: list[Cell] = [
    (2019, "Incidence", "All cases", "All cases", 7.5),
    (2019, "Mortality", "At hospital discharge", "All cases", 2.4),
    (2019, "Species", "Area: All", "C. albicans", 0.4),
    (2019, "Drug resistance", "Candida glabrata", "Fluconazole", 0.08),
]


@pytest.mark.parametrize(
    ("rows", "rule", "status"),
    [
        ([*GOOD, GOOD[0]], "one_row_per_year_topic_view_and_series", "fail"),
        ([*GOOD, (2019, "Hospitalizations", "All cases", "All cases", 1.0)], "topic_is_one_of_four", "fail"),
    ],
)
def test_each_contract_rule_catches_the_case_it_names(rows: list[Cell], rule: str, status: str) -> None:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (yearname BIGINT, topic VARCHAR, viewby VARCHAR, series VARCHAR, value DOUBLE)"
    )
    rules = quality.rules_for(load_registry(ROOT).get(DS).contract)
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?)", GOOD)
    good = quality.run_rules(con, "t", rules)
    assert not good.rule_errors and {r["status"] for r in good.results} == {"pass"}, good.results
    con.execute("DELETE FROM t")
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?)", rows)
    report = quality.run_rules(con, "t", rules)
    assert not report.rule_errors
    assert {r["test"]: r["status"] for r in report.results}[rule] == status
