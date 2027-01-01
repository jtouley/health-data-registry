"""Every stored source's contract rules, total-row flag and unmapped-labels queue, seen working on its own fixture.

A check that has never been seen to fail is no reassurance (#198). For each stored source with a transform fixture
(tests/fixtures/transform/raw_records, the list tests/test_raw_layer.py keeps in step with the catalog):

- each library rule (fill rate, listed values, row count) is seen passing and then failing, as a data failure and
  never as a rule error. It passes on the fixture, or, where the fixture already breaches it (a column the fixture
  leaves empty, a label off the list, fewer rows than a finished release holds), once the fixture is repaired to meet
  it: the column filled, the label replaced by a listed one, the rows repeated up to the count. It then fails once
  the fixture is altered to breach it: the column emptied, a value off the list added, the rows removed, or one row
  too many. A rule that fails whatever the data holds fails here;
- `is_total_row`, built from the same SQL the generated int_<id> model adds over stg_<id>.* (transform_gen.
  derived_columns over staging.typed_select), marks the contract's totalRows exactly, is never NULL, reads false
  on a row with every compared column empty, and is true and false on some of the fixture's rows (#198);
- the generated flag_unmapped_labels model, its refs swapped for one table per source holding a listed and an
  unlisted label, lists exactly the unlisted one, once per source (#237).

Synthetic fixtures only (hard rule 5). The SQL rules are custom per contract, so this file can't breach them
generically; they are pinned by a source's own hand-written tests where those exist, and the dbt-expectations rules
by scripts/dq_bad_fixtures.py. This file plus those tests does not cover every SQL rule.
"""

from __future__ import annotations

import functools
import json
import re
from typing import Any

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from health_data_registry import quality, staging
from health_data_registry import transform_gen as tg
from health_data_registry.quality import Rule
from health_data_registry.registry import Dataset, Registry, load_registry
from tests.raw_layer_helpers import FIXTURES, REPO, STORED

INVALID_TEXT = "a value no contract lists"


@functools.cache
def _registry() -> Registry:
    return load_registry(REPO)


def _dataset(dataset_id: str) -> Dataset:
    return _registry().get(dataset_id)


