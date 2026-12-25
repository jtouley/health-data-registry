"""Run a contract's ODCS quality rules on a table: every lake snapshot, every live read (#45 item 1).

A rule comes only from the contract (hard rule 1): its id, what it measures, the bound the publisher's codebook
or a reviewed structural fact sets, a dimension and a severity. Two outcomes are kept apart:

    data failure  the rule ran and the data is outside the bound. With severity error the result is "fail",
                  with severity warn it is "warn"; either way answers from the table carry a caveat in plain
                  words, and the data is never changed.
    rule error    the rule could not run (a column it names is gone, its SQL no longer fits the table) or ran
                  and returned no number (NULL, e.g. max() over no rows): the rule, not the data, needs a
                  maintainer, so it goes to the manifest's rule_errors (a drift issue) and never becomes a caveat
                  about the numbers. The generated dbt test raises an error on the same NULL (odcs_check.sql),
                  so the read path and the gate agree.

Beside the contract's own rules, three kinds of check are generated. The table must have rows (has_rows, severity
error): an empty table passes every count and value check, and "the table has rows" is an exact structural fact.
And every column that is not required gets a fill-rate check (severity warn): an all-empty column passes every
value check, so "is anything there at all" is asked separately. A flag column (flagFor) is empty wherever its
count is published, and a column the contract marks mayBeEmpty may be empty by design, so neither gets one. And
every column with an enum gets an invalidValues check (severity warn) on the values it lists, unless it is a flag
column or the contract already checks the column's values itself (enum_rules and own_value_rule, #193): a closed
list a contract states is checked.

Contract SQL is untrusted text (hard rule 3 lets a model draft a contract). A sql rule must pass the same guard as
query_sql (sql_guard.guard_sql: one SELECT, allowlisted functions, the contract's own columns) when the contract
loads, is re-checked as one SELECT before it runs, and lake snapshots are checked on a read-only, locked-down
connection (staging.check_snapshot).

The same rules become named dbt tests (transform_gen.py), so the transform build and the read path check the
same things.

What "not evaluated" covers (#156): a library invalidValues rule on a column with no values at all is not evaluated
(it blocks at error severity), because the rule judges that one column's values. A sql rule counts the rows its own
query names, so on an all-empty column it counts none and passes: its guarantee is only "no row breaks this", and
the column's fill-rate check is what says the column is empty. Every sql rule in the contracts is a count (COUNT, or
a CASE over counts; tests/test_quality.py checks this), so none returns NULL over an empty table; were one to, NULL
would be a rule error as above, and the rule should be rewritten as a count.

A warning may say which rows its rule judges (customProperties.appliesTo: column -> values, #608). Only an answer
that certainly reads none of them leaves the warning out (without_unread): a filter of what it reads pins one of
those columns to values all outside the list. Anything less keeps it. A failure, a check that never ran and a rule
error are never left out, and describe_dataset, list_caveats and get_provenance are not narrowed at all.

A run that leaves a check with no result proves nothing (issue #222). Every report carries the ids of the checks
it was asked to run (`expected_checks`); an expected check with neither a result nor a rule error, a result whose
status is not one run_rules writes, or a record with no result at all, is not evaluated, and that blocks, whatever
the check's severity. A malformed record is read as no record: nothing in it says a check passed. A contract that declares no
quality rules of its own still gets the generated checks, so its record is never empty; list_caveats says plainly
that it declares none.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import duckdb

from health_data_registry.dq_checks import RULE_ID, is_check
from health_data_registry.sql_guard import SqlRefused, guard_sql, require_single_select

DIMENSIONS = frozenset(
    {"accuracy", "completeness", "conformity", "consistency", "coverage", "timeliness", "uniqueness"}
)
SEVERITIES = frozenset({"error", "warn"})
LIBRARY_METRICS = frozenset({"invalidValues", "rowCount", "nullValues"})
# ODCS v3 comparison keys and what each asks of the measured number. "Between" leaves out both ends, as the standard
# defines it (mustBeBetween is mustBeGreaterThan and mustBeLessThan together); one exact number is mustBe.
COMPARATORS: dict[str, Callable[[Any, Any], bool]] = {
    "mustBe": lambda v, b: v == b,
    "mustNotBe": lambda v, b: v != b,
    "mustBeGreaterThan": lambda v, b: v > b,
    "mustBeGreaterOrEqualTo": lambda v, b: v >= b,
    "mustBeLessThan": lambda v, b: v < b,
    "mustBeLessOrEqualTo": lambda v, b: v <= b,
    "mustBeBetween": lambda v, b: b[0] < v < b[1],
    "mustNotBeBetween": lambda v, b: not (b[0] < v < b[1]),
}
FILL_RATE_PREFIX = "fill_rate_"
NOT_EVALUATED = "not_evaluated"  # a value rule whose column had no values: never a pass
# The test id of a rule error that stopped the whole run (judge_snapshot could not open the file): it stands for
# every expected check, so they are not also listed as having no result.
WHOLE_RUN = "contract-rules"

HAS_ROWS = "has_rows"  # the generated volume check
EMPTY_SHARE = "emptyShare"  # the generated fill-rate checks only: the share of rows with no value, 0 to 1
GUARD_TABLE = "rule_object"  # what {object} stands for while the guard checks a sql rule


class QualityRuleInvalid(ValueError):
    """A contract quality rule is malformed (caught when the registry loads, not when data is read)."""


class NoMeasurement(ValueError):
    """A rule ran but returned no number (NULL): a rule error, never a pass and never a zero."""


class NotEvaluated(NoMeasurement):
    """A value rule found no values in its column to judge: not evaluated, which is never a pass."""


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str  # "library" or "sql"
    description: str
    dimension: str
    severity: str
    comparator: str
    bound: Any
    column: str | None = None
    metric: str | None = None
    valid_values: tuple[Any, ...] = ()
    query: str | None = None
    # The column's mayBeEmpty: an all-empty column is then expected, so a value rule on it passes rather than
    # counting as not evaluated.
    may_be_empty: bool = False
    # The rule's customProperties.wholeLoad: it states what the publisher's whole load holds (an exact count of a
    # finished release, say). A load that differs fails it like any rule; only the dbt build of the synthetic
    # fixtures, a few made-up rows, takes it as a warning (transform_gen.py).
    whole_load: bool = False
    # The rule's customProperties.appliesTo: (column, values) pairs naming the rows it judges. Empty: all rows.
    applies_to: tuple[tuple[str, tuple[Any, ...]], ...] = ()

    def bound_text(self) -> str:
        words = {
            "mustBe": "should equal",
            "mustNotBe": "should not equal",
            "mustBeGreaterThan": "should be more than",
            "mustBeGreaterOrEqualTo": "should be at least",
            "mustBeLessThan": "should be less than",
            "mustBeLessOrEqualTo": "should be at most",
            "mustBeBetween": "should be more than {:g} and less than {:g}",
            "mustNotBeBetween": "should be at most {:g} or at least {:g}",
        }[self.comparator]
        b = self.bound
        return words.format(*b) if isinstance(b, list | tuple) else f"{words} {b:g}"


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


OBJECT = "{object}"
# A SQL comment, a double-quoted name or a single-quoted string, matched left to right, so an apostrophe inside a
# comment or a name (Men's) is never taken for the start of a string.
_TOKEN = re.compile(r"--[^\n]*|/\*.*?\*/|\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'", re.DOTALL)


def _protect(m: re.Match[str]) -> str:
    text = m.group(0)
    if text.startswith("'") and OBJECT in text:
        return "(" + text.replace(OBJECT, "{' || 'object}") + ")"
    return text


def object_sql(query: str, relation: str = OBJECT) -> str:
    """`query` with its {object} placeholder replaced by `relation`, outside string literals only (#570). A quoted
    value that holds the text {object} (an accepted label, say) is rewritten as the same value, built in two parts,
    so it is never read as the relation, here or by the dbt test that replaces {object} in this text again."""
    protected = _TOKEN.sub(_protect, query)
    return protected.replace(OBJECT, relation)


def _guard_rule_sql(query: str, columns: frozenset[str], where: str) -> None:
    """A sql rule must be one read-only SELECT over {object} that query_sql's guard accepts."""
    try:
        guard_sql(object_sql(query, GUARD_TABLE), allowed_tables={GUARD_TABLE: columns})
    except SqlRefused as e:
        raise QualityRuleInvalid(
            f"{where}: a sql rule is one read-only SELECT over {{object}} ({e.message})"
        ) from e


def _property(item: Mapping[str, Any], name: str, default: Any = None) -> Any:
    """One of a rule's customProperties, by name."""
    props = item.get("customProperties") or []
    return next(
        (c.get("value") for c in props if isinstance(c, Mapping) and c.get("property") == name), default
    )


def _applies_to(
    item: Mapping[str, Any], severity: str, enums: Mapping[str, tuple[Any, ...]], where: str
) -> tuple[tuple[str, tuple[Any, ...]], ...]:
    """A rule's customProperties.appliesTo (Rule.applies_to), checked strictly: a list that names a column or value
    the contract doesn't have would read as rows no answer ever reads, and the warning would be left out of all."""
    declared = _property(item, "appliesTo")
    if declared is None:
        return ()
    if severity != "warn":
        raise QualityRuleInvalid(
            f"{where}: appliesTo is for a warn rule; a failure is carried by every answer"
        )
    if not isinstance(declared, Mapping) or not declared:
        raise QualityRuleInvalid(f"{where}: appliesTo maps columns to the values the rule judges")
    for column, values in declared.items():
        if column not in enums:
            raise QualityRuleInvalid(
                f"{where}: appliesTo names {column!r}, which is not a column of the contract"
            )
        if not (isinstance(values, list) and values and all(isinstance(v, str) and v for v in values)):
            raise QualityRuleInvalid(f"{where}: appliesTo.{column} is a list of the values the rule judges")
        if enums[column] and (unknown := [v for v in values if v not in enums[column]]):
            raise QualityRuleInvalid(
                f"{where}: appliesTo.{column} holds values the column's enum doesn't list: {', '.join(unknown)}"
            )
    return tuple((str(column), tuple(values)) for column, values in declared.items())


def _whole_load(item: Mapping[str, Any], where: str) -> bool:
    """A rule's customProperties.wholeLoad (Rule.whole_load)."""
    whole = _property(item, "wholeLoad", False)
    if not isinstance(whole, bool):
        raise QualityRuleInvalid(f"{where}: wholeLoad must be true or false")
    return whole


def _rule(
    item: Mapping[str, Any], column: str | None, where: str, enums: Mapping[str, tuple[Any, ...]]
) -> Rule:
    rid = str(item.get("id") or "").strip()
    if not rid:
        raise QualityRuleInvalid(f"{where}: every quality rule needs an id")
    if not RULE_ID.match(rid):  # it names a dbt test, which the release gate matches by name
        raise QualityRuleInvalid(
            f"{where}: rule id {rid!r} must be lower-case letters, digits and underscores"
        )
    where = f"{where}.{rid}"
    kind = str(item.get("type") or "")
    if kind not in ("library", "sql"):
        raise QualityRuleInvalid(f"{where}: type must be library or sql")
    dimension, severity = str(item.get("dimension") or ""), str(item.get("severity") or "")
    if dimension not in DIMENSIONS:
        raise QualityRuleInvalid(f"{where}: dimension must be one of {', '.join(sorted(DIMENSIONS))}")
    if severity not in SEVERITIES:
        raise QualityRuleInvalid(f"{where}: severity must be error or warn")
    found = [k for k in COMPARATORS if k in item]
    if len(found) != 1:
        raise QualityRuleInvalid(f"{where}: give exactly one of {', '.join(COMPARATORS)}")
    comparator, bound = found[0], item[found[0]]
    if comparator.endswith("Between"):
        if not (isinstance(bound, list) and len(bound) == 2 and all(_number(b) for b in bound)):
            raise QualityRuleInvalid(f"{where}: {comparator} takes [low, high], two numbers")
        if bound[0] >= bound[1]:
            raise QualityRuleInvalid(
                f"{where}: {comparator} takes [low, high] with low below high; for one exact number use mustBe"
            )
    elif not _number(bound):
        raise QualityRuleInvalid(f"{where}: {comparator} takes a number")
    whole = _whole_load(item, where)
    applies = _applies_to(item, severity, enums, where)
    description = str(item.get("description") or "").strip()
    if not description:
        raise QualityRuleInvalid(f"{where}: every quality rule needs a description quoting its source")
    if kind == "sql":
        query = str(item.get("query") or "")
        if OBJECT not in object_sql(query) or not query.lstrip().upper().startswith("SELECT"):
            raise QualityRuleInvalid(f"{where}: a sql rule is one SELECT over {{object}}")
        _guard_rule_sql(query, frozenset(enums), where)
        return Rule(
            rid, kind, description, dimension, severity, comparator, bound, column, query=query,
            whole_load=whole, applies_to=applies,
        )  # fmt: skip
    metric = str(item.get("metric") or "")
    if metric not in LIBRARY_METRICS:
        raise QualityRuleInvalid(
            f"{where}: library metric must be one of {', '.join(sorted(LIBRARY_METRICS))}"
        )
    valid: tuple[Any, ...] = ()
    if metric in ("invalidValues", "nullValues") and column is None:
        raise QualityRuleInvalid(f"{where}: {metric} is a column rule; put it under the column")
    if metric == "invalidValues":
        valid = tuple((item.get("arguments") or {}).get("validValues") or ())
        if not valid:
            raise QualityRuleInvalid(f"{where}: invalidValues needs arguments.validValues from the codebook")
    return Rule(
        rid,
        kind,
        description,
        dimension,
        severity,
        comparator,
        bound,
        column,
        metric,
        valid,
        whole_load=whole,
        applies_to=applies,
    )


def parse_rules(doc: Mapping[str, Any], where: str) -> tuple[Rule, ...]:
    """Every quality rule in an ODCS contract: on the schema object and on its columns. Ids are unique."""
    schema = (doc.get("schema") or [{}])[0]
    props = schema.get("properties") or []
    enums = {
        str(p.get("name")): tuple(
            e.get("value") if isinstance(e, Mapping) else e for e in p.get("enum") or []
        )
        for p in props
    }
    # A custom rule is a dbt-expectations check (dq_checks.py): it runs in the dbt build, not here.
    rules = [_rule(q, None, where, enums) for q in schema.get("quality") or [] if not is_check(q)]
    for p in props:
        name = str(p.get("name"))
        empty_ok = any(
            isinstance(cp, Mapping) and cp.get("property") == "mayBeEmpty" and cp.get("value") is True
            for cp in p.get("customProperties") or []
        )
        rules += [
            replace(_rule(q, name, f"{where}.{name}", enums), may_be_empty=empty_ok)
            for q in p.get("quality") or []
            if not is_check(q)
        ]
    checks = [q.get("id") for q in schema.get("quality") or [] if is_check(q)]
    checks += [q.get("id") for p in props for q in p.get("quality") or [] if is_check(q)]
    ids = [r.id for r in rules] + [str(i) for i in checks]
    if len(set(ids)) != len(ids):
        raise QualityRuleInvalid(f"{where}: quality rule ids must be unique")
    if any(i.startswith((FILL_RATE_PREFIX, ENUM_PREFIX)) or i == HAS_ROWS for i in ids):
        raise QualityRuleInvalid(
            f"{where}: the id {HAS_ROWS} and ids starting {FILL_RATE_PREFIX} or {ENUM_PREFIX} are kept for the "
            "generated checks"
        )
    return tuple(rules)


# Abbreviations whose stop doesn't end a sentence, so a description's first sentence isn't cut after them.
_ABBREVIATIONS = re.compile(r"\b(?:e\.g|i\.e|etc|vs|approx|incl|no|U\.S|Dr|St)\.$", re.IGNORECASE)


def _first_sentence(text: str) -> str:
    """Up to the first ". " that ends a sentence, never one that ends an abbreviation such as "e.g."."""
    start = 0
    while (cut := text.find(". ", start)) != -1:
        if not _ABBREVIATIONS.search(text[: cut + 1]):
            return text[:cut]
        start = cut + 2
    return text


def _phrase(description: str) -> str:
    """A contract column description as a phrase inside a sentence: its first sentence, no closing stop."""
    first = _first_sentence(description.strip()).strip().rstrip(".")
    return first[:1].lower() + first[1:] if first[1:2].islower() else first


def has_rows_rule() -> Rule:
    """The generated volume check: an empty table passes every other check, so it must have rows."""
    return Rule(
        id=HAS_ROWS,
        kind="library",
        description="This copy of the source has no rows, so there is nothing to answer from.",
        dimension="completeness",
        severity="error",
        comparator="mustBeGreaterThan",
        bound=0,
        metric="rowCount",
    )


def fill_rate_rules(columns: Sequence[Any]) -> tuple[Rule, ...]:
    """One fill-rate check per contract column (registry.Column) that is not required, not a flag column
    (flagFor: empty wherever its count is published) and not marked mayBeEmpty, in contract order."""
    return tuple(
        Rule(
            id=f"{FILL_RATE_PREFIX}{c.name}",
            kind="library",
            description=f"No row has a value for {_phrase(c.description)}.",
            dimension="completeness",
            severity="warn",
            comparator="mustBeLessThan",
            bound=1.0,
            column=c.name,
            metric=EMPTY_SHARE,
        )
        for c in columns
        if not c.required and c.flag_for is None and not c.may_be_empty
    )


ENUM_PREFIX = "enum_"


def enum_rules(columns: Sequence[Any], own: Sequence[Rule] = ()) -> tuple[Rule, ...]:
    """One invalidValues check (severity warn) per contract column with an enum, so a closed list the contract
    states is checked, not only described (#193). A column the contract already checks itself keeps its own rule
    alone (own_value_rule), so a new value is reported once. A flag column (flagFor) is left out: its codes already
    have their own report of a code the list doesn't hold (#1152). Empty is never judged here: an empty value is
    the fill-rate check's question."""
    return tuple(
        Rule(
            id=f"{ENUM_PREFIX}{c.name}",
            kind="library",
            description=f"A value of {c.name} is not one the contract lists for it: a new value to review, never "
            "read as one of the listed ones.",
            dimension="conformity",
            severity="warn",
            comparator="mustBe",
            bound=0,
            column=c.name,
            metric="invalidValues",
            valid_values=tuple(c.enum),
            may_be_empty=True,
        )
        for c in columns
        if c.enum and c.flag_for is None and not any(own_value_rule(r, c.name) for r in own)
    )


def own_value_rule(rule: Rule, column: str) -> bool:
    """Does a contract rule already check which values `column` takes: an invalidValues or conformity rule on the
    column, or a sql rule that tests the column with NOT IN (e.g. "WHERE topic NOT IN (...)")?"""
    if rule.column == column and (rule.metric == "invalidValues" or rule.dimension == "conformity"):
        return True
    pattern = rf'(?<![\w])"?{re.escape(column)}"?\s+NOT\s+IN\b'
    return rule.kind == "sql" and re.search(pattern, str(rule.query or ""), re.IGNORECASE) is not None


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def measure_sql(rule: Rule, relation: str) -> str:
    """One SELECT returning the single number a rule compares, over `relation` (a quoted name or a dbt ref).

    The read path runs it on a snapshot or live table; the generated dbt test runs the same text on the model. It
    is built over the {object} placeholder, then object_sql puts the relation in, so a quoted value holding the
    text {object} (a contract's own query, or an accepted label) stays a value (#570).
    """
    return object_sql(_measure_sql(rule), relation)


def _measure_sql(rule: Rule) -> str:
    relation = OBJECT
    if rule.kind == "sql":
        return str(rule.query)
    if rule.metric == "rowCount":
        return f"SELECT count(*) FROM {relation}"  # noqa: S608 - quoted contract identifiers, literal codes
    c = _q(str(rule.column))
    empty = f"({c} IS NULL OR trim(CAST({c} AS VARCHAR)) = '')"
    if rule.metric == "nullValues":  # ODCS: how many rows have no value (blank text counts as empty)
        return f"SELECT count(*) FILTER (WHERE {empty}) FROM {relation}"  # noqa: S608 - quoted contract identifiers, literal codes
    if rule.metric == EMPTY_SHARE:  # the fill-rate check: the share of rows with no value; 1 means all empty
        return f"SELECT CASE WHEN count(*) = 0 THEN 0.0 ELSE count(*) FILTER (WHERE {empty}) / count(*) END FROM {relation}"  # noqa: S608 - quoted contract identifiers, literal codes
    listed = ", ".join(_lit(v) for v in rule.valid_values)
    if rule.may_be_empty:
        return f"SELECT count(*) FROM {relation} WHERE NOT {empty} AND {c} NOT IN ({listed})"  # noqa: S608 - quoted contract identifiers, literal codes
    # A value rule on a column with no values at all has nothing to judge: NULL, never a pass (NotEvaluated).
    return (
        f"SELECT CASE WHEN count(*) FILTER (WHERE NOT {empty}) = 0 THEN NULL "  # noqa: S608 - quoted contract identifiers, literal codes
        f"ELSE count(*) FILTER (WHERE NOT {empty} AND {c} NOT IN ({listed})) END FROM {relation}"
    )


def condition_sql(rule: Rule, value: str) -> str:
    """SQL that is true when `value` (the measured number) meets the rule's bound; the dbt test's pass condition."""
    b = rule.bound
    ops = {
        "mustBe": "=",
        "mustNotBe": "<>",
        "mustBeGreaterThan": ">",
        "mustBeGreaterOrEqualTo": ">=",
        "mustBeLessThan": "<",
        "mustBeLessOrEqualTo": "<=",
    }
    if rule.comparator == "mustBeBetween":
        return f"({value} > {_lit(b[0])} AND {value} < {_lit(b[1])})"
    if rule.comparator == "mustNotBeBetween":
        return f"({value} <= {_lit(b[0])} OR {value} >= {_lit(b[1])})"
    return f"{value} {ops[rule.comparator]} {_lit(b)}"


def measure(con: duckdb.DuckDBPyConnection, table: str, rule: Rule) -> tuple[float, int | None]:
    """The number a rule compares, and how many rows it affects where the number is a row count.

    Raises SqlRefused when the SQL is not one SELECT, and NoMeasurement when it returns no number.
    """
    sql = measure_sql(rule, _q(table))
    require_single_select(sql)  # defence in depth: the guard checked the rule when the contract loaded
    row = con.execute(sql).fetchone()
    if not row or row[0] is None:
        if rule.metric == "invalidValues":
            raise NotEvaluated("no row has a value in this column, so there was nothing to check")
        raise NoMeasurement("the check returned no number")

    value = float(row[0])
    counts = rule.metric in ("invalidValues", "nullValues") or (
        rule.kind == "sql" and rule.comparator == "mustBe" and rule.bound == 0
    )
    return value, int(value) if counts else None


def _caveat_start(status: str, checks: Any, expected: str) -> str:
    """The words a failed or warning check's caveat starts with, up to the number measured."""
    lead = (
        "A data check on this source failed"
        if status == "fail"
        else "A data check on this source gave a warning"
    )
    return f"{lead}: {str(checks).rstrip('.')} (it {expected}; this copy measured "


def _reads_none(rule: Rule, pins: Mapping[str, frozenset[str]]) -> bool:
    """Does a read certainly hold none of the rows the rule judges? Only when it pins one of the rule's columns
    (casefolded) to values that are all outside the rule's list, compared as labels (registry.label_key)."""
    from health_data_registry.registry import label_key

    return any(
        (read := pins.get(column.casefold()))
        and not {label_key(v) for v in read} & {label_key(v) for v in values}
        for column, values in rule.applies_to
    )


def without_unread(
    notes: Sequence[str], rules: Sequence[Rule], reads: Sequence[Mapping[str, frozenset[str]]]
) -> list[str]:
    """A table's notes without each warning about rows that none of `reads` holds. `reads` is one map per metric the
    answer read, of the values each column is pinned to; none at all (SQL written by hand) leaves every note.

    A note is matched by the words the contract's rule gives it now, so it works on notes stored with a snapshot or
    release as on a live read's, and a note that doesn't match stays."""
    warnings = [r for r in rules if r.severity == "warn"]
    unread = [r for r in warnings if r.applies_to and reads and all(_reads_none(r, pins) for pins in reads)]

    def start(r: Rule) -> str:
        return _caveat_start("warn", r.description, r.bound_text())

    # Two rules in the same words are told apart by nothing, so the note stays while either is read.
    left_out = {start(r) for r in unread} - {start(r) for r in warnings if r not in unread}
    return [n for n in notes if not n.startswith(tuple(left_out))]


def _judged(r: Mapping[str, Any]) -> bool:
    """A result with a status run_rules writes: an allowlist, so an unknown status is never read as a pass."""
    status = r.get("status")
    return status in ("pass", "fail", NOT_EVALUATED) or (status == "warn" and r.get("severity") == "warn")


@dataclass(frozen=True)
class QualityReport:
    results: tuple[dict[str, Any], ...]
    rule_errors: tuple[dict[str, str], ...]
    # The ids of every check the run was asked to make (rules_for): each must come back as a result or a rule
    # error, or the check never ran (issue #222). Stored as `expected_checks`, apart from each result's `expected`
    # (the bound the rule asks for).
    expected_checks: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": "contract-rules",
            "results": list(self.results),
            "rule_errors": list(self.rule_errors),
            "expected_checks": list(self.expected_checks),
        }

    @property
    def whole_run_error(self) -> bool:
        """The run itself could not start (the file is missing or can't be opened), so no check could run."""
        return any(e.get("test") == WHOLE_RUN for e in self.rule_errors)

    @property
    def never_ran(self) -> tuple[str, ...]:
        """Checks not evaluated, so they block: an expected check with neither a result nor a rule error, and a
        result whose status run_rules never writes. Empty when a whole-run error already stands for them all."""
        if self.whole_run_error:
            return ()
        seen = {str(r.get("test")) for r in self.results if _judged(r)}
        seen |= {str(e.get("test")) for e in self.rule_errors}
        odd = [str(r.get("test")) for r in self.results if not _judged(r)]
        return tuple(dict.fromkeys(i for i in [*self.expected_checks, *odd] if i not in seen))

    @property
    def ran_nothing(self) -> bool:
        """No result and no rule error at all. Every run has at least the volume check (has_rows), so an empty
        record means the checks never ran: it blocks, even when nothing says which checks were expected."""
        return not self.results and not self.rule_errors

    def caveats(self) -> list[str]:
        """Plain-words caveats for answers: data failures only (a broken rule is a maintainer's job).

        Each says what was found and what to do next (hard rule 12); the rule's id stays in the manifest.
        """
        out = []
        for r in self.results:
            if r["status"] == "pass" or not _judged(r):  # an unknown status blocks instead (never_ran)
                continue
            if r["status"] == NOT_EVALUATED:
                out.append(
                    f"A data check on this source could not be judged: {str(r['checks']).rstrip('.')} (no row has "
                    "a value in that column, so there was nothing to check). Compare with the publisher's page "
                    "before relying on these numbers."
                )
                continue
            if str(r["test"]).startswith(FILL_RATE_PREFIX):
                out.append(
                    f"{r['checks']} Answers that need it will be blank: ask for another measure, or check the "
                    "publisher's page."
                )
                continue
            out.append(
                f"{_caveat_start(r['status'], r['checks'], r['expected'])}{r['observed']:g}). The numbers are shown "
                "as the publisher released them; compare with the publisher's page before relying on them."
            )
        return out

    @property
    def blocking(self) -> bool:
        """True when a check never ran: an error-severity rule was not evaluated, a rule could not run, or an
        expected check has no result (or the record has none at all). A check that ran and failed never blocks: it
        qualifies the answer (ADR 0018, #243)."""
        unevaluated = any(map(_leaves_nothing_judged, self.results))
        return unevaluated or bool(self.rule_errors) or self.unchecked

    @property
    def unchecked(self) -> bool:
        """Some check never ran: an expected check has no result, or the record has none at all."""
        return self.ran_nothing or bool(self.never_ran)


