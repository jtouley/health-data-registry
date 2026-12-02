"""The read path: attach snapshots read-only, compile metrics to SQL, run guarded SQL, wrap every answer.

Every result carries the table, the SQL that produced it, the source and its version, and a one-line method,
so a clinician (or a grader) can check the number without trusting the model that relayed it.
"""

from __future__ import annotations

import contextlib
import threading
from collections import OrderedDict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import duckdb
import sqlglot

from health_data_registry import deadline
from health_data_registry import limits as _limits_module
from health_data_registry.registry import (
    Column,
    Dataset,
    Metric,
    Registry,
    Uncertainty,
    is_single_value,
    label_key,
    unpinned_non_additive,
)
from health_data_registry.registry import label_key_sql as registry_label_key_sql
from health_data_registry.sql_guard import (
    GuardedQuery,
    SumRules,
    guard_sql,
    harden,
    run_guarded,
    weekly_sum_message,
)
from health_data_registry.store import Manifest, latest_snapshot, snapshot_dir

# The most rows one answer holds (limits.QUERY_MAX_ROWS, HDR_QUERY_MAX_ROWS); read once at start-up.
MAX_ROWS = int(_limits_module.QUERY_MAX_ROWS.read())
MAX_PINNED = 2  # engines kept on older pinned versions, so the next page of an answer needn't rebuild one
LOADED_VALUES_TIMEOUT_S = 5.0  # describe_dataset never waits longer than this for one column's values
FilterValue = str | int | float | bool | Sequence[str | int | float | bool]


# What to do next after each kind of decline, in plain words. Every refusal carries one (DEFAULT_NEXT_STEP when
# its code has none of its own), so a clinician is never left at a dead end.
DEFAULT_NEXT_STEP = "Ask suggest_datasets with your whole question to see which sources can answer it."
NEXT_STEPS: dict[str, str] = {
    "unknown_condition": "Open describe_dataset for a source search_datasets lists, pick one of its condition "
    "labels, and ask again with that label.",
    "filter_matched_nothing": "Ask again with one of the values listed as available.",
    "no_snapshot": "Run the Something's wrong helper, which walks you through loading this source again.",
    "no_place_breakdown": "Ask again without places, or ask which sources report by state.",
    "too_many_rows": "Ask again for fewer places or a shorter span of years.",
    "no_sex_split": "Ask again without sex.",
    "index_not_built": "Search PubMed for the condition and place in the meantime.",
    "no_denominator": "Use get_series for the counts, or a rate the source publishes (describe_dataset says).",
    "ambiguous_condition": "Ask again with the full label of one series as the condition.",
    "nothing_to_compare": "Ask again with other_location or other_year.",
    "no_rate": "Use get_rate to see which places and years have both a count and a population.",
    "too_few_points": "Ask for a longer span of years, or use get_series to read the counts.",
    "would_combine_rates": "Use describe_dataset to see the filters, and ask for one published group at a time.",
    "publisher_unreachable": "Try again in a few minutes.",
    "publisher_too_slow": "Try again in a few minutes; the other sources' rows are shown as usual.",
    "publisher_busy": "Try again in a minute.",
    "contract_mismatch": "Ask again after the next release, or use list_sources to see what else is available.",
    "not_on_hub": "Use list_sources to see which sources this server reads.",
    "publisher_bad_table": "Try again later; if it keeps happening, run the Something's wrong helper.",
    "quality_not_run": "Try again later; if it keeps happening, run the Something's wrong helper.",
    "needs_single_value": "Ask for the year's total, or for one week.",
    "non_additive": "Use describe_dataset to see the values, then ask again for one of them, or ask to see each "
    "one on its own row.",
    "not_a_human_count": "Use get_series to read these counts as published; they are not cases in people, so "
    "there is no rate per 100,000 people.",
    "not_incidence": "Use get_series to read these counts as published. A trend in the counts themselves is "
    'available from get_trend with fit_on="counts".',
    "weekly_sum": "For a year's count, use get_series, which reads the year-to-date count at the year's last week, "
    "or ask for one week at a time.",
    "empty_in_sum": "Ask for the rows without adding them up, to see each value with its flag, or use get_series.",
    "sum_over_subquery": "Write the sum directly over the catalogued table, without an inner query or WITH table.",
    "bad_page": "Ask for page=1, or leave page out.",
    "no_such_page": "Ask for a page the answer has, or leave page out for page 1.",
    "bad_pin": "Copy the Next line from the previous page exactly, or ask again without page and pin.",
    "page_data_changed": "Ask the same question again without page and pin, and set the older pages aside.",
    "page_rows_changed": "Ask the same question again without page and pin, and set the older pages aside.",
    "too_slow": "Try again in a few minutes, or narrow the question: one condition, fewer places or fewer years.",
    "busy": "Try again in a minute.",
    "too_large": "Ask again for fewer columns or one measure.",
    "lake_unverified": "Run the Something's wrong helper. A maintainer can rebuild the source's local copy "
    "with refresh, or remove that source's folder from the local lake so the published release is read "
    "instead.",
    "too_much_memory": "Ask again for fewer columns, fewer groups or a shorter span of years.",
}

# query_sql's own refusals (sql_guard.SqlRefused) reuse the codes too_large and too_slow for a different cause than
# the hosted call limits above, so they have their own next steps.
SQL_NEXT_STEPS: dict[str, str] = {
    "too_large": "Ask for fewer values joined together, or split the question into smaller ones that return the "
    "parts as separate rows or columns.",
    "too_slow": "Compare the values with =, LIKE or ILIKE instead.",
}
SQL_NEXT_STEP = "Use get_series, get_rate or describe_dataset, which answer most questions without SQL."


def next_step_for(code: str | None) -> str:
    return NEXT_STEPS.get(code or "", DEFAULT_NEXT_STEP)


