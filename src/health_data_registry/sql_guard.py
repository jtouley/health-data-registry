# SPDX-License-Identifier: Apache-2.0
# Adapted from the author's earlier MIT-licensed work (see NOTICE).
"""Read-only SQL over catalogued public datasets: a static guard, then a locked-down engine.

``query_sql`` is the escape hatch for questions no metric covers, so the SQL it runs is typed by a
model or a person. Two layers stand between that text and anything but a read of the catalogue:

1. :func:`guard_sql` parses the text with sqlglot (DuckDB dialect) and fails closed. Every node in
   the tree must be of an allowed type, and every function must be on an **allowlist** of scalar,
   aggregate and window functions, so a function this module has never heard of (a new
   ``read_*``, a ``*_scan``, ``getenv``) is refused rather than passed through. It accepts exactly
   one ``SELECT`` (``WITH``, ``UNION``/``INTERSECT``/``EXCEPT``, subqueries, joins and window
   functions included), reads only catalogued tables, checks columns where they can be resolved,
   lets one query reach two different catalogued tables only when that pair is declared (through
   a join, a subquery, a CTE or a set operation alike), bounds how large a value it can build
   (:func:`_check_output_size`), and injects or clamps the outer ``LIMIT``. What runs is SQL regenerated from the checked tree
   (comments dropped), never the caller's text, and DuckDB's own parser must agree that it is a
   single ``SELECT`` that reads only catalogued tables, its own WITH parts and subqueries, and calls only
   reviewed functions, in DuckDB's names (:func:`_check_as_duckdb_reads_it`), so SQL sqlglot writes
   differently from the tree it checked is refused, never run.
2. :func:`harden` locks the connection the views live on: no file or network access (except the
   exact files the views read, via ``allowed_paths``), no extension install or autoload, capped
   memory, threads and temp spill, then ``lock_configuration`` so no statement can undo it. Even a
   query that slipped past the guard cannot read ``/etc/passwd``, COPY, ATTACH a file or INSTALL.
   :func:`run_guarded` re-checks that it was handed one ``SELECT`` and interrupts it at a deadline.

Refusals raise :class:`SqlRefused` with a short machine ``code`` and a sentence a clinician can act
on. Messages never quote a cell value or a file path.

Changes from the source: the source admitted one aggregate shape over a single patient table (the
privacy rules of a patient-data app); this module admits general read-only SELECTs over public,
population-level tables, so joins, CTEs, set operations and window functions are allowed and the
privacy-specific checks (patient ID, PHI coarsening, quantile grid) are gone. The engine settings
follow the source's sandbox and its design record (ADR013 section 3: ``allowed_paths``, extension
flags, ``max_temp_directory_size='0B'``, ``lock_configuration``), and its engine-level escape tests
are ported. ``polars``/``structlog`` are replaced by plain tuples and stdlib ``logging``.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

import duckdb
import sqlglot
from sqlglot import TokenType, exp
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from health_data_registry.registry import label_key

logger = logging.getLogger(__name__)

MAX_SQL_CHARS: Final = 20_000
MAX_AST_NODES: Final = 3_000
DEFAULT_MEMORY_LIMIT: Final = "2GB"
DEFAULT_THREADS: Final = 2

_DIALECT: Final = "duckdb"


class SqlRefused(Exception):
    """The query was not run. ``code`` is for programs; ``message`` is for the person asking."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class GuardedQuery:
    """A query that passed :func:`guard_sql`: the SQL to run, the catalogued tables it reads, and its
    row limit (None: every row)."""

    sql: str
    tables: frozenset[str]
    limit: int | None
    # What the guard changed in the query so a sum follows the sources' rules, in plain words (SumRules).
    notes: tuple[str, ...] = ()
    # The columns of the catalogued tables it reads, casefolded: run_guarded's words for a column the engine can't find.
    columns: frozenset[str] = frozenset()


@dataclass(frozen=True)
class GuardedResult:
    """What a guarded query returned: its column names, its rows and the guard's notes on it (GuardedQuery.notes).

    The notes travel with the rows (issue #546): with sum_rules nothing is refused, so they are the only place a sum's
    or another aggregate's qualification lives, and a caller that serves ``rows`` has ``notes`` in the same value."""

    columns: list[str]
    rows: list[tuple[object, ...]]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Suppressed:
    """A count the publisher leaves empty when it falls from `low` to `high` (its codebook's words), on rows it
    marks in the column `flag` (NCHS: 1 to 9, the ``suppressed`` note)."""

    low: int
    high: int
    flag: str


@dataclass(frozen=True)
class SumRules:
    """What a sum over one catalogued table may mislead about, from its contract and semantic model. Every sum is
    worked out when asked; where one of these rules applies, the answer says so in plain words, names the rule
    and, where it can, puts the figure without that problem beside it (hard rule 2, ADR 0018).

    _apply_sum_rules holds sums (``sum`` and the summing functions in _SUM_FUNCTIONS) to every rule below;
    _qualify_aggregates holds every other aggregate and window function to the same rules where they apply (total
    rows taken in as more areas, counts with no number read as reported values only, and an average or product
    across weeks), with the same notes and columns beside it (issues #214, #298).

    total_rows: the contract's totalRows predicate (registry.check_predicate checked it at load). A sum that adds
        up several areas (no column of `areas` filtered to one value or grouped by) takes the summary rows in with
        their parts; the answer says so and, for a sum in the outer query's select list, adds a column with the
        same sum ``FILTER (WHERE NOT coalesce((total_rows), false))``.
    measures: count columns whose empty value (no reported cases, suppressed or missing) is never counted as 0:
        a sum adds the reported values only; the answer says so and, for a sum in the outer query's select list,
        adds a column counting the values with no number. `empty_meaning` is the contract's reading of the
        publisher's no-cases code, quoted in that note.
    per_week, within: columns (per-week counts and running totals) that mislead when added up across `within`
        (NNDSS: week), because late reports reach only the year-to-date count; `running` are the running totals
        among them, `within_reason` the semantic model's reason and `year_to_date` the running-total column that
        is the figure without that problem.
    lower_bound: measure columns the publisher leaves empty when the count falls in a range its codebook gives,
        and marks so in a flag column (column -> Suppressed; NCHS: 1 to 9, flagged in ``suppressed``). A plain
        ``sum(column)`` that is a whole output column of the outer query, and that nothing else in the query
        reads, gets the number of flagged rows it left out beside it (``<column>_suppressed_rows``), with a note
        that the sum is a lower bound and the range; any other sum of such a column gets the lower-bound note and
        how to ask for that count.
    """

    total_rows: str | None = None
    areas: frozenset[str] = frozenset()
    measures: frozenset[str] = frozenset()
    per_week: frozenset[str] = frozenset()
    within: str | None = None
    running: frozenset[str] = frozenset()
    within_reason: str = ""
    year_to_date: str | None = None
    empty_meaning: str = ""
    lower_bound: Mapping[str, Suppressed] = field(default_factory=dict)

    def __bool__(self) -> bool:
        """True when the table has any rule a sum must respect."""
        return bool(self.total_rows or self.measures or self.per_week)


# ---------------------------------------------------------------------------
# What a query may contain
# ---------------------------------------------------------------------------


def _classes(*names: str) -> tuple[type[exp.Expr], ...]:
    """The sqlglot expression classes with these names that exist in the installed version.

    Looked up by name so the module imports on every sqlglot in the supported range; a name the
    installed version lacks is simply not allowed (fail closed).
    """
    found: list[type[exp.Expr]] = []
    for name in names:
        cls = getattr(exp, name, None)
        if isinstance(cls, type) and issubclass(cls, exp.Expr):
            found.append(cls)
    return tuple(found)


# Query structure: clauses, references, literals and operators. No function is in this list.
_STRUCTURE: Final = _classes(
    "Select", "Union", "Intersect", "Except", "Subquery", "With", "CTE", "From", "Join", "Table",
    "TableAlias", "Where", "Group", "Having", "Qualify", "Order", "Ordered", "Limit", "Offset",
    "Alias", "Column", "Identifier", "Star", "Literal", "Boolean", "Null", "Paren", "Tuple",
    "Distinct", "Filter", "Window", "WindowSpec", "Interval", "DataType", "PropertyEQ", "Bracket",
    "Add", "Sub", "Mul", "Div", "IntDiv", "Mod", "Neg", "Pow", "DPipe",
    "EQ", "NEQ", "GT", "GTE", "LT", "LTE", "NullSafeEQ", "NullSafeNEQ", "Is", "In", "Between",
    "Like", "ILike", "SimilarTo", "And", "Or", "Not", "Xor", "Any", "All", "Exists",
    "BitwiseAnd", "BitwiseOr", "BitwiseXor", "BitwiseNot", "BitwiseLeftShift", "BitwiseRightShift",
    "Case", "If", "Cast", "TryCast",
)  # fmt: skip

# Scalar, aggregate and window functions sqlglot knows by type. None reads a file, a URL, a
# setting, a variable or the catalog, and none returns a table.
_FUNCTIONS: Final = _classes(
    # aggregates
    "Count", "CountIf", "Sum", "Avg", "Min", "Max", "Median", "PercentileCont", "PercentileDisc",
    "Quantile", "ApproxQuantile", "ApproxDistinct", "Stddev", "StddevPop", "StddevSamp",
    "Variance", "VariancePop", "Corr", "CovarPop", "CovarSamp", "AnyValue", "ArgMax", "ArgMin",
    "First", "Last", "LogicalAnd", "LogicalOr", "Mode", "Kurtosis",
    "Skewness", "RegrSlope", "RegrIntercept", "RegrR2", "RegrCount",
    # window
    "RowNumber", "Rank", "DenseRank", "PercentRank", "CumeDist", "Ntile", "Lag", "Lead",
    "FirstValue", "LastValue", "NthValue",
    # numbers
    "Abs", "Ceil", "Floor", "Round", "Trunc", "Sqrt", "Cbrt", "Exp", "Ln", "Log", "Log2", "Log10",
    "Sign", "Greatest", "Least", "Coalesce", "Nullif", "SafeDivide", "IsNan", "IsInf",
    # text
    "Lower", "Upper", "Trim", "Length", "Substring", "Replace", "Concat", "ConcatWs", "Left",
    "Right", "SplitPart", "StrPosition", "Pad", "Reverse", "StartsWith", "EndsWith",
    "Contains", "RegexpLike", "RegexpFullMatch", "RegexpILike", "RegexpExtract", "RegexpReplace",
    # dates and times
    "Year", "Quarter", "Month", "Week", "WeekOfYear", "Day", "DayOfMonth", "DayOfWeek",
    "DayOfWeekIso", "DayOfYear", "Hour", "Minute", "Second", "Extract", "TimestampTrunc",
    "DateTrunc", "DateDiff", "DateAdd", "DateSub", "TimestampDiff", "TimestampAdd", "TimestampSub",
    "TimeToStr", "StrToTime", "StrToDate", "TsOrDsToDate", "CurrentDate", "CurrentTimestamp",
    "Date", "DateFromParts", "LastDay", "MonthsBetween",
    # lists and structs built inline (no table output)
    "Array", "Struct", "ArraySize", "ArrayContains",
)  # fmt: skip

# DuckDB functions sqlglot does not type (they parse as Anonymous), by lower-case name.
# Aggregates other than sums (issues #214, #298). A sum is held to every SumRules rule by _apply_sum_rules; any other
# aggregate across areas, or of a count with no number, or across weeks, is qualified here the same way: worked out as
# asked, with a note citing the rule and, for a whole output column, the figure without that problem beside it.
_ANONYMOUS_AGGREGATES: Final = frozenset(
    {
        "favg", "product", "geomean", "geometric_mean", "entropy", "mad", "quantile", "quantile_disc",
        "quantile_cont", "bool_and", "bool_or", "max_by", "min_by", "arg_max_null", "arg_min_null", "count_star",
        "var_samp", "var_pop", "stddev_samp", "stddev_pop", "regr_avgx", "regr_avgy", "regr_sxx", "regr_syy",
        "regr_sxy",
    }
)  # fmt: skip

_ANONYMOUS_FUNCTIONS: Final = (
    frozenset(
        {
            "date_part", "datepart", "make_date", "make_timestamp", "epoch", "dayname", "monthname",
            "yearweek", "isodow", "isoyear", "century", "decade", "era", "to_years", "to_months",
            "to_days", "age", "try_strptime", "today", "now", "current_localtimestamp",
            "ifnull", "round_even", "even", "pi", "isfinite", "gcd", "lcm", "factorial", "fdiv", "fmod",
            "lcase", "ucase", "ltrim", "rtrim", "instr", "strpos", "position", "prefix",
            "suffix", "strip_accents", "regexp_split_to_array", "string_split", "str_split",
            "bit_length", "char_length", "len", "list_value", "array_length",
            "fsum", "sumkahan", "kahan_sum",
        }
    )
    | _ANONYMOUS_AGGREGATES
)  # fmt: skip

# Keyword arguments sqlglot keeps as Var: units, and ALL in GROUP BY ALL / ORDER BY ALL.
_VAR_PARENTS: Final = _classes(
    "Extract", "TimestampTrunc", "DateTrunc", "DateDiff", "DateAdd", "DateSub", "TimestampDiff",
    "TimestampAdd", "TimestampSub", "Interval", "Group", "Ordered", "WindowSpec", "LastDay",
)  # fmt: skip

_ALLOWED: Final = _STRUCTURE + _FUNCTIONS

# Functions whose output size or running time a query can push past what one answer may use, where DuckDB's
# memory limit and interrupt don't help (one long call holds memory the limit doesn't count, and can't be
# interrupted). Refused by name with a next step. lpad/rpad stay allowed with a capped length (MAX_PAD_LENGTH);
# repeat, range, generate_series, printf and format are not on the allowlist at all.
_UNBOUNDED_MESSAGE: Final = (
    "Joining many rows into one text or list (string_agg, group_concat, list, array_agg, ARRAY(SELECT ...), or "
    "max, min, arg_max or arg_min with a count) is not allowed here, because the result can grow without limit. "
    "Return the values as rows instead, with GROUP BY, or ORDER BY and LIMIT."
)
_UNBOUNDED_CLASSES: Final = _classes("GroupConcat", "ArrayAgg")
_UNBOUNDED_NAMES: Final = frozenset({"string_agg", "group_concat", "listagg", "list", "array_agg"})
_SLOW_CLASSES: Final = _classes("Levenshtein")
_SLOW_MESSAGE: Final = (
    "levenshtein() is not allowed here: on long text one call can run past the time limit. Compare values "
    "with =, LIKE or ILIKE instead."
)

# The longest text lpad/rpad may build, and how many times larger than its inputs a value may grow through
# concatenation, replace, lists and structs (see _check_output_size).
MAX_PAD_LENGTH: Final = 1_000
MAX_GROWTH: Final = 256
# The longest strftime format: each code can stand for a word, and a real format is a few dozen characters.
MAX_FORMAT_LENGTH: Final = 100
TOO_LARGE: Final = (
    "This query could build text or lists too large to answer safely. Join fewer values together (||, concat, "
    "replace, lists), or return the parts as separate columns."
)

# Clauses of a SELECT (and of a set operation) the guard understands; any other is refused.
_SELECT_CLAUSES: Final = frozenset(
    {"with_", "expressions", "distinct", "from_", "joins", "where", "group", "having", "qualify",
     "windows", "order", "limit", "offset", "this", "expression", "by_name", "side", "kind", "on"}
)  # fmt: skip
_TABLE_CLAUSES: Final = frozenset({"this", "alias"})