def _failed_and_holds(r: Mapping[str, Any]) -> bool:
    return r.get("status") == "fail" and _leaves_nothing_judged(r)


def _leaves_nothing_judged(r: Mapping[str, Any]) -> bool:
    """An error-severity rule that was not evaluated, or no rows at all: a copy with no rows leaves nothing for any
    check to judge, so it never replaces the served one."""
    if r.get("status") == NOT_EVALUATED:
        return r.get("severity") == "error"
    return r.get("status") == "fail" and r.get("test") == HAS_ROWS


class QualityBlocked(ValueError):
    """A snapshot has a check that never ran, or no rows: it is never served or published. A check that ran and
    failed doesn't raise this; it qualifies the answer (QualityReport.blocking)."""


def expected_ids(contract: Any) -> tuple[str, ...]:
    """The id of every check a run of the contract's rules must report on (rules_for)."""
    return tuple(r.id for r in rules_for(contract))


def _report(q: Mapping[str, Any] | None, expected: Sequence[str]) -> QualityReport | None:
    """A stored quality record as a report; None when no contract-rules run wrote it or it is malformed (a list
    field that is not a list, an entry that is not a mapping), so nothing in it says a check passed.

    The checks expected are the record's own and the caller's (the contract's current rules), so a record can't
    drop a check from its own expected list and pass."""
    q = q or {}
    if not isinstance(q, Mapping) or q.get("tool") != "contract-rules":
        return None
    fields = [q.get(k) or [] for k in ("results", "rule_errors", "expected_checks")]
    if not all(isinstance(f, list | tuple) for f in fields):
        return None
    results, errors, own = fields
    if not all(isinstance(r, Mapping) for r in [*results, *errors]):
        return None
    wanted = tuple(dict.fromkeys([*(str(i) for i in own), *expected]))
    return QualityReport(tuple(results), tuple(errors), wanted)


