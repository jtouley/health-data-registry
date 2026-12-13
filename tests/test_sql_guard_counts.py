"""query_sql row counts, declared additive counts and suppressed-count lower bounds (sql_guard).

The guard is still one read-only SELECT with allowlisted functions; these tests pin what it now lets through and
what it still refuses, on the real NCHS declarations and on synthetic rows run in an in-memory DuckDB.
"""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry import tools
from health_data_registry.query import additive_across, non_additive_columns, sum_rules
from health_data_registry.registry import (
    Measure,
    Registry,
    RegistryError,
    SemanticModel,
    Suppression,
    _check_suppressed,
    load_registry,
)
from health_data_registry.sql_guard import GuardedQuery, SqlRefused, SumRules, Suppressed, guard_sql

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
                    f"COUNT(*) AS weeks FROM {NCHS} GROUP BY pathogen")  # fmt: skip
    cols, rows = _run(q)
    assert cols[:3] == ["pathogen", "suppressed_weeks", "weeks"]
    assert sorted(r[:3] for r in rows) == [("COVID-19", 1, 4), ("RSV", 1, 1)]


@pytest.mark.parametrize("alias", ["weeks", "year", "days", "month"])
def test_an_alias_without_as_that_is_a_date_word_is_refused_with_the_fix(reg: Registry, alias: str) -> None:
    with pytest.raises(SqlRefused) as e:
        _guard(reg, f"SELECT pathogen, COUNT(*) {alias} FROM {NCHS} GROUP BY pathogen")
    assert e.value.code == "parse_error" and f"COUNT(*) AS {alias}" in str(e.value)
    q = _guard(reg, f"SELECT pathogen, COUNT(*) AS {alias} FROM {NCHS} GROUP BY pathogen")
    assert _run(q)[0] == ["pathogen", alias]


@pytest.mark.parametrize(
    "sql",
    [
        # An INTERVAL's unit is never turned into an output name (it would read as seconds): the query is refused.
        f"SELECT DATE '2024-01-27' - INTERVAL -2 weeks, COUNT(*) weeks FROM {NCHS}",
        f"SELECT DATE '2024-01-27' - INTERVAL ('2') weeks, COUNT(*) weeks FROM {NCHS}",
        f"SELECT COUNT(*) year FROM {NCHS} WHERE weekending_date > DATE '2024-02-01' - INTERVAL 2 weeks",
    ],
)
def test_a_query_is_never_rewritten_around_an_interval(reg: Registry, sql: str) -> None:
    assert _refused(reg, sql) == "parse_error"


def test_valid_intervals_and_other_words_are_unchanged(reg: Registry) -> None:
    q = _guard(
        reg,
        f"SELECT COUNT(*) AS year FROM {NCHS} WHERE weekending_date > DATE '2024-02-01' - INTERVAL 2 weeks",
    )
    assert "INTERVAL '2' WEEKS" in q.sql
    q = _guard(reg, f"SELECT EXTRACT(year FROM weekending_date) AS y, COUNT(*) FROM {NCHS} GROUP BY 1")
    assert "AS y" in q.sql
    # A word that is not a date part is refused as before.
    assert _refused(reg, f"SELECT COUNT(*) group FROM {NCHS}") == "parse_error"


# --------------------------------------------------------------------------- counts that add up


def test_weekly_deaths_add_up_across_weeks_with_cause_and_group_pinned(reg: Registry) -> None:
    q = _guard(reg, f"SELECT SUM(total_deaths) AS all_deaths FROM {NCHS} WHERE {PIN} AND year = 2024")
    assert q.sql.count("ERROR('hdr-empty-value-in-sum')") == 1  # an empty all-cause count still stops the sum
    assert _run(q)[1] == [(3830,)]


def test_a_sum_of_suppressed_deaths_is_a_lower_bound_with_the_rows_left_out_beside_it(reg: Registry) -> None:
    q = _guard(reg, f"SELECT year, SUM(deaths) d FROM {NCHS} WHERE {PIN} GROUP BY year")
    assert "deaths_suppressed_rows" in q.sql and "suppressed IS NULL" in q.sql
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


