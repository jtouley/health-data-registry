"""The data checks this repo declares on two Detroit dashboards, over made-up rows: each fires, and stays quiet."""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry.quality import run_rules
from health_data_registry.registry import load_registry


def outcome(source: str, rule: str, columns: str, rows: list[tuple[Any, ...]]) -> str:
    """The one rule's status over these rows, as the load runs it."""
    rules = [r for r in load_registry().get(source).contract.quality if r.id == rule]
    con = duckdb.connect(":memory:")
    con.execute(f"CREATE TABLE {source} ({columns})")
    con.executemany(f"INSERT INTO {source} VALUES ({', '.join('?' * len(rows[0]))})", rows)
    (got,) = run_rules(con, source, rules).results
    return str(got["status"])


@pytest.mark.parametrize(
    ("toddler_bar", "teen_bar", "status"),
    [(70.0, 85.0, "pass"), (40.0, 85.0, "warn"), (70.0, 50.0, "warn")],
)
def test_a_bar_under_every_yearly_figure_is_said(toddler_bar: float, teen_bar: float, status: str) -> None:
    rows = [
        ("MMR by Year", "MMR (1 dose)", 71.0),
        ("MMR by Year", "MMR (1 dose)", 69.0),
        ("MMR by Year", "MMR (2 doses)", 80.0),
        ("MMR by Age", "19-35 months", toddler_bar),
        ("MMR by Age", "13-17 years", teen_bar),
        ("MMR by Age", "another group", 1.0),  # compared with nothing
    ]
    columns = "worksheet VARCHAR, group_label VARCHAR, coverage DOUBLE"
    source, rule = "detroit_dhd_measles_vaccination", "age_bar_within_yearly_figures"
    assert outcome(source, rule, columns, rows) == status


@pytest.mark.parametrize(("second", "status"), [(0.75, "pass"), (0.5, "warn")])
def test_shares_of_an_illness_that_do_not_add_up_are_said(second: float, status: str) -> None:
    group = ("Diagnoses by Age", "RSV")
    visits = [(*group, "Emergency department visits", "2025-2026", share) for share in (0.25, second)]
    # Another visit type and season, each adding up on its own, never counts toward the first group.
    admitted = [(*group, "Hospitalizations", "2024-2025", share) for share in (0.25, 0.75)]
    columns = "worksheet VARCHAR, diagnosis VARCHAR, visit_type VARCHAR, season VARCHAR, share DOUBLE"
    source, rule = "detroit_dhd_resp_ed_demographics", "shares_add_to_one"
    assert outcome(source, rule, columns, visits + admitted) == status