def unchecked_message(
    dataset: str, quality: Mapping[str, Any] | None, *, expected: Sequence[str], publisher: str | None = None
) -> str | None:
    """Why a live or private table is not answered, in plain words; None when every expected check reported a
    verdict. The next step is the refusal code's own (query.NEXT_STEPS["quality_not_run"]), said once.

    The live and private paths answer a failed check with a caveat, but never a table whose checks did not all
    run: an expected check with no result, or a rule that could not run (issue #222), as the lake and publish
    paths judge the same record. run_rules reports on every rule it is given, so the no-result case is defence in
    depth; a rule error is the case that happens."""
    report = _report(quality, expected)
    if report is not None and not report.unchecked and not report.rule_errors:
        return None
    lead = f"{publisher} sent a table for {dataset}" if publisher else f"The table for {dataset} was read"
    return (
        f"{lead}, but not all of its data checks could run, so no numbers are shown for it. Other sources are "
        "not affected."
    )


NO_CHECKS_RAN = (
    "{dataset}: no data checks have run on this copy, so it is not served or published and the copy before it "
    "stays. Refresh it, or have a maintainer check the contract."
)


class PersonLevelFlagged(QualityBlocked):
    """A load the row guard reads as one row per person (hard rule 4's detection): it is stored whole, with the
    flag in its manifest, and nothing is deleted; it isn't served or published until masking on read is built."""


