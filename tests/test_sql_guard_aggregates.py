# SPDX-License-Identifier: Apache-2.0
"""query_sql qualifies every aggregate, not only sums (issues #214, #298; hard rule 2, ADR 0018).

A count, count_if, max, min, avg, product or rank across areas takes in the total rows as more areas; an aggregate
of a count reads its reported values only; an average or product of weekly counts across weeks undercounts as their
sum does. Each is worked out as asked, with a note citing the rule and, for a whole output column, the figure without
that problem beside it. Synthetic rows only.
"""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry.sql_guard import GuardedQuery, SumRules, Suppressed, guard_sql
from tests.sql_guard_helpers import NNDSS_LIKE_RULE as RULE
from tests.sql_guard_helpers import NNDSS_LIKE_TABLES as TABLES

# Two states and the national total row (location2 set), over two weeks; Ohio's week 2 has no number.
ROWS = (
    "('Michigan', NULL, 1, 4), ('Michigan', NULL, 2, 6), ('Ohio', NULL, 1, 3), ('Ohio', NULL, 2, NULL), "
    "('US RESIDENTS', 'US', 1, 7), ('US RESIDENTS', 'US', 2, 6)"
)


def guard(sql: str, rule: SumRules = RULE) -> GuardedQuery:
    return guard_sql(sql, allowed_tables=TABLES, sum_rules={"n": rule}, max_rows=50)


def run(q: GuardedQuery) -> tuple[list[str], list[tuple[Any, ...]]]:
    con = duckdb.connect(":memory:")
    con.execute(f"CREATE VIEW n AS SELECT * FROM (VALUES {ROWS}) AS t(states, location2, week, m1)")
    cur = con.execute(q.sql)
    return [d[0] for d in cur.description], cur.fetchall()


def totals_note(q: GuardedQuery) -> str:
    found = [n for n in q.notes if "total rows" in n and "one more place" in n]
    assert len(found) == 1, q.notes
    return found[0]


@pytest.mark.parametrize(
    "sql,columns,row",
    [
        ("SELECT count(*) AS places FROM n WHERE week = 1", ["places", "places_without_total_rows"], (3, 2)),
        ("SELECT count_if(m1 > 3) AS big FROM n", ["big", "big_without_total_rows"], (4, 2)),
        ("SELECT max(m1) AS top FROM n WHERE week = 1", ["top", "top_without_total_rows"], (7, 4)),
        ("SELECT min(m1) AS low FROM n WHERE week = 2", ["low", "low_without_total_rows"], (6, 6)),
        ("SELECT count(DISTINCT states) AS k FROM n", ["k", "k_without_total_rows"], (3, 2)),
    ],
)
def test_an_aggregate_across_areas_takes_in_the_total_rows_and_says_so(
    sql: str, columns: list[str], row: tuple[int, ...]
) -> None:
    """#214, #298: the US total row is counted as one more place, or returned as the largest area."""
    q = guard(sql)
    cols, rows = run(q)
    assert cols[:2] == columns and rows[0][:2] == row
    assert f"{columns[1]} beside it gives the same figure without them." in totals_note(q)


def test_an_unnamed_aggregate_is_named_after_what_it_reads() -> None:
    q = guard("SELECT max(m1), count(*) FROM n WHERE week = 1")
    cols, rows = run(q)
    got = dict(zip(cols, rows[0], strict=True))
    assert got["max_m1_without_total_rows"] == 4 and got["count_without_total_rows"] == 2
    assert got["max_m1_values_with_no_number"] == 0


def test_count_if_and_a_sum_of_ones_give_one_answer() -> None:
    """#298: the two spellings of one count are qualified alike, each with the count without total rows beside it."""
    counted = run(guard("SELECT count_if(m1 > 3) AS k FROM n"))
    summed = run(guard("SELECT sum(CASE WHEN m1 > 3 THEN 1 ELSE 0 END) AS k FROM n"))
    assert counted[1][0][:2] == summed[1][0][:2] == (4, 2)
    assert counted[0][1] == summed[0][1] == "k_without_total_rows"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT states, count(*), max(m1) FROM n GROUP BY states",
        "SELECT count(*), max(m1) AS top FROM n WHERE states = 'Ohio'",
        "SELECT states, rank() OVER (PARTITION BY states ORDER BY week) FROM n",
    ],
)
def test_an_aggregate_held_to_one_area_has_no_total_rows_note(sql: str) -> None:
    assert not [n for n in guard(sql).notes if "total rows" in n]


