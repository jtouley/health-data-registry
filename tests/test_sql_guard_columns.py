# SPDX-License-Identifier: Apache-2.0
"""A column that doesn't exist, written inside an inner query (issue #1075): refused in the guard's own words,
through query_sql, whether the guard finds it or the engine does."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry

PLAIN = "There is no column named {} in the tables this query reads."
ENGINE_WORDS = ("Binder", "Referenced column", "LINE 1", "Candidate", "does not have a column", "FROM clause")


def asked(registry: Registry, lake: Path, sql: str) -> dict[str, object]:
    out = tools.query_sql(Engine(registry=registry, lake=lake), sql=sql, fmt="json")
    return out if isinstance(out, dict) else json.loads(out)


@pytest.mark.parametrize(
    ("sql", "name", "close"),
    [
        ("WITH x AS (SELECT * FROM toy_cases WHERE yeer > 2000) SELECT * FROM x", "yeer", "year"),
        ("SELECT * FROM (SELECT reporting_are FROM toy_cases) AS x", "reporting_are", "reporting_area"),
        ("SELECT year FROM toy_cases WHERE cases > (SELECT max(casez) FROM toy_cases)", "casez", "cases"),
        ("SELECT year FROM toy_cases UNION SELECT yeer FROM toy_cases", "yeer", "year"),
        # the same two inside a WITH part, where the engine is the one to find them
        (
            "WITH x AS (SELECT year FROM toy_cases WHERE cases IN (SELECT casez FROM toy_cases)) SELECT * FROM x",
            "casez",
            "cases",
        ),
        (
            "WITH x AS (SELECT year FROM toy_cases UNION SELECT yeer FROM toy_cases) SELECT * FROM x",
            "yeer",
            "year",
        ),
        ("WITH x AS (SELECT year FROM toy_cases) SELECT x.zzz FROM x", "zzz", None),
    ],
)
def test_a_missing_column_is_named_in_plain_words(
    registry: Registry, lake: Path, sql: str, name: str, close: str | None
) -> None:
    out = asked(registry, lake, sql)
    message = str(out["message"])
    assert not [words for words in ENGINE_WORDS if words in message]
    assert out["refused"] == "unknown_column"
    assert PLAIN.format(name) in message
    if close:
        assert close in message.split("Columns with a close name:")[1]
    else:
        assert "close name" not in message
    columns = out["available_columns"]["toy_cases"]  # type: ignore[index]
    assert columns.split(", ") == [c.name for c in registry.get("toy_cases").contract.columns]
    assert out["next_step"] == "Ask again with one of the columns listed below."


def test_a_column_a_with_part_left_out_is_not_called_missing(registry: Registry, lake: Path) -> None:
    """The table has it, so saying no table does would be false: the engine's binder error keeps its wording."""
    out = asked(registry, lake, "WITH x AS (SELECT year FROM toy_cases) SELECT cases FROM x")
    assert out["refused"] == "query_failed"
    assert "The column at fault: cases." in str(out["message"])
    assert "There is no column" not in str(out["message"])


@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (SELECT reporting_area AS place, year FROM toy_cases) SELECT place, year FROM x",
        "WITH x(a, b) AS (SELECT reporting_area, year FROM toy_cases) SELECT a, b FROM x",
        "SELECT a FROM (SELECT reporting_area, year FROM toy_cases) t(a)",
        "SELECT year FROM toy_cases t WHERE EXISTS (SELECT 1 FROM toy_cases u WHERE u.year = t.year)",
        "SELECT year AS yy, (SELECT max(cases) FROM toy_cases u WHERE u.year = yy) FROM toy_cases",
        "SELECT * FROM toy_cases, (SELECT toy_cases.year) t",
        "WITH x AS (SELECT * EXCLUDE (year) FROM toy_cases) SELECT cases FROM x",
        "WITH x AS (SELECT * RENAME (year AS z) FROM toy_cases) SELECT z FROM x",
        "WITH x AS (SELECT year, year FROM toy_cases) SELECT year_1 FROM x",
        'SELECT "count_star()" FROM (SELECT count(*) FROM toy_cases)',
        "SELECT year AS y, count(*) AS n FROM toy_cases GROUP BY y HAVING n > 0 ORDER BY y",
        "SELECT year FROM toy_cases UNION SELECT cases FROM toy_cases ORDER BY year",
        "WITH x AS (SELECT t FROM toy_cases t) SELECT * FROM x",
        "WITH x AS (SELECT {'f': year} AS s FROM toy_cases) SELECT s['f'] FROM x",
    ],
)
def test_a_valid_inner_query_still_runs(registry: Registry, lake: Path, sql: str) -> None:
    out = asked(registry, lake, sql)
    assert "refused" not in out, out
    assert out["rows"]