def person_level_message(dataset_id: str, reason: str) -> str:
    return (
        f"{dataset_id}: this load reads as one row per person ({reason.rstrip('.')}). It was saved and flagged, and "
        "nothing was deleted; it isn't served or published until masking on read is built, so the copy before it "
        "stays."
    )


def blocked_message(
    dataset: str, quality: Mapping[str, Any] | None, *, expected: Sequence[str]
) -> str | None:
    """Why a snapshot's quality record (a manifest's `quality`) blocks it, in plain words; None when it doesn't.

    `expected` is required: the contract's current checks (expected_ids). A caller with no contract passes ()
    and says so, so failing closed never depends on remembering an optional argument.

    Four kinds, named apart: a copy with no rows, an error-severity value rule with no values to judge, a rule
    that could not run (a metric error), and a check with no result (never evaluated: missing from the record, or
    with a status no run writes). Each leaves the copy unchecked or empty: it is kept for inspection, but LATEST
    stays where it was and export-public refuses it. Any other failed rule only qualifies. A missing or
    malformed record, one no contract-rules run wrote, or one with no result at all, blocks too (#222).
    """
    report = _report(quality, expected)
    if report is None or report.ran_nothing:
        return NO_CHECKS_RAN.format(dataset=dataset)
    parts = _blocking_parts(report, quality or {})
    if not parts:
        return None
    return (
        f"{dataset}: {' and '.join(parts)}, so this copy is not served or published and the copy before it "
        "stays. Compare the data with the publisher's page, then refresh, or have a maintainer fix the contract."
    )