@functools.cache
def _records(dataset_id: str) -> tuple[dict[str, Any], ...]:
    rows = []
    for f in sorted((FIXTURES / dataset_id).glob("*.ndjson")):
        rows += [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
    return tuple(rows)


@functools.cache
def _staged(dataset_id: str) -> duckdb.DuckDBPyConnection:
    """One connection per source holding `base`: the fixture's records typed by the contract, as stg_<id> does."""
    contract = _dataset(dataset_id).contract
    fields = sorted({c.source_field for c in contract.columns})
    con = duckdb.connect(config={"threads": 1, "async_threads": 1})  # cached: no idle threads per source
    con.execute("CREATE TABLE src (" + ", ".join(f"{tg._q(f)} VARCHAR" for f in fields) + ")")
    for r in _records(dataset_id):
        con.execute(
            f"INSERT INTO src VALUES ({', '.join('?' * len(fields))})",
            [None if r.get(f) is None else str(r.get(f)) for f in fields],
        )
    con.execute(f"CREATE TABLE base AS SELECT {staging.typed_select(contract)} FROM src")
    return con


def _typed(dataset_id: str) -> duckdb.DuckDBPyConnection:
    """The source's connection with `t`, a fresh copy of `base` that a test may alter."""
    con = _staged(dataset_id)
    con.execute("CREATE OR REPLACE TABLE t AS SELECT * FROM base")
    return con


def _statuses(con: duckdb.DuckDBPyConnection, rules: list[Rule]) -> dict[str, str]:
    report = quality.run_rules(con, "t", rules)
    assert report.rule_errors == (), report.rule_errors
    return {r["test"]: r["status"] for r in report.results}


def _library_rules() -> list[tuple[str, str]]:
    return [
        (ds_id, r.id)
        for ds_id in STORED
        for r in quality.rules_for(_dataset(ds_id).contract)
        if r.kind == "library"
    ]


def _column_type(con: duckdb.DuckDBPyConnection, column: str) -> str:
    (typ,) = con.execute(
        "SELECT data_type FROM information_schema.columns WHERE table_name = 't' AND column_name = ?",
        [column],
    ).fetchone() or (None,)
    assert typ is not None, f"the typed table has no column {column}"
    return str(typ)


def _a_value(typ: str) -> str:
    """A literal of the column's type, for filling an empty column."""
    if typ == "VARCHAR":
        return "'a value'"
    if typ == "DATE":
        return "DATE '2020-01-05'"
    if typ.startswith("TIMESTAMP"):
        return "TIMESTAMP '2020-01-05 00:00:00'"
    if typ == "BOOLEAN":
        return "true"
    return f"CAST(1 AS {typ})"


def _repair(con: duckdb.DuckDBPyConnection, rule: Rule) -> None:
    """Alter `t` so that `rule` must pass: the fixture breaches it already, so it can't show the rule passing."""
    col = tg._q(rule.column) if rule.column else None
    if rule.metric == "emptyShare":
        con.execute(
            f"UPDATE t SET {col} = {_a_value(_column_type(con, str(rule.column)))} WHERE {col} IS NULL"
        )
    elif rule.metric == "invalidValues":
        typ = _column_type(con, str(rule.column))
        listed = [str(v) for v in rule.valid_values]
        con.execute(
            f"UPDATE t SET {col} = CAST(? AS {typ})"
            f" WHERE {col} IS NULL OR CAST({col} AS VARCHAR) NOT IN ({', '.join('?' * len(listed))})",
            [listed[0], *listed],
        )
    elif rule.metric == "rowCount" and rule.comparator == "mustBe":
        low = int(rule.bound)
        (n,) = con.execute("SELECT count(*) FROM t").fetchone() or (0,)
        copies = -(-low // max(int(n), 1))
        con.execute(f"CREATE OR REPLACE TABLE t AS SELECT t.* FROM t, range({copies}) LIMIT {low}")
    else:
        raise AssertionError(f"no repair written for {rule.metric} {rule.comparator}")


def _breach(con: duckdb.DuckDBPyConnection, rule: Rule) -> None:
    """Alter `t` so that `rule` must fail."""
    col = tg._q(rule.column) if rule.column else None
    if rule.metric == "emptyShare":
        con.execute(f"UPDATE t SET {col} = NULL")  # every value empty: a share of 1, never under 1
    elif rule.metric == "invalidValues":
        typ = _column_type(con, str(rule.column))
        if typ == "VARCHAR":
            off = f"'{INVALID_TEXT}'"
        else:
            numbers = [float(v) for v in rule.valid_values]
            off = f"CAST({max(numbers) + 1} AS {typ})"
        con.execute(f"INSERT INTO t SELECT * REPLACE ({off} AS {col}) FROM t LIMIT 1")
    elif rule.metric == "rowCount" and rule.comparator == "mustBeGreaterThan":
        con.execute("DELETE FROM t")
    elif rule.metric == "rowCount" and rule.comparator == "mustBe":
        con.execute("INSERT INTO t SELECT * FROM t LIMIT 1")
    else:  # a new kind of library rule needs its breach here before it can be seen to fail
        raise AssertionError(f"no breach written for {rule.metric} {rule.comparator}")


@pytest.mark.parametrize(("dataset_id", "rule_id"), _library_rules())
def test_each_library_rule_fails_once_the_fixture_breaches_it(dataset_id: str, rule_id: str) -> None:
    rules = quality.rules_for(_dataset(dataset_id).contract)
    (rule,) = [r for r in rules if r.id == rule_id]
    con = _typed(dataset_id)
    before = _statuses(con, [rule])[rule_id]
    if before != "pass":  # the fixture breaches it already: repair the copy so the rule is seen passing first
        _repair(con, rule)
        repaired = _statuses(con, [rule])[rule_id]
        assert repaired == "pass", (
            f"{dataset_id}.{rule_id}: {before} on the fixture, still {repaired} once repaired"
        )
    _breach(con, rule)
    after = _statuses(con, [rule])[rule_id]
    # A breached rule reports its own severity: fail for an error rule, warn for a warning.
    want = "warn" if rule.severity == "warn" else "fail"
    assert after == want, (
        f"{dataset_id}.{rule_id} ({rule.severity}): {before} on the fixture, {after} once breached"
    )


TOTALS = [ds_id for ds_id in STORED if _dataset(ds_id).contract.total_rows]


def _first_literal_atom(predicate: str) -> tuple[str, str] | None:
    """The first `column = 'text'` or `column IN ('text', ...)` in a totalRows predicate, as (column, text)."""
    tree = sqlglot.parse_one(predicate, dialect="duckdb", into=exp.Condition)
    for node in tree.walk():
        if isinstance(node, exp.EQ | exp.In):
            column = node.this.find(exp.Column)
            literal = node.expression if isinstance(node, exp.EQ) else (node.expressions or [None])[0]
            if column is not None and isinstance(literal, exp.Literal) and literal.is_string:
                return column.name, literal.this
    return None


@pytest.mark.parametrize("dataset_id", TOTALS)
def test_is_total_row_marks_the_contracts_totals_and_never_reads_null(dataset_id: str) -> None:
    contract = _dataset(dataset_id).contract
    total = contract.total_rows
    assert total
    name, _typ, flag_sql, _doc = tg.derived_columns(contract)[0]
    assert name == tg.TOTAL_ROW
    con = _typed(dataset_id)
    flags = [bool_ for (bool_,) in con.execute(f"SELECT {flag_sql} FROM t").fetchall()]
    if True not in flags:
        # The fixture holds no total row: one row set to the predicate's own label shows the flag marking one.
        atom = _first_literal_atom(total)
        assert atom, f"{dataset_id}: the fixture has no total row and totalRows names no label to make one"
        column, text = atom
        con.execute(f"INSERT INTO t SELECT * REPLACE ('{text}' AS {tg._q(column)}) FROM t LIMIT 1")
        flags = [bool_ for (bool_,) in con.execute(f"SELECT {flag_sql} FROM t").fetchall()]
    assert None not in flags, f"{dataset_id}: is_total_row read NULL"
    assert True in flags and False in flags, f"{dataset_id}: the fixture shows only {set(flags)}"
    # Exactly the contract's predicate, a NULL result read as false.
    want = [bool(v) for (v,) in con.execute(f"SELECT ({total}) FROM t").fetchall()]
    assert flags == want, dataset_id
    # A row whose compared columns are all empty is not a total (the NULL path), never NULL.
    cols = sorted({c.name for c in sqlglot.parse_one(total, dialect="duckdb").find_all(exp.Column)})
    nulls = ", ".join(f"NULL AS {tg._q(c)}" for c in cols)
    (empty,) = con.execute(
        f"SELECT {flag_sql} FROM (SELECT * REPLACE ({nulls}) FROM t LIMIT 1)"
    ).fetchone() or (None,)
    assert empty is False, f"{dataset_id}: a row with {cols} empty read {empty}"


REF = re.compile(r"\{\{ ref\('int_(?P<id>[a-z0-9_]+)'\) \}\}")


def test_the_unmapped_labels_queue_lists_only_unlisted_labels_once_per_source() -> None:
    reg = _registry()
    sql = tg.unmapped_labels_sql(reg)
    ids = REF.findall(sql)
    assert ids, "the queue reads no source"
    con = duckdb.connect()
    want = set()
    for ds_id in ids:
        cond = reg.get(ds_id).entry.conditions
        column = reg.get(ds_id).semantic.dimension(str(cond.dimension)).column
        unlisted = f"not on {ds_id}'s list"
        # int_<id> adds <column>_label where the column declares renames; neither value here is renamed.
        label = (
            f", v.c AS {tg._q(f'{column}_label')}"
            if reg.get(ds_id).contract.column(column).renamed_labels
            else ""
        )
        con.execute(
            f'CREATE TABLE "int_{ds_id}" AS SELECT v.c AS {tg._q(column)}{label} '
            "FROM (VALUES (?), (?), (NULL)) AS v(c)",
            [cond.labels[0], unlisted],
        )
        want.add((ds_id, unlisted, 1))
    rendered = REF.sub(lambda m: f'"int_{m["id"]}"', sql)
    rows = con.execute(f"SELECT dataset, label, row_count FROM ({rendered})").fetchall()
    assert len(rows) == len(want) and set(rows) == want