def test_an_aggregate_inside_an_expression_or_a_window_gets_the_where_that_leaves_them_out() -> None:
    q = guard("SELECT states, rank() OVER (ORDER BY m1 DESC) AS r FROM n WHERE week = 1")
    note = totals_note(q)
    assert (
        "For rank() without them, leave them out in the query's WHERE: "
        "NOT coalesce((location2 IS NOT NULL), false) (joined with AND to any condition already there)."
        in note
    )
    assert "without_total_rows" not in q.sql  # a window takes no FILTER: nothing is added beside it
    q = guard("SELECT avg(m1) * count(m1) AS total FROM n WHERE week = 1")
    assert "For avg(), count() without them" in totals_note(q)
    assert run(q)[1] == [(14.0,)]  # as asked: 4 + 3 + 7, the total row counted with its parts


def test_avg_times_count_across_weeks_gets_the_weekly_note() -> None:
    """#214: avg(m1) * count(m1) is a sum in all but name; across weeks it undercounts the year."""
    q = guard("SELECT states, avg(m1) * count(m1) AS total FROM n GROUP BY states")
    assert any("This averages weekly counts across weeks (avg() of m1)" in n for n in q.notes)
    assert not [n for n in q.notes if "one more place" in n]  # grouped by area
    q = guard("SELECT states, product(m1) AS p FROM n GROUP BY states")
    assert any("(product() of m1)" in n for n in q.notes)
    held = guard("SELECT states, week, avg(m1) FROM n GROUP BY states, week")
    assert not [n for n in held.notes if "across weeks" in n]


def test_an_aggregate_of_a_count_with_no_number_reads_the_reported_values_only() -> None:
    q = guard("SELECT states, avg(m1) AS mean FROM n GROUP BY states")
    cols, rows = run(q)
    assert cols == ["states", "mean", "mean_values_with_no_number"]
    assert dict((r[0], r[2]) for r in rows) == {"Michigan": 0, "Ohio": 1, "US RESIDENTS": 0}
    assert any(
        "reads the reported values only" in n and "mean_values_with_no_number says" in n for n in q.notes
    )
    # count(m1) asks for the number of reported values: no such note, nothing beside it.
    plain = guard("SELECT states, count(m1) AS reported FROM n GROUP BY states")
    assert plain.notes == () and run(plain)[0] == ["states", "reported"]


def test_a_where_on_the_count_leaves_its_empty_count_unknown_not_zero() -> None:
    q = guard("SELECT states, max(m1) AS top FROM n WHERE m1 > 0 GROUP BY states")
    assert all(r[2] is None for r in run(q)[1])


def test_an_aggregate_of_a_suppressed_count_says_it_reads_only_the_counts_shown() -> None:
    rule = SumRules(measures=frozenset({"m1"}), lower_bound={"m1": Suppressed(1, 9, "location2")})
    q = guard("SELECT states, avg(m1) FROM n GROUP BY states", rule)
    assert any("suppressed a count from 1 to 9" in n and "never those rows" in n for n in q.notes)


def test_an_aggregate_over_an_inner_query_of_a_ruled_table_is_qualified_not_refused() -> None:
    q = guard("SELECT count(*) AS k FROM (SELECT * FROM n WHERE week = 1) AS d")
    assert any("inner query or WITH table built from n" in n for n in q.notes)
    assert run(q)[1] == [(3,)]


def test_the_users_own_filter_is_kept_on_the_column_beside_it() -> None:
    q = guard("SELECT count(*) FILTER (WHERE m1 > 3) AS big FROM n")
    assert run(q)[1] == [(4, 2)]


def test_a_table_without_rules_gets_nothing() -> None:
    q = guard_sql("SELECT count(*), max(m1) FROM n", allowed_tables=TABLES, max_rows=5)
    assert q.notes == () and "FILTER" not in q.sql


# --- the notes travel with the rows (issue #546) -------------------------------------------------------------------