def sample_blocked_message(
    dataset: str, quality: Mapping[str, Any] | None, *, expected: Sequence[str]
) -> str | None:
    """Why a development sample (refresh --max-rows) fails a blocking check, in plain words; None when it doesn't.

    A sample is kept as the local copy so a maintainer can work with it, and it is never published, but a failed
    blocking check still fails the command that built it: the build never fails open (issue #173).
    """
    report = _report(quality, expected)
    if report is None or report.ran_nothing:
        lead = f"{dataset}: no data checks have run on this development sample."
    else:
        parts = _blocking_parts(report, quality or {})
        if not parts:
            return None
        lead = (
            f"{dataset}: {' and '.join(parts)} on this development sample, so the refresh failed, although the "
            "sample was kept as the local copy (it holds only the first --max-rows rows)."
        )
    return (
        f"{lead} The sample stays as the local copy for development only and is never published. Compare the "
        "data with the publisher's page, then refresh without --max-rows, or have a maintainer fix the contract."
    )


def _blocking_parts(report: QualityReport, q: Mapping[str, Any]) -> list[str]:
    """What blocks a report, one plain phrase per kind; empty when nothing does."""
    if not report.blocking:  # the one definition of what blocks, for a fresh build and a rerun alike
        return []
    results = report.results
    failed = [str(r.get("test")) for r in results if _failed_and_holds(r)]
    unjudged = [
        str(r.get("test"))
        for r in results
        if r.get("status") == NOT_EVALUATED and r.get("severity") == "error"
    ]
    parts = []
    if failed:
        parts.append(f"the error-severity check{'s' if len(failed) > 1 else ''} {', '.join(failed)} failed")
    if unjudged:
        parts.append(
            f"the error-severity check{'s' if len(unjudged) > 1 else ''} {', '.join(unjudged)} could not be "
            "judged (no values to check)"
        )
    whole = [e for e in report.rule_errors if e.get("test") == WHOLE_RUN]
    broken = [str(e.get("test")) for e in report.rule_errors if e.get("test") != WHOLE_RUN]
    if whole:
        parts.append(
            f"the data checks could not run at all ({str(whole[0].get('error') or 'no reason given')})"
        )
    if broken:
        parts.append(f"the check{'s' if len(broken) > 1 else ''} {', '.join(broken)} could not run")
    # A check the record itself never listed was added to the contract after this copy was checked; one it
    # listed, or a result with a status no run writes, simply has no result.
    listed = set(map(str, q.get("expected_checks") or ()))
    odd = {str(r.get("test")) for r in results if not _judged(r)}
    missing = report.never_ran
    stale = [i for i in missing if listed and i not in listed and i not in odd]
    lost = [i for i in missing if i not in stale]
    if lost:
        parts.append(f"{_checks(lost)} no result")
    if stale:
        parts.append(f"{_checks(stale)} no result (this copy was checked against an older contract)")
    return parts