READ_ONLY = "Only SELECT queries can run: the data is read-only."
NOT_SQL = "The query is not valid SQL."
NOT_TEXT = "The query holds a character that isn't valid text, so it can't be read. Type the query again."
SHARED_NAME = (
    "Each table in the query needs a name of its own, and two of them share one. Give each table a different "
    "name after it, as in FROM deaths AS a JOIN deaths AS b."
)
UNCHECKABLE = (
    "The query's structure could not be checked. Write it more simply, or split it into smaller questions."
)
ONE_STATEMENT = "Send one SELECT query at a time."
TIMED_OUT = "The query took too long and was stopped. Narrow it with WHERE, or ask for fewer groups."


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------


def guard_sql(
    sql: str,
    *,
    allowed_tables: Mapping[str, frozenset[str]],
    declared_joins: frozenset[frozenset[str]] = frozenset(),
    max_rows: int | None = None,
    non_additive: Mapping[str, frozenset[str]] | None = None,
    additive: Mapping[str, Mapping[str, frozenset[str]]] | None = None,
    ordered: bool = False,
    sum_rules: Mapping[str, SumRules] | None = None,
) -> GuardedQuery:
    """Check ``sql`` and return the SQL that may run.

    Args:
        sql: one query, as typed.
        allowed_tables: catalogued table (view) name -> its column names. Names compare
            case-insensitively, as DuckDB's do.
        declared_joins: pairs of table names a contract declares joinable.
        max_rows: the most rows the outer query may return; a larger or missing LIMIT becomes this. None (the
            default) adds no limit: every row is returned, and a LIMIT the query has is kept as written (the
            maintainer's decision of 12 Dec 2026).
        non_additive: catalogued table name -> the columns whose values overlap or count different things
            (the semantic model's non_additive dimensions). A sum over such a table must filter each of them
            to one value or group by it, the same rule the metric compiler applies. A sum that only counts rows
            (every column in it is only tested, as in ``sum(CASE WHEN x IS NULL THEN 1 ELSE 0 END)``) adds no
            value up, so it is not held to this.
        additive: catalogued table name -> non_additive column -> the count columns that may still be added
            across it (the semantic model's additive_measures: a week's deaths are that week's only). A sum that
            adds only those columns may leave that one column unpinned; every other column is still held.
        ordered: give the outer query a total order, so the rows and the rows the LIMIT keeps come in the same
            order on every run (answers cut into pages need that): ``ORDER BY ALL`` when it has no ORDER BY, and
            otherwise every output column after its own keys as tie-breakers.
        sum_rules: catalogued table name -> its SumRules. A sum that takes in total rows, meets a value with no
            number, or adds weekly counts across weeks is worked out as asked, and the returned ``notes`` say what
            it may mislead about; a sum in the outer query's select list gets a column beside it with the sum
            without the total rows and the number of values with no number. A caller that serves the result
            must put ``notes`` in the answer: with sum_rules nothing is refused, so the notes are the only place
            a sum's qualification lives.

    Raises:
        SqlRefused: anything outside the read-only shape, with a plain-language reason.
        ValueError: ``max_rows`` is not positive.
    """
    if max_rows is not None and max_rows < 1:
        raise ValueError(f"max_rows must be positive, got {max_rows!r}")
    tables = {name.casefold(): frozenset(c.casefold() for c in cols) for name, cols in allowed_tables.items()}
    joins = frozenset(frozenset(t.casefold() for t in pair) for pair in declared_joins)
    loose = {
        name.casefold(): frozenset(c.casefold() for c in cols) for name, cols in (non_additive or {}).items()
    }
    across = {
        name.casefold(): {col.casefold(): frozenset(m.casefold() for m in ms) for col, ms in cols.items()}
        for name, cols in (additive or {}).items()
    }

    rules = {name.casefold(): r for name, r in (sum_rules or {}).items()}

    tree = _parse(sql)
    _check_nodes(tree)
    _check_tables(tree, tables)
    scopes = _scopes(tree)
    _check_output_size(tree, scopes)
    used: set[str] = set()
    notes: list[str] = []
    for scope in scopes:
        _check_scope_sources(scope, tables, used)
        _check_columns(scope, tables)
        _check_joins(scope, tables, joins)
        _check_sums(scope, tables, loose, across)
    _check_star_has_a_table(tree)
    # Every catalogued table named anywhere, a CTE no scope reads included, is checked as one more scope.
    _check_pairs({t.name.casefold() for t in tree.find_all(exp.Table)} & set(tables), joins)
    # Every other aggregate of each scope, found before any rewrite: the columns the guard adds beside a figure hold
    # aggregates of their own, which are never qualified again.
    others = {id(scope): _other_aggregates(scope) for scope in scopes} if rules else {}
    asked = _check_output_names(tree) if rules else []
    for scope in scopes:  # after every check: these rewrite the tree the checks read
        notes += _apply_sum_rules(scope, tables, rules)
        notes += _qualify_aggregates(scope, tables, rules, others.get(id(scope), []))
    if isinstance(tree, exp.Select) and len(tree.expressions) > len(asked):
        _refuse_shared_names(asked)
    limit = _apply_limit(tree, max_rows)
    if ordered:
        tree = _total_order(tree)

    generated = _render_guarded_sql(tree)
    _require_single_select(generated)
    _check_as_duckdb_reads_it(generated, tables)
    return GuardedQuery(
        sql=generated,
        tables=frozenset(used),
        limit=limit,
        notes=tuple(dict.fromkeys(notes)),
        columns=frozenset().union(*(tables[name] for name in used)),
    )


def _render_guarded_sql(tree: exp.Query) -> str:
    for node in tree.walk():
        node.comments = None  # the generated SQL carries no caller text outside literals and names
        if isinstance(node, exp.Neg | exp.BitwiseNot) and isinstance(node.this, exp.Neg | exp.BitwiseNot):
            # sqlglot writes "- ~x" as "-~x" and "~ ~x" as "~~x", which DuckDB reads as one operator ("-~", "~~"):
            # brackets keep the two signs apart, so DuckDB reads what was checked (issue #77).
            node.set("this", exp.Paren(this=node.this))
    try:
        return tree.sql(dialect=_DIALECT)
    except (SqlglotError, ValueError, RecursionError) as e:
        # sqlglot's DuckDB writer parses its own templates for some functions (initcap() with no value failed
        # there, issue #72): every failure is the guard's own refusal.
        raise SqlRefused("parse_error", NOT_SQL) from e


# The endings of the columns the guard adds beside a figure (_beside, _count_suppressed), with the _2, _3 it adds on a
# clash. A name of the query's own that ends so could be read as the guard's column (issue #547).
_GUARD_SUFFIXES: Final = ("_without_total_rows", "_values_with_no_number", "_suppressed_rows")
_GUARD_NAME: Final = re.compile(rf".*({'|'.join(_GUARD_SUFFIXES)})(?:_\d+)?", re.IGNORECASE | re.DOTALL)


def _refuse_guard_suffix(name: str) -> None:
    if m := _GUARD_NAME.fullmatch(name):
        suffix = m[1].casefold()
        raise SqlRefused(
            "forbidden_construct",
            f"The column name {name[:_NAME_SHOWN]} ends like a column this server adds beside a figure "
            f"({suffix}), so the two could be mistaken for each other. Choose another name.",
        )


def _check_output_names(tree: exp.Query) -> list[str]:
    """Refuse any defined column name that ends like a column the guard adds beside a figure (at any depth, so
    inner aliases and CTE column lists cannot carry a reserved suffix into the answer via bare columns or SELECT *);
    return the outer select's own names (lower-cased; '' for an unnamed column), before the guard adds any."""
    for alias in tree.find_all(exp.Alias):
        _refuse_guard_suffix(alias.alias)
    for table_alias in tree.find_all(exp.TableAlias):
        for col in table_alias.columns:
            _refuse_guard_suffix(col.name)
    if not isinstance(tree, exp.Select):
        return []
    return [e.alias.casefold() if isinstance(e, exp.Alias) else "" for e in tree.expressions]


def _refuse_shared_names(asked: Sequence[str]) -> None:
    """With columns added beside a figure, two of the query's own columns may not share a name: the added ones are
    named after it, so they couldn't be matched to their figure (issue #547)."""
    named = [a for a in asked if a]
    shared = sorted({a for a in named if named.count(a) > 1})
    if shared:
        raise SqlRefused(
            "forbidden_construct",
            f"Two columns are named {shared[0][:_NAME_SHOWN]}: give each its own name (AS ...), so the columns added "
            "beside each figure can be matched to it.",
        )


def _total_order(tree: exp.Query) -> exp.Query:
    """Make the outer ORDER BY a total order, so ties never come back in a different order on another run.

    No ORDER BY: ``ORDER BY ALL``. An ORDER BY of its own (which may have ties, e.g. ``ORDER BY year`` over many
    places): its keys first, then every output column by position, or, when the select list has a star, every
    input column (``COLUMNS(*)``), which decides every output column. A set operation (UNION, INTERSECT, EXCEPT)
    over a star has output columns that can't be counted here, so it becomes the one input of an outer
    ``SELECT *`` that carries its ORDER BY keys, then ``COLUMNS(*)``, then its LIMIT and OFFSET. The set
    operation itself is unchanged and already checked; the wrapper adds no table, column or function.

    Returns the query to run: ``tree`` itself, changed in place, or the outer query around it.
    """
    order = tree.args.get("order")
    if order is None:
        tree.set("order", exp.Order(expressions=[exp.Ordered(this=exp.var("ALL"), nulls_first=False)]))
        return tree
    if any(isinstance(o.this, exp.Var) and o.this.name.upper() == "ALL" for o in order.expressions):
        return tree  # already total
    selects = tree.selects
    star = exp.Anonymous(this="COLUMNS", expressions=[exp.Star()])
    if any(
        isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
        for e in selects
    ):
        if isinstance(tree, exp.Select):
            order.append("expressions", exp.Ordered(this=star, nulls_first=False))
            return tree
        if any(c.table for c in order.find_all(exp.Column)):
            return (
                tree  # a key such as a.n names one of several inputs; outside, "n" could be another's column
            )
        # A set operation over a star: order its output from outside, by its own keys and then every column.
        limit, offset = tree.args.get("limit"), tree.args.get("offset")
        for key in ("order", "limit", "offset"):
            tree.set(key, None)
        outer = exp.select(exp.Star()).from_(exp.Subquery(this=tree))
        order.append("expressions", exp.Ordered(this=star, nulls_first=False))
        outer.set("order", order)
        outer.set("limit", limit)
        outer.set("offset", offset)
        return outer
    for i in range(1, len(selects) + 1):
        order.append("expressions", exp.Ordered(this=exp.Literal.number(i), nulls_first=False))
    return tree


def _parse(sql: str) -> exp.Query:
    if not sql.strip():
        raise SqlRefused("empty", "The query is empty.")
    try:
        sql.encode("utf-8")
    except UnicodeEncodeError as e:
        # A lone surrogate (a JSON "\\udcff" escape) is not text DuckDB's parser can take (issue #56).
        raise SqlRefused("parse_error", NOT_TEXT) from e
    if len(sql) > MAX_SQL_CHARS:
        raise SqlRefused("too_long", f"The query is longer than {MAX_SQL_CHARS:,} characters. Split it up.")
    _refuse_missing_as(sql)
    _require_single_select(sql)
    try:
        trees = sqlglot.parse(sql, read=_DIALECT)
    except (SqlglotError, ValueError, RecursionError) as e:
        raise SqlRefused("parse_error", NOT_SQL) from e
    statements = [t for t in trees if t is not None]
    if len(statements) != 1:
        raise SqlRefused("multiple_statements", ONE_STATEMENT)
    tree = statements[0]
    if not isinstance(tree, exp.Select | exp.SetOperation):
        raise SqlRefused("not_select", READ_ONLY)
    if sum(1 for _ in tree.walk()) > MAX_AST_NODES:
        raise SqlRefused("too_complex", "The query is too long to check. Split it into smaller questions.")
    return tree


# Words DuckDB's parser reads as a date part after a value (as in INTERVAL 2 weeks), so it refuses them as an output
# name written without AS ("count(*) weeks"); with AS they are ordinary names.
_DATE_PART_WORDS: Final = frozenset(
    {
        "year", "years", "month", "months", "day", "days", "hour", "hours", "minute", "minutes", "second",
        "seconds", "week", "weeks", "quarter", "quarters", "decade", "decades", "century", "centuries",
        "millennium", "millennia", "millisecond", "milliseconds", "microsecond", "microseconds",
    }
)  # fmt: skip
_VALUE_END: Final = frozenset(
    {
        TokenType.R_PAREN,
        TokenType.VAR,
        TokenType.NUMBER,
        TokenType.STRING,
        TokenType.IDENTIFIER,
        TokenType.END,
    }
)
_ALIAS_END: Final = frozenset({TokenType.COMMA, TokenType.FROM})


def _refuse_missing_as(sql: str) -> None:
    """Where DuckDB's parser refuses the query and a date-part word follows a value as if it were an output name
    ("count(*) weeks,"), refuse in words that say to write AS before it. The query is never rewritten: a word that
    belonged to an INTERVAL would silently change its unit."""
    try:
        duckdb.extract_statements(sql)
        return
    except duckdb.Error:
        pass
    except (TypeError, ValueError, UnicodeError):
        return  # text DuckDB can't take at all; _require_single_select gives its answer as before
    try:
        tokens = sqlglot.tokenize(sql, read=_DIALECT)
    except (SqlglotError, ValueError):
        return
    for i, tok in enumerate(tokens):
        if (
            i >= 1
            and tok.token_type == TokenType.VAR
            and tok.text.casefold() in _DATE_PART_WORDS
            and tokens[i - 1].token_type in _VALUE_END
            and (i + 1 == len(tokens) or tokens[i + 1].token_type in _ALIAS_END)
            # Only for the advice's wording: a word just after INTERVAL is its unit, not the name to fix.
            and not any(t.token_type == TokenType.INTERVAL for t in tokens[max(0, i - 4) : i])
        ):
            word = tok.text
            raise SqlRefused(
                "parse_error",
                f"The query is not valid SQL as written: DuckDB reads {word!r} after a value as a unit of time (as "
                f"in INTERVAL 2 {word}), not as a column name. To name a column {word}, write AS before it, as in "
                f"COUNT(*) AS {word}.",
            )


def require_single_select(sql: str) -> None:
    """Raise SqlRefused unless DuckDB's own parser sees exactly one SELECT in ``sql``.

    For SQL that does not go through :func:`guard_sql` at run time (contract quality rules, which the guard
    checked when the contract loaded): a second statement or a write never reaches the engine.
    """
    _require_single_select(sql)


def _require_single_select(sql: str) -> None:
    """DuckDB's own parser must see exactly one SELECT (defence in depth against a misparse)."""
    try:
        statements = duckdb.extract_statements(sql)
    except duckdb.Error as e:
        raise SqlRefused("parse_error", NOT_SQL) from e
    if len(statements) != 1:
        raise SqlRefused("multiple_statements" if statements else "empty", ONE_STATEMENT)
    try:
        kind = statements[0].type
    except ValueError as e:  # a statement type this duckdb build has no enum member for
        raise SqlRefused("not_select", READ_ONLY) from e
    if kind != duckdb.StatementType.SELECT:
        raise SqlRefused("not_select", READ_ONLY)


