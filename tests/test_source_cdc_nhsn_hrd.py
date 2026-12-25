"""cdc_nhsn_hrd (NHSN Weekly Hospital Respiratory Data, data.cdc.gov ua7e-t2fy) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and codes are the publisher's.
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
DS = "cdc_nhsn_hrd"
WEEK = "2024-11-02T00:00:00.000"


def _row(place: str, covid: str, flu: str, rsv: str | None, **kw: str) -> dict[str, str]:
    row = {
        "weekendingdate": WEEK, "jurisdiction": place, "respseason": "2024-2025",
        "totalconfc19newadm": covid, "totalconfflunewadm": flu,
        "totalconfc19newadmper100k": "1.5", "totalconfflunewadmper100k": "3.0", "totalconfrsvnewadmper100k": "0.75",
        "totalconfc19newadmperchosprep": "95.0", "totalconfflunewadmperchosprep": "95.0",
        "totalconfrsvnewadmperchosprep": "94.0", "pctinptbedsocc": "75.0", "pcticubedsocc": "70.0",
        "pctconfc19inptbeds": "2.0", "pctconffluinptbeds": "3.0", "pctconfrsvinptbeds": "1.0",
        "totalconfc19newadmperchosprepabove80pct": "1",
    }  # fmt: skip
    if rsv is not None:  # Socrata leaves an empty cell out of the record
        row["totalconfrsvnewadm"] = rsv
    return {**row, **kw}


# The loader refuses a load in which a declared field never appears (a renamed column), and Socrata leaves an empty
# cell out of its record, so one row carries every field the contract reads.
_EVERY_FIELD = {
    c.source_field: "1.0" for c in load_registry(ROOT).get(DS).contract.columns if c.physical_type == "DOUBLE"
}

RECORDS = [
    # CDC's own national and regional rows: never the sum of the state rows beside them.
    _row("USA", "5000.0", "9000.0", "1000.0", totalconfc19newadmper100k="1.6"),
    _row("Region 5", "800.0", "1500.0", "120.0"),
    _row("MI", "150.0", "300.0", None, totalconfc19newadmper100k="1.4"),
    {**_EVERY_FIELD, **_row("OH", "160.0", "310.0", "20.0", totalconfc19newadmper100k="1.3")},
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine, Path]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/ua7e-t2fy.json", RECORDS)], [f]
    )
    return reg, Engine(registry=reg, lake=lake), lake


def _rows(out: Any) -> list[dict[str, str]]:
    text = out if isinstance(out, str) else out.render("csv")
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def test_a_question_about_hospital_admissions_can_be_answered_here() -> None:
    reg = load_registry(ROOT)
    rows = _rows(tools.suggest_datasets(reg, "influenza hospital admissions by state"))
    mine = [r for r in rows if r["source_id"] == DS]
    # It fits on condition and measure; whether it covers a place stays unknown until its places are declared
    # (#223), so it is never a "no".
    assert mine and mine[0]["can_answer"] == "unknown", mine
    assert mine[0]["why"].startswith("this source doesn't declare which places it covers yet"), mine


def test_state_and_national_rates_are_read_as_published_by_postal_code(
    real: tuple[Registry, Engine, Path],
) -> None:
    reg, eng, _ = real
    out = tools.get_series(
        reg,
        eng,
        condition="COVID-19 hospital admissions",
        locations=["Michigan", "United States"],
        source_id=DS,
        fmt="json",
    )
    assert isinstance(out, dict), out
    at = {c: i for i, c in enumerate(out["columns"])}
    got = sorted((r[at["location"]], r[at["value"]]) for r in out["rows"])
    assert got == [("Michigan", 1.4), ("United States", 1.6)]


def _metric(eng: Engine, metric: str) -> dict[str, Any]:
    out = eng.query_metric(DS, metric, group_by=["place", "week_ending"])
    return {r[0]: r[2] for r in out["rows"]}


def test_admission_counts_are_never_added_across_places(real: tuple[Registry, Engine, Path]) -> None:
    """The USA row is CDC's own 5000, not Region 5 plus the states; each place reads its own cell."""
    _, eng, _ = real
    got = _metric(eng, "covid_hospital_admissions")
    assert got == {"USA": 5000.0, "Region 5": 800.0, "MI": 150.0, "OH": 160.0}