class QueryRefused(ValueError):
    """The question can't be answered this way; the message says why in plain words, next_step what to do."""

    def __init__(self, code: str, message: str, next_step: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.next_step = next_step or next_step_for(code)


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def within_period(sem: Any) -> str | None:
    """The column a source's running total is kept along within each period (NNDSS: week), or None.

    Declared by the semantic model: its cumulative_latest metrics' order_by, which SemanticModel validation
    requires to name one column, through dimensions declared non_additive. In such a source, late reports are
    added to the running total, not to the week they belong to, so a count per week is never added up across that
    column into a period's total: the running total at the period's last week is the period's count.
    """
    cols = {
        sem.dimension(str(m.order_by)).column
        for m in sem.metrics
        if m.aggregation == "cumulative_latest" and m.order_by
    }
    return cols.pop() if len(cols) == 1 else None


@dataclass(frozen=True)
class CompiledMetric:
    sql: str
    params: list[Any]
    columns: list[str]
    method: str


def compile_metric(
    ds: Dataset,
    metric_name: str,
    *,
    filters: Mapping[str, FilterValue] | None = None,
    group_by: Sequence[str] = (),
    period: Mapping[str, Any] | None = None,
) -> CompiledMetric:
    sem = ds.semantic
    try:
        metric = sem.metric(metric_name)
    except KeyError:
        names = ", ".join(m.name for m in sem.metrics)
        raise QueryRefused(
            "unknown_metric", f"{ds.id} has no metric {metric_name!r}. Metrics: {names}"
        ) from None
    measure = sem.measure(metric.measure)
    dims = {d.name: d for d in sem.dimensions}
    for d in metric.single_value_of:
        if measure.kind == "running_count":
            if d in group_by or not is_single_value((filters or {}).get(d)):
                raise QueryRefused(
                    "needs_single_value",
                    f"{metric.name} is a running total, so it is read at one {d}: filter {d} to a single value "
                    f"(normally the latest) and don't group by it. Adding up the running totals of several {d}s "
                    "would count the same cases many times.",
                )
        # A count whose values of d overlap (Michigan includes Detroit) or are different things (conditions): each
        # answer row holds one value of d, by a filter to one value or by grouping by it; never added across them.
        elif d not in group_by and not is_single_value((filters or {}).get(d)):
            raise QueryRefused(
                "needs_single_value",
                f"{metric.name} is never added up across {d}s: they overlap or count different things (for example "
                f"a state's count already includes its cities). Filter {d} to one value, or group by {d} to get one "
                "row each.",
            )
    within = within_period(sem)
    on_within = [
        d.name for d in sem.dimensions if d.column == within
    ]  # every name the model gives that column
    if (
        metric.aggregation == "sum"
        and measure.kind == "count"
        and on_within
        and not any(d in group_by or is_single_value((filters or {}).get(d)) for d in on_within)
    ):
        raise QueryRefused("weekly_sum", weekly_sum_message(str(within)))
    # The running-total column held under one of its names holds it under all of them.
    held_within = any(d in group_by or is_single_value((filters or {}).get(d)) for d in on_within)
    pinned_within = on_within if held_within else []

    def dim(name: str) -> str:
        if name not in dims:
            raise QueryRefused(
                "unknown_dimension", f"{ds.id} has no dimension {name!r}. Dimensions: {', '.join(dims)}"
            )
        return dims[name].column

    where: list[str] = [f"({f})" for f in metric.filters]
    params: list[Any] = []
    if metric.exclude_total_rows and ds.contract.total_rows:
        where.append(f"NOT coalesce(({ds.contract.total_rows}), false)")
    for name, value in (filters or {}).items():
        col = _q(dim(name))
        if isinstance(value, list | tuple):
            if not value:
                raise QueryRefused("empty_filter", f"filter {name} has no values")
            where.append(f"{col} IN ({', '.join('?' for _ in value)})")
            params.extend(value)
        else:
            where.append(f"{col} = ?")
            params.append(value)
    period_where: list[str] = []
    period_params: list[Any] = []
    period_col: str | None = None
    if period:
        time_dims = [d for d in sem.dimensions if d.type == "time"]
        pname = str(period.get("dimension") or (time_dims[0].name if time_dims else ""))
        if not pname or dims.get(pname) is None or dims[pname].type != "time":
            raise QueryRefused("no_time_dimension", f"{ds.id}: period needs a time dimension")
        tcol = dims[pname].column
        period_col = pname
        col = _q(tcol)
        is_date = ds.contract.column(tcol).physical_type in ("DATE", "TIMESTAMP")
        start, end = period.get("start"), period.get("end")
        # A year asked of a date dimension means that whole calendar year.
        if is_date and isinstance(start, int):
            start = f"{start}-01-01"
        if is_date and isinstance(end, int):
            end = f"{end}-12-31"
        is_text = ds.contract.column(tcol).physical_type == "VARCHAR"
        if is_text:
            # Text periods ("2025", "2025-01-04", "2025-26") compare as text: a year bound covers every value
            # that starts with that year.
            start = None if start is None else str(start)
            end = None if end is None else str(end) + "\uffff"
        cast = f"CAST(? AS {ds.contract.column(tcol).physical_type})" if is_date else "?"
        if start is not None:
            period_where.append(f"{col} >= {cast}")
            period_params.append(start)
        if end is not None:
            period_where.append(f"{col} <= {cast}")
            period_params.append(end)

    group_cols = [dim(g) for g in group_by]
    # Hard rule 2: a sum never adds across a dimension whose values overlap or count different things.
    loose = unpinned_non_additive(
        sem,
        metric,
        [*group_by, *(d for d, v in (filters or {}).items() if is_single_value(v)), *pinned_within],
    )
    if loose:
        # Plain words only (hard rule 12): each dimension's clinical description and the reason its values can't
        # be added, never the metric's or the dimension's internal name.
        what = "; ".join(
            f"{dims[d].description.rstrip('.')} ({dims[d].non_additive_reason or ''})".replace(" ()", "")
            for d in loose
        )
        one = "one of them" if len(loose) == 1 else "one value of each"
        raise QueryRefused(
            "non_additive",
            "These counts would be added up across groups that overlap or count different things: "
            f"{what}. Adding them together would count the same cases twice or mix different things into one "
            f"number, so nothing is added. Ask for {one}, or ask to see each one on its own row.",
            f"Use describe_dataset on {ds.id} to see the values you can choose, then ask again for {one}, or ask "
            "to see each one on its own row.",
        )
    select_dims = [f"{_q(c)} AS {_q(g)}" for g, c in zip(group_by, group_cols, strict=True)]
    m_col = _q(measure.column)
    bounds: list[tuple[str, str]] = []
    if isinstance(metric.uncertainty, Uncertainty):
        bounds = [
            ("lower", sem.measure(metric.uncertainty.lower).column),
            ("upper", sem.measure(metric.uncertainty.upper).column),
        ]
    table = _q(ds.id)
    flag = ds.contract.flag_column(measure.column)
    out_cols = [*group_by, metric.name, *(b for b, _ in bounds), *(["flag"] if flag else [])]
    if metric.aggregation == "cumulative_latest":
        return _compile_cumulative(
            ds, metric, where, params, period_where, period_params, period_col, group_by, filters or {}
        )
    where = where + period_where
    params = params + period_params
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    if metric.aggregation == "sum":
        # A group with any empty value has no total: sum() would skip the empty rows and return a smaller number
        # as if it were the whole count. suppressed_rows says how many were empty. An empty value is never read
        # as 0, whatever its flag: the codebook's "no reported cases" code ('-') stays an empty value with its
        # flag, never a number (issue #173).
        zero = flag.no_cases_code if flag else None
        is_empty = f"{m_col} IS NULL"
        empty = f"count(*) FILTER (WHERE {is_empty})"
        total = f"sum({m_col})"
        sel = [
            *select_dims,
            f"CASE WHEN {empty} = 0 THEN {total} END AS {_q(metric.name)}",
            f"{empty} AS suppressed_rows",
        ]
        out_cols = [*group_by, metric.name, "suppressed_rows", *(["flag"] if flag else [])]
        if flag:
            # The publisher's flags on the empty cells the sum had to leave out, so a gap is never silent.
            f_col = _q(flag.name)
            sel.append(
                f"string_agg(DISTINCT {f_col}, ', ' ORDER BY {f_col}) FILTER (WHERE {is_empty}) AS flag"
            )
        sql = f"SELECT {', '.join(sel)} FROM {table}{where_sql}"  # noqa: S608 - quoted contract identifiers, bound values
        if group_cols:
            sql += " GROUP BY ALL ORDER BY ALL"
        method = (
            f"Sum of {measure.name} ({measure.description or measure.kind})"
            + (f" by {', '.join(group_by)}" if group_by else "")
            + (
                ", publisher total rows excluded"
                if metric.exclude_total_rows and ds.contract.total_rows
                else ""
            )
            + ". A group with any suppressed or missing value has no total (never a partial sum); "
            "suppressed_rows gives how many of its values were empty."
            + (
                f" A count flagged '{zero}' (no reported cases, in the publisher's codebook) has no number and is "
                "never counted as 0: it is read as not reported (the maintainer's declaration in the contract), so a "
                "group that has one has no total."
                if zero is not None
                else ""
            )
        )
    else:
        # Rates, percents and estimates are read as published, never added up. One row per group or refuse.
        sel = [*select_dims, f"{m_col} AS {_q(metric.name)}", *(f"{_q(c)} AS {_q(b)}" for b, c in bounds)]
        if flag:
            sel.append(f"{_q(flag.name)} AS flag")
        # An empty published cell is a gap, never a silent blank (hard rule 2): not_published says so per row,
        # beside the publisher's flag where the contract has one.
        sel.append(f"{m_col} IS NULL AS not_published")
        out_cols = [*out_cols, "not_published"]
        sql = f"SELECT {', '.join(sel)} FROM {table}{where_sql}"  # noqa: S608 - quoted contract identifiers, bound values
        if group_cols:
            sql += " ORDER BY ALL"
        method = (
            f"{measure.name} as published ({measure.kind}); not summed. A row whose published cell is empty says "
            "so in not_published (suppressed or not published), never a blank read as a value."
        ) + (
            " Lower and upper are the publisher's own uncertainty bounds."
            if bounds
            else f" No uncertainty bounds: {metric.uncertainty_reason}"
            if metric.uncertainty == "none"
            else ""
        )
    return CompiledMetric(sql=sql, params=params, columns=out_cols, method=method)


def non_additive_columns(ds: Dataset) -> frozenset[str]:
    """Columns a sum in query_sql must filter to one value or group by: the semantic model's non_additive
    dimensions, and every categorical dimension a model leaves undeclared (fail closed). The period a running
    total is kept along (within_period) is left to sum_rules, whose refusal says why weeks never add up."""
    within = within_period(ds.semantic)
    return frozenset(
        d.column
        for d in ds.semantic.dimensions
        if (d.non_additive or (d.non_additive is None and d.type == "categorical")) and d.column != within
    )


def sum_rules(ds: Dataset) -> SumRules:
    """What a typed-SQL sum over this source must respect (sql_guard.SumRules), from its contract and model:
    the contract's totalRows and the columns that name an area (series' place dimensions and the columns
    totalRows reads), its measure columns (an empty one never counts as 0), and, where the model keeps a running
    total within each period, the per-week counts and running totals never added up across weeks."""
    sem = ds.semantic
    places = [s.location_dimension for s in sem.series] + [g.location_dimension for g in sem.generic_series]
    areas = {sem.dimension(p).column for p in places if p}
    if ds.contract.total_rows:
        tree = sqlglot.parse_one(ds.contract.total_rows, dialect="duckdb")
        areas |= {c.name for c in tree.find_all(sqlglot.exp.Column)}
    within = within_period(sem)
    return SumRules(
        total_rows=ds.contract.total_rows,
        areas=frozenset(a.casefold() for a in areas),
        measures=frozenset(c.name.casefold() for c in ds.contract.columns if c.role == "measure"),
        per_week=frozenset(
            m.column.casefold() for m in sem.measures if within and m.kind in ("count", "running_count")
        ),
        within=within.casefold() if within else None,
    )


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def label_key_sql(expr: str, renamed: Sequence[tuple[str, str]] = ()) -> str:
    """SQL for registry.label_key, then the contract's renamed labels mapped onto the label they continue."""
    key = registry_label_key_sql(expr)
    if not renamed:
        return key
    whens = " ".join(f"WHEN {_lit(label_key(a))} THEN {_lit(label_key(b))}" for a, b in renamed)
    return f"CASE {key} {whens} ELSE {key} END"


def _flag_text(flag: Column | None, code_sql: str) -> str:
    """SQL text for a publisher flag: its code and, where the contract quotes the codebook, what it means."""
    if flag is None or not flag.flag_codes:
        return f"'''' || {code_sql} || ''''"
    whens = " ".join(f"WHEN {_lit(c)} THEN {_lit(f"'{c}' = {m}")}" for c, m in flag.flag_codes)
    return f"CASE {code_sql} {whens} ELSE '''' || {code_sql} || '''' END"


def _compile_cumulative(
    ds: Dataset,
    metric: Metric,
    where: list[str],
    params: list[Any],
    period_where: list[str],
    period_params: list[Any],
    period_col: str | None,
    group_by: Sequence[str],
    filters: Mapping[str, FilterValue] = {},  # noqa: B006 - read only
) -> CompiledMetric:
    """A running total read at the last week that has a number in each period (e.g. NNDSS year-to-date).

    The next period's restatement (NNDSS: next year's prior-year column) is returned beside it, never in its
    place: the publisher's codebook doesn't say the two count the same thing, and for some conditions they
    differ widely. Each value says the week it comes from; neither is called final.
    """
    sem = ds.semantic
    time_dims = [d.name for d in sem.dimensions if d.type == "time" and d.name != metric.order_by]
    tname = period_col or (time_dims[0] if time_dims else None)
    if tname is None or tname not in group_by:
        raise QueryRefused(
            "needs_period",
            f"{metric.name} is a running total, so it is read once per {tname or 'period'}; "
            f"group by {tname or 'the time dimension'}.",
        )
    if tname == metric.order_by:
        raise QueryRefused(
            "needs_period", f"{metric.name} can't be grouped by {tname}, the within-period order."
        )
    # A running total is read once per group: with a place or condition neither grouped nor pinned, the last
    # week would pick one group's total at random instead of adding them up.
    loose = [
        d.name
        for d in sem.dimensions
        if d.type == "categorical" and d.name not in group_by and not is_single_value(filters.get(d.name))
    ]
    if loose:
        raise QueryRefused(
            "needs_grouping",
            f"{metric.name} is a running total kept separately for each {', '.join(loose)}, so it can't be read "
            f"for several at once: group by {', '.join(loose)} or filter each to one value.",
        )
    order_by = str(metric.order_by)
    col = {d.name: d.column for d in sem.dimensions}
    ob = _q(col[order_by])
    unit = "week" if "week" in order_by else order_by.replace("_", " ")
    span = "year" if "year" in tname else "period"
    others = [g for g in group_by if g != tname]
    # Publishers re-case and rename labels between years (NNDSS: MICHIGAN in 2024, Michigan from 2025), so a
    # period and its restatement are matched on the label key, with the contract's renamed labels mapped back.
    keys = [
        f"{label_key_sql(_q(col[g]), ds.contract.column(col[g]).renamed_labels)} AS {_q(g)}" for g in others
    ]
    t = _q(col[tname])
    m_col = sem.measure(metric.measure).column
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    def running(value_col: str, period_sql: str) -> str:
        """Per group and period: the last number published, the week it comes from, the period's last week,
        and the flag at that last week."""
        v = _q(value_col)
        fc = ds.contract.flag_column(value_col)
        last_flag = f"arg_max(coalesce({_q(fc.name)}, ''), {ob})" if fc else "''"
        cols = ", ".join([*keys, f"{period_sql} AS {_q(tname)}"])
        aggs = (
            f"arg_max({v}, {ob}) FILTER (WHERE {v} IS NOT NULL) AS v, "
            f"max({ob}) FILTER (WHERE {v} IS NOT NULL) AS v_at, max({ob}) AS last_at, {last_flag} AS last_flag"
        )
        return f"SELECT {cols}, {aggs} FROM base GROUP BY ALL"  # noqa: S608 - quoted contract identifiers

    m_flag = ds.contract.flag_column(m_col)
    gap = (
        f"'; later {unit}s have no number' || CASE WHEN c.last_flag <> '' THEN ' (flag at {unit} ' || c.last_at"
        f" || ': ' || {_flag_text(m_flag, 'c.last_flag')} || ')' ELSE '' END"
    )
    zero = m_flag.no_cases_code if m_flag else None
    # A period with no number (e.g. '-' in every week) stays empty, with its flag: the codebook's "no reported
    # cases" code is never counted as 0, so it is never added up or turned into a rate (issue #173).
    not_zero = (
        f" || CASE WHEN c.last_flag = {_lit(zero)} THEN '; read as not reported, never counted as 0' ELSE '' END"
        if zero is not None
        else ""
    )
    status = (
        f"CASE WHEN c.v IS NULL THEN 'no number published through {unit} ' || c.last_at"
        f" || CASE WHEN c.last_flag <> '' THEN ' (flag: ' || {_flag_text(m_flag, 'c.last_flag')} || ')' ELSE '' END"
        f"{not_zero}"
        f" WHEN c.v_at < c.last_at THEN 'incomplete: running total last published at {unit} ' || c.v_at"
        f" || ' of ' || c.last_at || {gap} || ', so this is not the {span} total'"
        f" WHEN {{ended}} THEN 'provisional: as published at {span} end (through {unit} ' || c.v_at || ')'"
        f" ELSE 'provisional: running total so far (through {unit} ' || c.v_at || ')' END"
    )
    flag_out = "CASE WHEN c.v_at IS DISTINCT FROM c.last_at THEN nullif(c.last_flag, '') END"
    ctes = f"WITH base AS (SELECT * FROM {_q(ds.id)}{where_sql}), cur AS ({running(m_col, t)})"  # noqa: S608 - quoted contract identifiers
    sel = [*(f"c.{_q(g)}" for g in group_by), f"c.v AS {_q(metric.name)}"]
    columns = [*group_by, metric.name, "period_status", "flag"]
    join = ""
    if metric.restated_by:
        r_col = sem.measure(metric.restated_by.measure).column
        r_flag = ds.contract.flag_column(r_col)
        ctes += f", nxt AS ({running(r_col, f'{t} - 1')})"
        join = " LEFT JOIN nxt n USING (" + ", ".join(_q(g) for g in [*others, tname]) + ")"
        status = status.replace("{ended}", "n.last_at IS NOT NULL")
        # Until a domain reviewer approves the two as the same count (resolution_policy), the next table's figure
        # is an unverified restatement: never a final disease count, never in place of the year's own total.
        r_status = (
            f"CASE WHEN n.last_at IS NULL THEN 'no next-{span} table yet'"
            f" WHEN n.v IS NULL THEN 'unverified_restatement: next {span}''s table has no number for this {span}'"
            f" || CASE WHEN n.last_flag <> '' THEN ' (flag: ' || {_flag_text(r_flag, 'n.last_flag')} || ')' ELSE '' END"
            f" ELSE 'unverified_restatement: as published in next {span}''s table (through {unit} ' || n.v_at || ')'"
            f" || CASE WHEN n.v_at < c.last_at THEN '; covers {unit}s 1-' || n.v_at || ' of ' || c.last_at"
            f" || ' only, not the whole {span}' ELSE '' END || '; not a final disease count' END"
        )
        sel += [
            f"{status} AS period_status",
            f"{flag_out} AS flag",
            "n.v AS restated",
            f"{r_status} AS restated_status",
            "CASE WHEN n.v_at IS DISTINCT FROM n.last_at THEN nullif(n.last_flag, '') END AS restated_flag",
        ]
        columns += ["restated", "restated_status", "restated_flag"]
    else:
        # Without a restatement there is no sign the period has ended, so the last week read is provisional.
        sel += [f"{status.replace('{ended}', 'false')} AS period_status", f"{flag_out} AS flag"]
    outer_where = [w.replace(t, f"c.{_q(tname)}", 1) for w in period_where]
    sql = f"{ctes} SELECT {', '.join(sel)} FROM cur c{join}"  # noqa: S608 - quoted contract identifiers, bound values
    if outer_where:
        sql += " WHERE " + " AND ".join(outer_where)
    sql += " ORDER BY ALL"
    method = (
        f"Running total ({sem.measure(metric.measure).name}) read at the last {unit} of each {span} that has a "
        f"number, labelled with that {unit}"
        + (
            f"; next {span}'s table's figure for the same {span} "
            f"({sem.measure(metric.restated_by.measure).name}) is kept as a separate observation, an unverified "
            f"restatement, with the {unit} it reaches. The two are never swapped or combined and neither is final "
            "until a domain reviewer approves that they count the same thing"
            if metric.restated_by
            else ""
        )
        + ("; publisher total rows excluded" if metric.exclude_total_rows and ds.contract.total_rows else "")
        + ". Weekly counts are never added up, because late reports land in the running total, not the week."
    )
    return CompiledMetric(sql=sql, params=[*params, *period_params], columns=columns, method=method)


def _limits() -> Any:
    from health_data_registry import limits

    return limits


def live_refusal(ds: Dataset, e: Exception) -> QueryRefused:
    """A failed live read in plain words, by what actually happened: the page sent no data, the publisher's table
    no longer matches the contract, or the publisher couldn't be reached. Each says what will help."""
    from health_data_registry.adapters.errors import LayoutError
    from health_data_registry.fetch import FetchRefused
    from health_data_registry.staging import StagingRefused

    e_ = ds.entry
    why = (
        "which is read live from the publisher because its terms don't allow us to keep a copy"
        if not e_.licence.redistribution
        else "which is read live from the publisher"
    )
    own_page = f"See the numbers on the publisher's own page ({e_.source.landing_url}), or use list_sources."
    if isinstance(e, FetchRefused) and e.code == "no_data":
        return QueryRefused(
            "publisher_sent_nothing",
            f"{e_.publisher}'s page for {e_.title} ({why}) opened but sent no data, so nothing could be read. "
            "Asking again soon is unlikely to help: the page may have changed.",
            next_step=own_page + " If it keeps happening, run the Something's wrong helper.",
        )
    if isinstance(e, LayoutError | StagingRefused):
        return QueryRefused(
            "publisher_layout_changed",
            f"{e_.publisher}'s table for {e_.title} ({why}) no longer matches how this dataset is described "
            "here, so nothing was read from it. Asking again won't help until a maintainer checks the change.",
            next_step=own_page + " Run the Something's wrong helper to tell the maintainer.",
        )
    return QueryRefused(
        "publisher_unreachable",
        f"{e_.publisher} could not be reached for {e_.title}, {why}. Try again in a few minutes.",
    )


def _live_enabled() -> bool:
    import os

    return os.environ.get("HDR_FETCH_AT_RUN_TIME", "1") != "0"


def _default_hub() -> Any:
    from health_data_registry.hub import Hub, cache_root, hub_from_env

    url = hub_from_env()
    return Hub(url=url, cache=cache_root()) if url else None


def _default_cache() -> Path:
    from health_data_registry.hub import cache_root

    return cache_root()


@dataclass
class Engine:
    """One in-memory DuckDB connection with every available source attached read-only, then locked down.

    A redistributable source comes from the local lake when it holds a snapshot (maintainers, CI), else from the
    published hub release (downloaded on first use, checked against its sha256, bounded cache). A restricted
    source (e.g. WHO GHO) is served live: fetched from the publisher per request, held in memory for at most
    live.LIVE_TTL_S (live.DASHBOARD_TTL_S for a dashboard read with the browser, stated in its provenance), and
    never written to disk (see live.py).
    """

    registry: Registry
    lake: Path
    manifests: dict[str, Manifest] = field(default_factory=dict)
    hub: Any = field(default_factory=_default_hub)  # hub.Hub | None
    cache: Path = field(default_factory=_default_cache)
    fetch_at_run_time: bool = field(default_factory=_live_enabled)
    getter: Any = None  # a crawl.Getter for live fetches; None builds the guarded HTTPS fetcher
    # Pairs of sources query_sql may combine (join, subquery or set operation). None is declared yet, so every
    # query_sql reads one source (ADR 0008); a pair is added only after a maintainer reviews the join.
    declared_joins: frozenset[frozenset[str]] = frozenset()
    _con: duckdb.DuckDBPyConnection | None = None
    _hub_files: dict[str, tuple[Path, Manifest]] = field(default_factory=dict)
    _live: dict[str, Any] = field(default_factory=dict)  # dataset id -> live.LiveTable (memory only)
    # Live tables that could not be loaded (dataset id -> why; refused once, then read afresh)
    _live_failed: dict[str, Exception] = field(default_factory=dict)
    _lake_refused: dict[str, QueryRefused] = field(
        default_factory=dict
    )  # lake snapshots that failed their checks
    _private: dict[str, Any] = field(default_factory=dict)  # dataset id -> (records, Manifest), memory only
    # Live or private tables whose data checks did not all run (dataset id -> why): refused once, never answered.
    _unchecked: dict[str, str] = field(default_factory=dict)
    # Lake snapshots to read instead of LATEST (dataset id -> snapshot id): a later page pinned to older data.
    lake_pins: dict[str, str] = field(default_factory=dict)
    # The sources the current call has read, in order (paging.respond clears it per call and reads it after).
    touched: dict[str, None] = field(default_factory=dict)
    _pinned: OrderedDict[tuple[tuple[str, tuple[str, str | None]], ...], Engine] = field(
        default_factory=OrderedDict
    )
    # isolation.Isolation: run every query in a killable child process (the hosted server). None runs queries on
    # this engine's own connection (stdio, the CLI): see isolation.py for why.
    isolation: Any = None
    _sources: list[Any] = field(default_factory=list)  # isolation.Source per table, as connect() set them up
    _sum_rules: dict[str, SumRules] = field(default_factory=dict)  # built once, on the first query_sql
    # The most one live read from a publisher may take of a call's deadline, in seconds (the hosted server sets it
    # from its config, HDR_LIVE_READ_S); None leaves a live read the whole deadline. Outside a deadline (stdio,
    # the CLI) it has no effect.
    live_read_s: float | None = None
    # How long a failed live read is answered from memory (limits.LIVE_FAILURE_KEPT, HDR_LIVE_FAILURE_S), so a
    # repeat question about a publisher that just failed answers at once instead of waiting for it again.
    live_failure_s: float = field(default_factory=lambda: _limits().LIVE_FAILURE_KEPT.read())
    _live_refused: dict[str, tuple[float, QueryRefused]] = field(default_factory=dict)
    # The hub's release manifest could not be read for a description (offline): don't ask again until a hub read
    # succeeds, so listing every source never waits on the network once per source.
    _hub_meta_failed: bool = False

    def sum_rules(self) -> dict[str, SumRules]:
        """Each source's SumRules for query_sql, built once from the registry (it never changes in a process)."""
        if not self._sum_rules:
            self._sum_rules = {ds.id: sum_rules(ds) for ds in self.registry}
        return self._sum_rules

    def connect(self) -> duckdb.DuckDBPyConnection:
        # Every read starts here: a call past its deadline (one the hosted guard gave up on) stops before it
        # touches the connection, so it never uses the engine alongside the next call.
        deadline.check()
        if self._con is not None:
            return self._con
        from health_data_registry.isolation import Source
        from health_data_registry.live import load_live
        from health_data_registry.quality import expected_ids, unchecked_message

        con = duckdb.connect(":memory:")
        parquet: list[str] = []
        self._lake_refused.clear()
        sources: list[Source] = []
        for ds in self.registry:
            if ds.entry.tier == "private":
                held = self._private.get(ds.id)
                if held is None:
                    continue  # read from its private store (private.read_rows) when first asked
                try:
                    staged = load_live(con, ds, held[0])  # in memory only, like a live table
                except Exception:  # noqa: BLE001 - one bad store must not break the other sources
                    del self._private[ds.id]
                    continue
                # A check that did not run is never answered (#222); run_rules reports on every rule, so this
                # holds against a rule error, and against a missing result as defence in depth.
                if why := unchecked_message(
                    ds.id, staged.quality.as_dict(), expected=expected_ids(ds.contract)
                ):
                    con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
                    del self._private[ds.id]
                    self._unchecked[ds.id] = why
                    continue
                self._unchecked.pop(ds.id, None)  # checked cleanly now: an older refusal no longer applies
                manifest = replace(  # its data checks reach answers as caveats, as a live table's do
                    held[1],
                    notes=[*held[1].notes, *staged.notes()],
                    silver=staged.staging.as_dict(),
                    quality=staged.quality.as_dict(),
                )
            elif not ds.entry.licence.redistribution:
                table = self._live.get(ds.id)
                if table is None:
                    continue  # restricted sources are never read from disk, even a maintainer's lake
                try:
                    report = load_live(con, ds, table.records)
                except Exception as e:  # noqa: BLE001 - one bad publisher table must not break the other sources
                    del self._live[ds.id]
                    self._live_failed[ds.id] = e
                    self._unchecked.pop(ds.id, None)  # this load's own refusal, not an older one
                    continue
                if why := unchecked_message(  # as for a private table above
                    ds.id,
                    report.quality.as_dict(),
                    expected=expected_ids(ds.contract),
                    publisher=ds.entry.publisher,
                ):
                    con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
                    del self._live[ds.id]
                    self._unchecked[ds.id] = why
                    continue
                self._unchecked.pop(ds.id, None)  # checked cleanly now: an older refusal no longer applies
                manifest = replace(
                    table.manifest,
                    notes=[*table.manifest.notes, *report.notes()],
                    silver=report.staging.as_dict(),
                    quality=report.quality.as_dict(),
                )
                sources.append(Source("live", ds.id, ds=ds, records=table.records))
            elif (found := self._lake_snapshot(ds)) is not None:
                path, manifest = found
                if not self._attach_lake(con, ds, path, manifest):
                    continue
                sources.append(Source("attach", ds.id, path=str(path / "data.duckdb")))
            elif ds.id in self._hub_files and not self._hub_intact(self._hub_files[ds.id][0]):
                del self._hub_files[
                    ds.id
                ]  # removed or changed in the cache: downloaded and checked again on next use
                continue
            elif ds.id in self._hub_files:
                file, manifest = self._hub_files[ds.id]
                lit = str(file).replace("'", "''")
                con.execute(f"CREATE VIEW {_q(ds.id)} AS SELECT * FROM read_parquet('{lit}')")  # noqa: S608 - quoted identifier, verified cache path
                parquet.append(str(file))
                sources.append(Source("parquet", ds.id, path=str(file)))
            else:
                continue
            self.manifests[ds.id] = manifest
        harden(con, allowed_paths=parquet)
        self._con = con
        self._sources = sources
        return con

    def _lake_refusal(self, ds: Dataset, message: str) -> QueryRefused:
        """A lake_unverified refusal whose next step names this lake's folder for the source."""
        from health_data_registry.hub import LAKE_UNVERIFIED

        return QueryRefused(
            LAKE_UNVERIFIED,
            message,
            next_step=(
                "Run the Something's wrong helper. A maintainer can rebuild this source's local copy with "
                f"`refresh {ds.id}`, or remove the folder {self.lake / 'datasets' / ds.id} so the published "
                "release is read instead."
            ),
        )

    def _attach_lake(
        self, con: duckdb.DuckDBPyConnection, ds: Dataset, path: Path, manifest: Manifest
    ) -> bool:
        """Check a lake snapshot (hub.verify_lake_snapshot) and attach it read-only; False, with the plain refusal
        kept for this source, when it fails. A damaged copy is that one source's refusal, never a crash of the others.
        """
        from health_data_registry.hub import HubError, verify_lake_snapshot

        alias = f"snap_{ds.id}"
        try:
            verify_lake_snapshot(ds, path, manifest)
            db = str(path / "data.duckdb").replace("'", "''")
            con.execute(f"ATTACH '{db}' AS {_q(alias)} (READ_ONLY)")
            con.execute(f"CREATE VIEW {_q(ds.id)} AS SELECT * FROM {_q(alias)}.{_q(ds.id)}")  # noqa: S608 - quoted contract identifiers, bound values
        except HubError as e:
            self._lake_refused[ds.id] = self._lake_refusal(ds, str(e))
            return False
        # A damaged manifest or file (a wrong type, a missing key, an unreadable or broken database) must not break
        # the other sources: it is this source's refusal.
        except (OSError, ValueError, LookupError, TypeError, AttributeError, duckdb.Error):
            with contextlib.suppress(duckdb.Error):  # best effort: nothing of it stays attached
                con.execute(f"DETACH DATABASE IF EXISTS {_q(alias)}")
            self._lake_refused[ds.id] = self._lake_refusal(
                ds,
                f"The local copy of {ds.entry.title} was not used, because it could not be checked or opened. "
                "No numbers were read from it.",
            )
            return False
        return True

    def _lake_snapshot(self, ds: Dataset) -> tuple[Path, Manifest] | None:
        """The lake snapshot of a source to read (LATEST, or the one a later page is pinned to); a damaged pointer
        or manifest is a refusal, not a crash."""
        try:
            sid = self.lake_pins.get(ds.id)
            if sid is None:
                return latest_snapshot(self.lake, ds.id)
            path = snapshot_dir(self.lake, ds.id, sid)
            return (
                (path, Manifest.read(path / "manifest.json")) if (path / "manifest.json").is_file() else None
            )
        except (OSError, ValueError, TypeError):
            self._lake_refused[ds.id] = self._lake_refusal(
                ds,
                f"The local copy of {ds.entry.title} was not used, because its LATEST pointer or manifest is "
                "damaged. No numbers were read from it.",
            )
            return None

    def _hub_intact(self, file: Path) -> bool:
        """Re-check a cached hub file's sha256 on every reconnect (a hub without that check: the file exists)."""
        check = getattr(self.hub, "still_intact", None)
        try:
            return bool(check(file)) if check is not None else file.is_file()
        except OSError:
            return False  # unreadable: downloaded and checked again on next use

    def _run(
        self, sql: str, params: Sequence[Any] = (), *, limit: int | None = None, guarded: GuardedQuery | None = None,
        timeout_s: float | None = None, tables: Collection[str] = (),
    ) -> tuple[list[str], list[Any]]:  # fmt: skip
        """Run one query: in a killable child process when this engine has an Isolation, else on the connection.

        `guarded` runs through sql_guard.run_guarded (query_sql); otherwise `sql` is trusted SQL this module built,
        with bound `params`, reading `tables`. Returns (columns, rows), at most `limit` rows (all when None). The
        child gets only the tables the query reads (a guarded query's own), so a large or broken table elsewhere
        never slows or fails it.
        """
        con = self.connect()
        if self.isolation is None:
            if guarded is not None:
                cols, got = run_guarded(con, guarded)
                return cols, list(got)
            cur = con.execute(sql, list(params))
            cols = [d[0] for d in cur.description or []]
            return cols, cur.fetchall() if limit is None else cur.fetchmany(limit)
        from health_data_registry.isolation import DEFAULT_JOB_TIMEOUT_S, IsolationRefused, Job

        reads = set(guarded.tables if guarded is not None else tables)
        job = Job(tuple(s for s in self._sources if s.dataset_id in reads), sql=sql, params=tuple(params),
                  limit=limit, guarded=guarded,
                  timeout_s=timeout_s or (20.0 if guarded is not None else DEFAULT_JOB_TIMEOUT_S))  # fmt: skip
        try:
            return self.isolation.run(job, deadline.remaining())  # type: ignore[no-any-return]
        except IsolationRefused as e:
            left = deadline.remaining()
            if e.code == "too_slow" and left is not None and left <= 0:
                raise deadline.DeadlineExceeded() from e  # the call's own budget ran out: its own message
            raise QueryRefused(e.code, e.message) from e

    def _reconnect(self) -> None:
        if self._con is not None:
            self._con.close()
        self._con = None
        self.manifests.clear()
        self.connect()

    def _hub_check(self, ds: Dataset) -> tuple[Any, Manifest | None]:
        """(the hub's reason it can't serve ds, or None; the release's description of ds without its data).

        Reads only the release manifest (already read at the hosted server's warm start). When the hub can't be
        reached, (None, None): nothing is claimed either way, and the hub isn't asked again until a read succeeds.
        """
        from health_data_registry.hub import HubError

        if self.hub is None or self._hub_meta_failed or not ds.entry.licence.redistribution:
            return None, None
        try:
            why = self.hub.readable(ds)
            return why, (None if why is not None else self.hub.described(ds))
        except deadline.DeadlineExceeded:
            raise
        except HubError:
            self._hub_meta_failed = True
            return None, None

    def unavailable(self, dataset_id: str) -> str | None:
        """Why this server can't read a source right now, in plain words, or None when it can (or can't tell
        without fetching from a publisher). Never downloads data: discovery tools call it for every source."""
        ds = self.registry.get(dataset_id)
        self.connect()
        if dataset_id in self.manifests:
            return None
        if dataset_id in self._lake_refused:
            return str(self._lake_refused[dataset_id])
        if ds.entry.tier == "private" or self._lake_snapshot(ds) is not None:
            return None
        why, _ = self._hub_check(ds)
        return str(why) if why is not None else None

    def described(self, dataset_id: str) -> Manifest | None:
        """The manifest of the copy this server reads for a source, loaded or not: the loaded copy's, else the hub
        release's own description of it (no data downloaded), else None. So discovery tools say the same thing
        whatever was asked before them."""
        self.connect()
        if (m := self.manifests.get(dataset_id)) is not None:
            return m
        ds = self.registry.get(dataset_id)
        if ds.entry.tier == "private" or self._lake_snapshot(ds) is not None:
            return None
        return self._hub_check(ds)[1]

    def hub_copy(self, dataset_id: str) -> bool:
        """Load a hub-served source's copy if this server can read it (describe_dataset shows its values whatever
        was asked before); never reads a publisher live. True when a copy is loaded."""
        ds = self.registry.get(dataset_id)
        self.connect()
        if dataset_id in self.manifests:
            return True
        if ds.entry.tier == "private" or not ds.entry.licence.redistribution or self.unavailable(dataset_id):
            return False
        if self._hub_check(ds)[1] is None:
            return False
        try:
            self.manifest(dataset_id)
        except QueryRefused:
            return False
        return dataset_id in self.manifests

    def prefetch_live(self, datasets: Sequence[Dataset]) -> dict[str, Exception]:
        """Read the live sources among `datasets` from their publishers at the same time, each within its own
        share of the call's deadline (live_read_s), before a question reads them one by one.

        One slow or unreachable publisher then costs one live read's time, not the sum of all of them, and never
        the other sources' answers. Returns each failed source's plain refusal (the caller reports it beside the
        other sources' rows); a source already in memory, or not read live, is left alone.
        """
        from concurrent.futures import ThreadPoolExecutor
        from contextvars import copy_context

        self.connect()
        unique = list({ds.id: ds for ds in datasets}.values())
        todo = [
            ds
            for ds in unique
            if not ds.entry.licence.redistribution
            and ds.entry.tier != "private"
            and ds.id not in self.manifests
            and ds.id not in self._live
            and self.fetch_at_run_time
        ]
        if not todo:
            return {}
        failed: dict[str, Exception] = {}
        with ThreadPoolExecutor(max_workers=len(todo), thread_name_prefix="live-read") as pool:
            futures = {ds.id: pool.submit(copy_context().run, self._read_live, ds) for ds in todo}
            for ds_id, fut in futures.items():
                try:
                    self._live[ds_id] = fut.result()
                except deadline.DeadlineExceeded:
                    raise
                except QueryRefused as e:
                    failed[ds_id] = e
        if len(failed) < len(todo):
            self._reconnect()
        return failed

    def _read_live(self, ds: Dataset) -> Any:
        """One live read from the publisher, within live_read_s of the call's deadline, one reader of the
        publisher's host at a time across this user's processes (access.HostLock); plain refusals only. A failure is
        remembered for live_failure_s, so the questions after it answer at once."""
        import time

        from health_data_registry.crawl import fetcher, shared_robots
        from health_data_registry.live import fetch_live

        kept = self._live_refused.get(ds.id)
        if kept is not None and time.monotonic() - kept[0] < self.live_failure_s:
            return self._remembered(kept)
        self._live_refused.pop(ds.id, None)
        # One access policy per server process: two live sources on one host keep its pace between them.
        get = self.getter or fetcher(self.registry, None, robots=shared_robots(self.registry))
        cap: float | None = None
        try:
            # The host's turn first (waiting for it isn't the publisher's time), then the read within its own cap.
            with self._host_turn(ds):
                left = deadline.remaining()
                if left is not None and self.live_read_s is not None and self.live_read_s < left:
                    cap = self.live_read_s
                with deadline.call_deadline(cap) if cap is not None else contextlib.nullcontext():
                    return fetch_live(ds, get)
        except deadline.DeadlineExceeded as e:
            if cap is None or (deadline.remaining() or 0) <= 0:
                raise  # the call's own budget ran out: its own plain message
            refused = QueryRefused(
                "publisher_too_slow",
                f"{ds.entry.publisher} didn't answer within {self.live_read_s:.0f} seconds for {ds.entry.title}, "
                "which is read live from the publisher, so it was left out of this answer. Other sources are not "
                "affected. Try again in a few minutes.",
            )
            self._live_refused[ds.id] = (time.monotonic(), refused)
            raise refused from e
        except QueryRefused:
            raise  # the host is busy with another reader: not the publisher's failure, so not remembered
        except Exception as e:  # noqa: BLE001 - any publisher failure becomes one plain refusal
            refused = live_refusal(ds, e)
            self._live_refused[ds.id] = (time.monotonic(), refused)
            raise refused from e

    def _remembered(self, kept: tuple[float, QueryRefused]) -> Any:
        import time

        when, refused = kept
        ago = max(1, round(time.monotonic() - when))
        again = max(1, round((self.live_failure_s - (time.monotonic() - when)) / 60))
        raise QueryRefused(
            refused.code,
            f"{refused} (This was found {ago} second{'s' if ago != 1 else ''} ago; the publisher is asked again in "
            f"about {again} minute{'s' if again != 1 else ''}.)",
            next_step=refused.next_step,
        )

    @contextlib.contextmanager
    def _host_turn(self, ds: Dataset) -> Any:
        """Hold the publisher host's lock (access.HostLock, shared by this user's processes: refreshes, other
        servers, and this server's other live reads of the host) for one live read. It waits only while a whole
        read (live_read_s) still fits in the call's deadline, so the wait never eats the time the rest of the
        answer needs; outside a deadline it waits up to one read's time."""
        import time

        from health_data_registry.access import CrawlStopped, HostLock

        one_read = self.live_read_s or _limits().LIVE_READ.default
        left = deadline.remaining()
        wait = max(0.0, left - one_read) if left is not None else one_read
        until = time.monotonic() + wait
        while True:
            try:
                lock = HostLock(ds.entry.source.host)
                break
            except CrawlStopped as e:
                left = until - time.monotonic()
                if left <= 0:
                    raise QueryRefused(
                        "publisher_busy",
                        f"Another read of {ds.entry.publisher}'s pages is running on this server, so "
                        f"{ds.entry.title} wasn't read now. Try again in a minute.",
                    ) from e
                time.sleep(min(0.5, left))
            except OSError:  # no lock folder can be made here: read without it, as before
                yield
                return
        with lock:
            yield

    def _obtain(self, ds: Dataset) -> bool:
        """Bring one source in: from the hub release, or live from the publisher (memory only)."""
        from health_data_registry.hub import HubError

        if ds.entry.tier == "private":
            self._private[ds.id] = self._read_private(ds)
            return True
        if ds.entry.licence.redistribution:
            if self.hub is None:
                return False
            try:
                self._hub_files[ds.id] = self.hub.snapshot(ds)
            except HubError as e:
                raise QueryRefused(e.code, str(e)) from e
            self._hub_meta_failed = False
            return True
        if not self.fetch_at_run_time:
            return False
        self._live[ds.id] = self._read_live(ds)
        return True

    def _read_private(self, ds: Dataset) -> tuple[list[dict[str, Any]], Manifest]:
        """A private-tier source's rows from its own store (local, then its private hub dataset), with a manifest
        that carries its version and provenance; plain-words refusals when it can't be read."""
        from health_data_registry import private

        e = ds.entry
        try:
            got = private.read_rows(self.lake, ds)
        except private.PrivateRefused as err:
            raise QueryRefused(
                "private_store_refused",
                f"{e.title} is kept in a private store, and that store isn't set up safely right now, so "
                f"nothing was read from it. Open the abstracts on {e.source.landing_url} instead, and tell the "
                "maintainer so they can fix the store's settings.",
            ) from err
        if got is None:
            raise QueryRefused(
                "private_store_unavailable",
                f"{e.title} is kept in a private store because its terms don't allow a public copy, and this "
                f"setup can't reach that store, so no rows are shown. Open the abstracts on {e.source.landing_url} "
                "instead, or ask the maintainer to connect the private store.",
            )
        records = [{k: (None if v is None else str(v)) for k, v in r.items()} for r in got.rows]
        urls: list[str] = []
        shas: list[str] = []
        cols = [("source_url", "raw_sha256")] + [
            (f"{api}_source_url", f"{api}_raw_sha256") for api in ("openalex", "europepmc")
        ]
        for r in got.rows:
            for u, h in cols:
                if r.get(u) and r.get(h) and r[h] not in shas:
                    urls.append(str(r[u]))
                    shas.append(str(r[h]))
        when = max((str(r.get("retrieved_at") or "") for r in got.rows), default="")
        notes = private.notes(ds)
        if not got.complete:
            notes.insert(
                0, "These rows come from a sample harvest, not the whole supplement, so some are missing."
            )
        m = Manifest(
            dataset=ds.id,
            snapshot_id=f"private-{got.version}",
            contract_version=ds.contract.version,
            semantic_version=ds.semantic.version,
            catalog_status=e.status,
            retrieved_at=when,
            source_urls=urls,
            raw_sha256=shas,
            row_count=len(records),
            licence=e.licence.id,
            redistribution=False,
            partial=not got.complete,
            origin="private",
            release_ref=got.revision,
            notes=notes,
        )
        return records, m

    def manifest(self, dataset_id: str) -> Manifest:
        self.connect()
        ds = self.registry.datasets.get(dataset_id)
        live = self._live.get(dataset_id)
        if ds is not None and live is not None and not live.fresh():
            del self._live[dataset_id]  # past the in-memory limit: read the publisher again
            self._reconnect()
        m = self.manifests.get(dataset_id)
        if m is None and dataset_id in self._lake_refused:
            raise self._lake_refused[dataset_id]  # never fall back quietly from a copy that failed its checks
        if m is None and ds is not None and self._obtain(ds):
            self._reconnect()
            m = self.manifests.get(dataset_id)
        if m is None and (why := self._unchecked.pop(dataset_id, None)):
            raise QueryRefused("quality_not_run", why)  # the next question reads the table afresh
        if m is None and dataset_id in self._live_failed:
            cause = self._live_failed.pop(dataset_id)  # the next question reads the publisher afresh
            refused = live_refusal(ds, cause) if ds is not None else None
            if refused is not None and refused.code == "publisher_layout_changed":
                import time

                self._live_refused[dataset_id] = (
                    time.monotonic(),
                    refused,
                )  # it won't change by asking again
                raise refused
            raise QueryRefused(
                "publisher_bad_table",
                f"{ds.entry.publisher if ds else 'The publisher'} sent a table for {dataset_id} that could not be "
                "read (a value did not match its column), so no numbers are shown for it. Other sources are not "
                "affected. Try again later; if it keeps happening, run the Something's wrong helper.",
            )
        if m is not None:
            self.touched[dataset_id] = None
        if m is None:
            raise QueryRefused(
                "no_snapshot",
                f"This setup has reading data turned off for {dataset_id} (neither the open data hub nor the "
                "publisher is read), so there are no numbers to show.",
            )
        return m

    def _serves(self, pins: Mapping[str, tuple[str, str | None]]) -> bool:
        """Does this engine read exactly these versions (snapshot id, hub release tag) of these sources?"""
        for dataset_id, version in pins.items():
            if dataset_id not in self.registry.datasets:
                return False
            try:
                m = self.manifest(dataset_id)
            except QueryRefused:
                return False
            if (m.snapshot_id, m.release_ref) != version:
                return False
        return True

    def _hub_at(self, pins: Mapping[str, tuple[str, str | None]]) -> Any:
        """The hub read at the pinned release tag, when the pins name one and this hub can be read at another."""
        from health_data_registry.hub import RELEASE_TAG, Hub

        refs = {r for _, r in pins.values() if r}
        if not refs or self.hub is None:
            return self.hub
        ref = refs.pop()
        # One answer reads one release; a local hub copy has only its own; and a pin may only name a tagged
        # release, never a bare commit (which could be any unreleased or pull-request commit of the hub).
        if refs or not self.hub.is_remote or not RELEASE_TAG.fullmatch(ref):
            return None
        if self.hub.revision() == ref:
            return self.hub
        return Hub(url=f"{self.hub.url.split('@')[0]}@{ref}", cache=self.cache, max_bytes=self.hub.max_bytes,
                   api=self.hub.api)  # fmt: skip

    def at(self, pins: Mapping[str, tuple[str, str | None]]) -> Engine | None:
        """An engine that reads exactly the pinned versions (this one when it does), or None when they are gone.

        A later page names the versions its first page read. This engine serves them if it still does; otherwise
        an engine on the pinned hub release or lake snapshot (kept for the next page, at most two) serves them;
        restricted sources are never re-read for an old page, because their copies are never kept.
        """
        key = tuple(sorted(pins.items()))
        try:
            if self._serves(pins):
                return self
            if key in self._pinned:
                self._pinned.move_to_end(key)
                return self._pinned[key]
            hub = self._hub_at(pins)
            if hub is None and any(r for _, r in pins.values()):
                return None
            alt = Engine(registry=self.registry, lake=self.lake, hub=hub, cache=self.cache, fetch_at_run_time=False,
                         getter=self.getter, isolation=self.isolation, lake_pins={i: s for i, (s, r) in pins.items() if r is None})  # fmt: skip
            if not alt._serves(pins):
                alt.close(release_hub=alt.hub is not self.hub)
                return None
        except deadline.DeadlineExceeded:
            raise  # out of time is not "the data changed" (DeadlineExceeded is an OSError)
        except (QueryRefused, ValueError, OSError):  # an old release that can't be read is gone
            return None
        self._pinned[key] = alt
        while len(self._pinned) > MAX_PINNED:
            _, old = self._pinned.popitem(last=False)
            old.close(release_hub=old.hub is not self.hub)
        return alt

    def engines(self) -> list[Engine]:
        """This engine and the pinned ones it keeps: every connection a call may be using."""
        return [self, *self._pinned.values()]

    def close(self, *, release_hub: bool = True) -> None:
        """Close the connection and (unless another engine shares the hub) give back the hub files its views
        read, so the cache may evict them."""
        if self._con is not None:
            self._con.close()
            self._con = None
        if release_hub and hasattr(self.hub, "release_files"):
            self.hub.release_files()

    def provenance(self, dataset_id: str) -> dict[str, Any]:
        """Where a source's numbers come from, without downloading anything: origin, contract, product, release."""
        from health_data_registry.product import load_ports
        from health_data_registry.publish import HF_PREFIX, add_to_claude

        ds = self.registry.get(dataset_id)
        self.connect()
        m = self.manifests.get(dataset_id)
        port = load_ports(self.registry.root).get(ds.contract.id)
        why = None if m is not None else self.unavailable(dataset_id)
        told = None if m is not None or why is not None else self.described(dataset_id)
        if why is not None:
            origin = why  # the reason, said as a sentence that starts with the source's title
        elif told is not None:
            origin = (
                f"the open data hub, release {told.release_ref} ({told.release_id}); its data are downloaded "
                "on first use"
            )
            m = told
        elif m is not None:
            origin = {
                "lake": "the local lake (a maintainer's copy)",
                "hub": f"the open data hub, release {m.release_ref} ({m.release_id})",
                "publisher": f"{ds.entry.publisher}, read live at {m.retrieved_at[:16]} UTC and not stored",
                "private": f"the source's private store, version {m.snapshot_id} (never published)",
            }.get(m.origin, m.origin)
        elif ds.entry.tier == "private":
            origin = "not loaded yet: the source's private store, read when asked (never published)"
        elif ds.entry.licence.redistribution:
            origin = (
                f"not loaded yet: the open data hub ({self.hub.url}) on first use"
                if self.hub is not None
                else "not loaded yet: no open data hub is configured (HDR_HUB)"
            )
        else:
            origin = (
                f"{ds.entry.publisher}, read live when asked (never stored)"
                if self.fetch_at_run_time
                else "not available: reading this publisher live is turned off"
            )
        return {
            "data_from": origin,
            "contract_id": ds.contract.id,
            "contract_version": ds.contract.version,
            "release_contract_version": m.release_contract_version if m else None,
            "data_product": port.product_id if port else None,
            "output_port": port.name if port else None,
            "release_id": m.release_id if m else None,
            "release_ref": m.release_ref if m else None,
            "run_date": m.run_date if m else None,
            "release_files": dict(m.release_files) if m else {},
            "quality": dict(m.quality) if m and m.quality else {"tool": None, "results": []},
            "add_to_claude": add_to_claude(
                ds,
                hub_url=self.hub.url.split("@")[0]
                if self.hub is not None and self.hub.url.startswith(HF_PREFIX)
                else None,
                tag=m.release_ref if m else None,
            ),
        }

    def query_metric(
        self,
        dataset_id: str,
        metric: str,
        *,
        filters: Mapping[str, FilterValue] | None = None,
        group_by: Sequence[str] = (),
        period: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ds = self.registry.get(dataset_id)
        manifest = self.manifest(dataset_id)
        cm = compile_metric(ds, metric, filters=filters, group_by=group_by, period=period)
        _, rows = self._run(cm.sql + f" LIMIT {MAX_ROWS + 1}", cm.params, tables=(dataset_id,))
        m = ds.semantic.metric(metric)
        if m.aggregation == "none" and group_by:
            keys = [tuple(r[: len(group_by)]) for r in rows]
            if len(keys) != len(set(keys)):
                raise QueryRefused(
                    "would_combine_rates",
                    "More than one published figure matches some of the groups asked for. Each published figure "
                    "is read on its own and never added to another, so nothing is shown rather than one picked "
                    "at random.",
                )
        elif m.aggregation == "none" and len(rows) > 1:
            raise QueryRefused(
                "would_combine_rates",
                "This figure is published separately for each group and is never added up, so one figure "
                "can't be given for all of them together.",
            )
        method = (
            f"{manifest.notes[0]} {cm.method}" if manifest.origin in ("publisher", "private") else cm.method
        )
        return envelope(ds, manifest, cm.columns, rows, sql=cm.sql, params=cm.params, method=method)

    def distinct_values(self, dataset_id: str, column: str) -> list[Any]:
        """Every value a dimension column takes in the snapshot (for matching place names)."""
        ds = self.registry.get(dataset_id)
        self.manifest(dataset_id)
        if column not in ds.contract.column_names:
            raise QueryRefused("unknown_column", f"{dataset_id} has no column {column}")
        sql = f"SELECT DISTINCT {_q(column)} FROM {_q(dataset_id)} ORDER BY 1"  # noqa: S608 - quoted contract identifiers
        _, rows = self._run(sql, tables=(dataset_id,))
        return [r[0] for r in rows if r[0] is not None]

    def loaded_values(
        self, dataset_id: str, column: str, timeout_s: float = LOADED_VALUES_TIMEOUT_S
    ) -> list[Any] | None:
        """The values a column takes in a copy that is already on this computer, or None when there is none.

        Never downloads or reads the publisher (describe_dataset is a catalog lookup), and gives up after
        timeout_s, so a slow or broken copy can't hold up the answer."""
        ds = self.registry.get(dataset_id)
        try:
            con = self.connect()
        except (duckdb.Error, OSError):
            return None
        if dataset_id not in self.manifests or column not in ds.contract.column_names:
            return None
        sql = f"SELECT DISTINCT {_q(column)} FROM {_q(dataset_id)} ORDER BY 1"  # noqa: S608 - quoted contract identifiers
        if self.isolation is not None:
            try:
                _, rows = self._run(sql, timeout_s=timeout_s, tables=(dataset_id,))
            except QueryRefused as e:
                if e.code == "busy":  # a poisoned engine: the clinician is told, and no further child starts
                    raise
                return None  # slow, too big or broken here: describe_dataset carries on without the values
            except OSError:
                return None
            # A DeadlineExceeded isn't caught: the call's whole budget is gone, so the call ends with its message.
            return [r[0] for r in rows if r[0] is not None]
        timer = threading.Timer(timeout_s, con.interrupt)
        timer.start()
        try:
            rows = con.execute(sql).fetchall()
        except (duckdb.Error, OSError):
            return None
        finally:
            timer.cancel()
        return [r[0] for r in rows if r[0] is not None]

    def query_sql(self, sql: str) -> dict[str, Any]:
        self.connect()
        available = {ds.id: ds.contract.column_names for ds in self.registry}
        q: GuardedQuery = guard_sql(
            sql,
            allowed_tables=available,
            declared_joins=self.declared_joins,
            max_rows=MAX_ROWS + 1,  # one more than is shown, so a cut is seen and said (ADR 0018)
            ordered=True,
            non_additive={ds.id: non_additive_columns(ds) for ds in self.registry},
            sum_rules=self.sum_rules(),
        )
        for t in sorted(q.tables):
            if t in self.registry.datasets:
                self.manifest(t)  # brings a hub or run-time source onto this computer on first use
        cols, rows = self._run(q.sql, guarded=q)
        matched = self._matched(sql, available) if len(rows) > MAX_ROWS else None
        ids = sorted(t for t in q.tables if t in self.manifests)
        notices = [
            n
            for i in ids
            if self.manifests[i].origin in ("publisher", "private")
            for n in self.manifests[i].notes
        ]
        if len(ids) == 1:
            ds = self.registry.get(ids[0])
            out = envelope(
                ds, self.manifests[ids[0]], cols, rows, sql=q.sql, params=[],
                method=" ".join(["Read-only SQL.", *q.notes]), matched=matched,
            )  # fmt: skip
            return out
        caveats = list(notices)
        for i in ids:  # each source's review state and licence travel with a joined answer too
            ds = self.registry.get(i)
            if ds.entry.status != "reviewed":  # the maintainer's recorded review (decisions.py)
                caveats.append(
                    f"{i}: this dataset's contract is a draft that no maintainer has reviewed yet."
                )
            caveats += [f"{i}: {c}" for c in ds.entry.caveats]
        if len(rows) > MAX_ROWS:
            caveats.insert(0, capped_note(matched))
        return {
            "columns": cols,
            "rows": [list(r) for r in rows[:MAX_ROWS]],
            "truncated": len(rows) > MAX_ROWS,
            "matched_rows": matched,
            "sql": q.sql,
            "sources": [_source(self.registry.get(i), self.manifests[i]) for i in ids],
            "method": " ".join(["Read-only SQL across datasets.", *q.notes]),
            "caveats": caveats,
        }

    def _matched(self, sql: str, available: Mapping[str, frozenset[str]]) -> int | None:
        """How many rows a query matches before the answer's cap: the same query, guarded again, counted. None when
        the count can't be run (it is then said as 'more than' the cap)."""
        from health_data_registry.sql_guard import SqlRefused

        try:
            inner = sqlglot.parse_one(sql, read="duckdb")
            counted = sqlglot.select("count(*) AS n").from_(sqlglot.exp.Subquery(this=inner, alias="matched"))
            q = guard_sql(
                counted.sql(dialect="duckdb"),  # the whole query is guarded again, as the original was
                allowed_tables=available,
                declared_joins=self.declared_joins,
                max_rows=1,
                non_additive={ds.id: non_additive_columns(ds) for ds in self.registry},
                sum_rules=self.sum_rules(),
            )
            _, rows = self._run(q.sql, guarded=q)
        except (SqlRefused, QueryRefused, duckdb.Error, sqlglot.errors.SqlglotError):
            return None
        return int(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else None

    def _tables(self) -> dict[str, frozenset[str]]:
        self.connect()
        return {i: self.registry.get(i).contract.column_names for i in self.manifests}


def _source(ds: Dataset, m: Manifest) -> dict[str, Any]:
    return {
        "dataset": ds.id,
        "title": ds.entry.title,
        "publisher": ds.entry.publisher,
        "source_urls": m.source_urls[:3] + (["..."] if len(m.source_urls) > 3 else []),
        "landing_url": ds.entry.source.landing_url,
        "retrieved_at": m.retrieved_at,
        "raw_sha256": list(m.raw_sha256),
        "snapshot_id": m.snapshot_id,
        "contract_version": m.contract_version,
        "review_status": ds.entry.status,  # the maintainer's recorded review (decisions.py), not the snapshot's
        "partial_snapshot": m.partial,
        "licence": ds.entry.licence.id,
        "terms_url": ds.entry.licence.terms_url,
        "citation": ds.entry.citation,
        "data_from": m.origin,
        "release_id": m.release_id,
        "release_ref": m.release_ref,
        "release_contract_version": m.release_contract_version,
        "release_files": dict(m.release_files),
    }


def capped_note(matched: int | None) -> str:
    """What a capped answer says: how many rows are shown, how many the question matched, and how to read the rest."""
    if matched is None:
        return f"Only the first {MAX_ROWS:,} rows are shown; the question matches more than that."
    return (
        f"Only the first {MAX_ROWS:,} rows are shown, of the {matched:,} the query matches: an answer holds at most "
        f"{MAX_ROWS:,} rows. To read the rest, narrow it with WHERE (one year, one place), count or group with "
        f"GROUP BY, or ask for the next rows with ORDER BY and LIMIT {MAX_ROWS} OFFSET {MAX_ROWS}."
    )


def envelope(
    ds: Dataset,
    m: Manifest,
    columns: list[str],
    rows: Sequence[Sequence[Any]],
    *,
    sql: str,
    params: list[Any],
    method: str,
    matched: int | None = None,
) -> dict[str, Any]:
    truncated = len(rows) > MAX_ROWS
    out = [list(r) for r in rows[:MAX_ROWS]]
    notes = list(ds.entry.caveats)
    if ds.entry.status != "reviewed":  # the maintainer's recorded review of this contract (decisions.py)
        notes.insert(0, "This dataset's contract is a draft that no maintainer has reviewed yet.")
    if m.partial:
        # A development sample (refresh --max-rows) is served locally even when a blocking check failed on it;
        # the refresh exited 1 for it, and every answer from it says so too.
        from health_data_registry.quality import expected_ids, sample_blocked_message

        checked = (m.quality or {}).get(
            "tool"
        ) == "contract-rules"  # a live read's partial copy has no checks
        if checked and (
            blocked := sample_blocked_message(ds.id, m.quality, expected=expected_ids(ds.contract))
        ):
            notes.insert(0, blocked)
        notes.insert(0, "This snapshot is a partial sample, not the full dataset.")
    if truncated:
        notes.insert(0, capped_note(matched))
    notes = list(m.notes) + notes  # e.g. a hub release built with another contract version comes first
    return {
        "columns": columns,
        "rows": out,
        "row_count": len(out),
        "truncated": truncated,
        "matched_rows": matched if truncated else len(out),
        "sql": sql,
        "params": params,
        "method": method,
        "source": _source(ds, m),
        "caveats": notes,
        "uncertainty": "Observed counts carry no uncertainty interval."
        if ds.entry.shape in ("surveillance_series", "frequency_table")
        else "Uncertainty bounds are shown only where the publisher gives them.",
    }