BITS = " + ".join(f"{2**k}*(((deaths // {2**k}) % 2) = 1)::INT" for k in range(6))


@pytest.mark.parametrize(
    "sql",
    [
        # A sum that passes a value through tests is not a row count: it would add deaths across causes and groups.
        f"SELECT SUM({BITS}) AS d FROM {NCHS}",
        f"SELECT pathogen, SUM(CASE WHEN deaths = 5 THEN 5 WHEN deaths = 6 THEN 6 ELSE 0 END) FROM {NCHS} "
        "GROUP BY pathogen",
        f"SELECT SUM(IF(deaths > 0, deaths, 0)) FROM {NCHS} WHERE demographic_type = 'Age Group'",
    ],
)
def test_a_sum_that_rebuilds_a_value_through_tests_is_not_a_row_count(reg: Registry, sql: str) -> None:
    assert _refused(reg, sql) == "non_additive"


def test_a_sum_that_tests_a_count_stops_on_its_empty_value(reg: Registry) -> None:
    # CASE WHEN deaths IS NULL THEN 0 would read a suppressed week as 0: the empty value stops the sum instead.
    q = _guard(reg, f"SELECT weekending_date, SUM(CASE WHEN deaths IS NULL THEN 0 ELSE deaths END) FROM {NCHS} "
                    f"WHERE {PIN} GROUP BY weekending_date")  # fmt: skip
    assert "ERROR('hdr-empty-value-in-sum')" in q.sql and "suppressed_rows" not in q.sql
    with pytest.raises(duckdb.Error, match="hdr-empty-value-in-sum"):
        _run(q)


@pytest.mark.parametrize(
    "sql",
    [
        # Only a sum that is a whole output column, read by nothing else, is answered as a lower bound. Inside
        # arithmetic it could be an upper bound or a percent of a lower bound; under COALESCE an all-suppressed sum
        # would read as 0; in HAVING, QUALIFY or ORDER BY it would filter or rank on a lower bound.
        f"SELECT SUM(total_deaths) - SUM(deaths) AS other FROM {NCHS} WHERE {PIN}",
        f"SELECT 100.0 * SUM(deaths) / SUM(total_deaths) AS pct FROM {NCHS} WHERE {PIN}",
        f"SELECT COALESCE(SUM(deaths), 0) AS d FROM {NCHS} WHERE {PIN}",
        f"SELECT year, SUM(deaths) AS d FROM {NCHS} WHERE {PIN} GROUP BY year HAVING SUM(deaths) < 40",
        f"SELECT year, SUM(deaths) AS d FROM {NCHS} WHERE {PIN} GROUP BY year HAVING d < 40",
        f"SELECT year, SUM(deaths) AS d FROM {NCHS} WHERE {PIN} GROUP BY year ORDER BY d DESC LIMIT 1",
        f"SELECT year, SUM(deaths) AS d FROM {NCHS} WHERE {PIN} GROUP BY year ORDER BY 2 DESC LIMIT 1",
        f"SELECT year, SUM(deaths) AS d, d * 2 AS twice FROM {NCHS} WHERE {PIN} GROUP BY year",
        # A FILTER on the count itself would drop the suppressed rows before they were counted.
        f"SELECT SUM(deaths) FILTER (WHERE deaths IS NOT NULL) AS d FROM {NCHS} WHERE {PIN}",
        f"SELECT SUM(deaths) FILTER (WHERE deaths > 5) AS d FROM {NCHS} WHERE {PIN}",
    ],
)
def test_a_suppressed_count_stops_a_sum_that_is_not_a_whole_output_column(reg: Registry, sql: str) -> None:
    q = _guard(reg, sql)
    assert "ERROR('hdr-empty-value-in-sum')" in q.sql
    if "HAVING SUM" not in sql:  # there the HAVING sum stops; the output sum beside it is a lower bound
        assert "suppressed_rows" not in q.sql and not q.notes
    with pytest.raises(duckdb.Error, match="hdr-empty-value-in-sum"):
        _run(q)