def test_run_guarded_returns_the_guards_notes_with_the_rows() -> None:
    from health_data_registry.sql_guard import GuardedResult, harden, run_guarded

    q = guard("SELECT sum(m1) AS s FROM n")
    con = duckdb.connect(":memory:")
    con.execute(f"CREATE VIEW n AS SELECT * FROM (VALUES {ROWS}) AS t(states, location2, week, m1)")
    harden(con, memory_limit="256MB", threads=1)
    result = run_guarded(con, q)
    assert isinstance(result, GuardedResult)
    assert result.notes == q.notes and any("total rows" in n for n in result.notes)
    assert result.columns == ["s", "s_without_total_rows", "s_values_with_no_number"]
    assert result.rows == [(26, 13, 1)]  # 4 + 6 + 3 + 7 + 6; without the US rows 13; Ohio week 2 empty


def test_the_engine_serves_query_sql_from_the_result_and_its_notes() -> None:
    """Engine.query_sql reads its method notes from what Engine.run_guarded returned, never from a second copy."""
    import inspect

    from health_data_registry import query

    source = inspect.getsource(query.Engine.query_sql)
    assert "self.run_guarded(q)" in source and "q.notes" not in source
    assert "notes=q.notes" in inspect.getsource(query.Engine.run_guarded)


# --- names that read as the guard's columns (issue #547) -----------------------------------------------------------


@pytest.mark.parametrize(
    "sql,suffix",
    [
        ("SELECT sum(m1) AS s_without_total_rows, sum(m1) AS s FROM n", "_without_total_rows"),
        ("SELECT max(m1) AS top_values_with_no_number FROM n", "_values_with_no_number"),
        ("SELECT count(*) AS m1_suppressed_rows_2 FROM n", "_suppressed_rows"),
        ("SELECT states AS S_WITHOUT_TOTAL_ROWS FROM n UNION SELECT states FROM n", "_without_total_rows"),
        (
            "SELECT k_without_total_rows FROM (SELECT count(*) AS k_without_total_rows FROM n) AS d",
            "_without_total_rows",
        ),
        ("SELECT * FROM (SELECT count(*) AS k_without_total_rows FROM n) AS d", "_without_total_rows"),
        ("WITH c(k_without_total_rows) AS (SELECT count(*) FROM n) SELECT * FROM c", "_without_total_rows"),
        (
            "WITH t AS (SELECT count(*) AS n_without_total_rows FROM n) SELECT n_without_total_rows FROM t",
            "_without_total_rows",
        ),
    ],
)
def test_a_name_ending_like_the_guards_columns_is_refused(sql: str, suffix: str) -> None:
    with pytest.raises(Exception) as e:
        guard(sql)
    assert getattr(e.value, "code", None) == "forbidden_construct"
    assert f"ends like a column this server adds beside a figure ({suffix})" in str(e.value)


def test_two_figures_sharing_a_name_are_refused_when_columns_are_added_beside_them() -> None:
    with pytest.raises(Exception) as e:
        guard("SELECT sum(m1) AS s, max(m1) AS s FROM n")
    assert "Two columns are named s" in str(e.value)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT states AS a, week AS a FROM n",  # nothing is added beside them
        "SELECT sum(m1) AS s_without_totals FROM n",
    ],
)
def test_other_names_still_run(sql: str) -> None:
    assert guard(sql).sql


def test_geomean_runs_in_duckdb_without_filter_error() -> None:
    q = guard("SELECT geomean(m1) AS g FROM n")
    cols, rows = run(q)
    assert cols == ["g"] and len(rows) == 1 and rows[0][0] is not None
    assert any("total rows" in note for note in q.notes)


def test_select_distinct_is_not_altered_by_beside_columns() -> None:
    q = guard("SELECT DISTINCT count(*) > 0 AS has_rows, max(week) AS w FROM n WHERE week = 1 GROUP BY m1")
    cols, rows = run(q)
    assert cols == ["has_rows", "w"]
    assert rows == [(True, 1)]
    assert any("total rows" in note for note in q.notes)


def test_avg_with_coalesce_does_not_claim_empty_is_never_counted_as_zero() -> None:
    q = guard("SELECT avg(coalesce(m1, 0)) AS a FROM n WHERE states = 'Ohio'")
    run(q)
    assert any("may count" in note or "replaces" in note or "as a value" in note for note in q.notes)
    assert not any("is never counted as 0" in note for note in q.notes)


