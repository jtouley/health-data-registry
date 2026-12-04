"""query_sql row counts, declared additive counts and suppressed-count lower bounds (sql_guard).

The guard is still one read-only SELECT with allowlisted functions; these tests pin what it now lets through and
what it still refuses, on the real NCHS declarations and on synthetic rows run in an in-memory DuckDB.
"""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry.query import additive_across, non_additive_columns, sum_rules
from health_data_registry.registry import Registry, SemanticModel, load_registry
from health_data_registry.sql_guard import GuardedQuery, SqlRefused, SumRules, guard_sql

NCHS = "nchs_resp_deaths_pct"
PIN = "pathogen = 'COVID-19' AND demographic_type = 'Age Group' AND demographic_values = '65+ years'"


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry()


def _guard(reg: Registry, sql: str) -> GuardedQuery:
    return guard_sql(
        sql,
        allowed_tables={ds.id: ds.contract.column_names for ds in reg},
        non_additive={ds.id: non_additive_columns(ds) for ds in reg},
        additive={ds.id: additive_across(ds) for ds in reg},
        sum_rules={ds.id: sum_rules(ds) for ds in reg},
        ordered=True,
    )


def _refused(reg: Registry, sql: str) -> str:
    with pytest.raises(SqlRefused) as e:
        _guard(reg, sql)
    return e.value.code


