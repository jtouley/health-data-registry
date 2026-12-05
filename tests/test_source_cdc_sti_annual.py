"""cdc_sti_annual (STI Surveillance, 2024 provisional data files, www.cdc.gov) through the real catalog.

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
DS = "cdc_sti_annual"
URL = "https://www.cdc.gov/sti-statistics/media/files/2025/09/STI-Surveillance-Report-2024-Provisional_data-files.zip"


def _row(sti: str, year: str, cases: str) -> dict[str, str]:
    return {"STI": sti, "Year": year, "Cases": cases, "STI (number format)": "General",
            "Year (number format)": "General", "Cases (number format)": "General", "document_url": URL,
            "document_sha256": "0" * 64, "document_retrieved_at": "2026-12-05T00:00:00+00:00"}  # fmt: skip


RECORDS = [
    _row("Chlamydia", "2023", "1000"),
    _row("Chlamydia", "2024*", "900"),
    _row("Gonorrhea", "2023", "400"),
    _row("Total syphilis", "2023", "200"),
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


def test_each_infection_is_its_own_national_series() -> None:
    reg = load_registry(ROOT)
    for label in ("Chlamydia", "Gonorrhea", "Total syphilis"):
        found = tools.series_for(reg, label, None, DS)
        assert len(found) == 1 and found[0][1].filters == {"sti": label}, label


def test_the_count_is_read_as_published_with_the_year_as_written(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="Chlamydia", source_id=DS, fmt="json"))
    assert {(str(r["year"]), r["value"]) for r in rows} == {("2023", 1000), ("2024*", 900)}


def test_a_state_question_is_told_the_table_is_national() -> None:
    rows = tools.suggest_datasets(load_registry(ROOT), "chlamydia cases in Michigan", fmt="json")
    assert isinstance(rows, dict)
    mine = [dict(zip(rows["columns"], r, strict=True)) for r in rows["rows"] if r[0] == DS]
    assert mine and mine[0]["can_answer"] == "no", mine


_COLS = {"sti": "VARCHAR", "year": "VARCHAR", "cases": "BIGINT", "document_url": "VARCHAR"}
_GOOD = {"sti": "Chlamydia", "year": "2024*", "cases": 900, "document_url": URL}


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in _COLS)})", [r[c] for c in _COLS])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_a_load_from_another_editions_file_fails() -> None:
    """The mart reads '2024*' with this edition's footnote, so another file never loads under this contract."""
    rule = "read_from_the_2024_provisional_data_files"
    assert _status([_GOOD], rule) == "pass"
    later = "https://www.cdc.gov/sti-statistics/media/files/2026/09/STI-Surveillance-Report-2025-Provisional_data-files.zip"
    assert _status([{**_GOOD, "document_url": later}], rule) == "fail"


def test_a_repeated_infection_and_year_fails() -> None:
    assert _status([_GOOD], "one_row_per_sti_and_year") == "pass"
    assert _status([_GOOD, _GOOD], "one_row_per_sti_and_year") == "fail"
