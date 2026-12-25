"""cdc_beam_report (BEAM Dashboard report data, data.cdc.gov jbhn-e8xn) through the real catalog.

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
DS = "cdc_beam_report"
PCT = "percentage_of_outbreak_associated_isolates_with_clinically_important_antimicrobial_resistance"


def _row(
    month: str, state: str, kind: str, site: str, pathogen: str, sero: str, n: str, **kw: str
) -> dict[str, str]:
    return {"year": "2025", "month": month, "state": state, "source_type": kind, "source_site": site,
            "pathogen": pathogen, "serotype_species": sero, "number_of_isolates": n, **kw}  # fmt: skip


RECORDS = [
    # Michigan Salmonella from people: two months, two sites, two serotypes (3 + 2 = 5 isolates in 2025).
    _row(
        "1",
        "MI",
        "Human",
        "Stool",
        "Salmonella",
        "Enteritidis",
        "3",
        outbreak_associated_isolates="1",
        new_outbreaks="1",
        **{PCT: "1.0"},
        number_of_sequenced_isolates_analyzed_by_narms="1.0",
    ),  # fmt: skip
    _row("2", "MI", "Human", "Blood", "Salmonella", "Typhimurium", "2"),
    # Food isolates in the same state, month and pathogen: never added to the isolates from people.
    _row("2", "MI", "Food", "Other", "Salmonella", "Enteritidis", "7"),
    _row(
        "3",
        "OH",
        "Human",
        "Stool",
        "STEC",
        "O157:H7",
        "4",
        outbreak_associated_isolates="2",
        new_outbreaks="1",
        new_outbreaks_us="1",
    ),  # fmt: skip
    _row("3", "MI", "Human", "Stool", "STEC", "O157:H7", "6", new_outbreaks="1"),
    _row("3", "MI", "Human", "Stool", "Campylobacter", "jejuni", "5"),
    # A row CDC codes 'US': one isolate, not a national total.
    _row("8", "US", "Human", "Stool", "Salmonella", "Newport", "1"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/jbhn-e8xn.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def _values(out: Any) -> list[tuple[str, str, Any]]:
    o = _json(out)
    at = {c: i for i, c in enumerate(o["columns"])}
    return sorted((r[at["location"]], str(r[at["year"]]), r[at["value"]]) for r in o["rows"])


def test_a_plain_question_about_salmonella_isolates_routes_here() -> None:
    reg = load_registry(ROOT)
    text = tools.suggest_datasets(reg, "Salmonella isolates by serotype in Michigan")
    rows = list(csv.DictReader(line for line in io.StringIO(str(text)) if not line.startswith("#")))
    mine = [r for r in rows if r["source_id"] == DS]
    # It fits on condition and measure; whether it covers Michigan stays unknown until its places are declared
    # (#223), so it is never a "no".
    assert mine and mine[0]["can_answer"] == "unknown", mine
    assert mine[0]["why"].startswith("this source doesn't declare which places it covers yet"), mine


def test_isolates_from_people_add_over_months_sites_and_serotypes_never_food(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    out = tools.get_series(reg, eng, condition="Salmonella", locations=["Michigan"], source_id=DS, fmt="json")
    assert _values(out) == [("Michigan", "2025", 5)]


def test_each_pathogen_reads_its_own_rows(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    for condition, want in (("STEC", 6), ("Campylobacter", 5)):
        out = tools.get_series(
            reg, eng, condition=condition, locations=["Michigan"], source_id=DS, fmt="json"
        )
        assert [v for _, _, v in _values(out)] == [want], condition


def test_cdcs_spelled_out_name_for_stec_finds_stec(real: tuple[Registry, Engine, Path]) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg, eng, condition="Shiga toxin-producing E. coli", locations=["Ohio"], source_id=DS, fmt="json"
    )
    assert _values(out) == [("Ohio", "2025", 4)]


def test_the_us_code_is_never_a_national_total(real: tuple[Registry, Engine, Path]) -> None:
    """The one 'US' isolate comes back with the caveat that it is not a national total."""
    reg, eng, _ = real
    out = tools.get_series(
        reg, eng, condition="Salmonella", locations=["United States"], source_id=DS, fmt="json"
    )
    assert "no national total" in json.dumps(out)


def test_state_outbreak_counts_are_never_added(real: tuple[Registry, Engine, Path]) -> None:
    """using-dbt review on #346: one state's count can sit on several rows of one month (two isolation sites of one
    serotype), and CDC doesn't say whether they are one outbreak, so the count is read only on its own row."""
    _, eng, _ = real
    assert eng.registry.get(DS).semantic.metric("new_multistate_outbreaks_in_state").aggregation == "none"
    # Asked for several states at once, each row comes back as published, never added up (ADR 0018).
    each = eng.query_metric(
        DS, "new_multistate_outbreaks_in_state", filters={"pathogen": "STEC", "source_type": "Human"}
    )
    assert isinstance(each, dict), each
    assert [r[0] for r in each["rows"]] == [1, 1]
    assert "not summed" in each["method"] and "never added up or averaged" in each["method"]
    out = eng.query_metric(
        DS,
        "new_multistate_outbreaks_in_state",
        filters={"pathogen": "STEC", "source_type": "Human"},
        group_by=["place"],
    )
    assert sorted((r[0], r[1]) for r in out["rows"]) == [("MI", 1), ("OH", 1)]