def test_an_empty_cell_stays_empty_never_a_zero(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    got = _metric(eng, "rsv_hospital_admissions")
    assert got.get("MI") is None
    assert got["OH"] == 20.0


def test_each_virus_reads_its_own_column(real: tuple[Registry, Engine, Path]) -> None:
    _, eng, _ = real
    assert _metric(eng, "influenza_hospital_admissions")["MI"] == 300.0
    assert _metric(eng, "covid_admissions_percent_hospitals_reporting")["MI"] == 95.0
    assert _metric(eng, "rsv_admissions_percent_hospitals_reporting")["MI"] == 94.0


def test_raw_layer_keeps_the_publisher_values_as_sent(real: tuple[Registry, Engine, Path]) -> None:
    """Hard rule 15: postal codes, timestamps and numbers as text, exactly as CDC sends them."""
    _, _, lake = real
    files = list((lake / "raw_records" / DS).glob("*.ndjson"))
    assert len(files) == 1
    kept = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    for sent, row in zip(RECORDS, kept, strict=True):
        assert {k: row[k] for k in sent} == sent


# The contract's quality rules on a hand-made staged table typed as the contract declares: each rule is shown
# failing (or warning) on the case it names.
def _table(rows: list[dict[str, Any]]) -> duckdb.DuckDBPyConnection:
    cols = load_registry(ROOT).get(DS).contract.columns
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c.name} {c.physical_type}' for c in cols)})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in cols)})", [r.get(c.name) for c in cols])
    return con


_GOOD: dict[str, Any] = {
    "week_end": "2024-11-02", "jurisdiction": "MI", "respseason": "2024-2025",
    "totalconfc19newadm": 150.0, "totalconfflunewadm": 300.0, "totalconfrsvnewadm": 20.0,
    "totalconfc19newadmperchosprep": 95.0, "pctinptbedsocc": 75.0,
    "totalconfc19newadmperchosprepabove80pct": 1.0,
}  # fmt: skip
_USA = {**_GOOD, "jurisdiction": "USA"}


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    reg = load_registry(ROOT)
    rules = [r for r in quality.rules_for(reg.get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    return str(quality.run_rules(_table(rows), "t", rules).results[0]["status"])


def test_every_rule_passes_on_a_clean_table() -> None:
    reg = load_registry(ROOT)
    report = quality.run_rules(_table([_GOOD, _USA]), "t", quality.rules_for(reg.get(DS).contract))
    assert report.rule_errors == ()
    # The generated fill-rate checks warn on this two-row table's empty columns; the contract's own rules all pass.
    own = {str(q["id"]) for q in reg.get(DS).contract.raw["schema"][0]["quality"]}
    assert {
        r["test"]: r["status"] for r in report.results if r["test"] in own and r["status"] != "pass"
    } == {}


def test_a_label_that_is_not_usa_a_region_or_a_postal_code_fails() -> None:
    rule = "jurisdiction_is_usa_a_region_or_a_postal_code"
    assert _status([_GOOD, _USA, {**_GOOD, "jurisdiction": "Region 10"}], rule) == "pass"
    for label in ("Michigan", "United States", "mi", "HHS Region 5"):
        assert _status([{**_GOOD, "jurisdiction": label}], rule) == "fail", label


def test_out_of_range_occupancy_and_negative_counts_warn_and_keep_the_row() -> None:
    assert _status([{**_GOOD, "pctinptbedsocc": 210.48}], "occupancy_percents_between_0_and_100") == "warn"
    assert _status([{**_GOOD, "numconfc19newadmunk": -69.0}], "counts_not_negative") == "warn"


def test_a_hospitals_reporting_percent_outside_0_to_100_fails() -> None:
    rule = "hospitals_reporting_percents_between_0_and_100"
    assert _status([{**_GOOD, "totalconfrsvnewadmperchosprep": 100.5}], rule) == "fail"


def test_a_binary_indicator_other_than_0_or_1_fails() -> None:
    rule = "binary_indicators_are_0_or_1"
    assert _status([{**_GOOD, "totalconfrsvnewadmperchosprepabove90pct": 0.0}], rule) == "pass"
    assert _status([{**_GOOD, "totalconfrsvnewadmperchosprepabove90pct": 80.0}], rule) == "fail"


def test_no_national_row_or_no_admissions_fails() -> None:
    assert _status([_GOOD], "some_national_rows_present") == "fail"
    assert _status([{**_GOOD, "totalconfrsvnewadm": None}], "some_rsv_admissions_present") == "fail"


def test_a_week_that_does_not_end_on_saturday_fails() -> None:
    assert _status([{**_GOOD, "week_end": "2024-11-03"}], "week_end_is_a_saturday") == "fail"


def test_a_season_that_is_not_two_consecutive_years_warns() -> None:
    rule = "respseason_names_two_consecutive_years"
    assert _status([{**_GOOD, "respseason": "2024-25"}], rule) == "warn"
    assert _status([{**_GOOD, "respseason": "2024-2026"}], rule) == "warn"
