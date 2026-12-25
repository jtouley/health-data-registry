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


# --- the SQL that runs is the SQL that was checked (issues #71, #77, #105, #171) --------------------------------


@pytest.mark.parametrize(
    "sql,words",
    [
        ("SELECT initcap(state) FROM deaths", "initcap() is not allowed"),
        ("SELECT length(state, year) FROM deaths", "takes one value"),
        ("SELECT len(state, year) FROM deaths", "takes one value"),
        ("SELECT char_length(state, year) FROM deaths", "takes one value"),
        ("SELECT current_date(state) FROM deaths", "takes no value"),
        ("SELECT today(state) FROM deaths", "takes no value"),
        ("SELECT current_timestamp(state, NULL) FROM deaths", "takes no value"),
    ],
)
def test_a_function_sqlglot_would_rewrite_off_the_allowlist_is_refused(sql: str, words: str) -> None:
    """Issue #71: sqlglot wrote these as array_to_string with a lambda, typeof and octet_length, or AT TIME ZONE."""
    e = refused(sql)
    assert e.code == "forbidden_function" and words in e.message


def test_the_plain_forms_still_run() -> None:
    q = guard_sql(
        "SELECT length(state), len(cause), current_date AS d, current_timestamp AS t, today() AS y FROM deaths",
        allowed_tables=TABLES,
    )
    assert "TYPEOF" not in q.sql and "TIME ZONE" not in q.sql


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT - ~5 AS v", -(~5)),
        ("SELECT - ~ ~5 AS v", -(~(~5))),
        ("SELECT ~ ~5 AS v", ~(~5)),
        ("SELECT ~ -5 AS v", ~(-5)),
        ("SELECT - -5 AS v", 5),
    ],
)
def test_two_signs_in_a_row_run_as_they_were_checked(sql: str, expected: int) -> None:
    """Issue #77: "- ~x" was written "-~x", which DuckDB reads as one unknown operator; brackets keep them apart."""
    import duckdb

    q = guard_sql(sql, allowed_tables=TABLES)
    assert duckdb.connect(":memory:").execute(q.sql).fetchone() == (expected,)


@pytest.mark.parametrize(
    "sql",
    [
        "WITH t AS (SELECT state, -////op FROM deaths) SELECT state FROM t",
        "WITH t AS (SELECT state, -////op) SELECT state FROM t",
    ],
)
def test_a_name_made_of_operator_signs_is_refused(sql: str) -> None:
    """Issue #171: sqlglot read "-////op" as a negated column named "//", which DuckDB then read as operator -//."""
    e = refused(sql)
    assert e.code == "parse_error" and "// is not a name" in e.message


def test_a_quoted_name_with_signs_is_an_ordinary_name() -> None:
    q = guard_sql('SELECT state AS "a//b" FROM deaths', allowed_tables=TABLES)
    assert '"a//b"' in q.sql


@pytest.mark.parametrize(
    "sql,code",
    [
        ("SELECT * FROM read_csv('x')", "table_function"),
        ("SELECT * FROM (VALUES (1)) AS t(a)", "table_function"),
        ("SELECT * FROM main.deaths", "forbidden_construct"),
        ("SELECT * FROM duckdb_settings", "forbidden_construct"),
        ("SELECT version()", "forbidden_function"),
        ("SELECT main.lower(state) FROM deaths", "forbidden_function"),
        ("SELECT list_transform([1], x -> x + 1)", "forbidden_function"),
        (
            "SELECT CASE WHEN true THEN (x -> x) END",
            "forbidden_construct",
        ),  # a lambda is no reviewed expression
        ("SELECT array_to_string([state], '') FROM deaths", "forbidden_function"),
        ("SELECT -~9", "forbidden_function"),
        ("SELECT * FROM (WITH c AS (SELECT 1 AS a) SELECT * FROM c) AS t, c", "forbidden_construct"),
        ("DELETE FROM deaths", "parse_error"),  # json_serialize_sql reads SELECTs only
        ("SELECT (", "parse_error"),
    ],
)
def test_duckdbs_own_parse_refuses_what_the_guard_never_reviewed(sql: str, code: str) -> None:
    """Issue #105: the SQL that runs is read again with DuckDB's json_serialize_sql: every table reference must be a
    catalogued table, a WITH part in scope or a subquery, and every function a reviewed one, in DuckDB's names."""
    with pytest.raises(SqlRefused) as e:
        sql_guard._check_as_duckdb_reads_it(sql, TABLES)
    assert e.value.code == code


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM deaths AS read_csv",  # DuckDB reads a catalogued table with an alias, not a call
        "WITH c AS (SELECT state FROM deaths) SELECT * FROM c JOIN pop USING (state)",
        "SELECT state FROM deaths UNION ALL SELECT state FROM pop ORDER BY ALL LIMIT 3",
        "SELECT state, (SELECT max(year) FROM pop) FROM deaths WHERE state IN (SELECT state FROM pop)",
        "SELECT count(*) FILTER (WHERE deaths > 1), rank() OVER (ORDER BY year) FROM deaths GROUP BY year",
        "SELECT DATE '2020-01-01' - INTERVAL 2 WEEKS, CAST(year AS TEXT), year BETWEEN 1 AND 2 FROM deaths",
    ],
)
def test_duckdbs_own_parse_passes_what_the_guard_allows(sql: str) -> None:
    sql_guard._check_as_duckdb_reads_it(sql, TABLES)