# What DuckDB's own parse of the SQL that runs may hold (issue #105). sqlglot checks one tree and DuckDB reads the
# text sqlglot writes; where the two disagree (a function sqlglot rewrites into others, two signs DuckDB reads as one
# operator), this re-read refuses, whatever the cause. Each list is fixed and reviewed, in DuckDB's own names.
_DUCKDB_FUNCTIONS: Final = frozenset(
    {
        # aggregates
        "count", "count_star", "count_if", "countif", "sum", "avg", "mean", "min", "max", "median",
        "quantile", "quantile_cont", "quantile_disc", "approx_quantile", "approx_count_distinct",
        "stddev", "stddev_pop", "stddev_samp", "variance", "var_pop", "var_samp", "corr", "covar_pop",
        "covar_samp", "any_value", "arg_max", "arg_min", "argmax", "argmin", "max_by", "min_by",
        "arg_max_null", "arg_min_null", "first", "last", "bool_and", "bool_or", "mode", "kurtosis",
        "kurtosis_pop", "skewness", "regr_slope", "regr_intercept", "regr_r2", "regr_count", "regr_avgx",
        "regr_avgy", "regr_sxx", "regr_syy", "regr_sxy", "fsum", "favg", "sumkahan", "kahan_sum", "product",
        "geomean", "geometric_mean", "entropy", "mad",
        # window
        "row_number", "rank", "dense_rank", "percent_rank", "cume_dist", "ntile", "lag", "lead",
        "first_value", "last_value", "nth_value",
        # numbers
        "abs", "ceil", "ceiling", "floor", "round", "trunc", "sqrt", "cbrt", "exp", "ln", "log", "log2",
        "log10", "sign", "greatest", "least", "coalesce", "nullif", "isnan", "isinf", "isfinite",
        "round_even", "even", "pi", "gcd", "lcm", "factorial", "fdiv", "fmod", "ifnull", "pow", "power",
        "divide",
        # text
        "lower", "upper", "lcase", "ucase", "trim", "ltrim", "rtrim", "length", "len", "char_length",
        "bit_length", "substring", "substr", "replace", "concat", "concat_ws", "left", "right",
        "split_part", "strpos", "instr", "position", "lpad", "rpad", "reverse",
        "starts_with", "ends_with", "suffix", "prefix", "contains", "regexp_matches",
        "regexp_full_match", "regexp_extract", "regexp_replace", "regexp_split_to_array",
        "strip_accents", "string_split", "str_split",
        # dates and times
        "year", "quarter", "month", "week", "weekofyear", "day", "dayofmonth", "dayofweek", "isodow",
        "dayofyear", "hour", "minute", "second", "date_part", "datepart", "date_trunc", "datetrunc",
        "date_diff", "datediff", "date_add", "date_sub", "strftime", "strptime", "try_strptime",
        "current_date", "current_timestamp", "get_current_timestamp", "now", "today",
        "current_localtimestamp", "make_date", "make_timestamp", "last_day", "epoch", "epoch_ms",
        "dayname", "monthname", "yearweek", "isoyear", "century", "decade", "era", "to_years",
        "to_months", "to_days", "age", "time_bucket", "to_timestamp",
        # INTERVAL n <unit>, as DuckDB reads it
        "to_millennia", "to_centuries", "to_decades", "to_quarters", "to_weeks", "to_hours", "to_minutes",
        "to_seconds", "to_milliseconds", "to_microseconds",
        # lists and structs built inline
        "list_value", "struct_pack", "row", "array_length", "list_contains", "array_contains",
        "list_has", "array_has", "array_value",
    }
)  # fmt: skip
# Operators DuckDB's parse names as functions (arithmetic, ||, bitwise, LIKE's ~~ forms, brackets on a list).
_DUCKDB_OPERATORS: Final = frozenset(
    {
        "+", "-", "*", "/", "//", "%", "**", "^", "||", "&", "|", "<<", ">>", "~", "xor", "~~", "!~~",
        "~~*", "!~~*", "~~~", "!~~~", "array_extract", "array_slice", "list_extract", "list_slice",
        "struct_extract", "struct_extract_at", "like_escape", "not_like_escape", "ilike_escape",
        "not_ilike_escape",
    }
)  # fmt: skip
# Expression classes, and the table references a FROM may hold (a catalogued table, a WITH part or a subquery).
_DUCKDB_CLASSES: Final = frozenset(
    {
        "CONSTANT", "COLUMN_REF", "FUNCTION", "WINDOW", "SUBQUERY", "COMPARISON", "CONJUNCTION", "OPERATOR",
        "CASE", "CAST", "BETWEEN", "STAR", "TYPE",
    }
)  # fmt: skip
_DUCKDB_TABLE_REFS: Final = frozenset({"BASE_TABLE", "JOIN", "SUBQUERY", "EMPTY"})
_DUCKDB_NOT_TABLES: Final = frozenset(
    {"TABLE_FUNCTION", "EXPRESSION_LIST", "PIVOT", "SHOW_REF", "COLUMN_DATA", "DELIM_GET"}
)
NOT_AS_CHECKED = (
    "The query was not run: DuckDB, the engine that runs it, would read part of it differently from how it was "
    "checked. Write that part more simply (plain functions and brackets around each sign), or split the question up."
)

TABLES_ONLY = "Only catalogued tables can be read: table functions and file or web reads are not allowed."

_reader = threading.local()


def _duckdb_reading(sql: str) -> dict[str, object]:
    """DuckDB's own parse of ``sql`` (json_serialize_sql), on a connection of this thread's that reads no file."""
    con = getattr(_reader, "con", None)
    if con is None:
        con = duckdb.connect(":memory:")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        _reader.con = con
    row = con.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()
    doc: dict[str, object] = json.loads(row[0]) if row else {"error": True}
    return doc


def _cte_names(cur: dict[str, object]) -> frozenset[str]:
    cte_map = cur.get("cte_map")
    if isinstance(cte_map, dict) and isinstance(cte_map.get("map"), list):
        return frozenset(
            str(item.get("key", "")).casefold() for item in cte_map["map"] if isinstance(item, dict)
        )
    return frozenset()


def _scoped(node: object, ctes: frozenset[str]) -> Iterator[tuple[dict[str, object], frozenset[str]]]:
    """Every dict in DuckDB's tree, with the WITH names visible at it: iterative so deep operator chains never hit
    Python's recursion limit."""
    stack: list[tuple[object, frozenset[str]]] = [(node, ctes)]
    while stack:
        cur, cur_ctes = stack.pop()
        if isinstance(cur, dict):
            cur_ctes = cur_ctes | _cte_names(cur)
            yield cur, cur_ctes
            children: Iterable[object] = cur.values()
        elif isinstance(cur, list):
            children = cur
        else:
            continue
        stack.extend((v, cur_ctes) for v in children if isinstance(v, (dict, list)))


def _table_leaves(ref: object) -> Iterator[object]:
    stack: list[object] = [ref]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict) and cur.get("type") == "JOIN":
            stack.append(cur.get("right"))
            stack.append(cur.get("left"))
        else:
            yield cur


def _check_duckdb_from_table(from_table: object) -> None:
    for leaf in _table_leaves(from_table):
        leaf_kind = leaf.get("type") if isinstance(leaf, dict) else None
        if leaf_kind in _DUCKDB_NOT_TABLES:
            raise SqlRefused("table_function", TABLES_ONLY)
        if leaf_kind not in _DUCKDB_TABLE_REFS:
            raise SqlRefused("forbidden_construct", NOT_AS_CHECKED)


def _check_duckdb_ref(
    d: dict[str, object], ctes: frozenset[str], tables: Mapping[str, frozenset[str]]
) -> None:
    if d.get("type") == "BASE_TABLE":
        name = str(d.get("table_name", "")).casefold()
        if d.get("schema_name") or d.get("catalog_name") or (name not in tables and name not in ctes):
            raise SqlRefused("forbidden_construct", NOT_AS_CHECKED)
    if d.get("class") in ("FUNCTION", "WINDOW"):
        name = str(d.get("function_name", "")).casefold()
        if d.get("schema") or d.get("catalog") or name not in _DUCKDB_FUNCTIONS | _DUCKDB_OPERATORS:
            raise SqlRefused("forbidden_function", NOT_AS_CHECKED)


def _check_duckdb_node(
    d: dict[str, object], ctes: frozenset[str], tables: Mapping[str, frozenset[str]]
) -> None:
    cls, kind = d.get("class"), d.get("type")
    if isinstance(cls, str) and cls not in _DUCKDB_CLASSES:
        raise SqlRefused("forbidden_construct", NOT_AS_CHECKED)
    if isinstance(kind, str) and kind.endswith("_NODE") and kind not in ("SELECT_NODE", "SET_OPERATION_NODE"):
        raise SqlRefused("forbidden_construct", NOT_AS_CHECKED)
    if d.get("sample") is not None:
        raise SqlRefused("forbidden_construct", NOT_AS_CHECKED)
    if kind in _DUCKDB_NOT_TABLES:
        raise SqlRefused("table_function", TABLES_ONLY)
    if "from_table" in d:
        _check_duckdb_from_table(d["from_table"])
    _check_duckdb_ref(d, ctes, tables)


def _check_as_duckdb_reads_it(sql: str, tables: Mapping[str, frozenset[str]]) -> None:
    """Refuse unless DuckDB's own parse of the SQL that runs reads only catalogued tables, the query's WITH parts and
    subqueries (never a table function, a VALUES list or a schema-qualified name), and calls only reviewed functions
    and operators (issue #105). It is checked on DuckDB's tree, not sqlglot's, so a rewrite or a misreading between
    the two (issues #71, #77, #171) is refused rather than run."""
    try:
        doc = _duckdb_reading(sql)
    except duckdb.Error as e:
        raise SqlRefused("parse_error", NOT_SQL) from e
    except RecursionError as e:
        raise SqlRefused(
            "too_complex", "This query is too deeply nested to check safely. Simplify it."
        ) from e
    statements = doc.get("statements")
    if doc.get("error") or not isinstance(statements, list) or len(statements) != 1:
        raise SqlRefused("parse_error", NOT_SQL)
    root = statements[0].get("node") if isinstance(statements[0], dict) else None
    if not isinstance(root, dict) or root.get("type") not in ("SELECT_NODE", "SET_OPERATION_NODE"):
        raise SqlRefused("not_select", READ_ONLY)
    for d, ctes in _scoped(root, frozenset()):
        _check_duckdb_node(d, ctes, tables)


def _function_name(node: exp.Expr) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name)
    if isinstance(node, exp.Func):
        return node.sql_name().lower()
    return node.key


# Statement words never used as a bare name (SELECT 1 COPY parses as an alias named copy): refused so the query
# that runs never even reads like a write, attach or install. A quoted name ("update") is an ordinary name: it is
# regenerated quoted, so it can't read as a statement.
_STATEMENT_WORDS = frozenset(
    {"copy", "drop", "attach", "detach", "install", "load", "pragma", "export", "import", "call", "insert",
     "update", "delete", "create", "alter"}
)  # fmt: skip

# Function names never used as a bare alias, window or WITH name (FROM deaths read_csv('x') parses as a table alias
# named read_csv with a column alias x): refused so the query that runs never even reads like a file read, a table
# function or a setting. It is a reviewed, fixed list, so a DuckDB upgrade never changes what query_sql accepts on its
# own. It holds every table function DuckDB 2.0.1 lists (a test fails when an installed DuckDB lists one that is
# neither here nor reviewed as an ordinary word), the readers of the extensions named below, and scalar functions
# that read settings, variables or the environment. Readers of other extensions are not listed: such a name still
# passes as an alias, which reads nothing, and harden() stops extensions from loading at all. Ordinary words that are
# also table functions (range, repeat, summary, checkpoint), and table macros and pragmas (version, show, histogram),
# stay usable names. A quoted name ("glob") is an ordinary name: it is regenerated quoted, so it can't read as a call.
_FUNCTION_NAMES: Final = frozenset(
    {  # DuckDB 2.0.1 table functions (duckdb_* and pragma_* come under _FUNCTION_PREFIXES)
     "add_grammar_extension", "arrow_scan", "arrow_scan_dumb", "create_external_resource",
     "deregister_external_resource", "destroy_external_resource", "disable_logging", "disable_profiling",
     "enable_logging", "enable_profiling", "force_checkpoint", "generate_series", "glob", "icu_calendar_names",
     "json_each", "json_execute_serialized_sql", "json_tree", "pandas_scan", "parquet_bloom_probe",
     "parquet_file_metadata", "parquet_full_metadata", "parquet_kv_metadata", "parquet_metadata",
     "parquet_page_index", "parquet_scan", "parquet_schema", "pg_timezone_names", "python_arrow_scan",
     "python_map_function", "query", "query_table", "read_blob", "read_csv", "read_csv_auto", "read_duckdb",
     "read_json", "read_json_auto", "read_json_objects", "read_json_objects_auto", "read_ndjson", "read_ndjson_auto",
     "read_ndjson_objects", "read_parquet", "read_single_csv_file", "read_single_json_file",
     "read_single_parquet_file", "read_text", "register_external_resource", "register_external_resource_type",
     "remove_grammar_extension", "repeat_row", "seq_scan", "sniff_csv", "test_all_types", "test_vector_types",
     "truncate_duckdb_logs", "unnest", "which_secret",
     # readers of the excel, spatial, sqlite, postgres, mysql, delta, iceberg and http extensions
     "read_xlsx", "st_read", "st_readosm", "st_read_meta", "st_readshp", "sqlite_scan", "sqlite_attach",
     "sqlite_query", "postgres_scan", "postgres_attach", "postgres_query", "postgres_execute", "mysql_scan",
     "mysql_attach", "mysql_query", "mysql_execute", "delta_scan", "iceberg_scan", "iceberg_metadata",
     "iceberg_snapshots", "http_get", "http_post", "http_head",
     # scalar functions that read settings, variables or the environment, or load code
     "getenv", "getvariable", "set_variable", "current_setting", "load_extension"}
)  # fmt: skip
# Families whose names are never ordinary words: DuckDB's catalogue and settings, pragmas, and ducklake.
_FUNCTION_PREFIXES: Final = ("duckdb_", "pragma_", "ducklake_")
_NAME_SHOWN: Final = 40  # a refusal repeats at most this many characters of a name


def _looks_like_function(name: str) -> bool:
    key = name.casefold()
    return key in _FUNCTION_NAMES or key.startswith(_FUNCTION_PREFIXES)


def _is_definition(node: exp.Identifier) -> bool:
    """The identifier is a name the query gives, not a column reference: a column alias, a table alias (or its column
    list), a WITH name, or a named window, both where it is defined (WINDOW w AS (...)) and where it is used (OVER w,
    OVER (w)). An Identifier sits directly under an Alias or a Window only as such a name: the aliased expression and
    the window's columns are Column nodes."""
    return isinstance(node.parent, exp.TableAlias | exp.Alias | exp.Window)


def _check_name(node: exp.Identifier) -> None:
    """A bare name may not read like a statement or, where the query gives it as a name, like a function."""
    if node.args.get("quoted"):
        return  # a quoted name stays quoted in the SQL that runs
    name = str(node.name)
    if name.casefold() in _STATEMENT_WORDS:  # one of a few short words, so the message stays short
        raise SqlRefused(
            "forbidden_construct",
            f"{name} can't be used as a name here: choose another name for the column or table.",
        )
    if _is_definition(node) and _looks_like_function(name):
        shown = name[:_NAME_SHOWN]
        raise SqlRefused(
            "forbidden_construct",
            f"{shown} looks like the name of a function, so it can't name a column, table, window or WITH part: "
            f'choose another name, or put it in double quotes ("{shown}").',
        )


