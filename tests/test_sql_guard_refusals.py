# SPDX-License-Identifier: Apache-2.0
"""Every way the guard declines a query is its own SqlRefused, never another library's exception escaping it."""

from __future__ import annotations

import pytest

from health_data_registry import sql_guard
from health_data_registry.sql_guard import SqlRefused, guard_sql

TABLES: dict[str, frozenset[str]] = {
    "deaths": frozenset({"state", "year", "cause", "deaths"}),
    "pop": frozenset({"state", "year", "population"}),
}


def refused(sql: str) -> SqlRefused:
    with pytest.raises(SqlRefused) as caught:
        guard_sql(sql, allowed_tables=TABLES, max_rows=10)
    assert caught.value.code and caught.value.message
    return caught.value


@pytest.mark.parametrize("sql", ["SELECT 1 AS \udcff", "SELECT state FROM deaths WHERE cause = '\ud800'"])
def test_text_that_is_not_utf8_is_refused_as_not_text(sql: str) -> None:
    """Issue #56: a lone surrogate (a JSON-RPC client's "\\udcff" escape) reached duckdb's binding as a TypeError."""
    e = refused(sql)
    assert e.code == "parse_error" and e.message == sql_guard.NOT_TEXT


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT d.state FROM deaths d JOIN deaths d ON true",
        "SELECT d.state FROM deaths AS d, pop AS d",
        "SELECT x.state FROM deaths x JOIN (SELECT state FROM pop) x ON true",
    ],
)
def test_two_tables_sharing_a_name_are_refused_with_the_fix(sql: str) -> None:
    """Issue #57: sqlglot's lazy scope raised OptimizeError ("Alias already used") outside the guard's try."""
    e = refused(sql)
    assert e.code == "forbidden_construct" and e.message == sql_guard.SHARED_NAME
    assert "FROM deaths AS a JOIN deaths AS b" in e.message


def test_the_same_table_twice_under_two_names_still_runs() -> None:
    q = guard_sql("SELECT a.state FROM deaths a JOIN deaths b ON a.state = b.state", allowed_tables=TABLES)
    assert q.tables == {"deaths"}


def test_a_failure_while_writing_the_sql_is_refused_as_not_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #72: sqlglot's DuckDB writer parses its own templates for some functions (initcap() with no value
    failed there with a ParseError); any failure while writing the SQL that runs is the guard's refusal."""
    from sqlglot import exp
    from sqlglot.errors import ParseError

    def broken(self: exp.Expr, *_a: object, **_k: object) -> str:
        raise ParseError("Required keyword: 'expression' missing")

    monkeypatch.setattr(exp.Select, "sql", broken)
    e = refused("SELECT state FROM deaths")
    assert e.code == "parse_error" and e.message == sql_guard.NOT_SQL


def test_initcap_with_no_value_is_refused() -> None:
    assert refused("SELECT initcap() FROM deaths").code in ("parse_error", "forbidden_function")