def _checks(ids: Sequence[str]) -> str:
    """'the check a has' or 'the checks a, b have'."""
    return f"the check {ids[0]} has" if len(ids) == 1 else f"the checks {', '.join(ids)} have"


def rules_for(contract: Any) -> tuple[Rule, ...]:
    """The volume check, the contract's own quality rules, the enum checks (enum_rules), then the fill-rate checks
    (fill_rate_rules)."""
    own = tuple(contract.quality)
    return (has_rows_rule(), *own, *enum_rules(contract.columns, own), *fill_rate_rules(contract.columns))


def run_rules(con: duckdb.DuckDBPyConnection, table: str, rules: Sequence[Rule]) -> QualityReport:
    """Every rule, each to a result or a rule error; the report names them all as expected."""
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for rule in rules:
        try:
            value, rows = measure(con, table, rule)
            ok = COMPARATORS[rule.comparator](value, rule.bound)
        except (
            NotEvaluated
        ):  # not a pass, and not a metric error: a result of its own that blocks (error rules)
            results.append(
                {
                    "test": rule.id,
                    "checks": rule.description,
                    "status": NOT_EVALUATED,
                    "rows_affected": None,
                    "dimension": rule.dimension,
                    "severity": rule.severity,
                    "column": rule.column,
                    "observed": None,
                    "expected": rule.bound_text(),
                }
            )
            continue
        except (duckdb.Error, SqlRefused, NoMeasurement, TypeError) as e:
            errors.append({"test": rule.id, "error": (str(e).splitlines() or [type(e).__name__])[0]})
            continue
        results.append(
            {
                "test": rule.id,
                "checks": rule.description,
                "status": "pass" if ok else ("fail" if rule.severity == "error" else "warn"),
                "rows_affected": rows,
                "dimension": rule.dimension,
                "severity": rule.severity,
                "column": rule.column,
                "observed": value,
                "expected": rule.bound_text(),
            }
        )
    return QualityReport(tuple(results), tuple(errors), tuple(rule.id for rule in rules))