def _check_nodes(tree: exp.Expr) -> None:
    """Fail closed: every node is known structure or an allowlisted function."""
    for node in tree.walk():
        if isinstance(node, exp.Identifier):
            _check_name(node)
        if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
            raise SqlRefused("table_function", TABLES_ONLY)
        if isinstance(node, exp.Fetch | exp.LimitOptions):
            raise SqlRefused("bad_limit", "Use a plain LIMIT with a whole number of rows.")
        if isinstance(node, exp.Placeholder | exp.Parameter):
            raise SqlRefused(
                "parameter", "Write values into the query itself: parameters like ? or $1 are not used."
            )
        if isinstance(node, exp.Star) and isinstance(node.parent, exp.Neg | exp.BitwiseNot | exp.Not):
            # A sign on * names no column, and sqlglot writes "- *" back as "-*", which DuckDB reads as one
            # unknown operator (found by fuzz_sql_guard).
            raise SqlRefused("parse_error", NOT_SQL)
        if isinstance(node, exp.Var):
            if isinstance(node.parent, _VAR_PARENTS):
                continue
            raise SqlRefused("forbidden_construct", f"This is not supported here: {node.name[:40]}.")
        if isinstance(node, _UNBOUNDED_CLASSES) or (
            isinstance(node, exp.Anonymous) and str(node.name).casefold() in _UNBOUNDED_NAMES
        ):
            raise SqlRefused("too_large", _UNBOUNDED_MESSAGE)
        if isinstance(node, _SLOW_CLASSES):
            raise SqlRefused("slow_function", _SLOW_MESSAGE)
        _check_rewritten(node)
        if isinstance(node, exp.Anonymous):
            if str(node.name).casefold() in _ANONYMOUS_FUNCTIONS:
                continue
            raise SqlRefused(
                "forbidden_function", f"The function {_function_name(node)}() is not allowed here."
            )
        if isinstance(node, _ALLOWED):
            if isinstance(node, exp.Select | exp.SetOperation):
                _check_clauses(node)
            continue
        if isinstance(node, exp.Func):
            raise SqlRefused(
                "forbidden_function", f"The function {_function_name(node)}() is not allowed here."
            )
        if isinstance(node, exp.Into):
            raise SqlRefused("not_select", READ_ONLY)
        raise SqlRefused(
            "forbidden_construct", f"This part of the query is not supported: {node.key.upper()}."
        )


# What sqlglot's DuckDB writer turns into other functions (issue #71): length(x, y) into typeof and octet_length,
# current_date(x) and current_timestamp(x) into AT TIME ZONE (timezone). Refused here with the plain form, before the
# check of what DuckDB reads (_check_as_duckdb_reads_it) would refuse them by the names the query never wrote.
_NO_ARGUMENTS: Final = _classes("CurrentDate", "CurrentTimestamp")
_ONE_ARGUMENT: Final = _classes("Length")
# A name DuckDB reads without quotes: letters, digits, _ and $, not starting with a digit or $.
_BARE_NAME: Final = re.compile(r"[^\W\d][\w$]*")


def _check_rewritten(node: exp.Expr) -> None:
    """Refuse the calls sqlglot would write as functions nobody reviewed, and names DuckDB would read as operators."""
    if isinstance(node, _NO_ARGUMENTS) and any(v not in (None, [], False) for v in node.args.values()):
        name = "current_date (or today())" if isinstance(node, exp.CurrentDate) else "current_timestamp"
        raise SqlRefused(
            "forbidden_function", f"{name} takes no value here: write it on its own, with nothing in it."
        )
    if isinstance(node, _ONE_ARGUMENT) and any(
        v not in (None, [], False) for k, v in node.args.items() if k != "this"
    ):
        raise SqlRefused(
            "forbidden_function", "length() (or len, char_length) takes one value here, as in length(state)."
        )
    if (
        isinstance(node, exp.Identifier)
        and not node.args.get("quoted")
        and not _BARE_NAME.fullmatch(node.name)
    ):
        # sqlglot read "-////x" as a negated column named "//", written back as "-// //x", which DuckDB reads as one
        # operator "-//" (issue #171).
        shown = node.name[:_NAME_SHOWN]
        raise SqlRefused(
            "parse_error",
            f"The query is not valid SQL: {shown} is not a name. Check the query for a stray symbol, or put a name "
            "that has symbols in it in double quotes.",
        )


def _string_literal_length(node: exp.Expr | None) -> int | None:
    if isinstance(node, exp.Literal) and node.is_string:
        return len(node.name)
    return None