def test_an_empty_count_without_the_publishers_flag_still_stops_the_lower_bound_sum(reg: Registry) -> None:
    q = _guard(reg, f"SELECT SUM(deaths) AS d FROM {NCHS} WHERE {PIN}")
    con = duckdb.connect()
    con.execute(
        f"CREATE TABLE {NCHS} AS SELECT * FROM (VALUES "
        "('COVID-19', 'Age Group', '65+ years', DATE '2024-01-06', 10, NULL),"
        "('COVID-19', 'Age Group', '65+ years', DATE '2024-01-13', NULL, NULL)"
        ") AS t(pathogen, demographic_type, demographic_values, weekending_date, deaths, suppressed)"
    )
    with pytest.raises(duckdb.Error, match="hdr-empty-value-in-sum"):
        con.execute(q.sql).fetchall()


def test_the_suppressed_count_leaves_out_the_total_rows_its_sum_leaves_out() -> None:
    rules = SumRules(
        total_rows="area = 'All'",
        areas=frozenset({"area"}),
        measures=frozenset({"n"}),
        lower_bound={"n": Suppressed(1, 4, "flag")},
    )
    q = guard_sql(
        "SELECT yr, SUM(n) AS n FROM t GROUP BY yr",
        allowed_tables={"t": frozenset({"yr", "area", "n", "flag"})},
        sum_rules={"t": rules},
    )
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t AS SELECT * FROM (VALUES (2024, 'A', 5, NULL), (2024, 'B', NULL, 'x'), "
        "(2024, 'All', NULL, 'x')) AS v(yr, area, n, flag)"
    )
    # The total row is suppressed too, but the sum leaves it out, so its count does as well.
    assert con.execute(q.sql).fetchall() == [(2024, 5, 1)]
    assert any("lower bound" in note for note in q.notes)


def test_describe_dataset_says_which_counts_add_up_across_weeks_and_which_are_suppressed(
    reg: Registry,
) -> None:
    out = tools.describe_dataset(reg, NCHS, fmt="json")
    assert isinstance(out, dict)
    week = out["dimension_values"]["week_ending"]
    assert week["counts_that_add_up_across_it"] == ["deaths_involving", "all_cause_deaths"]
    assert "deaths" in week["never_added_up_because"]
    assert any("lower bound" in c for c in out["counts_and_rates"] if c.startswith("deaths_involving"))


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
    sup = {"low": 1, "high": 9, "flag": "note"}
    got = _model(measure={"suppressed": sup}).measures[0].suppressed
    assert got is not None and (got.low, got.high, got.flag) == (1, 9, "note")
    for low, high in ((0, 9), (9, 1)):
        with pytest.raises(ValueError, match="low and high"):
            _model(measure={"suppressed": {**sup, "low": low, "high": high}})
    with pytest.raises(ValueError, match="only on a count"):
        _model(measure={"suppressed": sup, "kind": "rate"})


def test_nchs_declares_weekly_deaths_additive_and_suppressed_from_1_to_9(reg: Registry) -> None:
    ds = reg.get(NCHS)
    assert additive_across(ds) == {"weekending_date": frozenset({"deaths", "total_deaths"})}
    assert sum_rules(ds).lower_bound == {"deaths": Suppressed(1, 9, "suppressed")}
    assert (
        ds.semantic.version == "0.6.0"
    )  # 0.3.0 additive weekly deaths; 0.4.0 breakdown by sex; 0.5.0 by age; 0.6.0 by race and ethnicity


def test_the_suppressed_range_and_flag_must_match_the_contract(reg: Registry) -> None:
    contract = reg.get(NCHS).contract
    ok = Measure(
        name="d", column="deaths", kind="count", suppressed=Suppression(low=1, high=9, flag="suppressed")
    )
    _check_suppressed(NCHS, contract, ok)
    for bad in (Suppression(low=1, high=10, flag="suppressed"), Suppression(low=1, high=9, flag="no_such")):
        with pytest.raises(RegistryError):
            _check_suppressed(
                NCHS, contract, Measure(name="d", column="deaths", kind="count", suppressed=bad)
            )
