"""cdc_hiv_surveillance_report (NHSS data release, Table 16, www.cdc.gov) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's.
"""

from __future__ import annotations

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
DS = "cdc_hiv_surveillance_report"
URL = "https://www.cdc.gov/hiv-data/media/files/2026/04/hiv_surveillance_data_release_tables_2024.xlsx"
D, P = "Diagnosis, 2024a", "Prevalence of diagnosed HIV, year-end 2024"
GROUPS = ("Persons aged ≥ 13 years", "Children (< 13 years)", "Total")
KEYS = [f"{g} | {a} | {k}" for g in (D, P) for a in GROUPS for k in ("No.", "Rateb")]


def _row(area: str, row: int, vals: list[str | None]) -> dict[str, Any]:
    return {"Area of residence": area, **dict(zip(KEYS, vals, strict=True)), "sheet_row": str(row),
            "diagnosis_year": "2024", "prevalence_year_end": "2024", "document_url": URL,
            "document_sha256": "0" * 64, "document_retrieved_at": "2026-12-05T00:00:00+00:00"}  # fmt: skip


RECORDS = [
    _row("Michigan", 27, ["700", "8.1", "1", "0.1", "701", "7", "17000", "200", "10", "0.6", "17010", "170"]),
    _row("Ohio", 40, ["900", "9", "0", "0", "900", "7.6", "24000", "240", "5", "0.3", "24005", "203"]),
    _row(
        "Subtotal",
        56,
        ["1600", "8.5", "1", "0.1", "1601", "7.3", "41000", "220", "15", "0.4", "41015", "187"],
    ),
    _row("U.S. territories and freely associated states", 57, [None] + [" "] * 11),
    _row(
        "Total", 66, ["1600", "8.5", "1", "0.1", "1601", "7.3", "41000", "220", "15", "0.4", "41015", "187"]
    ),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(URL, RECORDS)], [f])
    return reg, Engine(registry=reg, lake=lake)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_an_hiv_question_reads_diagnoses_by_state(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(
        tools.get_series(reg, eng, condition="HIV", locations=["Michigan"], source_id=DS, fmt="json")
    )
    assert [(r["location"], r["value"]) for r in rows] == [("Michigan", 701)]


def test_a_plain_hiv_question_never_reads_prevalence_as_diagnoses() -> None:
    found = tools.series_for(load_registry(ROOT), "HIV", None, DS)
    assert [s.metric for _, s in found] == ["hiv_diagnoses"]
    asked = tools.series_for(load_registry(ROOT), "HIV prevalence", None, DS)
    assert [s.metric for _, s in asked] == ["hiv_prevalence"]


def test_every_printed_row_is_kept_and_the_heading_row_has_no_figures(real: tuple[Registry, Engine]) -> None:
    _reg, eng = real
    sql = "SELECT area, sheet_row, diagnoses_total FROM cdc_hiv_surveillance_report ORDER BY sheet_row"
    rows = _table(tools.query_sql(eng, sql, fmt="json"))
    assert [r["area"] for r in rows] == [r["Area of residence"] for r in RECORDS]  # none dropped, none added
    heading = [r for r in rows if r["area"].startswith("U.S. territories")]
    assert heading == [
        {"area": "U.S. territories and freely associated states", "sheet_row": 57, "diagnoses_total": None}
    ]


_COLS = {
    "area": "VARCHAR", "diagnoses_13_plus": "BIGINT", "diagnoses_children": "BIGINT", "diagnoses_total": "BIGINT",
    "prevalence_13_plus": "BIGINT", "prevalence_children": "BIGINT", "prevalence_total": "BIGINT",
    "sheet_row": "BIGINT",
}  # fmt: skip
_GOOD = {"area": "Michigan", "diagnoses_13_plus": 700, "diagnoses_children": 1, "diagnoses_total": 701,
         "prevalence_13_plus": 17000, "prevalence_children": 10, "prevalence_total": 17010, "sheet_row": 27}  # fmt: skip


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in _COLS)})", [r[c] for c in _COLS])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_a_total_that_is_not_its_age_groups_warns() -> None:
    assert _status([_GOOD], "totals_are_age_groups_together") == "pass"
    assert _status([{**_GOOD, "diagnoses_total": 702}], "totals_are_age_groups_together") == "warn"


def test_two_records_from_one_sheet_row_fail() -> None:
    assert _status([_GOOD, {**_GOOD, "area": "Subtotal", "sheet_row": 56}], "one_row_per_sheet_row") == "pass"
    assert _status([_GOOD, _GOOD], "one_row_per_sheet_row") == "fail"
