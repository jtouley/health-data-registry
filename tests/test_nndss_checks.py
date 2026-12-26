"""The NNDSS weekly contract's checks: each is quiet on a small table that adds up and fires on one broken cell."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import quality as q
from health_data_registry.registry import Dataset, load_registry

ROOT = Path(__file__).resolve().parents[1]
CASES = "Legionellosis"
# (reporting area, heading column, m1, m3) in CDC's printed order: headings, then the areas under them.
AREAS = [
    ("US RESIDENTS", "location2", 3, 30),
    ("NEW ENGLAND", "location2", 3, 30),
    ("CONNECTICUT", "location1", 1, 10),
    ("MAINE", "location1", 2, 20),
    ("US TERRITORIES", "location2", 4, 40),
    ("GUAM", "location1", 4, 40),
    ("NON-US RESIDENTS", "location2", 5, 50),
    ("TOTAL", "location2", 12, 120),
]
PARTS = [("Q fever, Total", 3), ("Q fever, Acute", 2), ("Q fever, Chronic", 1)]
AURIS = ["Candida auris, clinical", "Candida auris, screening"]


@pytest.fixture(scope="module")
def weekly() -> Dataset:
    return load_registry(ROOT).get("cdc_nndss_weekly")


@pytest.fixture
def added_up(weekly: Dataset) -> Iterator[duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    cols = ", ".join(f'"{c.name}" {c.physical_type}' for c in weekly.contract.columns)
    con.execute(f"CREATE TABLE t ({cols})")
    for year, week in ((2024, 1), (2024, 2)):
        for i, (area, head, m1, m3) in enumerate(AREAS):
            _add(con, area, year, week, CASES, m1, m3, **{head: area, "sort_order": f"{year}{week:02}{i:05}"})
        for j, (label, n) in enumerate(PARTS):
            _add(con, "MAINE", year, week, label, n, n, sort_order=f"{year}{week:02}{900 + j:05}")
        for j, label in enumerate(AURIS):
            _add(con, "MAINE", year, week, label, 1, 1, sort_order=f"{year}{week:02}{950 + j:05}")
    # Q fever and C. auris rows carry no TOTAL row, so no sum of areas is judged for them.
    yield con
    con.close()


def _add(
    con: duckdb.DuckDBPyConnection, area: str, year: int, week: int, label: str, m1: int, m3: int, **kw: Any
) -> None:
    row = {"states": area, "year": year, "week": week, "label": label, "m1": m1, "m3": m3, **kw}
    names = ", ".join(f'"{n}"' for n in row)
    con.execute(f"INSERT INTO t ({names}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))


def _rule(weekly: Dataset, rule_id: str) -> q.Rule:
    return next(r for r in weekly.contract.quality if r.id == rule_id)


def _value(weekly: Dataset, con: duckdb.DuckDBPyConnection, rule_id: str) -> float:
    return q.measure(con, "t", _rule(weekly, rule_id))[0]


AT = f"week = 2 AND label = '{CASES}' AND states = "


@pytest.mark.parametrize(
    ("rule_id", "breaks", "measured"),
    [
        ("m1_total_equals_its_areas", f"UPDATE t SET m1 = 15 WHERE {AT} 'TOTAL'", 3),
        ("m3_total_equals_its_areas", f"UPDATE t SET m3 = 119 WHERE {AT} 'TOTAL'", 1),
        ("m1_heading_equals_its_areas", f"UPDATE t SET m1 = 9 WHERE {AT} 'MAINE'", 1),
        ("m1_heading_equals_its_areas", f"UPDATE t SET m1 = NULL WHERE {AT} 'GUAM'", 1),
        (
            "m1_total_label_equals_its_parts",
            "UPDATE t SET m1 = 9 WHERE week = 2 AND label = 'Q fever, Total'",
            1,
        ),
        ("one_row_per_area_year_week_and_condition", f"INSERT INTO t SELECT * FROM t WHERE {AT} 'MAINE'", 1),
        ("sort_order_eleven_digits", f"UPDATE t SET sort_order = '' WHERE {AT} 'MAINE'", 1),
        ("sort_order_eleven_digits", f"UPDATE t SET sort_order = NULL WHERE {AT} 'MAINE'", 1),
        ("sort_order_eleven_digits", f"UPDATE t SET sort_order = '202402003' WHERE {AT} 'MAINE'", 1),
        ("sort_order_eleven_digits", f"UPDATE t SET sort_order = '20240200003.1' WHERE {AT} 'MAINE'", 1),
        (
            "cauris_labels_present",
            "UPDATE t SET label = 'C. auris' WHERE week = 2 AND label LIKE '%screening'",
            1,
        ),
    ],
)
def test_one_broken_cell_fires_its_rule(
    weekly: Dataset, added_up: duckdb.DuckDBPyConnection, rule_id: str, breaks: str, measured: int
) -> None:
    rule = _rule(weekly, rule_id)
    assert _value(weekly, added_up, rule_id) == rule.bound
    added_up.execute(breaks)
    assert _value(weekly, added_up, rule_id) == measured


def test_a_gap_is_not_reported_as_a_number_of_rows(
    weekly: Dataset, added_up: duckdb.DuckDBPyConnection
) -> None:
    added_up.execute(f"UPDATE t SET m1 = 15 WHERE {AT} 'TOTAL'")
    assert q.measure(added_up, "t", _rule(weekly, "m1_total_equals_its_areas")) == (3.0, None)


def test_a_flagged_area_is_never_read_as_zero(weekly: Dataset, added_up: duckdb.DuckDBPyConnection) -> None:
    # A heading with no number above an area with none passes; the same heading printed as 0 does not.
    added_up.execute(f"UPDATE t SET m1 = NULL WHERE {AT} 'GUAM'")
    added_up.execute(f"UPDATE t SET m1 = NULL WHERE {AT} 'US TERRITORIES'")
    assert _value(weekly, added_up, "m1_heading_equals_its_areas") == 0
    added_up.execute(f"UPDATE t SET m1 = 0 WHERE {AT} 'US TERRITORIES'")
    assert _value(weekly, added_up, "m1_heading_equals_its_areas") == 1


def test_two_decimal_row_positions_are_read(weekly: Dataset, added_up: duckdb.DuckDBPyConnection) -> None:
    added_up.execute("UPDATE t SET sort_order = sort_order || '.01' WHERE week = 2")
    assert _value(weekly, added_up, "sort_order_eleven_digits") == 0


def test_the_heading_rule_leaves_out_exactly_the_weeks_printed_out_of_order(weekly: Dataset) -> None:
    under = next(c.printed_under for c in weekly.contract.columns if c.printed_under)
    assert under.out_of_order == ((("year", 2023), ("week", 12)),)
    assert "NOT (year = 2023 AND week = 12)" in str(_rule(weekly, "m1_heading_equals_its_areas").query)


def test_the_us_resident_metrics_read_the_nation_label_the_contract_declares(weekly: Dataset) -> None:
    con = duckdb.connect()
    con.execute("CREATE TABLE t (states VARCHAR)")
    con.execute(
        "INSERT INTO t VALUES ('US RESIDENTS'), ('U.S. Residents'), ('NON-US RESIDENTS'), ('TOTAL'), ('MAINE')"
    )
    for name in (
        "us_resident_year_to_date_cases",
        "us_resident_annual_cases",
        "us_resident_weekly_cases",
    ):
        (predicate,) = weekly.semantic.metric(name).filters
        kept = con.execute(f"SELECT states FROM t WHERE {predicate}").fetchall()
        assert kept == [("US RESIDENTS",), ("U.S. Residents",)]
