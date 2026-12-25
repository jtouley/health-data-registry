"""Shared by tests/test_quality.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from typing import Any

from tests.conftest import CONTRACT

RULED = CONTRACT.replace(
    '          - {property: missingCodes, value: ["-", "N"]}\n',
    '          - {property: missingCodes, value: ["-", "N"]}\n'
    "        quality:\n"
    "          - {id: cases_under_5000, type: sql, query: 'SELECT COUNT(*) FROM {object} WHERE cases >= 5000',"
    " mustBe: 0, dimension: accuracy, severity: error, description: Toy bound.}\n",
)


def failed_checks(manifest: Any) -> set[str]:
    """The checks a stored copy failed: it is served all the same, and each one qualifies its answers."""
    return {str(r["test"]) for r in manifest.quality["results"] if r["status"] == "fail"}
