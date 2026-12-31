"""cdc_preliminary_covid_burden_estimates and cdc_preliminary_rsv_burden_estimates (data.cdc.gov ahrf-yqdt and sumd-iwm8) through the real
catalog: modelled ranges with no point estimate, read with query_sql, never offered as one figure.

Synthetic records only (hard rule 5): the values below are made up; the field names and codes are the publisher's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from tests.fixture_lake_helpers import built, registry
from tests.rule_rows_helpers import rule_statuses

RECORDS = [
    {
        "burden": "Deaths",
        "season": "2025-2026",
        "date": "2026-01-31T00:00:00.000",
        "low": "100",
        "high": "300",
    },
    {
        "burden": "Deaths",
        "season": "2025-2026",
        "date": "2026-02-07T00:00:00.000",
        "low": "120",
        "high": "340",
    },
]
SOURCES = {
    "cdc_preliminary_covid_burden_estimates": "COVID-19",
    "cdc_preliminary_rsv_burden_estimates": "RSV",
}


@pytest.mark.parametrize("source_id", sorted(SOURCES))
def test_the_two_bounds_are_served_and_no_single_figure_is(tmp_path: Path, source_id: str) -> None:
    condition = SOURCES[source_id]
    reg = registry()
    ds = reg.get(source_id)
    assert not ds.semantic.metrics and not ds.semantic.series  # no point estimate, so no figure to show alone
    engine, _manifest = built(tmp_path, source_id, RECORDS)
    out = tools.query_sql(
        engine,
        f"SELECT week_end, estimate_low_95, estimate_high_95 FROM {source_id} ORDER BY week_end",
        fmt="json",
    )
    assert isinstance(out, dict), out
    assert [(str(r[0])[:10], r[1], r[2]) for r in out["rows"]] == [
        ("2026-01-31", 100.0, 300.0),
        ("2026-02-07", 120.0, 340.0),
    ]
    asked = tools.get_series(reg, engine, condition=condition, source_id=source_id, fmt="json")
    assert isinstance(asked, dict) and asked.get("refused"), asked
    assert any(source_id in n for n in tools.table_only_sources(reg, condition))


COLUMNS = (
    "burden_category VARCHAR, season VARCHAR, week_end DATE, estimate_low_95 DOUBLE, estimate_high_95 DOUBLE"
)


def _rows(source_id: str) -> list[tuple[str, str, str, float | None, float | None]]:
    """One good made-up row for each kind of burden the source's contract lists."""
    kinds = registry().get(source_id).contract.column("burden_category").enum
    return [(kind, "2025-2026", "2026-01-31", 100.0, 300.0) for kind in kinds]


@pytest.mark.parametrize(
    ("bad", "rule"),
    [
        (("Deaths", "2025-2026", "2026-01-31", 100.0, 300.0), "one_row_per_burden_season_and_week"),
        (("Cases", "2025-2026", "2026-02-07", 1.0, 2.0), "burden_codes"),
        (("Deaths", "2025-2026", "2026-02-06", 1.0, 2.0), "week_end_is_a_saturday"),
        (("Deaths", "2025-26", "2026-02-07", 1.0, 2.0), "season_is_two_consecutive_years"),
        (("Deaths", "2025-2027", "2026-02-07", 1.0, 2.0), "season_is_two_consecutive_years"),
        (("Deaths", "2025-2026", "2025-09-27", 1.0, 2.0), "week_is_inside_its_season"),
        (("Deaths", "2025-2026", "2026-10-10", 1.0, 2.0), "week_is_inside_its_season"),
        (("Deaths", "2025-2026", "2026-02-07", 3.0, 2.0), "low_not_above_high"),
        (("Deaths", "2025-2026", "2026-02-07", -1.0, 2.0), "low_not_above_high"),
        (("Deaths", "2025-2026", "2026-02-07", None, 2.0), "every_row_has_both_bounds"),
    ],
)
@pytest.mark.parametrize("source_id", sorted(SOURCES))
def test_each_rule_fails_on_its_own_bad_row(
    source_id: str, bad: tuple[str, str, str, float | None, float | None], rule: str
) -> None:
    results = rule_statuses(source_id, COLUMNS, [*_rows(source_id), bad])
    assert results[rule] != "pass", results


@pytest.mark.parametrize("source_id", sorted(SOURCES))
def test_good_rows_pass_and_empty_bounds_fail_the_fill_rates(source_id: str) -> None:
    assert set(rule_statuses(source_id, COLUMNS, _rows(source_id)).values()) == {"pass"}
    empty = [(kind, season, week, None, None) for kind, season, week, _, _ in _rows(source_id)]
    results = rule_statuses(source_id, COLUMNS, empty)
    assert results["some_bounds_present"] == "fail"
    assert results["every_burden_has_a_range"] != "pass"