def _run(q: GuardedQuery) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run guarded SQL on four synthetic weeks of NCHS-shaped rows: 10, suppressed, 0 and 25 deaths."""
    con = duckdb.connect()
    con.execute(
        f"CREATE TABLE {NCHS} AS SELECT * FROM (VALUES "
        "('COVID-19', 'Age Group', '65+ years', DATE '2024-01-06', 2024, 10, 1000, 1.0, NULL),"
        "('COVID-19', 'Age Group', '65+ years', DATE '2024-01-13', 2024, NULL, 900, NULL, 'suppressed'),"
        "('COVID-19', 'Age Group', '65+ years', DATE '2024-01-20', 2024, 0, 950, 0.0, NULL),"
        "('COVID-19', 'Age Group', '65+ years', DATE '2024-01-27', 2024, 25, 980, 2.6, NULL),"
        "('RSV', 'Age Group', '65+ years', DATE '2024-01-06', 2024, NULL, 1000, NULL, 'suppressed')"
        ") AS t(pathogen, demographic_type, demographic_values, weekending_date, year, deaths, total_deaths, "
        "percent_deaths, suppressed)"
    )
    cur = con.execute(q.sql)
    return [d[0] for d in cur.description], cur.fetchall()


# --------------------------------------------------------------------------- row counts


@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT suppressed, COUNT(*) FROM {NCHS} GROUP BY suppressed",
        f"SELECT pathogen, COUNT(DISTINCT weekending_date) AS weeks FROM {NCHS} GROUP BY pathogen",
        f"SELECT pathogen, COUNT(deaths) reported FROM {NCHS} GROUP BY pathogen",
        # A sum that only tests its columns counts rows, so overlapping groups don't matter to it.
        f"SELECT demographic_values, SUM(CASE WHEN deaths IS NULL THEN 1 ELSE 0 END) AS n FROM {NCHS} GROUP BY 1",
        f"SELECT pathogen, SUM(CASE WHEN suppressed IS NOT NULL THEN 1 ELSE 0 END) n FROM {NCHS} GROUP BY pathogen",
    ],
)
def test_row_counts_by_flag_group_or_place_are_allowed(reg: Registry, sql: str) -> None:
    q = _guard(reg, sql)
    assert "ERROR(" not in q.sql and not q.notes


def test_a_row_count_runs_and_counts_rows(reg: Registry) -> None:
    q = _guard(reg, f"SELECT pathogen, SUM(CASE WHEN deaths IS NULL THEN 1 ELSE 0 END) suppressed_weeks, "
                    f"COUNT(*) weeks FROM {NCHS} GROUP BY pathogen")  # fmt: skip
    cols, rows = _run(q)
    assert cols[:3] == ["pathogen", "suppressed_weeks", "weeks"]
    assert sorted(r[:3] for r in rows) == [("COVID-19", 1, 4), ("RSV", 1, 1)]


@pytest.mark.parametrize("alias", ["weeks", "year", "days", "month"])
def test_an_alias_without_as_that_is_a_date_word_is_read_as_an_alias(reg: Registry, alias: str) -> None:
    q = _guard(reg, f"SELECT pathogen, COUNT(*) {alias} FROM {NCHS} GROUP BY pathogen")
    assert f"COUNT(*) AS {alias}" in q.sql
    assert _run(q)[0] == ["pathogen", alias]


def test_as_is_never_added_inside_an_interval_or_a_function(reg: Registry) -> None:
    q = _guard(
        reg, f"SELECT COUNT(*) year FROM {NCHS} WHERE weekending_date > DATE '2024-02-01' - INTERVAL 2 weeks"
    )
    assert "INTERVAL '2' WEEKS" in q.sql and "COUNT(*) AS year" in q.sql
    q = _guard(reg, f"SELECT EXTRACT(year FROM weekending_date) AS y, COUNT(*) FROM {NCHS} GROUP BY 1")
    assert "AS y" in q.sql
    # A word that is not a date part, and a query that is wrong for other reasons, are not rewritten.
    assert _refused(reg, f"SELECT COUNT(*) group FROM {NCHS}") == "parse_error"


# --------------------------------------------------------------------------- counts that add up


def test_weekly_deaths_add_up_across_weeks_with_cause_and_group_pinned(reg: Registry) -> None:
    q = _guard(reg, f"SELECT SUM(total_deaths) AS all_deaths FROM {NCHS} WHERE {PIN} AND year = 2024")
    assert q.sql.count("ERROR('hdr-empty-value-in-sum')") == 1  # an empty all-cause count still stops the sum
    assert _run(q)[1] == [(3830,)]


def test_a_sum_of_suppressed_deaths_is_a_lower_bound_with_the_rows_left_out_beside_it(reg: Registry) -> None:
    q = _guard(reg, f"SELECT year, SUM(deaths) d FROM {NCHS} WHERE {PIN} GROUP BY year")
    assert "COUNT(*) FILTER(WHERE deaths IS NULL) AS deaths_suppressed_rows" in q.sql
    assert len(q.notes) == 1 and "lower bound" in q.notes[0] and "from 1 to 9" in q.notes[0]
    cols, rows = _run(q)
    assert cols == ["year", "d", "deaths_suppressed_rows"]
    assert rows == [
        (2024, 35, 1)
    ]  # 10 + 0 + 25, and one suppressed week (1 to 9 more deaths), never read as 0
    # The sum's own FILTER applies to its count too.
    q = _guard(reg, f"SELECT SUM(deaths) FILTER (WHERE weekending_date < DATE '2024-01-20') AS early FROM {NCHS} "
                    f"WHERE {PIN}")  # fmt: skip
    assert _run(q)[1] == [(10, 1)]


def test_a_suppressed_count_still_stops_any_other_kind_of_sum(reg: Registry) -> None:
    # A window sum, or a sum inside an expression of more than the column, keeps the plain rule: it stops.
    for sql in (
        f"SELECT SUM(deaths) OVER (ORDER BY weekending_date) FROM {NCHS} WHERE {PIN}",
        f"SELECT weekending_date, SUM(deaths + 0) FROM {NCHS} WHERE {PIN} GROUP BY weekending_date",
    ):
        q = _guard(reg, sql)
        assert "ERROR('hdr-empty-value-in-sum')" in q.sql and "suppressed_rows" not in q.sql
    # Dropping the suppressed rows first would hide them: refused, as for every count.
    assert (
        _refused(reg, f"SELECT SUM(deaths) FROM {NCHS} WHERE {PIN} AND deaths IS NOT NULL") == "empty_in_sum"
    )


@pytest.mark.parametrize(
    "sql",
    [
        # A percent never adds across weeks, and a sum of ratios is not a sum of counts.
        f"SELECT SUM(percent_deaths) FROM {NCHS} WHERE {PIN}",
        f"SELECT SUM(deaths / total_deaths) FROM {NCHS} WHERE {PIN}",
        # Groups and causes overlap: still never added across.
        f"SELECT SUM(deaths) FROM {NCHS} WHERE pathogen = 'COVID-19' AND demographic_type = 'Age Group'",
        f"SELECT SUM(deaths) FROM {NCHS} WHERE demographic_type = 'Age Group' AND demographic_values = '65+ years'",
        f"SELECT SUM(CASE WHEN pathogen = 'RSV' THEN deaths ELSE 0 END) FROM {NCHS} "
        "WHERE demographic_type = 'Age Group' AND demographic_values = '65+ years'",
    ],
)
def test_estimates_and_sums_across_groups_are_still_refused(reg: Registry, sql: str) -> None:
    assert _refused(reg, sql) == "non_additive"


def test_without_the_declaration_weeks_are_held_as_before() -> None:
    tables = {"t": frozenset({"week", "n"})}
    with pytest.raises(SqlRefused):
        guard_sql("SELECT SUM(n) FROM t", allowed_tables=tables, non_additive={"t": frozenset({"week"})})
    ok = guard_sql("SELECT SUM(n) FROM t", allowed_tables=tables, non_additive={"t": frozenset({"week"})},
                   additive={"t": {"week": frozenset({"n"})}}, sum_rules={"t": SumRules()})  # fmt: skip
    assert "SUM(n)" in ok.sql


# --------------------------------------------------------------------------- the declarations


BASE = {
    "dataset": "toy",
    "version": "0.1.0",
    "dimensions": [
        {
            "name": "week",
            "column": "week",
            "type": "time",
            "non_additive": True,
            "non_additive_reason": "why",
        },
    ],
    "measures": [
        {"name": "deaths", "column": "deaths", "kind": "count"},
        {"name": "pct", "column": "pct", "kind": "percent"},
    ],
    "metrics": [
        {
            "name": "m",
            "measure": "deaths",
            "aggregation": "none",
            "exclude_total_rows": False,
            "description": "d",
        }
    ],
    "series": [],
}


def _model(dim: dict[str, Any] | None = None, measure: dict[str, Any] | None = None) -> SemanticModel:
    doc: dict[str, Any] = {**BASE, "dimensions": [{**BASE["dimensions"][0], **(dim or {})}]}
    if measure:
        doc["measures"] = [{**BASE["measures"][0], **measure}, BASE["measures"][1]]
    return SemanticModel.model_validate(doc)


def test_only_counts_may_be_declared_additive_or_suppressed() -> None:
    assert _model({"additive_measures": ["deaths"]}).dimensions[0].additive_measures == ["deaths"]
    with pytest.raises(ValueError, match="not a count measure"):
        _model({"additive_measures": ["pct"]})
    with pytest.raises(ValueError, match="only goes with non_additive: true"):
        _model({"additive_measures": ["deaths"], "non_additive": False, "non_additive_reason": None})
    assert _model(measure={"suppressed_range": [1, 9]}).measures[0].suppressed_range == (1, 9)
    for bad in ([0, 9], [9, 1]):
        with pytest.raises(ValueError, match="suppressed_range"):
            _model(measure={"suppressed_range": bad})
    with pytest.raises(ValueError, match="suppressed_range"):
        _model(measure={"suppressed_range": [1, 9], "kind": "rate"})


def test_nchs_declares_weekly_deaths_additive_and_suppressed_from_1_to_9(reg: Registry) -> None:
    ds = reg.get(NCHS)
    assert additive_across(ds) == {"weekending_date": frozenset({"deaths", "total_deaths"})}
    assert sum_rules(ds).lower_bound == {"deaths": (1, 9)}
    assert ds.semantic.version == "0.2.0"
