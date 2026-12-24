# SPDX-License-Identifier: Apache-2.0
"""The sqlglot expression classes sql_guard admits, snapshotted (issue #362).

sql_guard admits a node with ``isinstance(node, _ALLOWED)``, so a sqlglot release that adds a class under an allowed
one (say a ``ReadX(Func)`` under an allowed function) would widen the sandbox with no change in this repo. This test
lists every class the installed sqlglot admits and compares it with the list below: a Dependabot bump that adds or
drops one fails here and gets a person's look before the list is updated. Classes admitted only as a subclass of a
named one (Distribute, IntervalSpan, JSONCast, ObjectIdentifier, PivotAlias, PseudoType, Pseudocolumn, Sort and
TeradataNamed under sqlglot 30.38.0) are in the list too; whatever they are written as, DuckDB's own parse of the SQL
that runs must still pass the guard's re-read (issue #105).
"""

from __future__ import annotations

from sqlglot import exp

from health_data_registry import sql_guard

ADMITTED: frozenset[str] = frozenset(
    {
    "Abs", "Add", "Alias", "All", "And", "Any", "AnyValue", "ApproxDistinct", "ApproxQuantile", "ArgMax", "ArgMin",
    "Array", "ArrayContains", "ArraySize", "Avg", "Between", "BitwiseAnd", "BitwiseLeftShift", "BitwiseNot",
    "BitwiseOr", "BitwiseRightShift", "BitwiseXor", "Boolean", "Bracket", "CTE", "Case", "Cast", "Cbrt", "Ceil",
    "Coalesce", "Column", "Concat", "ConcatWs", "Contains", "Corr", "Count", "CountIf", "CovarPop", "CovarSamp",
    "CumeDist", "CurrentDate", "CurrentTimestamp", "DPipe", "DataType", "Date", "DateAdd", "DateDiff",
    "DateFromParts", "DateSub", "DateTrunc", "Day", "DayOfMonth", "DayOfWeek", "DayOfWeekIso", "DayOfYear",
    "DenseRank", "Distinct", "Distribute", "Div", "EQ", "EndsWith", "Except", "Exists", "Exp", "Extract", "Filter",
    "First", "FirstValue", "Floor", "From", "GT", "GTE", "Greatest", "Group", "Having", "Hour", "ILike",
    "Identifier", "If", "In", "IntDiv", "Intersect", "Interval", "IntervalSpan", "Is", "IsInf", "IsNan", "JSONCast",
    "Join", "Kurtosis", "LT", "LTE", "Lag", "Last", "LastDay", "LastValue", "Lead", "Least", "Left", "Length",
    "Like", "Limit", "Literal", "Ln", "Log", "LogicalAnd", "LogicalOr", "Lower", "Max", "Median", "Min", "Minute",
    "Mod", "Mode", "Month", "MonthsBetween", "Mul", "NEQ", "Neg", "Not", "NthValue", "Ntile", "Null", "NullSafeEQ",
    "NullSafeNEQ", "Nullif", "ObjectIdentifier", "Offset", "Or", "Order", "Ordered", "Pad", "Paren", "PercentRank",
    "PercentileCont", "PercentileDisc", "PivotAlias", "Pow", "PropertyEQ", "PseudoType", "Pseudocolumn", "Qualify",
    "Quantile", "Quarter", "Rank", "RegexpExtract", "RegexpFullMatch", "RegexpILike", "RegexpLike", "RegexpReplace",
    "RegrCount", "RegrIntercept", "RegrR2", "RegrSlope", "Replace", "Reverse", "Right", "Round", "RowNumber",
    "SafeDivide", "Second", "Select", "Sign", "SimilarTo", "Skewness", "Sort", "SplitPart", "Sqrt", "Star",
    "StartsWith", "Stddev", "StddevPop", "StddevSamp", "StrPosition", "StrToDate", "StrToTime", "Struct", "Sub",
    "Subquery", "Substring", "Sum", "Table", "TableAlias", "TeradataNamed", "TimeToStr", "TimestampAdd",
    "TimestampDiff", "TimestampSub", "TimestampTrunc", "Trim", "Trunc", "TryCast", "TsOrDsToDate", "Tuple", "Union",
    "Upper", "Variance", "VariancePop", "Week", "WeekOfYear", "Where", "Window", "WindowSpec", "With", "Xor", "Year",
    }
)  # fmt: skip


def _subclasses(root: type) -> set[type]:
    found: set[type] = set()
    stack = [root]
    while stack:
        for sub in stack.pop().__subclasses__():
            if sub not in found:
                found.add(sub)
                stack.append(sub)
    return found


def test_the_classes_the_guard_admits_match_the_reviewed_list() -> None:
    admitted = {c.__name__ for c in _subclasses(exp.Expr) if issubclass(c, sql_guard._ALLOWED)}
    added, dropped = sorted(admitted - ADMITTED), sorted(ADMITTED - admitted)
    assert not added and not dropped, (
        f"sqlglot now admits {added} and no longer admits {dropped}: review each new class (what it parses, and "
        "what DuckDB SQL it is written as), then update ADMITTED"
    )


def test_no_two_admitted_classes_share_a_name() -> None:
    """The list compares names, so a name must stand for one class."""
    admitted = [c.__name__ for c in _subclasses(exp.Expr) if issubclass(c, sql_guard._ALLOWED)]
    assert len(admitted) == len(set(admitted))