def test_the_guard_refuses_when_duckdb_would_read_another_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever sqlglot writes, the guard returns only SQL DuckDB reads as reviewed: a future rewrite fails closed."""
    from sqlglot import exp

    monkeypatch.setattr(exp.Select, "sql", lambda self, *_a, **_k: "SELECT version() FROM deaths")
    assert refused("SELECT state FROM deaths").message == sql_guard.NOT_AS_CHECKED


def test_every_duckdb_function_the_guard_admits_by_name_is_reviewed() -> None:
    """An untyped function the guard admits reaches DuckDB under its own name, so the re-read must know it."""
    assert sql_guard._ANONYMOUS_FUNCTIONS <= sql_guard._DUCKDB_FUNCTIONS


def test_long_operator_chain_never_raises_raw_recursion_error() -> None:
    sql = "SELECT deaths" + " + 1" * 450 + " FROM deaths"
    try:
        out = sql_guard.guard_sql(sql, allowed_tables=TABLES)
        assert out.sql
    except sql_guard.SqlRefused:
        pass


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT replace('{'x' * 4000}', 'x', '{'y' * 200}') AS s FROM deaths",
        f"WITH w AS (SELECT '{'x' * 4000}' AS v FROM deaths) SELECT replace(v, 'x', '{'y' * 200}') AS s FROM w",
        f"SELECT ({', '.join(['state'] * 300)}) AS s FROM deaths",
        f"SELECT strftime(current_date, '{'%B' * 60}') AS s FROM deaths",
    ],
)
def test_text_written_in_the_query_counts_toward_its_size(sql: str) -> None:
    assert refused(sql).code == "too_large"


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT replace(state || ', ', ',', '{'y' * 200}') AS s FROM deaths",
        f"SELECT {' || '.join(['state'] * 200)} || ' of ' || state AS s FROM deaths",
        f"SELECT '{'x' * 4000}' AS note, state FROM deaths",
        "SELECT strftime(current_date, '%A %d %B %Y') AS s FROM deaths",
    ],
)
def test_short_text_and_ordinary_formats_still_run(sql: str) -> None:
    assert guard_sql(sql, allowed_tables=TABLES).sql


_LONG, _GROWN = "x" * 4000, "y" * 200


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT replace(CAST({{'{_LONG}': state}} AS VARCHAR), 'x', '{_GROWN}') AS s FROM deaths",
        f"SELECT replace(CAST(struct_pack({_LONG} := state) AS VARCHAR), 'x', '{_GROWN}') AS s FROM deaths",
        f"SELECT replace(CAST(t AS VARCHAR), 'x', '{_GROWN}') AS s FROM (SELECT state AS {_LONG} FROM deaths) AS t",
        "WITH w AS (SELECT state AS k FROM deaths) SELECT w AS s FROM w",
        f"SELECT '{_LONG}' AS a, replace(a, 'x', '{_GROWN}') AS s FROM deaths",
        f"SELECT lpad('x', 1000, 'x') AS a, concat({', '.join(['a'] * 200)}) AS b, concat({', '.join(['b'] * 20)}) AS c "
        "FROM deaths",
    ],
)
def test_names_and_reused_aliases_count_toward_a_values_size(sql: str) -> None:
    assert refused(sql).code == "too_large"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT state AS s, s || ' ' || s AS twice FROM deaths",
        "SELECT {'state': state, 'year': year} AS k FROM deaths",
        "SELECT n FROM (SELECT count(*) AS n FROM deaths) AS n",
    ],
)
def test_ordinary_aliases_and_structs_still_run(sql: str) -> None:
    assert guard_sql(sql, allowed_tables=TABLES).sql