def test_following_total_rows_advice_clears_the_note() -> None:
    initial = guard("SELECT states, rank() OVER (ORDER BY m1 DESC) AS r FROM n WHERE week = 1")
    assert any("total rows" in note for note in initial.notes)
    # Following the advised WHERE exclusion (joined with AND) runs cleanly and clears the note.
    cleared = guard(
        "SELECT states, rank() OVER (ORDER BY m1 DESC) AS r FROM n "
        "WHERE week = 1 AND NOT coalesce((location2 IS NOT NULL), false)"
    )
    run(cleared)
    assert not any("total rows" in note for note in cleared.notes), cleared.notes
    # Equivalent direct exclusion also clears the note.
    direct = guard("SELECT count(*) AS c FROM n WHERE location2 IS NULL")
    run(direct)
    assert not any("total rows" in note for note in direct.notes), direct.notes


def test_hidden_empty_count_column_is_explained() -> None:
    q = guard("SELECT max(m1) AS top FROM n WHERE m1 > 0")
    cols, rows = run(q)
    assert "top_values_with_no_number" in cols
    assert rows[0][cols.index("top_values_with_no_number")] is None
    assert any("left empty" in note for note in q.notes), q.notes


def test_window_over_grouped_states_warns_about_total_rows() -> None:
    q = guard("SELECT states, rank() OVER (ORDER BY sum(m1) DESC) AS r FROM n WHERE week = 1 GROUP BY states")
    run(q)
    assert any("total rows" in note for note in q.notes), q.notes


def test_count_star_over_join_warns_about_total_rows() -> None:
    q = guard_sql(
        "SELECT count(*) AS c FROM n a JOIN n b ON a.states = b.states",
        allowed_tables=TABLES,
        sum_rules={"n": RULE},
    )
    assert any("total rows" in note for note in q.notes), q.notes


@pytest.mark.parametrize(
    "figure", ["max(b.m1) AS top", "count(*) AS c", "max(b.m1) FILTER (WHERE a.location2 IS NULL) AS top"]
)
def test_leaving_out_one_copys_total_rows_does_not_clear_the_others(figure: str) -> None:
    where = "" if "FILTER" in figure else " WHERE a.location2 IS NULL"
    q = guard_sql(
        f"SELECT {figure} FROM n a JOIN n b ON a.week = b.week{where}",
        allowed_tables=TABLES,
        sum_rules={"n": RULE},
    )
    assert any("total rows" in note for note in q.notes), q.notes


def test_leaving_out_each_copys_total_rows_clears_the_note() -> None:
    q = guard_sql(
        "SELECT max(b.m1) AS top FROM n a JOIN n b ON a.week = b.week "
        "WHERE a.location2 IS NULL AND b.location2 IS NULL",
        allowed_tables=TABLES,
        sum_rules={"n": RULE},
    )
    assert not any("total rows" in note for note in q.notes), q.notes


def test_avg_weekly_note_does_not_call_ytd_the_same_figure() -> None:
    q = guard("SELECT avg(m1) AS a FROM n WHERE states = 'Ohio'")
    run(q)
    weekly = [note for note in q.notes if "weekly counts" in note]
    assert weekly and "as a sum does" not in weekly[0]
    assert "The figure without that problem is" not in weekly[0]


def test_not_incidence_per_table_filter_and_conditional_wording(tmp_path: Any) -> None:
    from pathlib import Path

    from health_data_registry.query import _may_read_labels, not_incidence_caveats
    from health_data_registry.registry import load_registry

    # Self-join filtering only alias a still reads screening rows from alias b.
    assert _may_read_labels(
        "SELECT * FROM n AS a JOIN n AS b ON a.s = b.s WHERE a.label = 'clinical'",
        "n",
        "label",
        {"screening"},
    )
    reg = load_registry(Path(__file__).resolve().parents[1])
    ds = reg.get("cdc_nndss_weekly")
    caveats = not_incidence_caveats(
        ds, "SELECT sum(current_week) FROM cdc_nndss_weekly WHERE label LIKE 'Legionell%'"
    )
    assert caveats and "may include" in caveats[0]
    assert "ask for it beside this one" not in caveats[0]
