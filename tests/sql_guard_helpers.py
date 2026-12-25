"""Shared synthetic SumRules fixtures for sql_guard aggregate and non-additive tests."""

from __future__ import annotations

from health_data_registry.sql_guard import SumRules

NNDSS_LIKE_RULE = SumRules(
    total_rows="location2 IS NOT NULL",
    areas=frozenset({"states", "location2"}),
    measures=frozenset({"m1"}),
    per_week=frozenset({"m1"}),
    within="week",
)
NNDSS_LIKE_TABLES: dict[str, frozenset[str]] = {"n": frozenset({"states", "location2", "week", "m1"})}
