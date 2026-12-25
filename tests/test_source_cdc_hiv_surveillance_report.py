"""cdc_hiv_surveillance_report (NHSS data release, Table 16, www.cdc.gov) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import coverage, quality, registry, tools
from health_data_registry import transform_gen as tg
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, load_registry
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
    out = tools.get_series(reg, eng, condition="HIV", locations=["Michigan"], measure="cases", fmt="json")
    rows = [r for r in _table(out) if r["source_id"] == DS]
    assert [(r["location"], r["value"]) for r in rows] == [("Michigan", 701)]


def _metrics(condition: str, measure: str | None = None) -> list[str]:
    """The series a question reads from this source when it names no source (a question pinned to one source with
    source_id reads that source's gated series too, by design)."""
    return [s.metric for ds, s in tools.series_for(load_registry(ROOT), condition, measure) if ds.id == DS]


def test_a_plain_hiv_question_never_reads_prevalence_as_diagnoses() -> None:
    assert _metrics("HIV") == ["hiv_diagnoses", "hiv_diagnosis_rate"]
    assert _metrics("HIV prevalence") == ["hiv_prevalence", "hiv_prevalence_rate"]
    assert _metrics("people living with HIV", "cases") == ["hiv_prevalence"]


def test_cdcs_own_rates_are_series_and_prevalence_is_dated_by_its_year_end() -> None:
    assert _metrics("HIV", "rate") == ["hiv_diagnosis_rate"]
    assert _metrics("HIV prevalence", "rate") == ["hiv_prevalence_rate"]
    sem = load_registry(ROOT).get(DS).semantic
    columns = {d.name: d.column for d in sem.dimensions}
    by_metric = {s.metric: s for s in sem.series}
    assert columns[by_metric["hiv_diagnoses"].time_dimension] == "diagnosis_year"
    assert columns[by_metric["hiv_prevalence"].time_dimension] == "prevalence_year_end"
    assert columns[by_metric["hiv_prevalence_rate"].time_dimension] == "prevalence_year_end"


def test_an_hiv_rate_question_reads_cdcs_published_rate(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(reg, eng, condition="HIV", locations=["Michigan"], measure="rate", fmt="json")
    rows = [r for r in _table(out) if r["source_id"] == DS]
    assert [(r["location"], r["value"]) for r in rows] == [("Michigan", 7.0)]  # CDC's own, as published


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


def _layout(*areas: str) -> list[dict[str, Any]]:
    return [{**_GOOD, "area": a, "sheet_row": i} for i, a in enumerate(areas, start=1)]


def test_a_territory_outside_its_heading_or_a_new_row_under_it_fails() -> None:
    rule = "territories_sit_under_their_heading"
    heading = "U.S. territories and freely associated states"
    good = _layout("Ohio", "Subtotal", heading, "Guam", "Puerto Rico", "Subtotal", "Total")
    assert _status(good, rule) == "pass"
    assert _status(_layout("Ohio", "Subtotal", heading, " Guam ", "Subtotal", "Total"), rule) == "pass"
    renamed = _layout("Ohio", "Subtotal", heading, "Commonwealth of the Northern Mariana Islands", "Subtotal")
    assert _status(renamed, rule) == "fail"  # never labelled a state by the mart
    assert _status(_layout("Guam", "Subtotal", heading, "Puerto Rico", "Subtotal"), rule) == "fail"
    assert _status(_layout("Ohio", "Subtotal", "Guam", "Total"), rule) == "fail"  # no heading above it


def test_the_fetch_is_https_to_the_catalogued_cdc_host() -> None:
    entry = load_registry(ROOT).get(DS).entry
    assert entry.source.host == "www.cdc.gov"
    assert entry.source.api_url.startswith("https://www.cdc.gov/")


def test_two_records_from_one_sheet_row_fail() -> None:
    assert _status([_GOOD, {**_GOOD, "area": "Subtotal", "sheet_row": 56}], "one_row_per_sheet_row") == "pass"
    assert _status([_GOOD, _GOOD], "one_row_per_sheet_row") == "fail"


def test_each_printed_field_needs_a_typed_contract_column() -> None:
    ds = load_registry(ROOT).get(DS)
    without = dataclasses.replace(
        ds.contract, columns=tuple(c for c in ds.contract.columns if c.source_field != "prevalence_year_end")
    )
    with pytest.raises(RegistryError, match="adds prevalence_year_end to every row"):
        registry._check_load_metadata(ds.entry, without)


def test_the_caveats_say_which_row_is_the_50_states_and_dc() -> None:
    reg = load_registry(ROOT)
    rows = _table(tools.list_caveats(reg, source_id=DS, fmt="json"))
    assert any(
        "gives the 50 states and DC as its first 'Subtotal' row" in str(v) for r in rows for v in r.values()
    )


def test_naming_two_countries_for_matching_claims_no_coverage() -> None:
    """(#1151) Palau and the Marshall Islands get their keys. Without matchOnly the source would seem to cover those two
    alone, and a question about Michigan would be told it isn't here."""
    ds = load_registry(ROOT).get("cdc_hiv_surveillance_report")
    (keys,) = (sql for path, sql in tg.place_key_models(ds).items() if path.suffix == ".sql")
    assert "'REPUBLIC OF PALAU', 'PLW'" in keys and "'REPUBLIC OF THE MARSHALL ISLANDS', 'MHL'" in keys
    held = coverage.declared_coverage(ds)
    assert held.place_keys is None and held.holds("US-26") is None