def _factor(node: exp.Expr) -> int:
    """How many times larger than its input text a replace or regexp_replace can make it."""
    replacement = _string_literal_length(node.args.get("replacement"))
    if replacement is None:
        raise SqlRefused(
            "too_large",
            "In replace() and regexp_replace(), write the replacement as quoted text, such as ' ' or '-'.",
        )
    search = _string_literal_length(node.expression)
    if isinstance(node, exp.Replace) and search:
        return max(1, -(-replacement // search))  # each match of the search text becomes the replacement
    return replacement + 1  # a pattern can match between every pair of characters


# Functions that turn one text into a list: n characters can become n entries of about 16 bytes each.
_SPLITTERS: Final = frozenset({"regexp_split_to_array", "string_split", "str_split"})
SPLIT_GROWTH: Final = 16


def _is_splitter(node: exp.Expr) -> bool:
    split = getattr(exp, "Split", None)
    return (isinstance(split, type) and isinstance(node, split)) or (
        isinstance(node, exp.Anonymous) and str(node.name).casefold() in _SPLITTERS
    )


# After ConcatWs, a Concat. PropertyEQ is a struct's field, and its key is part of the struct's text.
_JOINING: Final = (
    exp.ConcatWs, exp.PropertyEQ, exp.DPipe, exp.Concat, exp.Array, exp.Struct, exp.Tuple,
)  # fmt: skip


def _joined_size(node: exp.Expr, children: list[float]) -> float:
    if isinstance(node, exp.ConcatWs):
        separator, *values = children or [0]
        return sum(values) + separator * max(0, len(values) - 1)
    if isinstance(node, exp.PropertyEQ):
        return len(node.this.name) / MAX_PAD_LENGTH + (children[-1] if children else 0)
    return sum(children)


def _node_size(node: exp.Expr, children: list[float], column_size: float) -> float:
    """How large one node's value can be, in units of the largest value a table cell holds, from its children's.

    A cell is 1, a padded string is at least 1, text written in the query is its length in units of
    MAX_PAD_LENGTH characters, and any other constant 0. Joining values (||, concat, concat_ws, lists, structs)
    adds their sizes; replace, regexp_replace (on at least 1 unit so constant or padded inputs cannot multiply by
    0) and the splitters multiply; every other node is no larger than its largest input.
    """
    if isinstance(node, exp.Column | exp.Star):
        return column_size
    if isinstance(node, exp.Literal):  # other ways to write text ($$...$$, E'...') are refused
        return len(node.name) / MAX_PAD_LENGTH if node.is_string else 0
    if isinstance(node, exp.Pad):
        return max(1, max(children, default=0))
    if isinstance(node, _JOINING):
        return _joined_size(node, children)
    if isinstance(node, exp.Replace | exp.RegexpReplace):
        return max(1, children[0]) * _factor(node) if children else 0
    if _is_splitter(node):
        return (children[0] if children else 0) * SPLIT_GROWTH
    return max(children, default=0)


def _check_shape(node: exp.Expr) -> None:
    """Refuse the constructs that grow without a bound the size model can see."""
    if isinstance(node, exp.With) and node.args.get("recursive"):
        raise SqlRefused(
            "too_large",
            "Recursive WITH queries are not allowed here, because they can grow without limit. Ask for the "
            "rows you need directly, with WHERE and GROUP BY.",
        )
    if isinstance(node, exp.Pad):
        length = _literal_int(node.expression)
        if length is None or length > MAX_PAD_LENGTH:
            raise SqlRefused(
                "too_large",
                f"lpad and rpad can make text at most {MAX_PAD_LENGTH:,} characters long here: give the "
                f"length as a whole number up to {MAX_PAD_LENGTH:,}.",
            )
    if isinstance(node, exp.Array | exp.Struct):
        # ARRAY(SELECT ...) and [(SELECT ...)] gather a whole column into one list, as array_agg does.
        values = (v.expression if isinstance(v, exp.PropertyEQ) else v for v in node.expressions)
        if any(isinstance(v, exp.Query | exp.Subquery) for v in values):
            raise SqlRefused("too_large", _UNBOUNDED_MESSAGE)
    if isinstance(node, exp.Min | exp.Max | exp.ArgMax | exp.ArgMin) and node.args.get("count") is not None:
        raise SqlRefused("too_large", _UNBOUNDED_MESSAGE)  # max(x, n) returns a list of the n largest values
    if isinstance(node, exp.TimeToStr):
        _check_format(node.args.get("format"))


def _check_format(fmt: exp.Expr | None) -> None:
    length = _string_literal_length(fmt)
    if length is None or length > MAX_FORMAT_LENGTH:
        raise SqlRefused(
            "too_large",
            "In strftime(), write the format as quoted text of at most "
            f"{MAX_FORMAT_LENGTH} characters, such as '%Y-%m-%d'.",
        )


def _alias_sizes(
    scope: Scope, measure: Callable[[exp.Expr, Scope, Mapping[str, float]], None], size: Mapping[int, float]
) -> dict[str, float]:
    """The size of each output alias of a SELECT, measured in order: a later expression may reuse an earlier one."""
    aliases: dict[str, float] = {}
    for e in scope.expression.expressions if isinstance(scope.expression, exp.Select) else []:
        measure(e, scope, aliases)
        if isinstance(e, exp.Alias):
            aliases[e.alias.casefold()] = size[id(e)]
    return aliases


def _alias_size(node: exp.Expr, aliases: Mapping[str, float]) -> float:
    if isinstance(node, exp.Column) and not node.table:
        return aliases.get(node.name.casefold(), 0)
    return 0


def _check_output_size(tree: exp.Expr, scopes: list[Scope]) -> None:
    """Bound how large a value the query can build, before it runs (issue #74).

    DuckDB's memory limit doesn't count a string one function call builds, and an interrupt can't stop that
    call, so the guard refuses what could grow without limit: a recursive WITH, which can repeat any step;
    lpad/rpad with a length that isn't a whole number up to MAX_PAD_LENGTH; a list built from a subquery
    (ARRAY(SELECT ...)) or by max/min/arg_max with a count, which gather a whole column as array_agg does; and
    strftime with a format that isn't quoted text of at most MAX_FORMAT_LENGTH characters.

    Every other value is sized per expression, bottom-up (:func:`_node_size`): a cell is 1, joining values adds
    their sizes, replace and splitting multiply. A column read from a CTE or a derived table carries the size of
    that query's largest output, so growth through a chain of CTEs is counted. Any value larger than MAX_GROWTH is
    refused. Separate output columns and conditions don't multiply each other: the largest one counts.

    The real ceiling for one value is MAX_PAD_LENGTH x MAX_GROWTH characters (256,000, and under one unit of the
    query's own short text more), because lpad/rpad can turn
    a one-character cell into MAX_PAD_LENGTH characters before it is joined. The OS-level memory limit and hard
    kill of a child process are the second layer (#64).
    """
    for node in tree.walk():
        _check_shape(node)
    size: dict[int, float] = {}
    by_expression = {id(scope.expression): scope for scope in scopes}

    def _output(scope: Scope) -> float:
        key = id(scope.expression)
        if key not in size:
            aliases = _alias_sizes(scope, _measure, size)
            _measure(scope.expression, scope, aliases)
        return size[key]

    def _derived(scope: Scope | None, qualifier: str = "") -> float:
        """The size of a column read from the CTEs and derived tables in reach (1 for a catalogued table)."""
        found: float = 1
        while scope is not None:
            for name, (_node, source) in scope.selected_sources.items():
                if isinstance(source, Scope) and (not qualifier or name.casefold() == qualifier):
                    found = max(found, _output(source))
            # Only a subquery can name its outer query's columns; a CTE or derived table can't.
            scope = scope.parent if scope.is_subquery else None
        return found

    def _in_scope(root: exp.Expr) -> list[exp.Expr]:
        """The nodes under root in pre-order, stopping at (but including) each nested query's own node."""
        found: list[exp.Expr] = []
        stack = [root]
        while stack:
            node = stack.pop()
            found.append(node)
            if node is root or id(node) not in by_expression:
                stack.extend(node.iter_expressions())
        return found

    def _measure(root: exp.Expr, scope: Scope | None, aliases: Mapping[str, float]) -> None:
        for node in reversed(_in_scope(root)):  # children before parents
            if id(node) in size:
                continue
            inner = by_expression.get(id(node))
            if inner is not None and inner is not scope:
                _output(inner)
                continue
            column_size: float = 1
            if isinstance(node, exp.Column | exp.Star):
                column_size = _derived(scope, node.table.casefold() if isinstance(node, exp.Column) else "")
                column_size = max(column_size, _alias_size(node, aliases))
            if inner is not None and isinstance(node, exp.Select):
                value = max((size[id(e)] for e in node.expressions), default=0)
            else:
                value = _node_size(node, [size[id(c)] for c in node.iter_expressions()], column_size)
            if value >= MAX_GROWTH + 1:  # a fraction over is a separator or two, not growth
                raise SqlRefused("too_large", TOO_LARGE)
            size[id(node)] = value

    for scope in scopes:
        _output(scope)
    _measure(tree, by_expression.get(id(tree)), {})


def _check_clauses(node: exp.Expr) -> None:
    used = {k for k, v in node.args.items() if v not in (None, [], False)}
    extra = used - _SELECT_CLAUSES
    if "into" in extra:
        raise SqlRefused("not_select", READ_ONLY)
    if extra:
        raise SqlRefused(
            "forbidden_construct",
            f"This part of the query is not supported: {', '.join(sorted(extra)).upper()}.",
        )


def _check_tables(tree: exp.Expr, tables: Mapping[str, frozenset[str]]) -> None:
    """Every table reference is a catalogued table or a CTE of the query, written plainly."""
    ctes = {cte.alias_or_name.casefold() for cte in tree.find_all(exp.CTE)}
    shadowing = ctes & set(tables)
    if shadowing:
        raise SqlRefused(
            "forbidden_construct",
            f"A WITH name can't reuse the table name {sorted(shadowing)[0]}: choose another name.",
        )
    for table in tree.find_all(exp.Table):
        extra = {k for k, v in table.args.items() if v not in (None, [], False)} - _TABLE_CLAUSES
        if table.args.get("db") or table.args.get("catalog"):
            raise SqlRefused("unknown_table", f"Name the table on its own, without a schema: {table.name}.")
        if extra:
            raise SqlRefused(
                "forbidden_construct",
                f"Read the table {table.name} as it is (no sampling, pivots or options).",
            )
        name = table.name.casefold()
        if name not in tables and name not in ctes:
            raise SqlRefused("unknown_table", f"There is no catalogued table named {table.name}.")


def _scopes(tree: exp.Expr) -> list[Scope]:
    """Every scope of the query, with its sources resolved here: sqlglot works them out lazily, and two sources
    sharing one name fail there (OptimizeError, issue #57), which must be the guard's own refusal."""
    try:
        scopes = list(traverse_scope(tree))
        for scope in scopes:
            _ = scope.selected_sources
    except OptimizeError as e:
        if str(e).startswith("Alias already used"):
            raise SqlRefused("forbidden_construct", SHARED_NAME) from e
        raise SqlRefused("parse_error", UNCHECKABLE) from e
    except (SqlglotError, ValueError, RecursionError) as e:
        raise SqlRefused("parse_error", UNCHECKABLE) from e
    return scopes


def _check_scope_sources(scope: Scope, tables: Mapping[str, frozenset[str]], used: set[str]) -> None:
    for _node, source in scope.selected_sources.values():
        if isinstance(source, exp.Table):
            name = source.name.casefold()
            if name not in tables:  # a CTE name used outside the WITH that defines it
                raise SqlRefused("unknown_table", f"There is no catalogued table named {source.name}.")
            used.add(name)


def _resolve_qualifier(scope: Scope | None, qualifier: str) -> exp.Table | Scope | None:
    """The source a ``qualifier.column`` names, looking outward for correlated subqueries."""
    wanted = qualifier.casefold()
    while scope is not None:
        for name, (_node, source) in scope.selected_sources.items():
            if name.casefold() == wanted:
                return source
        scope = scope.parent
    return None


def _output_aliases(scope: Scope) -> set[str]:
    select = scope.expression
    if not isinstance(select, exp.Select):
        return set()
    return {p.alias.casefold() for p in select.expressions if isinstance(p, exp.Alias)}


def _unqualified_known(scope: Scope, name: str, tables: Mapping[str, frozenset[str]]) -> bool:
    """False only when the column is certainly unknown: every source in reach is a catalogued table
    and none of them, nor an output alias, has that name."""
    current: Scope | None = scope
    while current is not None:
        if name in _output_aliases(current):
            return True
        sources = [source for _node, source in current.selected_sources.values()]
        if any(not isinstance(s, exp.Table) for s in sources):
            return True  # a derived table or CTE: its columns are not resolved here
        if any(
            name in tables.get(s.name.casefold(), frozenset()) for s in sources if isinstance(s, exp.Table)
        ):
            return True
        current = current.parent
    return False


def _columns_in_reach(scope: Scope, tables: Mapping[str, frozenset[str]]) -> frozenset[str]:
    """The columns of the catalogued tables this query reads, in this scope and the scopes around it, so a hint
    never points at another table's column."""
    out: set[str] = set()
    current: Scope | None = scope
    while current is not None:
        for _node, source in current.selected_sources.values():
            if isinstance(source, exp.Table):
                out |= tables.get(source.name.casefold(), frozenset())
        current = current.parent
    return frozenset(out)


def _closest(name: str, known: frozenset[str]) -> str:
    """The table's own columns closest to a name that isn't one ("mmwr_year" -> "year"), as a hint."""
    folded = name.casefold()
    close = difflib.get_close_matches(folded, sorted(known), n=3, cutoff=0.6)
    close += [c for c in sorted(known) if c not in close and (c in folded or folded in c)][: 3 - len(close)]
    return f" Columns with a close name: {', '.join(close)}." if close else ""


def _check_columns(scope: Scope, tables: Mapping[str, frozenset[str]]) -> None:
    # Deliberately not resolved inside CTEs and derived tables: DuckDB judges those, and _missing_column words it (#1075).
    if isinstance(scope.expression, exp.SetOperation):
        return  # ORDER BY of a set operation names its output columns
    stars = [c for c in scope.stars if isinstance(c, exp.Column)]
    for column in [*scope.columns, *stars]:
        if column.find_ancestor(exp.Select, exp.SetOperation) is not scope.expression:
            continue  # inside a subquery: checked in that subquery's own scope
        qualifier = column.table
        if qualifier:
            source = _resolve_qualifier(scope, qualifier)
            if source is None:
                raise SqlRefused(
                    "unknown_column", f"There is no table or alias named {qualifier} in this query."
                )
            if isinstance(column.this, exp.Star) or not isinstance(source, exp.Table):
                continue
            known = tables.get(source.name.casefold(), frozenset())
            if column.name.casefold() not in known:
                raise SqlRefused(
                    "unknown_column",
                    f"The table {source.name} has no column named {column.name}.{_closest(column.name, known)}",
                )
            continue
        if isinstance(column.this, exp.Star):
            continue
        _refuse_whole_row(scope, column.name)
        if not _unqualified_known(scope, column.name.casefold(), tables):
            known = _columns_in_reach(scope, tables)
            raise SqlRefused(
                "unknown_column",
                f"There is no column named {column.name} in the tables this query reads."
                + _closest(column.name, known),
            )


def _refuse_whole_row(scope: Scope | None, name: str) -> None:
    """A CTE's or derived table's own name used as a value is the whole row, column names included, which the size
    check can't bound."""
    wanted = name.casefold()
    while scope is not None:
        if any(
            _is_whole_row(alias, source, wanted) for alias, (_n, source) in scope.selected_sources.items()
        ):
            raise SqlRefused(
                "too_large",
                f"{name} names a whole row here, which can't be used as one value. Name the columns you need.",
            )
        scope = scope.parent


def _is_whole_row(alias: str, source: object, wanted: str) -> bool:
    if (
        alias.casefold() != wanted
        or not isinstance(source, Scope)
        or not isinstance(source.expression, exp.Query)
    ):
        return False
    return wanted not in (n.casefold() for n in source.expression.named_selects)


def _check_star_has_a_table(tree: exp.Expr) -> None:
    """A * in a SELECT with no FROM has nothing to show (issue #1076): "SELECT * FRO" reads FRO as a name for the *."""
    for star in tree.find_all(exp.Star):
        if isinstance(star.parent, exp.Count | exp.Column):
            continue  # count(*) names no column; t.* is checked with the columns
        select = star.find_ancestor(exp.Select)
        if select is not None and not select.args.get("from_"):
            raise SqlRefused(
                "no_table",
                "This query names no table, so * has no columns to show. Add FROM and the source_id of the table "
                "to read after the *.",
            )


def _reachable(
    scope: Scope, tables: Mapping[str, frozenset[str]], seen: frozenset[int] = frozenset()
) -> set[str]:
    """Every catalogued table a scope reads, through its CTEs, derived tables and subqueries."""
    if id(scope) in seen:  # a recursive CTE refers to itself
        return set()
    seen = seen | {id(scope)}
    found: set[str] = set()
    for _node, source in scope.selected_sources.values():
        if isinstance(source, exp.Table):
            if source.name.casefold() in tables:
                found.add(source.name.casefold())
        else:
            found |= _reachable(source, tables, seen)
    for child in (*scope.subquery_scopes, *scope.set_operation_scopes):
        found |= _reachable(child, tables, seen)
    return found


def _check_joins(
    scope: Scope, tables: Mapping[str, frozenset[str]], joins: frozenset[frozenset[str]]
) -> None:
    """Rows of two different catalogued tables are combined only when the pair is declared.

    Checked for every scope: each SELECT, each branch of a UNION, INTERSECT or EXCEPT, every subquery and every
    CTE. Every catalogued table a scope reaches, through its sources, subqueries and set-operation branches,
    must be declared joinable with every other one it reaches. Stacking rows with UNION ALL and adding them up
    in an outer GROUP BY combines two tables just as a join does (issue #74), so set operations get no
    exemption.
    """
    _check_pairs(_reachable(scope, tables), joins)


def _check_pairs(names: Iterable[str], joins: frozenset[frozenset[str]]) -> None:
    """Refuse when two different tables among ``names`` are not a declared pair."""
    reached = sorted(names)
    for i, a in enumerate(reached):
        for b in reached[i + 1 :]:
            if frozenset({a, b}) not in joins:
                raise SqlRefused(
                    "undeclared_join",
                    f"The tables {a} and {b} can't be combined: their contracts don't declare a join "
                    "between them, so rows may not line up. Query each one on its own.",
                )


# Aggregates that add values up. Other aggregates (count, avg, min, max) don't add a column's values together; they
# are qualified by _qualify_aggregates.
_SUM_FUNCTIONS: Final = frozenset({"fsum", "sumkahan", "kahan_sum"})


def _bare(node: exp.Expr) -> exp.Expr:
    while isinstance(node, exp.Lower | exp.Upper | exp.Trim | exp.Paren):
        node = node.this
    return node


def _conjuncts(node: exp.Expr) -> Iterator[exp.Expr]:
    node = node.unnest()
    if isinstance(node, exp.And):
        yield from _conjuncts(node.left)
        yield from _conjuncts(node.right)
    else:
        yield node


def pinned_columns(condition: exp.Expr | None) -> frozenset[tuple[str, str]]:
    """(qualifier, column) pairs a condition fixes to one value, both casefolded ('' when unqualified).

    A column is pinned by `column = 'literal'` (the column may be wrapped in lower, upper or trim) or by
    `column IN (...)` whose literals are one label spelled several ways (registry.label_key: case, edge
    spaces and dots, e.g. 'US RESIDENTS' and 'U.S. RESIDENTS'), joined by AND. Anything under OR or NOT, or a
    comparison with several different values, pins nothing. The metric compiler (registry.filter_pins) and
    query_sql both use this one rule.
    """
    pinned: set[tuple[str, str]] = set()
    if condition is None:
        return frozenset()
    for c in _conjuncts(condition):
        if isinstance(c, exp.EQ):
            pair = [_bare(c.left), _bare(c.right)]
        elif isinstance(c, exp.In) and c.expressions and not c.args.get("query"):
            values = c.expressions
            if not all(isinstance(v, exp.Literal) for v in values):
                continue
            if len({label_key(v.name) for v in values}) != 1:
                continue
            pair = [_bare(c.this), values[0]]
        else:
            continue
        cols = [x for x in pair if isinstance(x, exp.Column)]
        if len(cols) == 1 and any(isinstance(x, exp.Literal) for x in pair):
            pinned.add((cols[0].table.casefold(), cols[0].name.casefold()))
    return frozenset(pinned)


def _is_sum(node: exp.Expr) -> bool:
    return isinstance(node, exp.Sum) or (
        isinstance(node, exp.Anonymous) and str(node.name).casefold() in _SUM_FUNCTIONS
    )


def _grouped_columns(select: exp.Select) -> set[tuple[str, str]]:
    """(qualifier, column) pairs a SELECT groups by: by column, output alias, position or GROUP BY ALL."""
    group = select.args.get("group")
    if group is None:
        return set()
    outputs = select.expressions
    keys: list[exp.Expr] = list(group.expressions)
    if group.args.get("all"):
        keys += [o for o in outputs if not o.find(exp.AggFunc)]
    aliases = {o.alias.casefold(): o.this for o in outputs if isinstance(o, exp.Alias)}
    out: set[tuple[str, str]] = set()
    for key in keys:
        position = _literal_int(key)
        if position is not None and 1 <= position <= len(outputs):
            key = outputs[position - 1]
        if isinstance(key, exp.Alias):
            key = key.this
        key = _bare(key)
        if isinstance(key, exp.Column) and not key.table and key.name.casefold() in aliases:
            key = _bare(aliases[key.name.casefold()])
        if isinstance(key, exp.Column):
            out.add((key.table.casefold(), key.name.casefold()))
    return out


def _unparen(node: exp.Expr | None) -> exp.Expr | None:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _is_mark(node: exp.Expr | None) -> bool:
    """A row count's per-row result: the literal 0 or 1, NULL, or nothing (a CASE with no ELSE)."""
    node = _unparen(node)
    return (
        node is None
        or isinstance(node, exp.Null)
        or (isinstance(node, exp.Literal) and not node.is_string and node.name in ("0", "1"))
    )


def _counts_rows(node: exp.Expr) -> bool:
    """True when a sum adds no value up but counts rows, like count(*): its argument reads no column, or gives
    each row only 0 or 1, as in sum(CASE WHEN deaths IS NULL THEN 1 ELSE 0 END), sum(IF(x, 1, 0)) or
    sum((x)::INT) for a test x. Nothing else counts: a test can pass a value through (a sum of
    ((deaths // 2^k) % 2 = 1)::INT * 2^k rebuilds deaths), so every other sum is held to every rule."""
    if not isinstance(node, exp.Sum) and len(node.expressions) != 1:
        return False
    arg = _unparen(node.this if isinstance(node, exp.Sum) else node.expressions[0])
    if arg is None or arg.find(exp.Column) is None:
        return True
    if isinstance(arg, exp.Case):
        return all(_is_mark(i.args.get("true")) for i in arg.args.get("ifs") or []) and _is_mark(
            arg.args.get("default")
        )
    if isinstance(arg, exp.If):
        return _is_mark(arg.args.get("true")) and _is_mark(arg.args.get("false"))
    if isinstance(arg, exp.Cast):  # TryCast is a Cast
        return isinstance(_unparen(arg.this), exp.Predicate | exp.Connector | exp.Not | exp.Boolean)
    return False


def _summed_column(node: exp.Expr) -> exp.Column | None:
    """The column a sum adds up when its argument is that column alone (sum(deaths), sum((deaths))); None
    otherwise, a DISTINCT sum included."""
    arg = node.this if isinstance(node, exp.Sum) else (node.expressions[0] if node.expressions else None)
    while isinstance(arg, exp.Paren):
        arg = arg.this
    return arg if isinstance(arg, exp.Column) else None


def _owners(scope: Scope, tables: Mapping[str, frozenset[str]]) -> dict[str, str]:
    """column -> the one source alias of the SELECT whose catalogued table has it (columns two tables share are
    left out: an unqualified one belongs to neither for certain)."""
    seen: dict[str, list[str]] = {}
    for name, (_n, src) in scope.selected_sources.items():
        for col in tables.get(src.name.casefold(), frozenset()) if isinstance(src, exp.Table) else ():
            seen.setdefault(col, []).append(name.casefold())
    return {col: names[0] for col, names in seen.items() if len(names) == 1}


def _check_sums(
    scope: Scope,
    tables: Mapping[str, frozenset[str]],
    loose: Mapping[str, frozenset[str]],
    across: Mapping[str, Mapping[str, frozenset[str]]] | None = None,
) -> None:
    """A sum never adds across values the semantic model declares non-additive (they overlap or count different
    things).

    Every column the semantic model marks non-additive, in each catalogued table the summing SELECT reads, must
    be filtered to one value in WHERE (pinned_columns) or grouped by (GROUP BY, or PARTITION BY for a window
    sum), except a column `across` lets the sum's own count columns add up across (Dimension.additive_measures).
    A sum that only counts rows adds no value, so it is not held to this. A sum over a subquery or CTE built
    from such a table is refused: its rows can't be traced back here.
    """
    select = scope.expression
    if not isinstance(select, exp.Select) or not loose:
        return
    sums = [
        n
        for n in select.walk()
        if _is_sum(n) and n.find_ancestor(exp.Select, exp.SetOperation) is select and not _counts_rows(n)
    ]
    if not sums:
        return
    where = select.args.get("where")
    pinned = pinned_columns(where.this if where is not None else None)
    grouped = _grouped_columns(select)
    owners = _owners(scope, tables)
    for alias, (_node, source) in scope.selected_sources.items():
        if not isinstance(source, exp.Table):
            if any(loose.get(t) for t in _reachable(source, tables)):
                raise SqlRefused(
                    "sum_over_subquery",
                    "This query adds up rows of an inner query or WITH table, so it can't be checked that "
                    "values which overlap or count different things (a Total row beside its parts, different "
                    "conditions) are kept apart.",
                )
            continue
        cols = loose.get(source.name.casefold(), frozenset())
        excused = (across or {}).get(source.name.casefold(), {})
        for n in sums:
            _, held = _window_held(n, select, frozenset(), grouped)
            # Only a plain sum of one of this table's columns, sum(deaths), may add across a column `across`
            # names: sum(deaths / total_deaths) adds ratios, which never add up.
            arg = _summed_column(n)
            plain = (
                arg.name.casefold()
                if arg is not None and any(c is arg for c in _sum_columns(n, alias.casefold(), owners))
                else None
            )
            missing = sorted(
                c
                for c in cols
                if not ({("", c), (alias.casefold(), c)} & (pinned | held))
                and not (plain is not None and plain in excused.get(c, frozenset()))
            )
            if missing:
                raise SqlRefused(
                    "non_additive",
                    f"This query adds up {source.name} across {', '.join(missing)}, whose values overlap or "
                    "count different things (a Total row beside its parts, or different conditions), so the "
                    "sum would count the same cases twice or mix different things. Filter each of them to one "
                    "value in WHERE, or add it to GROUP BY to get one row per value.",
                )


def _sum_columns(node: exp.Expr, alias: str, owners: Mapping[str, str]) -> list[exp.Column]:
    """The columns inside a sum's arguments that belong to one source of the SELECT: qualified by its alias, or
    unqualified and found in that source's table only (`owners`: column -> the one alias whose table has it)."""
    return [
        c
        for c in node.find_all(exp.Column)
        if c.table.casefold() == alias or (not c.table and owners.get(c.name.casefold()) == alias)
    ]


def _select_item(select: exp.Select, node: exp.Expr, prefix: str = "sum") -> tuple[exp.Expr, str] | None:
    """For a sum that is a whole select-list item of the outer query (with its own FILTER and alias), the sum with
    its FILTER and the name its column has; None for a sum inside an expression, a window, a DISTINCT select or an
    inner query, which gets no column beside it."""
    if select.parent is not None or select.args.get("distinct") or node.find_ancestor(exp.Window) is not None:
        return None
    top = node.parent if isinstance(node.parent, exp.Filter) and node.parent.this is node else node
    item = top.parent if isinstance(top.parent, exp.Alias) else top
    if not any(e is item for e in select.expressions):
        return None
    if isinstance(item, exp.Alias) and item.alias:
        return top, item.alias
    # Unaliased: named from the columns it adds up (sum(cases) -> sum_cases), so two sums' columns never share
    # a name that says nothing about which sum they go with.
    inside = list(dict.fromkeys(c.name for c in node.find_all(exp.Column)))
    return top, "_".join([prefix, *inside])


# Operations that give an empty result for an empty input, so a value with no number stays empty through them. Any
# other function or operator between a count and its sum may give a value where the count has none (coalesce,
# ifnull, greatest, least, if, a CASE with a fixed value), so the guard says it may (an allowlist, never a list of
# the replacements it knows: one it misses would make the note say the opposite of what the query did).
_KEEPS_EMPTY: Final = _classes(
    "Paren", "Cast", "TryCast", "Add", "Sub", "Mul", "Div", "Mod", "IntDiv", "Neg", "Abs", "Ceil", "Floor",
    "Round", "Trunc", "Sqrt", "Cbrt", "Exp", "Ln", "Log", "Log2", "Log10", "Sign", "Nullif", "Distinct", "Alias",
    "Filter", "Window",
)  # fmt: skip


def _in_condition(node: exp.Expr, top: exp.Expr) -> bool:
    """True when `node` is read only in a test (a CASE's WHEN or operand, or if()'s condition) below `top`, so it
    picks a branch rather than being the value."""
    child, parent = node, node.parent
    while parent is not None and parent is not top:
        if isinstance(parent, exp.If | exp.Case) and child is parent.this:
            return True
        child, parent = parent, parent.parent
    return False


def _gives_value_for_empty(node: exp.Expr, top: exp.Expr) -> bool:
    """True when, between `node` and `top`, the query may give a value where `node` is empty: any operation not in
    _KEEPS_EMPTY, or a CASE or if() with a branch that is neither empty nor reads `node`."""
    if _in_condition(node, top):
        return False
    parent = node.parent
    while parent is not None and parent is not top:
        if isinstance(parent, exp.If) and isinstance(parent.parent, exp.Case):
            pass  # one WHEN of a CASE: its branches are read at the CASE
        elif isinstance(parent, exp.Case | exp.If):
            branches = (
                [*(i.args.get("true") for i in parent.args.get("ifs") or []), parent.args.get("default")]
                if isinstance(parent, exp.Case)
                else [parent.args.get("true"), parent.args.get("false")]
            )
            if any(
                b is not None and not isinstance(_bare(b), exp.Null) and not any(x is node for x in b.walk())
                for b in branches
            ):
                return True
        elif not isinstance(parent, _KEEPS_EMPTY):
            return True
        parent = parent.parent
    return False


def _replaced(column: exp.Column, top: exp.Expr) -> bool:
    """True when, between the column and the sum `top`, the query may swap an empty value for something else, as
    in sum(coalesce(m1, 0)) or sum(least(m1, 10)): the sum then counts a value with no number as that value."""
    return _gives_value_for_empty(column, top)


def _sum_replaced(node: exp.Expr, select: exp.Select) -> bool:
    """True when something around the sum in its output column (coalesce, ifnull, greatest and the like) may turn
    an empty sum into a value. A sum read only in HAVING, QUALIFY or ORDER BY puts no value in the answer."""
    item = node
    while item.parent is not None and item.parent is not select:
        item = item.parent
    if item.parent is not select or not any(item is e for e in select.expressions):
        return False
    return _gives_value_for_empty(node, select)


def _filtered(top: exp.Expr, agg: exp.Expr, predicate: exp.Expr) -> exp.Expr:
    """`agg` with the FILTER of `top` (a sum, or a sum with its own FILTER) and `predicate` as well."""
    if isinstance(top, exp.Filter):
        predicate = exp.and_(top.args["expression"].this.copy(), predicate)
    return exp.Filter(this=agg, expression=exp.Where(this=predicate))


def _beside(select: exp.Select, expr: exp.Expr, name: str) -> str:
    """Add a column to the outer select list, named so it doesn't clash with another output column."""
    taken = {e.alias_or_name.casefold() for e in select.expressions}
    out, i = name, 2
    while out.casefold() in taken:
        out, i = f"{name}_{i}", i + 1
    select.append("expressions", exp.alias_(expr, out, quoted=True))
    return out


def _apply_sum_rules(
    scope: Scope, tables: Mapping[str, frozenset[str]], rules: Mapping[str, SumRules]
) -> list[str]:
    """Each catalogued table's SumRules, on every sum of one SELECT. Nothing is refused: each sum runs as asked,
    and the returned notes say, in plain words and citing the rule, what it may mislead about. A sum that is a
    whole item of the outer select list also gets columns beside it: the sum without the total rows, and how
    many values had no number (ADR 0018)."""
    select = scope.expression
    if not isinstance(select, exp.Select) or not rules:
        return []
    sums = [
        n for n in select.walk() if _is_sum(n) and n.find_ancestor(exp.Select, exp.SetOperation) is select
    ]
    if not sums:
        return []
    where = select.args.get("where")
    pinned = pinned_columns(where.this if where is not None else None)
    grouped = _grouped_columns(select)
    sources = scope.selected_sources
    owners = _owners(scope, tables)
    notes: list[str] = []
    # Plain sums of a column with a declared suppressed range, each a whole output column of the outer query:
    # (sum, column, table, alias, its suppression).
    bounded: list[tuple[exp.Expr, exp.Column, str, str, Suppressed]] = []
    outer = select.parent is None
    # The query's own output columns, before the guard adds any beside a sum: a column added here reads the
    # summed column again, which must not read as the query reading the sum's output.
    asked = list(select.expressions)
    for alias, (_node, source) in sources.items():
        if not isinstance(source, exp.Table):
            if any(rules.get(t) for t in _reachable(source, tables)):
                raise SqlRefused(
                    "sum_over_subquery",
                    "This query adds up rows of an inner query or WITH table, so it can't be said whether total "
                    "rows, weeks or counts with no number are in the sum.",
                )
            continue
        rule = rules.get(source.name.casefold())
        if not rule:
            continue
        a = alias.casefold()
        across_weeks: set[str] = set()
        across_items: list[str] = []
        totals_beside: list[str] = []
        totals_unseen = False
        empties_beside: list[str] = []
        empties_unseen: set[str] = set()
        summed_measures: set[str] = set()
        replaced: set[str] = set()
        sum_replaced = False
        unbounded: dict[str, Suppressed] = {}

        def own(c: exp.Column, a: str = a) -> bool:
            return c.table.casefold() == a or (not c.table and owners.get(c.name.casefold()) == a)

        # WHERE m1 IS NOT NULL (or m1 > 0) before sum(m1) can drop the counts with no number before the sum sees
        # them, so a count of them beside the sum would read 0 as fact: it is left empty instead.
        # A JOIN's ON reads rows the same way, so it counts as well.
        filters = _select_filters(select, where)
        where_measures = {
            c.name.casefold()
            for f in filters
            for c in f.find_all(exp.Column)
            if c.name.casefold() in rule.measures and own(c)
        }
        for n in sums:
            _, held = _window_held(n, select, pinned, grouped)

            def is_held(col: str, held: set[tuple[str, str]] = held, a: str = a) -> bool:
                return bool({("", col), (a, col)} & held)

            inside = _sum_columns(n, a, owners)
            # A row count adds no value up. Any other sum adds every column it reads: a test can pass a value
            # through (_counts_rows), and CASE WHEN m IS NULL THEN 0 ELSE m END turns an empty count into 0
            # (_replaced says so).
            added = [] if _counts_rows(n) else inside
            item = _select_item(select, n)
            if rule.within and not is_held(rule.within):
                weekly = {c.name for c in added if c.name.casefold() in rule.per_week}
                across_weeks |= weekly
                if weekly:
                    across_items.append(item[1] if item else "a sum inside an expression")
            # A sum that reads this table (or adds up its rows, as count-like sums over one table do) across areas.
            if rule.total_rows and (inside or len(sources) == 1) and not any(is_held(c) for c in rule.areas):
                if item is None:
                    totals_unseen = True
                else:
                    predicate = sqlglot.parse_one(rule.total_rows, dialect=_DIALECT)
                    for c in predicate.find_all(exp.Column):
                        c.set("table", exp.to_identifier(alias))
                    keep = exp.Not(
                        this=exp.Coalesce(this=exp.Paren(this=predicate), expressions=[exp.false()])
                    )
                    totals_beside.append(
                        _beside(select, _filtered(item[0], n.copy(), keep), f"{item[1]}_without_total_rows")
                    )
            measured = [c for c in added if c.name.casefold() in rule.measures]
            if measured:
                summed_measures |= {c.name.casefold() for c in measured}
                replaced |= {c.name for c in measured if _replaced(c, n)}
                sum_replaced = sum_replaced or _sum_replaced(n, select)
                for c in measured:
                    sup = rule.lower_bound.get(c.name.casefold())
                    if sup is None:
                        continue
                    if (
                        outer
                        and _summed_column(n) is c
                        and _bounds_alone(select, n, c, asked)
                        and c.name.casefold() not in where_measures
                    ):
                        bounded.append((n, c, source.name, alias, sup))
                    else:
                        unbounded[c.name] = sup
                if item is None:
                    empties_unseen |= {c.name for c in measured}
                else:
                    # A WHERE or the sum's own FILTER that reads the count can drop its empty values first, so a
                    # count of them would read 0 as fact: it is left empty instead.
                    counted = _empty_count_expr(item[0], n, measured, where_measures)
                    empties_beside.append(_beside(select, counted, f"{item[1]}_values_with_no_number"))
        notes += _sum_notes(
            source.name,
            rule,
            sorted(across_weeks),
            list(dict.fromkeys(across_items)),
            totals_beside,
            totals_unseen,
            empties_beside,
            sorted(empties_unseen),
            sorted(replaced),
            sum_replaced,
        )
        for name, sup in sorted(unbounded.items()):
            notes.append(
                f"{source.name}.{name} is empty where the publisher suppressed a count from {sup.low} to {sup.high} "
                f"(its flag in {sup.flag}), so a sum of it leaves those rows out and is a lower bound, not the total. "
                f"Ask for sum({name}) as an output column of its own, with nothing else in the query reading it, to "
                "see how many rows were suppressed."
            )
        filtered = sorted(
            {
                c.name
                for c in (where.find_all(exp.Column) if where is not None else ())
                if own(c) and c.name.casefold() in summed_measures
            }
        )
        if filtered:
            notes.append(
                f"This query's WHERE tests the count it adds up ({', '.join(filtered)}), which can drop the counts "
                "that have no number before the sum sees them, so the sum can't show them and its column of values "
                "with no number is left empty (not 0). Ask without that condition to see how many had no number."
            )
    # The publisher's suppressed counts each plain lower-bound sum left out, counted beside it.
    notes += _count_suppressed(select, bounded)
    return notes


# Window functions: they read the rows of their window (a rank, the row before), take no FILTER, and get the WHERE
# that leaves total rows out as their next step.
_WINDOW_ONLY: Final = _classes(
    "RowNumber", "Rank", "DenseRank", "PercentRank", "CumeDist", "Ntile", "Lag", "Lead", "FirstValue", "LastValue",
    "NthValue",
)  # fmt: skip
# Aggregates that combine a column's values into one figure as a sum does: across weeks they undercount (weekly
# counts) or count each case again (running totals) just as a sum would. avg(m) * count(m) is a sum in all but name.
_COMBINING: Final = _classes("Avg")
_ANONYMOUS_COMBINING: Final = frozenset({"favg", "product", "geomean", "geometric_mean"})


def _is_other_aggregate(node: exp.Expr) -> bool:
    if _is_sum(node):
        return False
    if isinstance(node, exp.Anonymous):
        return str(node.name).casefold() in _ANONYMOUS_AGGREGATES
    return isinstance(node, exp.AggFunc | exp.RowNumber)


def _other_aggregates(scope: Scope) -> list[exp.Expr]:
    """The aggregates and window functions of one SELECT that are not sums, outermost first."""
    select = scope.expression
    if not isinstance(select, exp.Select):
        return []
    return [
        n
        for n in select.walk()
        if _is_other_aggregate(n)
        and n.find_ancestor(exp.Select, exp.SetOperation) is select
        and not any(_is_other_aggregate(a) or _is_sum(a) for a in _ancestors(n, select))
    ]


def _ancestors(node: exp.Expr, top: exp.Expr) -> Iterator[exp.Expr]:
    parent = node.parent
    while parent is not None and parent is not top:
        yield parent
        parent = parent.parent


def _shown(node: exp.Expr) -> str:
    """How a note names an aggregate: count(*), count(), max(), product()."""
    name = _function_name(node)
    return "count(*)" if isinstance(node, exp.Count) and isinstance(node.this, exp.Star) else f"{name}()"


# Aggregates that are DuckDB macros and reject FILTER clauses (CR #1): qualify with the unseen note instead.
_NO_FILTER_AGGREGATES: Final = frozenset({"geomean", "geometric_mean"})


@dataclass
class _AggQualifications:
    totals_beside: list[str]
    totals_unseen: list[str]
    empties_beside: list[str]
    empties_hidden: list[str]
    empties_unseen: dict[str, set[str]]
    replaced: set[str]
    weekly: dict[str, list[str]]
    read_measures: set[str]


def _window_held(
    n: exp.Expr, select: exp.Select, pinned: frozenset[tuple[str, str]], grouped: set[tuple[str, str]]
) -> tuple[exp.Window | None, set[tuple[str, str]]]:
    window = n.find_ancestor(exp.Window)
    if window is not None and window.find_ancestor(exp.Select) is select:
        # A window runs after GROUP BY, so GROUP BY columns do not hold areas apart for the window; only WHERE pins
        # and the window's own PARTITION BY do.
        held = set(pinned) | {
            (p.table.casefold(), p.name.casefold())
            for p in (_bare(x) for x in window.args.get("partition_by") or [])
            if isinstance(p, exp.Column)
        }
        return window, held
    return window, set(pinned) | grouped


def _strip_table(expr: exp.Expr) -> exp.Expr:
    copy = expr.copy()
    for c in copy.find_all(exp.Column):
        c.set("table", None)
    return copy


def _total_null_col(pred: exp.Expr) -> str | None:
    un = pred.unnest()
    if (
        isinstance(un, exp.Not)
        and isinstance(un.this, exp.Is)
        and isinstance(un.this.this, exp.Column)
        and isinstance(un.this.expression, exp.Null)
    ):
        return un.this.this.name.casefold()
    return None


def _is_total_exclusion(conjunct: exp.Expr, target_sql: str, null_col: str | None) -> bool:
    c = _strip_table(conjunct.unnest())
    if c.sql(dialect=_DIALECT).casefold() == target_sql:
        return True
    if (
        null_col
        and isinstance(c, exp.Is)
        and isinstance(c.this, exp.Column)
        and isinstance(c.expression, exp.Null)
    ):
        return c.this.name.casefold() == null_col
    return False


def _excludes_total_rows(
    condition: exp.Expr | None, total_rows: str, alias: str, owners: Mapping[str, str]
) -> bool:
    """Whether a condition leaves out the total rows of the table read as `alias`. In a self-join, a condition on
    the other copy says nothing about this one."""
    if condition is None:
        return False
    pred = sqlglot.parse_one(total_rows, dialect=_DIALECT)
    target = exp.Not(this=exp.Coalesce(this=exp.Paren(this=pred), expressions=[exp.false()]))
    target_sql = _strip_table(target).sql(dialect=_DIALECT).casefold()
    null_col = _total_null_col(pred)
    parts = [condition]
    while parts:
        cur = parts.pop().unnest()
        if isinstance(cur, exp.And):
            parts += [cur.left, cur.right]
            continue
        here = all(
            (c.table or owners.get(c.name.casefold(), alias)).casefold() == alias
            for c in cur.find_all(exp.Column)
        )
        if here and _is_total_exclusion(cur, target_sql, null_col):
            return True
    return False


def _select_filters(select: exp.Select, where: exp.Expr | None) -> list[exp.Expr]:
    return [
        *([where] if where is not None else []),
        *(j.args["on"] for j in select.args.get("joins") or [] if j.args.get("on") is not None),
    ]


def _is_empty_hidden(
    base: exp.Expr, n: exp.Expr, measured: Sequence[exp.Column], where_measures: set[str]
) -> bool:
    own_filter = {
        x.name.casefold() for x in (base.args["expression"].find_all(exp.Column) if base is not n else ())
    }
    return any(c.name.casefold() in where_measures | own_filter for c in measured)


def _empty_count_expr(
    base: exp.Expr, n: exp.Expr, measured: Sequence[exp.Column], where_measures: set[str]
) -> exp.Expr:
    hidden = _is_empty_hidden(base, n, measured, where_measures)
    empty = exp.or_(*(exp.Is(this=c.copy(), expression=exp.Null()) for c in measured))
    return exp.cast(exp.Null(), "BIGINT") if hidden else _filtered(base, exp.Count(this=exp.Star()), empty)


def _qualify_agg_empty(
    select: exp.Select,
    n: exp.Expr,
    item: tuple[exp.Expr, str] | None,
    shown: str,
    measured: list[exp.Column],
    where_measures: set[str],
    acc: _AggQualifications,
) -> None:
    acc.read_measures |= {c.name for c in measured}
    acc.replaced |= {c.name for c in measured if _replaced(c, n)}
    if item is None:
        acc.empties_unseen.setdefault(shown, set()).update(c.name for c in measured)
        return
    hidden = _is_empty_hidden(item[0], n, measured, where_measures)
    counted = _empty_count_expr(item[0], n, measured, where_measures)
    col = _beside(select, counted, f"{item[1]}_values_with_no_number")
    if hidden:
        acc.empties_hidden.append(col)
    else:
        acc.empties_beside.append(col)


def _qualify_agg_total(
    select: exp.Select,
    n: exp.Expr,
    alias: str,
    total_rows: str,
    item: tuple[exp.Expr, str] | None,
    shown: str,
    acc: _AggQualifications,
) -> None:
    if item is None:
        acc.totals_unseen.append(shown)
        return
    acc.totals_beside.append(
        _beside(
            select,
            _filtered(item[0], n.copy(), _not_total(total_rows, alias)),
            f"{item[1]}_without_total_rows",
        )
    )


def _qualify_agg_weekly(
    n: exp.Expr,
    a: str,
    rule: SumRules,
    held: set[tuple[str, str]],
    shown: str,
    cols: Sequence[exp.Column],
    acc: _AggQualifications,
) -> None:
    combining = isinstance(n, _COMBINING) or (
        isinstance(n, exp.Anonymous) and str(n.name).casefold() in _ANONYMOUS_COMBINING
    )
    if not (combining and rule.within) or ({("", rule.within), (a, rule.within)} & held):
        return
    for c in cols:
        if c.name.casefold() in rule.per_week:
            acc.weekly.setdefault(shown, []).append(c.name)


def _agg_filter_cond(n: exp.Expr) -> exp.Expr | None:
    parent = n.parent
    if isinstance(parent, exp.Filter) and parent.this is n:
        expr = parent.args.get("expression")
        return expr.this if isinstance(expr, exp.Where) else expr
    return None


def _is_no_filter_aggregate(n: exp.Expr) -> bool:
    return isinstance(n, _WINDOW_ONLY) or (
        isinstance(n, exp.Anonymous) and str(n.name).casefold() in _NO_FILTER_AGGREGATES
    )


def _agg_measured_columns(n: exp.Expr, inside: Sequence[exp.Column], rule: SumRules) -> list[exp.Column]:
    # count(m) counts the reported values (that is what it asks), count_if and a column read only to pick a
    # CASE branch test a count rather than read its value, and a window function reads its row's value.
    if isinstance(n, (exp.Count, exp.CountIf, *_WINDOW_ONLY)):
        return []
    return [c for c in inside if c.name.casefold() in rule.measures and not _in_condition(c, n)]


def _qualify_one_aggregate(
    select: exp.Select,
    n: exp.Expr,
    alias: str,
    rule: SumRules,
    pinned: frozenset[tuple[str, str]],
    grouped: set[tuple[str, str]],
    single_source: bool,
    owners: Mapping[str, str],
    where_measures: set[str],
    where_excludes_totals: bool,
    acc: _AggQualifications,
) -> None:
    a = alias.casefold()
    window, held = _window_held(n, select, pinned, grouped)
    own_cond = _agg_filter_cond(n)
    if own_cond is not None:
        held = held | pinned_columns(own_cond)
    reads = window if window is not None and isinstance(n, _WINDOW_ONLY) else n
    inside = _sum_columns(reads, a, owners)
    item = None if _is_no_filter_aggregate(n) else _select_item(select, n, _function_name(n))
    shown = _shown(n)
    area_held = any(bool({("", c), (a, c)} & held) for c in rule.areas)
    excluded = where_excludes_totals or (
        bool(rule.total_rows) and _excludes_total_rows(own_cond, rule.total_rows or "", a, owners)
    )
    touches_source = bool(inside) or single_source or isinstance(n, (exp.Count, *_WINDOW_ONLY))
    if rule.total_rows and touches_source and not area_held and not excluded:
        _qualify_agg_total(select, n, alias, rule.total_rows, item, shown, acc)
    measured = _agg_measured_columns(n, inside, rule)
    if measured:
        _qualify_agg_empty(select, n, item, shown, measured, where_measures, acc)
    _qualify_agg_weekly(n, a, rule, held, shown, measured or inside, acc)


def _qualify_indirect_source(
    aggregates: Sequence[exp.Expr],
    source: Scope,
    tables: Mapping[str, frozenset[str]],
    rules: Mapping[str, SumRules],
) -> list[str]:
    ruled = sorted(t for t in _reachable(source, tables) if rules.get(t))
    if not ruled:
        return []
    shown = ", ".join(dict.fromkeys(_shown(n) for n in aggregates))
    return [
        f"This query's {shown} read{'s' if len(aggregates) == 1 else ''} rows of an inner query or WITH "
        f"table built from {', '.join(ruled)}, so it can't be said here whether total rows, weeks or counts "
        "with no number are among them. Leave them out in the inner query, or ask the table directly to "
        "see what the answer takes in."
    ]


def _qualify_aggregates(
    scope: Scope,
    tables: Mapping[str, frozenset[str]],
    rules: Mapping[str, SumRules],
    aggregates: Sequence[exp.Expr],
) -> list[str]:
    """Each catalogued table's SumRules, on the aggregates of one SELECT that are not sums (issues #214, #298).
    Nothing is refused: a count, count_if, max, min, avg, product or rank across areas takes in the total rows as
    more areas, an aggregate of a count reads its reported values only, and a mean or product of weekly counts across
    weeks undercounts as their sum does. Each runs as asked; the notes say so, citing the rule, and an aggregate that
    is a whole item of the outer select list gets the figure without the total rows, and how many values had no
    number, in columns beside it (ADR 0018)."""
    select = scope.expression
    if not isinstance(select, exp.Select) or not rules or not aggregates:
        return []
    where = select.args.get("where")
    where_cond = where.this if where is not None else None
    filters = _select_filters(select, where)
    pinned = pinned_columns(where_cond)
    grouped = _grouped_columns(select)
    owners = _owners(scope, tables)
    sources = scope.selected_sources
    notes: list[str] = []
    for alias, (_node, source) in sources.items():
        if not isinstance(source, exp.Table):
            notes += _qualify_indirect_source(aggregates, source, tables, rules)
            continue
        rule = rules.get(source.name.casefold())
        if not rule:
            continue
        a = alias.casefold()
        where_measures = {
            c.name.casefold()
            for f in filters
            for c in f.find_all(exp.Column)
            if c.name.casefold() in rule.measures
            and (c.table.casefold() == a or (not c.table and owners.get(c.name.casefold()) == a))
        }
        where_excludes = bool(rule.total_rows) and _excludes_total_rows(
            where_cond, rule.total_rows or "", a, owners
        )
        acc = _AggQualifications([], [], [], [], {}, set(), {}, set())
        for n in aggregates:
            _qualify_one_aggregate(
                select,
                n,
                alias,
                rule,
                pinned,
                grouped,
                len(sources) == 1,
                owners,
                where_measures,
                where_excludes,
                acc,
            )
        notes += _aggregate_notes(source.name, rule, acc)
    return notes


def _not_total(total_rows: str, alias: str) -> exp.Expr:
    """NOT coalesce((totalRows), false), its columns read from `alias`: true on every row that is not a total row."""
    predicate = sqlglot.parse_one(total_rows, dialect=_DIALECT)
    for c in predicate.find_all(exp.Column):
        c.set("table", exp.to_identifier(alias))
    return exp.Not(this=exp.Coalesce(this=exp.Paren(this=predicate), expressions=[exp.false()]))


def _aggregate_total_notes(
    table: str, rule: SumRules, totals_beside: Sequence[str], totals_unseen: Sequence[str]
) -> list[str]:
    if not (totals_beside or totals_unseen):
        return []
    without = (
        f" {', '.join(totals_beside)} beside it give{'s' if len(totals_beside) == 1 else ''} the same figure "
        "without them."
        if totals_beside
        else ""
    )
    unseen = (
        f" For {', '.join(dict.fromkeys(totals_unseen))} without them, leave them out in the query's WHERE: "
        f"NOT coalesce(({rule.total_rows}), false) (joined with AND to any condition already there)."
        if totals_unseen
        else ""
    )
    return [
        f"This query reads {table}'s total rows (summary rows such as national or regional totals, which the "
        "source's contract names as totalRows) as if they were more areas: a count counts each of them as one "
        "more place, and a largest, smallest, average or ranked value can be a total rather than an area."
        f"{without}{unseen}"
    ]


def _empty_count_clause(empties_beside: Sequence[str]) -> str:
    if not empties_beside:
        return ""
    verb = "says" if len(empties_beside) == 1 else "say"
    return f" {', '.join(empties_beside)} {verb} how many values had no number."


def _aggregate_empty_notes(table: str, rule: SumRules, acc: _AggQualifications) -> list[str]:
    if not (acc.empties_beside or acc.empties_hidden or acc.empties_unseen):
        return []
    meaning = f" {rule.empty_meaning}" if rule.empty_meaning else ""
    count = _empty_count_clause(acc.empties_beside)
    hidden = (
        f" {', '.join(acc.empties_hidden)} {'is' if len(acc.empties_hidden) == 1 else 'are'} left empty (not 0) "
        "because WHERE or FILTER tests the count and can drop missing values before the figure sees them."
        if acc.empties_hidden
        else ""
    )
    cols = sorted({c for cs in acc.empties_unseen.values() for c in cs})
    unseen = (
        f" count(*) FILTER (WHERE {' OR '.join(f'{c} IS NULL' for c in cols)}) counts them." if cols else ""
    )
    replaced = sorted(acc.replaced)
    if replaced:
        lead = (
            f"This query replaces empty counts in {table} ({', '.join(replaced)}) before combining them, so a count "
            "with no number (not reported, unavailable or suppressed; the flag column next to it gives the "
            "publisher's reason) may count as a value rather than being left out."
        )
    else:
        lead = (
            f"A count in {table} with no number (not reported, unavailable or suppressed; the flag column next to it "
            "gives the publisher's reason) is never counted as 0: an average, largest or smallest value of it (or any "
            "other figure worked out from it) reads the reported values only."
        )
    notes = [f"{lead}{meaning}{count}{hidden}{unseen}"]
    for c in sorted(acc.read_measures):
        sup = rule.lower_bound.get(c.casefold())
        if sup is not None:
            notes.append(
                f"{table}.{c} is empty where the publisher suppressed a count from {sup.low} to {sup.high} (its "
                f"flag in {sup.flag}), so an average, largest or smallest value of it reads only the counts shown, "
                "never those rows."
            )
    return notes


def _aggregate_weekly_notes(table: str, rule: SumRules, weekly: Mapping[str, Sequence[str]]) -> list[str]:
    if not weekly:
        return []
    why = (
        f" (semantic model for {table}: weeks are non-additive, because {rule.within_reason})"
        if rule.within_reason
        else ""
    )
    ytd = f"the year-to-date count ({rule.year_to_date})" if rule.year_to_date else "the year-to-date count"
    what = ", ".join(f"{fn} of {', '.join(dict.fromkeys(cs))}" for fn, cs in weekly.items())
    running = sorted({c for cs in weekly.values() for c in cs if c.casefold() in rule.running})
    if running:
        return [
            f"This query combines running totals across weeks ({what}), so each case counts again in every later "
            f"week{why}. A running total read at one week is the figure without that problem; get_series gives "
            "the year's for each year."
        ]
    only_avg = all(fn in ("avg()", "favg()") for fn in weekly)
    if only_avg:
        return [
            f"This averages weekly counts across weeks ({what}). Each week's count can be low, because reports that "
            f"arrive late are added to the year-to-date count, not to their week{why}, so the average can be low "
            f"too. For the year's total, read {ytd} at the year's last week; get_series gives it for each year."
        ]
    return [
        f"This query combines weekly counts across weeks ({what}). Weekly counts can be low because reports that "
        f"arrive late are added to the year-to-date count, not to the week they belong to{why}. For the year's "
        f"total, read {ytd} at the year's last week; get_series gives it for each year."
    ]


def _aggregate_notes(table: str, rule: SumRules, acc: _AggQualifications) -> list[str]:
    """The plain-words notes on one table's aggregates other than sums: what each may mislead about, the rule it
    comes from, and the figure without that problem (a column beside it, or how to get it)."""
    return [
        *_aggregate_total_notes(table, rule, acc.totals_beside, acc.totals_unseen),
        *_aggregate_empty_notes(table, rule, acc),
        *_aggregate_weekly_notes(table, rule, acc.weekly),
    ]


def _sum_notes(
    table: str,
    rule: SumRules,
    across_weeks: Sequence[str],
    across_items: Sequence[str],
    totals_beside: Sequence[str],
    totals_unseen: bool,
    empties_beside: Sequence[str],
    empties_unseen: Sequence[str],
    replaced: Sequence[str] = (),
    sum_replaced: bool = False,
) -> list[str]:
    """The plain-words notes on one table's sums: what each may mislead about, the rule it comes from, and the
    figure without that problem (a column beside the sum, or how to get it)."""
    notes: list[str] = []
    running = [c for c in across_weeks if c.casefold() in rule.running]
    weekly = [c for c in across_weeks if c.casefold() not in rule.running]
    why = (
        f" (semantic model for {table}: weeks are non-additive, because {rule.within_reason})"
        if rule.within_reason
        else ""
    )
    ytd = f"the year-to-date count ({rule.year_to_date})" if rule.year_to_date else "the year-to-date count"
    where = f" in {', '.join(across_items)}" if across_items else ""
    if weekly:
        notes.append(
            f"This adds up weekly counts ({', '.join(weekly)}) across weeks{where}. Weekly counts undercount the year: "
            f"reports that arrive late are added to the year-to-date count, not to the week they belong to{why}. "
            f"The figure without that problem is {ytd} at the year's last week; get_series gives it for each year."
        )
    if running:
        notes.append(
            f"This adds up running totals ({', '.join(running)}) across weeks{where}, so each case is counted again in "
            f"every later week{why}. A running total read at one week is the figure without that problem; "
            "get_series gives the year's for each year."
        )
    if totals_beside or totals_unseen:
        without = (
            f" {', '.join(totals_beside)} beside it give{'s' if len(totals_beside) == 1 else ''} the same sum "
            "without them."
            if totals_beside
            else ""
        )
        unseen = (
            f" For the sum without them, add FILTER (WHERE NOT coalesce(({rule.total_rows}), false)) to the sum."
            if totals_unseen
            else ""
        )
        notes.append(
            f"This sum adds {table}'s total rows (summary rows such as national or regional totals, which the "
            "source's contract names as totalRows) to the areas they total, so those cases are counted more than "
            f"once.{without}{unseen}"
        )
    if empties_beside or empties_unseen:
        meaning = f" {rule.empty_meaning}" if rule.empty_meaning else ""
        count = _empty_count_clause(empties_beside)
        unseen = (
            f" count(*) FILTER (WHERE {' OR '.join(f'{c} IS NULL' for c in empties_unseen)}) counts them."
            if empties_unseen
            else ""
        )
        empty = "" if replaced or sum_replaced else ", and is empty when none has a number"
        notes.append(
            f"A count in {table} with no number (not reported, unavailable or suppressed; the flag column next to "
            f"it gives the publisher's reason) is never counted as 0: each sum adds the reported values only"
            f"{empty}.{meaning}{count}{unseen}"
        )
    if replaced:
        notes.append(
            f"This query replaces a count with no number inside the sum ({', '.join(replaced)}, with coalesce, "
            "ifnull, greatest, least, if, a CASE with a fixed value or another function that can give a value for "
            "an empty one), so the sum may count each such value as that value (for example 0) instead of leaving "
            "it out, and a group whose counts all have no number may show that value, not an empty sum. Ask "
            "without the replacement to see the sum of the reported values only."
        )
    if sum_replaced:
        notes.append(
            "This query may turn an empty sum into a number (coalesce, ifnull, greatest, least, if or another "
            "function around the sum), so a group whose counts all have no number may show that number, not an "
            "empty value. Ask without it to see which groups have no number."
        )
    return notes


def _bounds_alone(select: exp.Select, n: exp.Expr, c: exp.Column, asked: Sequence[exp.Expr]) -> bool:
    """True when a plain sum(c) can be answered as a lower bound: it is a whole output column of `select` (alone,
    under its own FILTER or an alias), its FILTER doesn't read c (which would drop the suppressed rows before the
    count saw them), and nothing else in the query reads its output (HAVING, QUALIFY, ORDER BY, another output),
    which would then filter, rank or compute on a lower bound as if it were the total."""
    if not isinstance(n, exp.Sum) or n.find_ancestor(exp.Window) is not None:
        return False
    out: exp.Expr = n
    parent = n.parent
    if isinstance(parent, exp.Filter) and parent.this is n:
        if any(
            x.name.casefold() == c.name.casefold() for x in parent.args["expression"].find_all(exp.Column)
        ):
            return False
        out = parent
    if isinstance(out.parent, exp.Alias):
        out = out.parent
    if out.parent is not select or out.arg_key != "expressions":
        return False
    position = next(i for i, o in enumerate(select.expressions, 1) if o is out)
    name = out.alias.casefold() if isinstance(out, exp.Alias) else ""
    for key in ("having", "qualify", "order"):
        part = select.args.get(key)
        if part is None:
            continue
        if name and any(not x.table and x.name.casefold() == name for x in part.find_all(exp.Column)):
            return False
        if key == "order" and any(_literal_int(o.this) == position for o in part.expressions):
            return False
    others = (o for o in asked if o is not out)
    return not (
        name
        and any(not x.table and x.name.casefold() == name for o in others for x in o.find_all(exp.Column))
    )


def _count_suppressed(
    select: exp.Select,
    bounded: Sequence[tuple[exp.Expr, exp.Column, str, str, Suppressed]],
) -> list[str]:
    """Beside each lower-bound sum (_bounds_alone), an output column counting the rows that sum skipped: empty
    and flagged by the publisher, under the sum's own FILTER; and a note that the sum is a lower bound."""
    names = {o.alias_or_name.casefold() for o in select.expressions}
    notes: list[str] = []
    for n, c, table, alias, sup in bounded:
        flag = exp.column(sup.flag, table=exp.to_identifier(alias))
        parts: list[exp.Expr] = [
            exp.Is(this=c.copy(), expression=exp.Null()),
            exp.Not(this=exp.Is(this=flag, expression=exp.Null())),
        ]
        parent = n.parent
        if isinstance(parent, exp.Filter) and parent.this is n:
            parts.append(exp.Paren(this=parent.args["expression"].this.copy()))
        name = f"{c.name}_suppressed_rows"
        k = 2
        while name.casefold() in names:
            name, k = f"{c.name}_suppressed_rows_{k}", k + 1
        names.add(name.casefold())
        count = exp.Filter(this=exp.Count(this=exp.Star()), expression=exp.Where(this=exp.and_(*parts)))
        select.append("expressions", exp.alias_(count, name, quoted=False))
        notes.append(
            f"{table}.{c.name} is empty where the publisher suppressed a count from {sup.low} to {sup.high} (its "
            f"flag in {sup.flag}), so each sum of it leaves those rows out and is a lower bound, not the total. "
            f"{name} counts the rows left out: the total is at least the sum plus {sup.low} for each, and at most "
            f"the sum plus {sup.high} for each. An empty sum means every row it covered had no number. An empty "
            "value without the flag is not a suppressed count: the sum leaves it out too, and the column of values "
            "with no number counts it with the rest."
        )
    return notes


def _literal_int(node: exp.Expr | None) -> int | None:
    if isinstance(node, exp.Literal) and not node.is_string and node.name.isdigit():
        return int(node.name)
    return None


def _apply_limit(tree: exp.Query, max_rows: int | None) -> int | None:
    """Clamp the outer LIMIT to ``max_rows``, or add one. Returns the limit that will apply (None: no limit).

    With ``max_rows`` None, a LIMIT the query has is still checked (a plain whole number) and kept as written."""
    offset = tree.args.get("offset")
    if offset is not None and _literal_int(offset.expression) is None:
        raise SqlRefused("bad_limit", "OFFSET takes a whole number.")
    limit = tree.args.get("limit")
    if limit is None:
        if max_rows is None:
            return None
        tree.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
        return max_rows
    if not isinstance(limit, exp.Limit) or any(
        limit.args.get(k) for k in ("limit_options", "expressions", "offset")
    ):
        raise SqlRefused("bad_limit", "Use a plain LIMIT with a whole number of rows.")
    value = _literal_int(limit.expression)
    if value is None:
        raise SqlRefused("bad_limit", "LIMIT takes a whole number.")
    effective = value if max_rows is None else min(value, max_rows)
    limit.set("expression", exp.Literal.number(effective))
    return effective


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


_MEMORY_LIMIT = re.compile(r"\d+(\.\d+)?\s*(MB|GB|TB|MiB|GiB)")


def harden(
    con: duckdb.DuckDBPyConnection,
    *,
    allowed_paths: Iterable[str] = (),
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
) -> None:
    """Lock ``con`` down for untrusted reads. Call once, after the catalogue's views are created.

    Afterwards no statement on ``con`` can read or write a file or URL other than ``allowed_paths``
    (pass the exact local files the views read, e.g. cached Parquet snapshots), install or load an
    extension, spill to disk, or change any setting (``lock_configuration``).
    """
    if threads < 1:
        raise ValueError(f"threads must be positive, got {threads!r}")
    if not _MEMORY_LIMIT.fullmatch(memory_limit):
        raise ValueError(
            f"memory_limit must be a size such as '2GB' or '512MB' (MB, GB, TB, MiB, GiB), got {memory_limit!r}"
        )
    paths = [str(p) for p in allowed_paths]
    con.execute("SET autoinstall_known_extensions = false")
    con.execute("SET autoload_known_extensions = false")
    con.execute("SET allow_community_extensions = false")
    con.execute("SET allow_unsigned_extensions = false")
    if paths:
        con.execute("SET allowed_paths = ?", [paths])
    con.execute("SET enable_external_access = false")
    con.execute("SET max_temp_directory_size = '0B'")
    con.execute(f"SET memory_limit = '{memory_limit}'")
    con.execute(f"SET threads = {int(threads)}")
    con.execute("SET lock_configuration = true")


_BINDER_COLUMN = re.compile(r'column "?([A-Za-z_][A-Za-z0-9_]{0,63})"? not found')
_NO_SUCH_COLUMN = re.compile(
    rf'{_BINDER_COLUMN.pattern}|does not have a column named "?([A-Za-z_][A-Za-z0-9_]{{0,63}})"?'
)
_COULD_NOT_RUN: Final[tuple[tuple[type[duckdb.Error], str, str], ...]] = (
    (
        duckdb.OutOfMemoryException,
        "too_much_memory",
        "The query needs more memory than one question may use.",
    ),
    (
        duckdb.ConversionException,
        "query_failed",
        "A value could not be converted to the type the query needs.",
    ),
    (duckdb.BinderException, "query_failed", "The query does not fit the tables' columns or types."),
    (duckdb.PermissionException, "not_allowed", "The query tried to reach something outside the catalogue."),
)


def _missing_column(e: duckdb.Error, q: GuardedQuery) -> SqlRefused | None:
    """The guard's own words for the engine finding no column of a name in any table the query reads, such as one
    misspelled inside a WITH part; None for every other error. Only a name the query itself wrote is echoed."""
    found = _NO_SUCH_COLUMN.search(str(e)) if isinstance(e, duckdb.BinderException) else None
    if found is None or not q.columns:
        return None
    name = found[1] or found[2]
    written = sqlglot.parse_one(q.sql, dialect=_DIALECT).find_all(exp.Identifier)
    # A name a table does have is out of reach here for another reason (a WITH part didn't select it).
    if name.casefold() in q.columns or name.casefold() not in {i.name.casefold() for i in written}:
        return None
    return SqlRefused(
        "unknown_column",
        f"There is no column named {name} in the tables this query reads.{_closest(name, q.columns)}",
    )


def _engine_refusal(e: duckdb.Error, q: GuardedQuery) -> SqlRefused:
    """The refusal for a query the engine could not run."""
    # The engine's message can quote a cell value or a path: log the type only.
    logger.info("guarded SQL failed: %s", type(e).__name__)
    if missing := _missing_column(e, q):
        return missing
    for kind, code, message in _COULD_NOT_RUN:
        if isinstance(e, kind):
            # A column the query itself names is safe to echo (an identifier, never a cell value).
            named = _BINDER_COLUMN.search(str(e)) if isinstance(e, duckdb.BinderException) else None
            return SqlRefused(code, message + (f" The column at fault: {named[1]}." if named else ""))
    return SqlRefused("query_failed", "The query could not run on these tables.")


def run_guarded(con: duckdb.DuckDBPyConnection, q: GuardedQuery, *, timeout_s: float = 20.0) -> GuardedResult:
    """Run a guarded query on a hardened connection; return its column names and rows with the guard's notes on it
    (``q.notes``), so no caller serves the rows without them (issue #546).

    A timer thread calls ``con.interrupt()`` at the deadline. At most ``q.limit`` rows are fetched (every row when
    it is None).

    Raises:
        SqlRefused: not one SELECT (``not_select``), timed out (``timeout``) or failed in the engine.
        ValueError: ``timeout_s`` is not positive.
    """
    if not timeout_s > 0:
        raise ValueError(f"timeout_s must be positive, got {timeout_s!r}")
    _require_single_select(q.sql)  # a GuardedQuery is a plain value: re-check what it carries
    # The connection must have gone through harden(): never run on one that can reach files or the network.
    hardened = con.execute(
        "SELECT current_setting('enable_external_access') = false AND current_setting('lock_configuration')"
    ).fetchone()
    if not (hardened and hardened[0]):
        raise SqlRefused("not_hardened", "The query was not run: the data connection is not locked down.")

    lock = threading.Lock()
    finished = False

    def interrupt() -> None:
        with lock:
            if not finished:
                con.interrupt()

    timer = threading.Timer(timeout_s, interrupt)
    timer.daemon = True
    timer.start()
    try:
        cursor = con.execute(q.sql)
        columns = [d[0] for d in cursor.description or []]
        rows = cursor.fetchall() if q.limit is None else cursor.fetchmany(q.limit)
    except duckdb.InterruptException as e:
        raise SqlRefused("timeout", TIMED_OUT) from e
    except duckdb.Error as e:
        raise _engine_refusal(e, q) from e
    finally:
        with lock:
            finished = True
        timer.cancel()
    return GuardedResult(columns=columns, rows=list(rows), notes=q.notes)
