"""cdc_sti_annual (STI Surveillance, 2024 provisional data files, www.cdc.gov) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are the publisher's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.smoke.fixtures import CENSUS, CENSUS_URL

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_sti_annual"
URL = "https://www.cdc.gov/sti-statistics/media/files/2025/09/STI-Surveillance-Report-2024-Provisional_data-files.zip"
PINNED = "b02c137cd63cd25a49a896a7cbf0fcf0ca614b58e4ec09b86969b3fc65f82439"  # the catalog's expected_sha256


def _row(sti: str, year: str, cases: str) -> dict[str, str]:
    return {"STI": sti, "Year": year, "Cases": cases, "STI (number format)": "General",
            "Year (number format)": "General", "Cases (number format)": "General", "document_url": URL,
            "document_sha256": PINNED, "document_retrieved_at": "2026-12-05T00:00:00+00:00"}  # fmt: skip


RECORDS = [
    _row("Chlamydia", "2023", "1000"),
    _row("Chlamydia", "2024*", "900"),
    _row("Gonorrhea", "2023", "400"),
    _row("Total syphilis", "2023", "200"),
    *(_row("Gonorrhea", y, c) for y, c in (("2021", "300"), ("2022", "350"), ("2024*", "420"))),
]
# A synthetic Census denominator: one state row a year, so the nation's population is that row.
POP = [{"SUMLEV": "040", "REGION": "1", "DIVISION": "2", "STATE": "26", "COUNTY": "000", "STNAME": "Michigan",
        "CTYNAME": "Michigan", "YEAR": str(y), "POPESTIMATE": "1000000"} for y in range(2021, 2025)]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(URL, RECORDS)], [f])
    p = tmp_path / "pop.ndjson"
    write_ndjson(p, POP)
    build_snapshot(lake, reg.get(CENSUS), [raw_fetch(CENSUS_URL, POP)], [p])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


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


def test_the_provisional_year_says_so_and_no_other_year_does(real: tuple[Registry, Engine]) -> None:
    """CDC's footnote mark '*' (the contract's periodMarks) is the status of the '2024*' row, and only of it."""
    reg, eng = real
    rows = {
        str(r["year"]): r
        for r in _table(tools.get_series(reg, eng, condition="Chlamydia", source_id=DS, fmt="json"))
    }
    assert rows["2024*"]["period_status"] == (
        "'*' = 2024 data are provisional as of August 14, 2025. (the publisher's footnote)"
    )
    assert rows["2023"]["period_status"] == "the publisher marks no provisional or final status for this row"


def test_the_national_series_is_read_for_the_united_states_with_2024_as_a_year(
    real: tuple[Registry, Engine],
) -> None:
    """The table covers the nation (no place_coverage), and '2024*' reads as 2024 with its provisional status."""
    reg, eng = real
    ds = reg.get(DS)
    s = next(x for x in ds.semantic.series if x.condition == "Chlamydia")
    got, unmatched = analysis.read_series(eng, ds, s, ["United States"], None, None)
    assert unmatched == []
    assert {(o.place, o.year, o.value) for o in got} == {
        ("United States", 2023, 1000.0),
        ("United States", 2024, 900.0),
    }
    assert [o.status for o in got if o.year == 2024] == [
        "'*' = 2024 data are provisional as of August 14, 2025. (the publisher's footnote)"
    ]
    assert [o.status for o in got if o.year == 2023] == [""]


def test_rate_trend_and_comparison_answer_for_the_united_states(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rate = _table(analysis.get_rate(reg, eng, condition="Chlamydia", year=2024, locations=["United States"],
                                    source_id=DS, fmt="json"))  # fmt: skip
    assert rate and rate[0]["cases"] == 900 and rate[0]["population"] == 1000000, rate
    assert "provisional" in str(rate[0]["period_status"]), rate
    trend = analysis.get_trend(reg, eng, condition="Gonorrhea", location="United States", fit_on="counts",
                               source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(trend, dict) and "rows" in trend and "refused" not in trend, trend
    both = analysis.compare_rates(reg, eng, condition="Chlamydia", location="United States", year=2024,
                                  other_year=2023, source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(both, dict) and "rows" in both and "refused" not in both, both


def test_the_marts_provisional_label_is_the_contracts_footnote() -> None:
    """The mart's year_status rule and the source contract's periodMarks quote the same footnote."""
    import yaml

    col = load_registry(ROOT).get(DS).contract.column("year")
    mart = yaml.safe_load((ROOT / "contracts" / "models" / "fct_cdc_sti_annual.odcs.yaml").read_text())
    prop = next(p for p in mart["schema"][0]["properties"] if p["name"] == "year_status")
    rule = next(c["value"] for c in prop["customProperties"] if c["property"] == "derivedBy")
    for case in rule["cases"]:
        mark = col.period_mark(case["when"]["equals"])
        assert mark is not None and mark[1].rstrip(".").endswith(case["then"]), (case, mark)


def test_a_state_question_is_told_the_table_is_national() -> None:
    rows = tools.suggest_datasets(load_registry(ROOT), "chlamydia cases in Michigan", fmt="json")
    assert isinstance(rows, dict)
    mine = [dict(zip(rows["columns"], r, strict=True)) for r in rows["rows"] if r[0] == DS]
    assert mine and mine[0]["can_answer"] == "no", mine


_COLS = {
    "sti": "VARCHAR",
    "year": "VARCHAR",
    "cases": "BIGINT",
    "document_url": "VARCHAR",
    "document_sha256": "VARCHAR",
}
_GOOD = {"sti": "Chlamydia", "year": "2024*", "cases": 900, "document_url": URL, "document_sha256": PINNED}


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
    # The same address with changed bytes (CDC finalising 2024 in place) fails too, and so does a near-miss address.
    assert _status([{**_GOOD, "document_sha256": "1" * 64}], rule) == "fail"
    assert _status([{**_GOOD, "document_url": URL.replace("_data-files", "Xdata-files")}], rule) == "fail"


def test_a_repeated_infection_and_year_fails() -> None:
    assert _status([_GOOD], "one_row_per_sti_and_year") == "pass"
    assert _status([_GOOD, _GOOD], "one_row_per_sti_and_year") == "fail"