# The contract's quality rules on hand-made staged tables: each rule is shown failing on the case it names.
_COLS = {
    "year": "BIGINT", "month": "BIGINT", "state": "VARCHAR", "source_type": "VARCHAR", "source_site": "VARCHAR",
    "pathogen": "VARCHAR", "serotype_species": "VARCHAR", "number_of_isolates": "BIGINT",
    "outbreak_associated_isolates": "BIGINT", "new_outbreaks": "BIGINT", "new_outbreaks_us": "BIGINT",
    PCT: "DOUBLE", "number_of_sequenced_isolates_analyzed_by_narms": "BIGINT",
}  # fmt: skip
_GOOD: dict[str, Any] = {c: None for c in _COLS} | {
    "year": 2025, "month": 1, "state": "MI", "source_type": "Human", "source_site": "Stool",
    "pathogen": "Salmonella", "serotype_species": "Enteritidis", "number_of_isolates": 3,
}  # fmt: skip


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in _COLS)})", [r[c] for c in _COLS])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_a_month_outside_1_to_12_fails() -> None:
    assert _status([_GOOD], "month_is_a_calendar_month") == "pass"
    assert _status([{**_GOOD, "month": 13}], "month_is_a_calendar_month") == "fail"


def test_subset_counts_never_exceed_the_rows_isolates() -> None:
    for rule, col in (
        ("outbreak_isolates_within_isolates", "outbreak_associated_isolates"),
        ("narms_isolates_within_isolates", "number_of_sequenced_isolates_analyzed_by_narms"),
    ):
        assert _status([{**_GOOD, col: 3}], rule) == "pass", rule
        assert _status([{**_GOOD, col: 4}], rule) == "warn", rule


def test_a_new_pathogen_label_and_a_missing_pathogen_are_named() -> None:
    assert _status([{**_GOOD, "pathogen": "Listeria"}], "pathogen_codes") == "warn"
    five = [{**_GOOD, "pathogen": p} for p in ("Salmonella", "STEC", "Campylobacter", "Shigella", "Vibrio")]
    assert _status(five, "every_pathogen_has_human_isolates") == "pass"
    assert _status(five[:4], "every_pathogen_has_human_isolates") == "warn"
    assert _status([{**_GOOD, "source_type": "Food"}], "human_isolates_present") == "warn"


def test_the_percent_labelled_column_is_never_checked_as_a_percent() -> None:
    """Values above 100 are published (2026-12-02); no rule may call them out of range until CDC says what it is."""
    contract = load_registry(ROOT).get(DS).contract
    assert not [r for r in quality.rules_for(contract) if PCT in str(getattr(r, "query", "") or "")]


def test_a_year_still_running_when_fetched_is_marked_part_year(tmp_path: Path) -> None:
    reg = load_registry(ROOT)
    records = [{**r, "year": "2026"} for r in RECORDS]  # fetched 2026-11-24: 2026 isn't over
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    lake = tmp_path / "lake"
    lake.mkdir()
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/jbhn-e8xn.json", records)], [f]
    )
    eng = Engine(registry=reg, lake=lake)
    out = _json(
        tools.get_series(reg, eng, condition="Salmonella", locations=["Michigan"], source_id=DS, fmt="json")
    )
    status = dict(zip(out["columns"], out["rows"][0], strict=True))["period_status"]
    assert "the year had not ended when this figure was fetched" in status, status
