"""The read path: attach snapshots read-only, compile metrics to SQL, run guarded SQL, wrap every answer.

Every result carries the table, the SQL that produced it, the source with its snapshot id and contract version,
and a one-line method, so a clinician (or a grader) can check the number without trusting the model that relayed it.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

from health_data_registry import deadline, derived_marts, history
from health_data_registry.data_findings import LOAD_RESULTS, other_notes, said_of
from health_data_registry.period_status import (
    PART_YEAR,
    PART_YEARS,
    PERIOD_END_UNSTATED,
    period_status_sql,
    select_period_status,
    summed_period_status_sql,
)
from health_data_registry.registry import (
    Column,
    Contract,
    Dataset,
    Dimension,
    Measure,
    Metric,
    Registry,
    Uncertainty,
    data_notes,
    filter_pins,
    is_single_value,
    label_key,
    unpinned_non_additive,
)
from health_data_registry.registry import label_key_sql as registry_label_key_sql
from health_data_registry.research_tags import ResearchTagsError
from health_data_registry.sql_guard import (
    GuardedQuery,
    GuardedResult,
    SumRules,
    Suppressed,
    guard_sql,
    harden,
    run_guarded,
)
from health_data_registry.sql_quoting import quote_ident as _q
from health_data_registry.staging import ContractLayoutRefused, period_mark_sql
from health_data_registry.store import (
    Manifest,
    ProvenanceClash,
    latest_snapshot,
    snapshot_dir,
)

_ops_log = logging.getLogger("health_data_registry.ops")  # content passes the hosted privacy filter
MAX_PINNED = 2  # engines kept on older pinned versions, so the next page of an answer needn't rebuild one
LOADED_VALUES_TIMEOUT_S = 5.0  # describe_dataset never waits longer than this for one column's values
FilterValue = str | int | float | bool | Sequence[str | int | float | bool]


# What one tool call read, for the hosted server's content-free counters (hosted.Metrics; the maintainer's decision
# of 12 Dec 2026: "if we need to give 5000 rows to give an answer then we need to optimize"). No row cap stops an
# answer: every read returns every row, and a large one is counted so its mart can be aggregated further. Each read
# is (the catalog source_ids it read, the rows it returned). It is noted before it runs, with no rows yet, so one
# that times out, runs out of memory or is refused by the engine is still counted against its source (#815). Only a
# source_id the registry resolved is noted, never an argument, a value or SQL text. Nothing is noted outside
# reads_in_call (stdio, the CLI).
@dataclass(frozen=True)
class Read:
    sources: tuple[str, ...]
    rows: int | None  # None: it didn't finish


_READS: ContextVar[list[Read] | None] = ContextVar("reads", default=None)


@contextlib.contextmanager
def reads_in_call() -> Iterator[list[Read]]:
    """Collect every read the engine makes in this context (one hosted tool call) into the list it yields."""
    reads: list[Read] = []
    token = _READS.set(reads)
    try:
        yield reads
    finally:
        _READS.reset(token)


def _note_read(sources: Collection[str]) -> Callable[[int | None], None]:
    """Note a read that is about to run, and return what to call once it has: with its row count, or with None for a
    lookup of a column's values, which is counted only when it doesn't finish."""
    reads = _READS.get()
    if reads is None:
        return lambda rows: None
    noted = Read(tuple(sorted(sources)), None)
    reads.append(noted)

    def finished(rows: int | None) -> None:
        if rows is None:
            reads.remove(noted)
        else:
            reads[reads.index(noted)] = replace(noted, rows=rows)

    return finished


# What to do next after each kind of decline, in plain words. Every refusal carries one (DEFAULT_NEXT_STEP when
# its code has none of its own), so a clinician is never left at a dead end.
DEFAULT_NEXT_STEP = "Ask suggest_datasets with your whole question to see which sources can answer it."
NEXT_STEPS: dict[str, str] = {
    "unknown_condition": "Open describe_dataset for a source search_datasets lists, pick one of its condition "
    "labels, and ask again with that label.",
    "filter_matched_nothing": "Ask again with one of the values listed below.",
    "no_snapshot": "Run the Something's wrong helper, which walks you through loading this source again.",
    "no_place_breakdown": "Ask again without places, or ask which sources report by state.",
    "too_many_rows": "Ask again for fewer places or a shorter span of years.",
    "index_not_built": "Search PubMed for the condition and place in the meantime.",
    "no_discovery_settings": "Use suggest_datasets or search_datasets for the sources that are loaded. To have "
    "this list set up here, run the Something's wrong helper and mention this message.",
    "no_discovery_index": "Use suggest_datasets or search_datasets for the sources that are loaded; to see what else "
    "a publisher offers, open its own data portal (CDC's is data.cdc.gov).",
    "discovery_index_refused": "Use suggest_datasets or search_datasets for the sources that are loaded, and tell the "
    "maintainer so they can fix the store's settings.",
    "discovery_index_token_refused": "Use suggest_datasets or search_datasets for the sources that are loaded, and "
    "tell the maintainer so they can fix the store's settings.",
    "conference_not_indexed": "Ask again for a conference the abstract index holds, or search PubMed.",
    "years_not_indexed": "Ask again for years the abstract index holds, or search PubMed.",
    "index_incomplete": "Search the conference's own abstract site for the years not fully indexed, or search PubMed.",
    "multi_valued_running_total": "Ask without grouping by that list, or filter it to the values you want.",
    "bad_years": "Ask again with a year (2024) or a span of years (2023-2025).",
    "bad_count_by": "Ask again with count_by set to conference, year or tag (or several).",
    "no_denominator": "Use get_series for the counts, or a rate the source publishes (describe_dataset says).",
    "ambiguous_condition": "Ask again with the full label of one series as the condition.",
    "nothing_to_compare": "Ask again with other_location or other_year.",
    "too_few_points": "Ask for a longer span of years, or use get_series to read the counts.",
    "no_publication_pairs": "Use get_series to read its figures by year.",
    "bad_cutoff": "Ask again with drop_largest values of 1 or more (each leaves out that many of the largest changes), "
    "or leave drop_largest out.",
    "no_such_week": "Ask for a week from 1 to the MMWR year's last week (52 or 53), or leave week out for the latest "
    "week in the registry's copy.",
    "publisher_unreachable": "Try again in a few minutes.",
    "not_covered": "Ask about the years it covers, or ask which other sources cover those asked.",
    "not_loaded": "Ask suggest_datasets with your whole question to see the other sources that can answer it, or read "
    "the figures on the publisher's page.",
    "publisher_bad_table": "Try again later; if it keeps happening, run the Something's wrong helper.",
    "quality_not_run": "Try again later; if it keeps happening, run the Something's wrong helper.",
    "needs_single_value": "Ask for the year's total, or for one week.",
    "non_additive": "Use describe_dataset to see the values, then ask again for one of them, or ask to see each "
    "one on its own row.",
    "not_a_human_count": "Use get_series to read these counts as published; they are not cases in people, so "
    "there is no rate per 100,000 people.",
    "no_population_by_group": "Use get_series to read each group's count as published, or the publisher's own "
    "rate for that group where it has one (describe_dataset says).",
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
    "reply_too_large": "Ask again for fewer columns, fewer places or a shorter span of years.",
    "contract_mismatch": "Ask suggest_datasets which other sources answer the question, or run the server on your "
    "own computer, which reads the source from the publisher; the maintainer rebuilds the release.",
    "no_release": "Run the server on your own computer (see the setup guide), which can load the sources itself.",
    "hub_unreachable": "Try again in a few minutes; the open data release could not be reached.",
    "hub_missing_file": "Run the Something's wrong helper, so the maintainer can rebuild the release.",
    "hub_hash_mismatch": "Run the Something's wrong helper, so the maintainer can rebuild the release.",
    "hub_bad_manifest": "Run the Something's wrong helper, so the maintainer can rebuild the release.",
    "hub_bad_build": "Run the Something's wrong helper, so the maintainer can rebuild the release.",
    "no_rows": "Use describe_dataset to see the years, places and conditions the source holds, and ask for one of them.",
    "unknown_column": "Use describe_dataset to see the source's columns, and ask again with one of them.",
    "unknown_dimension": "Use describe_dataset to see the values you can filter on, and ask again with one of them.",
    "unknown_metric": "Use describe_dataset to see the figures the source gives, and ask again with one of them.",
    "unknown_table": "Use search_datasets to find the source_id, and query that table by its source_id.",
    "empty_filter": "Ask again with at least one value to filter on, or without that filter.",
    "method_provenance_clash": "Read the figures on the publisher's own page for now (get_provenance gives the "
    "link), and run the Something's wrong helper so the maintainer hears of it; asking again won't help.",
    # Both are raised with the publisher's own page in their next step (_publisher_page_step): get_provenance can't
    # give it, since it reads the source first and meets the same refusal.
    "live_models_stale": "Run the Something's wrong helper so the maintainer rebuilds this server; asking again "
    "won't help.",
    "publisher_layout_changed": "Run the Something's wrong helper so the maintainer hears of it.",
    "not_on_hub": "Ask suggest_datasets which sources this server serves, or run the server on your own computer "
    "(see the setup guide), which can load this source.",
    "modelled_measure": "Run the IHME GBD connector call given below. For observed counts here, ask "
    "get_series for the condition without the modelled measure.",
    "served_as_other_measure": "Use get_series to read the figures as the publisher gives them.",
    "no_breakdown": "Ask again without that subgroup, or for one of the groups listed below.",
    "private_store_unavailable": "Open the abstracts on the publisher's page named above, and search PubMed for "
    "the published papers.",
    "private_store_empty": "Open the abstracts on the publisher's page named above, search PubMed, and ask again "
    "in a few days.",
    "private_store_refused": "Open the abstracts on the publisher's page named above, and tell the maintainer.",
    "private_store_token_refused": "Open the abstracts on the publisher's page named above, and tell the maintainer.",
    "private_store_left_out": "Open the publisher's page named above, or ask suggest_datasets which other sources "
    "cover the question.",
}

# What suggest_datasets says of a source the open data release refuses for a reason that has no phrase of its own
# (hub.HubError.phrase): never "fits" for a source whose numbers would be refused.
NOT_SERVED_OTHERWISE = "can't be read on this server right now (its open data release can't serve it)"

# query_sql's own refusals (sql_guard.SqlRefused) reuse the code too_large for a different cause than
# the hosted call limits above, so they have their own next steps; slow_function is theirs alone.
SQL_NEXT_STEPS: dict[str, str] = {
    "too_large": "Ask for fewer values joined together, or split the question into smaller ones that return the "
    "parts as separate rows or columns.",
    "slow_function": "Compare the values with =, LIKE or ILIKE instead.",
    "no_table": "Use search_datasets to find the source_id, add FROM and that source_id, and ask again.",
}
SQL_NEXT_STEP = "Use get_series, get_rate or describe_dataset, which answer most questions without SQL."


def next_step_for(code: str | None) -> str:
    return NEXT_STEPS.get(code or "", DEFAULT_NEXT_STEP)


def place_set_declared(ds: Dataset) -> bool:
    """Does the source declare a page per place (html_table page places), so a live read can be scoped to some?"""
    from health_data_registry.source_config import HtmlTableConfig

    cfg = ds.entry.source.config()
    return isinstance(cfg, HtmlTableConfig) and cfg.pages is not None and cfg.pages.place_set() is not None


def place_match_key(text: str) -> str:
    """How a place asked for is compared with a place a source declares: the place geo.py knows it as, else its
    label key (tools._place_key's rule for a column with no renamed labels)."""
    from health_data_registry import geo
    from health_data_registry.registry import norm_label

    p = geo.place(text)
    return p.name if p is not None else norm_label(text)


class QueryRefused(ValueError):
    """The question can't be answered this way; the message says why in plain words, next_step what to do."""

    def __init__(self, code: str, message: str, next_step: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.next_step = next_step or next_step_for(code)


def _publisher_page_step(ds: Dataset, code: str) -> str:
    """The next step of a refusal that another question can't get past: the publisher's own page, by its address,
    then the code's own step."""
    return (
        f"Read the figures on {ds.entry.publisher}'s own page, {ds.entry.source.landing_url}, for now. "
        f"{next_step_for(code)}"
    )


def _stale_models_refusal(ds: Dataset) -> QueryRefused:
    return QueryRefused(
        "live_models_stale",
        f"The steps this server reads {ds.id} with were not made from the contract installed for it (they come "
        "from another version of it, or were changed since), so no numbers are shown for it rather than read them "
        "by rules the contract doesn't hold. Other sources are not affected.",
        _publisher_page_step(ds, "live_models_stale"),
    )


def _check_live_models(ds: Dataset) -> None:
    """Refuse, before anything is read, a source whose compiled models don't fit the installed contract
    (live.models_for): it depends only on installed files, so the read could never be answered."""
    from health_data_registry.live import LiveModelsUnavailable, models_for

    if not ds.entry.models_in_memory:
        return
    try:
        models_for(ds)
    except LiveModelsUnavailable as e:
        raise _stale_models_refusal(ds) from e


def _select(sel: Sequence[str], table: str, where_sql: str = "") -> str:
    """One SELECT built here: every name in it is quoted with _q, and every value is a bound parameter."""
    sql = f"SELECT {', '.join(sel)} FROM {table}{where_sql}"  # noqa: S608 - quoted contract identifiers, bound values
    return sql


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
    # The breakdown_ column saying which spelling of one condition label each row was published under (_by_spelling).
    spelling_column: str | None = None


def _multi_alias(name: str) -> str:
    """The column a multi-valued dimension's one value is read into, for a metric grouped by it."""
    return f"__one_{name}"


def _values_sql(column_sql: str, separator: str) -> str:
    """The values a multi-valued column holds on a row, as a list, each trimmed; an empty list for an empty cell."""
    sep = separator.replace("'", "''")
    return f"[trim(x) for x in string_split(coalesce({column_sql}, ''), '{sep}') if trim(x) <> '']"


def multi_valued_from(table: str, multi: Sequence[tuple[str, str, str]]) -> str:
    """``table`` read once per value of each multi-valued column (alias, column, separator) it is grouped by, the
    value in alias; a row holding no value is read once, with an empty value, so it is never dropped (ADR 0018)."""
    for alias, column, sep in multi:
        values = _values_sql(_q(column), sep)
        one = f"unnest(CASE WHEN len({values}) = 0 THEN [NULL::VARCHAR] ELSE {values} END) AS {_q(alias)}"
        table = "(" + _select(["*", one], table) + ") AS " + _q(alias + "_rows")
    return table


def multi_valued_note(dims: Sequence[Dimension]) -> str:
    """What a figure grouped by a multi-valued dimension is, in plain words (ADR 0018: qualified, not refused)."""
    names = ", ".join(d.name.replace("_", " ") for d in dims)
    return (
        f"One record can hold several values of {names}, so it is counted once under each of them: these rows "
        "overlap and are never added up to a total. A record holding none is counted under an empty value."
    )


def _beside(ds: Dataset, column: str) -> tuple[Column | None, Column | None, *tuple[Column, ...]]:
    """The columns that qualify a published figure: its text as printed, the number printed beside it, and its
    notes."""
    c = ds.contract
    return c.display_column(column), c.margin_column(column), *c.note_columns(column)


def measure_flag(ds: Dataset, measure: Measure) -> Column | None:
    """The publisher's flag column for a measure: the one the contract ties to its column, else the row's own flag
    the semantic model names (row_flag)."""
    own = ds.contract.flag_column(measure.column)
    return own if own is not None or measure.row_flag is None else ds.contract.column(measure.row_flag)


def no_number_columns(ds: Dataset, measure: Measure) -> tuple[list[Column], Column | None]:
    """Where a publisher's code for "no number" is kept for a measure column: the text columns holding what was
    written in the number's own place (read from the same publisher field, or declared as its printed text), the
    flag first; and a text flag with declared codes kept in another field, if that is where the contract has it."""
    c, column = ds.contract, measure.column
    field = c.column(column).source_field
    flag, shown = measure_flag(ds, measure), c.display_column(column)
    texts = [
        x
        for x in c.columns
        if x.name != column and x.physical_type == "VARCHAR" and (x.source_field == field or x == shown)
    ]
    texts.sort(key=lambda x: x != flag)
    apart = (
        flag is not None and flag not in texts and flag.physical_type == "VARCHAR" and bool(flag.flag_codes)
    )
    return texts, flag if apart else None


def _select_no_number(sel: list[str], out_cols: list[str], ds: Dataset, measure: Measure, m_col: str) -> None:
    """Add what the publisher wrote where there is no number (printed, marked), so a printed code is never called an
    empty cell."""
    texts, mark = no_number_columns(ds, measure)
    for name, columns in (("printed", texts), ("marked", [mark] if mark else [])):
        if columns:
            text = ", ".join(f"nullif(trim({_q(c.name)}), '')" for c in columns)
            text = f"coalesce({text})" if len(columns) > 1 else text
            sel.append(f"CASE WHEN {m_col} IS NULL THEN {text} END AS {name}")
            out_cols.append(name)


def _cell_flag_sql(
    m_col: str,
    flag: Column | None,
    note: Column | None,
    shown_as: Column | None = None,
    margin: Column | None = None,
    *said: Column,
) -> str:
    """What a published cell's flag column says, as SQL: the publisher's flag; its row note, where the cell is empty;
    and, where the text it prints for the figure ('<0.01 [<0.01 - <0.1]') makes it a limit, that text and what it
    means: a figure printed as "less than" is never passed on as if it were exact (hard rule 1)."""
    parts = []
    if flag is not None:
        parts.append(_q(flag.name))
    elif note is not None:
        parts.append(f"CASE WHEN {m_col} IS NULL THEN {_q(note.name)} END")
    if shown_as is not None:
        text = _q(shown_as.name)
        parts.append(
            f"CASE WHEN regexp_matches({text}, '[<>]') THEN 'published as ' || {text} || "
            "': a figure with < or > is a limit, not an exact value' END"
        )
    if margin is not None:
        parts.append(
            f"CASE WHEN {m_col} IS NOT NULL AND {_q(margin.name)} IS NOT NULL THEN 'the publisher prints ' || "
            f"{_q(margin.name)} || ' beside this figure and doesn''t say what it is, so it isn''t an interval here' END"
        )
    parts += [_note_sql(c) for c in said]
    return parts[0] if len(parts) == 1 else f"nullif(concat_ws('; ', {', '.join(parts)}), '')"


def _note_sql(note: Column) -> str:
    """A row note as SQL; one with noteUnless is said only where it differs from that column."""
    if note.note_unless is None:
        return _q(note.name)
    name, other = _q(note.name), _q(note.note_unless)
    return f"CASE WHEN {name} IS DISTINCT FROM CAST({other} AS VARCHAR) THEN 'covers ' || {name} END"


def _week_ending_sql(column: str) -> str:
    """The Saturday that ends the MMWR week (Sunday to Saturday) holding the day in `column`."""
    return f"CAST({_q(column)} + CAST(6 - dayofweek({_q(column)}) AS INTEGER) AS DATE)"


def _mmwr_year_bounds(start: Any, end: Any) -> tuple[Any, Any]:
    """Years asked of a weekly dimension, as the Saturdays that end the MMWR year's first and last weeks. MMWR week 1
    is the first Sunday-to-Saturday week with four or more days in the year, so it ends on the first Saturday on or
    after 4 January. Anything that isn't a year is left as asked."""

    def first(year: int) -> date:
        fourth = date(year, 1, 4)
        return fourth + timedelta(days=(5 - fourth.weekday()) % 7)

    if isinstance(start, int):
        start = first(start).isoformat()
    if isinstance(end, int):
        end = (first(end + 1) - timedelta(days=7)).isoformat()
    return start, end


def _dimension_sql(dimension: Dimension, column: Column) -> str:
    """A dimension's column as SQL: its MMWR week (Dimension.bucket), else its declared group or the column."""
    return (
        _week_ending_sql(column.name)
        if dimension.bucket
        else value_band_sql(column)
        if column.value_bands
        else _q(column.name)
    )


def _weeks_grouped(dims: Mapping[str, Dimension], group_by: Sequence[str]) -> list[str]:
    """The day columns this query groups into weeks."""
    return [dims[g].column for g in group_by if g in dims and dims[g].bucket]


def _with_week_mark(mark_sel: list[str], weeks: Sequence[str]) -> list[str]:
    """A week the source lists only part of is not a whole week's count: say so, unless a mark is already there."""
    if not weeks or mark_sel:
        return mark_sel
    days = f"count(DISTINCT {_q(weeks[0])})"
    return [
        f"CASE WHEN {days} < 7 THEN 'incomplete week: the source lists ' || {days} || ' of its 7 days' END "
        "AS period_mark"
    ]


def _week_words(weeks: Sequence[str]) -> str:
    words = " (days added into MMWR weeks, Sunday to Saturday, each named by its Saturday; a year is its MMWR year)"
    return words if weeks else ""


def _minimum_note(ds: Dataset, column: str) -> str:
    """Where the publisher shows a marker in place of this column's small values, a group's sum is a minimum (#543)."""
    marker = ds.contract.suppression_marker(column)
    if marker is None:
        return ""
    return (
        f" The publisher shows '{marker}' in place of small values (the contract's unreliableRule, "
        "publisher_suppressed), and a value with no number is not in the sum, so a group with suppressed_rows has "
        "at least the sum shown: the true figure is that or more."
    )


def _dimension_words(dim: Dimension) -> str:
    """A dimension in clinical words for a refusal: its description and, where the model gives one, the reason its
    values are never added (hard rule 12); never its internal name."""
    what = dim.description.rstrip(".") or "one of the source's groupings"
    return f"{what} ({dim.non_additive_reason})" if dim.non_additive_reason else what


def _dimensions_words(dims: Mapping[str, Dimension], names: Sequence[str]) -> str:
    return "; ".join(_dimension_words(dims[n]) for n in names)


def _never_added(unit: str | None, dim: Dimension) -> str:
    return (
        f"These {unit or 'figures'} are never added up across groups that overlap or count different things: "
        f"{_dimension_words(dim)}. Ask for one of them, or ask to see each one on its own row."
    )


def _by_spelling(
    ds: Dataset,
    compile_one: Callable[..., CompiledMetric],
    filters: Mapping[str, FilterValue] | None,
    group_by: Sequence[str],
) -> CompiledMetric:
    """compile_one(filters=filters); but a filter to a condition label the contract declares under more than one
    spelling is compiled once per spelling and the rows stacked, so rows published under two spellings are never added
    together, whatever the metric does, and a breakdown_ column (spelling_column) says which spelling each was
    published under."""
    for name, value in (filters or {}).items():
        spellings = ds.label_spellings(name, value)
        if len(spellings) > 1:
            break
    else:
        return compile_one(filters=filters)
    column = ds.semantic.dimension(name).column
    told = BREAKDOWN_PREFIX + name
    sqls: list[str] = []
    params: list[Any] = []
    for spelling in spellings:
        one = compile_one(filters={**(filters or {}), name: spelling})
        params += one.params
        where = ""
        if not group_by:  # a total of no rows is still a row: none for a spelling the table doesn't hold
            held = _select(["1"], _q(ds.id), f" WHERE {_q(column)} = ?")
            where = f" WHERE EXISTS ({held})"
            params.append(spelling)
        sqls.append(_select(["*", f"{_lit(spelling)} AS {_q(told)}"], f"({one.sql})", where))
    # One spelling's order (group, then breakdown), with the spelling last.
    order = [*group_by, *(c for c in one.columns if c.startswith(BREAKDOWN_PREFIX)), told]
    return CompiledMetric(
        sql=_select(["*"], f"({' UNION ALL BY NAME '.join(sqls)})", f" ORDER BY {', '.join(map(_q, order))}"),
        params=params,
        columns=[*one.columns, told],
        method=one.method,
        spelling_column=told,
    )


def _spellings_said(cm: CompiledMetric, rows: Sequence[Sequence[Any]], n_keys: int) -> str:
    """What the method adds when the rows returned hold more than one spelling of the condition, else nothing: the
    spellings, in one order, and, where one group (the first `n_keys` columns) has rows under two, that neither row
    may be the whole figure."""
    if cm.spelling_column is None:
        return ""
    at = cm.columns.index(cm.spelling_column)
    published = sorted({str(r[at]) for r in rows})
    if len(published) < 2:
        return ""
    said = f" Rows published as {' and '.join(map(repr, published))} are read as one condition."
    groups = {(*r[:n_keys], r[at]) for r in rows}
    if len(groups) > len({g[:-1] for g in groups}):
        said += (
            " Each row holds only what was published under that spelling, so it may not be the whole figure for "
            "that place and period. The rows are never added together."
        )
    return said


def _one_of(column: str, values: Sequence[str]) -> str:
    """The column holds one of the values, each bound."""
    return f"{_q(column)} IN ({', '.join('?' for _ in values)})"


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
    within = within_period(sem)
    on_within = [
        d.name for d in sem.dimensions if d.column == within
    ]  # every name the model gives that column

    def held(d: str) -> bool:
        return d in group_by or is_single_value((filters or {}).get(d))

    # A sum across the weeks a running total is kept along (NNDSS: weekly counts into a year, or running totals
    # across weeks) is worked out when asked, with a note and the running total beside it (ADR 0018).
    across_within = (
        metric.aggregation == "sum"
        and measure.kind == "count"
        and bool(on_within)
        and not any(map(held, on_within))
    )
    running_across: list[str] = []  # dimensions a running total is added up across
    for d in metric.single_value_of:
        if measure.kind == "running_count":
            if not held(d):
                running_across.append(d)
                across_within = across_within or d in on_within
        # A count whose values of d overlap (Michigan includes Detroit) or are different things (conditions): each
        # answer row holds one value of d, by a filter to one value or by grouping by it; never added across them.
        elif not held(d):
            # Plain words only (hard rule 12): the dimension's clinical description and the reason its values can't
            # be added, never the metric's or the dimension's internal name.
            raise QueryRefused(
                "needs_single_value",
                _never_added(measure.unit, dims[d]),
            )
    # Weeks and the running total's own dimensions are handled above, each with its note: the week is let through
    # the non-additive check only when the query holds it or the sum across weeks above is worked out with its note.
    pinned_within = [
        *(on_within if across_within or any(map(held, on_within)) else []),
        *running_across,
    ]

    def dim(name: str) -> str:
        if name not in dims:
            raise QueryRefused(
                "unknown_dimension", f"{ds.id} has no dimension {name!r}. Dimensions: {', '.join(dims)}"
            )
        return dims[name].column

    # A dimension holding several values a row (separator, e.g. an abstract's tags) is grouped by one value at a
    # time: the rows are read once per value they hold (multi_valued_from), so each counts under each of its values.
    multi_grouped = [g for g in group_by if g in dims and dims[g].separator is not None]

    def dim_sql(name: str) -> str:
        """A dimension as SQL: its column, the one value of a multi-valued dimension a row is read for, or the
        label of the declared group its value falls in (valueBands)."""
        if name in multi_grouped:
            return _q(_multi_alias(name))
        return _dimension_sql(dims[name], ds.contract.column(dim(name)))

    where: list[str] = [f"({f})" for f in metric.filters]
    params: list[Any] = []
    if metric.exclude_total_rows and ds.contract.total_rows:
        where.append(f"NOT coalesce(({ds.contract.total_rows}), false)")
    # A filter on a dimension the newest release is chosen across (CDC's variants) is applied after that choice,
    # in the QUALIFY, so the newest release is found over every variant and never by the one asked for.
    newest = picks_newest_release(metric, group_by, filters or {})
    across = set(metric.newest_release_across) if newest else set()
    late: list[str] = []
    late_params: list[Any] = []
    for name, value in (filters or {}).items():
        col = dim_sql(name)
        bands = ds.contract.column(dim(name)).value_bands
        if bands:
            # A banded column is filtered by its group labels: a single value (42) would compare a label with a
            # number and match nothing, or fail, so it is refused with the labels to choose from.
            labels = [b[0] for b in bands]
            asked = list(value) if isinstance(value, list | tuple) else [value]
            if any(v not in labels for v in asked):
                raise QueryRefused(
                    "unknown_band",
                    f"{name} is answered in groups, not single values. Ask for one or more of: {', '.join(labels)}.",
                )
        to, to_params = (late, late_params) if name in across else (where, params)
        if isinstance(value, list | tuple) and not value:
            raise QueryRefused("empty_filter", f"filter {name} has no values")
        if dims[name].separator is not None:
            # A row holds several values: it is read when any of them is one asked for, never by the whole text.
            # Grouped by the same dimension, each row is read once per value it holds, so the filter applies to that
            # one value: only the values asked for are counted, never the co-tags of a row that matched.
            asked = list(value) if isinstance(value, list | tuple) else [value]
            if name in multi_grouped:
                to.append(f"{_q(_multi_alias(name))} IN ({', '.join('?' for _ in asked)})")
                to_params.extend(str(v) for v in asked)
            else:
                to.append(f"list_has_any({_values_sql(_q(dim(name)), str(dims[name].separator))}, ?)")
                to_params.append([str(v) for v in asked])
        elif isinstance(value, list | tuple):
            to.append(f"{col} IN ({', '.join('?' for _ in value)})")
            to_params.extend(value)
        else:
            to.append(f"{col} = ?")
            to_params.append(value)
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
        col = _dimension_sql(dims[pname], ds.contract.column(tcol))
        is_date = ds.contract.column(tcol).physical_type in ("DATE", "TIMESTAMP")
        start, end = period.get("start"), period.get("end")
        if dims[pname].bucket:  # a weekly figure belongs to its MMWR year, not its Saturday's calendar year
            start, end = _mmwr_year_bounds(start, end)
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
        period_where, period_params = _or_spans(ds.contract.column(tcol), period_where, period_params)

    group_cols = [dim(g) for g in group_by]
    # A sum never adds across a dimension the semantic model declares non-additive (its values overlap or count
    # different things); weeks are the exception above, worked out with a note.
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
    select_dims = [f"{dim_sql(g)} AS {_q(g)}" for g in group_by]
    # A record count keyed by several columns counts each distinct key once (the model's primary entity).
    keyed = sem.primary_entity() if measure.entity is not None else None
    m_col = "(" + ", ".join(_q(c) for c in keyed.columns) + ")" if keyed else _q(measure.column)
    bounds: list[tuple[str, str]] = []
    if isinstance(metric.uncertainty, Uncertainty):
        bounds = [
            ("lower", sem.measure(metric.uncertainty.lower).column),
            ("upper", sem.measure(metric.uncertainty.upper).column),
        ]
    table = multi_valued_from(
        _q(ds.id), [(_multi_alias(g), dim(g), str(dims[g].separator)) for g in multi_grouped]
    )
    flag = measure_flag(ds, measure)
    # A row-level note that says some count on the row was suppressed (NCHS's footnote, the semantic model's
    # suppressed.flag) names no cell, so it is this measure's flag only where this measure's own cell is empty.
    note = (
        ds.contract.column(measure.suppressed.flag)
        if flag is None and measure.suppressed is not None
        else None
    )
    beside = _beside(ds, measure.column) if metric.aggregation == "none" else ()
    said = flag or note or any(beside)
    out_cols = [*group_by, metric.name, *(b for b, _ in bounds), *(["flag"] if said else [])]
    if metric.aggregation == "cumulative_latest":
        if multi_grouped:
            # The running-total path reads raw columns; it can't read a row once per value it holds.
            raise QueryRefused(
                "multi_valued_running_total",
                "This figure is a running total, which is read at one value a row, and "
                f"{_dimensions_words(dims, multi_grouped)} holds several values a row. Ask "
                "without grouping by it, or filter it to the values you want.",
            )
        banded = [d for d in [*group_by, *(filters or {})] if ds.contract.column(dim(d)).value_bands]
        if banded:
            # The running-total path reads raw columns; grouping a banded one there would answer in single values.
            raise QueryRefused(
                "banded_running_total",
                "This figure is a running total, which can't be grouped into the declared groups of "
                f"{_dimensions_words(dims, banded)}. Ask without grouping or filtering by "
                "those groups.",
            )
        return _compile_cumulative(
            ds, metric, where, params, period_where, period_params, period_col, group_by, filters or {}
        )
    # A period the publisher marks (STI Surveillance's '2024*') says what its footnote says the mark means.
    marked = [
        (g, ds.contract.column(dims[g].column))
        for g in group_by
        if g in dims and dims[g].type == "time" and ds.contract.column(dims[g].column).period_marks
    ]
    mark_sel = [period_mark_sql(c, _q(c.name)) + " AS period_mark" for _, c in marked[:1]]
    mark_sel += _span_marks(ds, dims, group_by)
    weeks = _weeks_grouped(dims, group_by)
    mark_sel = _with_week_mark(mark_sel, weeks)
    # A year whose figure stops before its last day (NCHS's year in progress) says how far it runs.
    through = [
        ds.contract.column(dims[g].column)
        for g in group_by
        if g in dims and dims[g].type == "time" and ds.contract.column(dims[g].column).period_through
    ]
    if through:
        # registry refuses periodThrough beside periodMarks on one column; a time dimension with marks beside
        # another with periodThrough keeps both, the part-year status first so every analysis still sees it.
        part = period_through_sql(through[0], aggregated=metric.aggregation == "sum")
        mark_sel = [
            f"nullif(concat_ws('; ', {part}, {sel.removesuffix(' AS period_mark')}), '') AS period_mark"
            for sel in mark_sel
        ] or [part + " AS period_mark"]
    where = where + period_where
    params = params + period_params + late_params
    # where_sql is the WHERE clause and, when the metric reads the newest release, the QUALIFY after it (holding
    # each row to the newest release of its cell, then the filters in `late`): append nothing to it after this.
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    if newest:
        where_sql += newest_release_sql(metric, sem.dimensions, late)
    if metric.aggregation == "sum":
        # An empty value is never read as 0, whatever its flag: the codebook's "no reported cases" code ('-')
        # stays an empty value with its flag, never a number (issue #173). sum() adds the reported values only, so
        # a group with an empty value gets the sum of its reported values, and suppressed_rows says how many had
        # no number (ADR 0018); a group with no reported value at all has no sum.
        zero = flag.no_cases_code if flag else None
        # A key of several columns is empty when any part of it is: DuckDB never reads a row value (a, b) as NULL,
        # so each part is tested, and only a key with every part filled is counted (a partial key is one of the
        # rows suppressed_rows counts, never an abstract of its own).
        is_empty = " OR ".join(f"{_q(c)} IS NULL" for c in keyed.columns) if keyed else f"{m_col} IS NULL"
        empty = f"count(*) FILTER (WHERE {is_empty})"
        # A record count counts the records (one per distinct key value), never a number the publisher sent.
        total = (
            f"count(DISTINCT {m_col}) FILTER (WHERE NOT ({is_empty}))"
            if keyed and measure.kind == "record_count"
            else f"count(DISTINCT {m_col})"
            if measure.kind == "record_count"
            else f"sum({m_col})"
        )
        sel = [*select_dims, f"{total} AS {_q(metric.name)}", f"{empty} AS suppressed_rows"]
        shown = flag or note
        out_cols = [*group_by, metric.name, "suppressed_rows", *(["flag"] if shown else [])]
        if shown:
            # The publisher's flags on the empty cells the sum had to leave out, so a gap is never silent.
            f_col = _q(shown.name)
            sel.append(
                f"string_agg(DISTINCT {f_col}, ', ' ORDER BY {f_col}) FILTER (WHERE {is_empty}) AS flag"
            )
        if mark_sel:
            sel += mark_sel
            out_cols = [*out_cols, "period_mark"]
        # The intermediate model's per-row period_status (period_status.py), told for the rows this total adds:
        # how many the publisher marks provisional, or its statement for the whole dataset.
        select_period_status(sel, out_cols, summed_period_status_sql(ds.contract))
        sql = _select(sel, table, where_sql)
        if group_cols:
            sql += " GROUP BY ALL ORDER BY ALL"
        method = (
            f"{'Count' if measure.kind == 'record_count' else 'Sum'} of {measure.name} "
            f"({measure.description or measure.kind})"
            + (f" by {', '.join(group_by)}" if group_by else "")
            + _week_words(weeks)
            + (
                ", publisher total rows excluded"
                if metric.exclude_total_rows and ds.contract.total_rows
                else ""
            )
            + ". A value with no number (suppressed, missing or not reported) is never counted as 0: a group that "
            "has one gives the sum of its reported values only, and suppressed_rows says how many had no number "
            "(flag gives the publisher's reason)."
            + (
                f" A count flagged '{zero}' (no reported cases, in the publisher's codebook) is read as not reported "
                "so it is one of those."
                if zero is not None
                else ""
            )
        )
        method += _minimum_note(ds, measure.column)
        if multi_grouped:
            method += " " + multi_valued_note([dims[g] for g in multi_grouped])
        if across_within:
            ytd = _running_total_beside(ds, measure.column if measure.kind == "running_count" else None)
            method += " " + _across_weeks_note(ds, measure.kind == "running_count", ytd is not None)
            if ytd is not None:
                sql = _with_running_total(ds, ytd, where_sql, select_dims, group_by, group_cols, sel)
                out_cols = [*out_cols, RUNNING_TOTAL_BESIDE, RUNNING_TOTAL_WEEK, RUNNING_TOTAL_EMPTY]
        elif running_across:
            method += (
                f" This adds up running totals across {', '.join(running_across)}, so the same cases are counted "
                f"again for each value (semantic model: {metric.name} is read at one {', '.join(running_across)})."
            )
    else:
        # Rates, percents and estimates are read as published, one row each; several for one group are all shown,
        # each with the breakdown that tells it apart (the dimensions the question neither groups by nor fixes),
        # after the columns callers read by position.
        fixed = {dims[g].column for g in group_by if g in dims}
        fixed |= {dims[d].column for d, v in (filters or {}).items() if d in dims and is_single_value(v)}
        fixed |= {dims[d].column for d in filter_pins(metric.filters, sem.dimensions)}
        if newest:
            # The newest release is chosen per cell and comes back in the release column: never a breakdown.
            fixed.add(dims[str(metric.newest_release)].column)
        breakdown: list[tuple[str, str]] = []
        for each_dim in sem.dimensions:
            if each_dim.column not in fixed:
                fixed.add(each_dim.column)
                breakdown.append((each_dim.name, each_dim.column))
        sel = [*select_dims, f"{m_col} AS {_q(metric.name)}", *(f"{_q(c)} AS {_q(b)}" for b, c in bounds)]
        if said:
            sel.append(f"{_cell_flag_sql(m_col, flag, note, *beside)} AS flag")
        # An empty published cell is a gap, never a silent blank (hard rule 2, ADR 0018): not_published says so per
        # row, beside the publisher's flag where the contract has one.
        sel.append(f"{m_col} IS NULL AS not_published")
        out_cols = [*out_cols, "not_published"]
        _select_no_number(sel, out_cols, ds, measure, m_col)
        if mark_sel:
            sel += mark_sel
            out_cols = [*out_cols, "period_mark"]
        # The intermediate model's period_status column (period_status.py), read with the same generated SQL
        # until answers read the gate-passed build (ADR 0020): never derived here.
        select_period_status(sel, out_cols, period_status_sql(ds.contract))
        if newest:
            sel.append(f"{_q(dims[str(metric.newest_release)].column)} AS release")
            out_cols = [*out_cols, "release"]
        gaps, asked = (
            newest_release_gaps_sql(
                metric, sem.dimensions, ds.id, where, select_dims, mark_sel, filters or {}, group_by
            )
            if newest
            else ("", [])
        )
        if newest and metric.newest_release_across:
            # A gap is data (hard rule 2): a cell whose newest release doesn't list the value asked for on its own
            # gets a row with no figure and not_listed, never a figure from an older release and never no row.
            # The column is there whenever the metric picks its release across a dimension, gap rows or not.
            sel.append("false AS not_listed")
            out_cols = [*out_cols, "not_listed"]
        sel += [f"{_q(c)} AS {_q(BREAKDOWN_PREFIX + n)}" for n, c in breakdown]
        out_cols = [*out_cols, *(BREAKDOWN_PREFIX + n for n, _ in breakdown)]
        sql = _select(sel, table, where_sql)
        if gaps:
            # Gap rows have no breakdown of their own: UNION BY NAME leaves those columns empty on them.
            sql += " UNION ALL BY NAME " + gaps
            params = [*params, *params[: len(params) - len(late_params)], *asked]
        if breakdown:
            # Each group's rows together, then told apart by their breakdown.
            sql += " ORDER BY " + ", ".join(
                _q(c) for c in [*group_by, *(BREAKDOWN_PREFIX + n for n, _ in breakdown)]
            )
        elif group_cols:
            sql += " ORDER BY ALL"
        method = (
            (
                f"{measure.name} as published ({measure.kind}); not summed. A row with no published number says "
                "so in not_published (suppressed or not published), never a blank read as a value."
            )
            + (
                f" Each figure is read from the publisher's newest release that has its cell ({metric.newest_release}, "
                "in the release column): the newest release for that place, period and every other dimension's value"
                + (
                    f", whichever {', '.join(metric.newest_release_across)} it lists"
                    if metric.newest_release_across
                    else ""
                )
                + "; the earlier releases' figures for the same period stay in the table, never combined with it."
                + (
                    f" A {' or '.join(metric.newest_release_across)} the newest release no longer lists on its own "
                    "for a period gets a row with no figure, not_published and not_listed true, naming that release: "
                    "it is never read from an older release, whose grouping differs."
                    if gaps
                    else f" A {' or '.join(metric.newest_release_across)} the newest release no longer lists on its "
                    "own for a period has no row for that period: it is never read from an older release, whose "
                    "grouping differs."
                    if metric.newest_release_across
                    else ""
                )
                if newest
                else ""
            )
            + (
                " Lower and upper are the publisher's own uncertainty bounds."
                if bounds
                else f" No uncertainty bounds: {metric.uncertainty_reason}"
                if metric.uncertainty == "none"
                else ""
            )
        )
    return CompiledMetric(sql=sql, params=params, columns=out_cols, method=method)


# A published figure's breakdown columns (the dimensions a question neither groups by nor fixes to one value) are
# named with this prefix, so two figures for one group are told apart (query_metric names them in its note).
BREAKDOWN_PREFIX = "breakdown_"


def breakdown_notes(
    rows: Sequence[Sequence[Any]], columns: Sequence[str], n_keys: int, said_always: Collection[str] = ()
) -> list[str]:
    """For each row of a metric's answer, the breakdown that tells it apart from another row with the same first
    `n_keys` columns ("; age_group: 65+"), or '' when no other row shares them. Where the answer is grouped by a
    breakdown in `said_always` (a sample's identifier), every row says its breakdowns: a day with one sample is
    still that sample's site and units. A breakdown with no value on a row is not said."""
    told = [
        (i, c.removeprefix(BREAKDOWN_PREFIX)) for i, c in enumerate(columns) if c.startswith(BREAKDOWN_PREFIX)
    ]
    keys = [tuple(r[:n_keys]) for r in rows]
    seen: dict[tuple[Any, ...], int] = {}
    for k in keys:
        seen[k] = seen.get(k, 0) + 1
    every = any(name in said_always for _, name in told)
    said = [", ".join(f"{name}: {r[i]}" for i, name in told if r[i] is not None) for r in rows]
    return ["; " + x if x and (every or seen[k] > 1) else "" for x, k in zip(said, keys, strict=True)]


RUNNING_TOTAL_BESIDE = "year_to_date_at_last_week"
# Beside it: the week (or span of weeks, across series) it was read at, and how many series had no number at all.
RUNNING_TOTAL_WEEK = "year_to_date_week_read"
RUNNING_TOTAL_EMPTY = "year_to_date_series_with_no_number"


def _running_total_beside(ds: Dataset, column: str | None) -> str | None:
    """The running-total column to put beside a sum across weeks: the summed column itself when it is a running
    total, else the measure the source's cumulative_latest metric reads (NNDSS: the year-to-date count)."""
    if column is not None:
        return column
    sem = ds.semantic
    within = within_period(sem)
    cum = next(
        (
            m
            for m in sem.metrics
            if m.aggregation == "cumulative_latest"
            and m.order_by
            and sem.dimension(str(m.order_by)).column == within
        ),
        None,
    )
    return None if cum is None else sem.measure(cum.measure).column


def _across_weeks_note(ds: Dataset, running: bool, beside: bool) -> str:
    """The qualification on a sum across the weeks a running total is kept along, citing the semantic model."""
    sem = ds.semantic
    within = within_period(sem)
    dim = next(d for d in sem.dimensions if d.column == within)
    why = dim.non_additive_reason or "the model declares them so"
    agency = ds.entry.agency
    head = (
        "This adds up running totals across weeks, so each case is counted again in every later week"
        if running
        else "This adds up weekly counts across weeks. Weekly counts undercount the year: reports that arrive late "
        "are added to the year-to-date count, not to the week they belong to"
    )
    tail = (
        f" Beside it, {RUNNING_TOTAL_BESIDE} is {agency}'s year-to-date count at the last week asked for that has "
        "a number (it counts from the first week of the year), read for each place and condition in the row and "
        f"added up; {RUNNING_TOTAL_WEEK} gives the week it was read at (a span when they differ), and "
        f"{RUNNING_TOTAL_EMPTY} how many of them had no year-to-date number at any week asked for, which are not "
        "in it (never counted as 0)."
        if beside
        else ""
    )
    return f"{head} (semantic model for {ds.id}: weeks are non-additive, because {why}).{tail}"


def _with_running_total(
    ds: Dataset,
    ytd: str,
    where_sql: str,
    select_dims: list[str],
    group_by: Sequence[str],
    group_cols: Sequence[str],
    sel: list[str],
) -> str:
    """Wrap a sum across weeks so each row also carries the running total at the last week with a number: read
    per series (place, condition, year), then added up, with the week it was read at and how many series had no
    number at all. A series is every categorical dimension plus the period, never another time column, so a
    column that changes week by week can't split a series into one per week."""
    sem = ds.semantic
    within = within_period(sem)
    period = next((d.column for d in sem.dimensions if d.type == "time" and d.column != within), None)
    keys = list(
        dict.fromkeys(
            d.column
            for d in sem.dimensions
            if (d.type == "categorical" or d.column == period) and d.column not in group_cols
        )
    )
    y, w = _q(ytd), _q(str(within))
    inner = ", ".join(
        [
            *select_dims,
            *(_q(k) for k in keys),
            f"arg_max({y}, {w}) FILTER (WHERE {y} IS NOT NULL) AS v",
            f"max({w}) FILTER (WHERE {y} IS NOT NULL) AS v_at",
        ]
    )
    inner_sql = _select([inner], "base") + (" GROUP BY ALL" if select_dims or keys else "")
    names = [_q(g) for g in group_by]
    beside = _select(
        [
            *names,
            f"sum(v) AS {_q(RUNNING_TOTAL_BESIDE)}",
            "CASE WHEN min(v_at) = max(v_at) THEN CAST(min(v_at) AS VARCHAR) "
            f"ELSE min(v_at) || '-' || max(v_at) END AS {_q(RUNNING_TOTAL_WEEK)}",
            f"count(*) FILTER (WHERE v IS NULL) AS {_q(RUNNING_TOTAL_EMPTY)}",
        ],
        f"({inner_sql})",
    )
    if names:
        beside += " GROUP BY ALL"
    agg = _select(sel, "base") + (" GROUP BY ALL" if group_cols else "")
    # NULL-safe, so a group whose key is empty still meets its own running total.
    on = " AND ".join(f"agg.{n} IS NOT DISTINCT FROM beside.{n}" for n in names)
    join = f"LEFT JOIN beside ON {on}" if names else "CROSS JOIN beside"
    ctes = f"WITH base AS ({_select(['*'], _q(ds.id), where_sql)}), agg AS ({agg}), beside AS ({beside}) "
    out = [f"beside.{_q(c)}" for c in (RUNNING_TOTAL_BESIDE, RUNNING_TOTAL_WEEK, RUNNING_TOTAL_EMPTY)]
    return ctes + _select(["agg.*", *out], f"agg {join}") + " ORDER BY ALL"


def non_additive_columns(ds: Dataset) -> frozenset[str]:
    """Columns a sum in query_sql must filter to one value or group by: the semantic model's non_additive
    dimensions, and every categorical dimension a model leaves undeclared (fail closed). The period a running
    total is kept along (within_period) is left to sum_rules, whose refusal says why weeks never add up, but only
    where that running total is a count: sum_rules guards counts only, so a source whose running figure is a rate
    (RESP-NET's cumulative rate) keeps the period non-additive, and a sum of its weekly rates is refused."""
    sem = ds.semantic
    within = within_period(sem)
    if within and any(
        sem.measure(m.measure).kind != "running_count"
        for m in sem.metrics
        if m.aggregation == "cumulative_latest"
    ):
        within = None
    return frozenset(
        d.column
        for d in ds.semantic.dimensions
        if (d.non_additive or (d.non_additive is None and d.type == "categorical")) and d.column != within
    )


def additive_across(ds: Dataset) -> dict[str, frozenset[str]]:
    """For each non_additive column: the count columns the semantic model says may still be added across it
    (Dimension.additive_measures), so query_sql lets a sum of only those columns leave it unpinned."""
    sem = ds.semantic
    columns = {m.name: m.column.casefold() for m in sem.measures}
    return {
        d.column.casefold(): frozenset(columns[m] for m in d.additive_measures)
        for d in sem.dimensions
        if d.additive_measures
    }


def sum_rules(ds: Dataset) -> SumRules:
    """What a typed-SQL sum over this source may mislead about (sql_guard.SumRules), from its contract and model:
    the contract's totalRows and the columns that name an area (series' place dimensions and the columns
    totalRows reads), its measure columns (an empty one never counts as 0) and its no-cases code, and, where the
    model keeps a running total within each period, the per-week counts and running totals that undercount or
    double count when added up across weeks, with the running total that is the figure without that problem."""
    sem = ds.semantic
    places = [s.location_dimension for s in sem.series] + [g.location_dimension for g in sem.generic_series]
    areas = {sem.dimension(p).column for p in places if p}
    if ds.contract.total_rows:
        tree = sqlglot.parse_one(ds.contract.total_rows, dialect="duckdb")
        areas |= {c.name for c in tree.find_all(sqlglot.exp.Column)}
    within = within_period(sem)
    week = next((d for d in sem.dimensions if within and d.column == within), None)
    zero = next(
        (
            (c.no_cases_code, dict(c.flag_codes).get(c.no_cases_code or ""))
            for c in ds.contract.columns
            if c.no_cases_code
        ),
        None,
    )
    return SumRules(
        total_rows=ds.contract.total_rows,
        areas=frozenset(a.casefold() for a in areas),
        measures=frozenset(c.name.casefold() for c in ds.contract.columns if c.role == "measure"),
        per_week=frozenset(
            m.column.casefold() for m in sem.measures if within and m.kind in ("count", "running_count")
        ),
        within=within.casefold() if within else None,
        running=frozenset(m.column.casefold() for m in sem.measures if within and m.kind == "running_count"),
        within_reason=(week.non_additive_reason or "") if week else "",
        year_to_date=_running_total_beside(ds, None) if within else None,
        empty_meaning=(
            f"A count flagged '{zero[0]}' ({ds.entry.agency}'s '{zero[1]}') is read as not reported."
            if zero
            else ""
        ),
        lower_bound={
            m.column.casefold(): Suppressed(m.suppressed.low, m.suppressed.high, m.suppressed.flag.casefold())
            for m in sem.measures
            if m.suppressed is not None
        },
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


def _or_spans(column: Column, where: list[str], params: list[Any]) -> tuple[list[str], list[Any]]:
    """A year filter that also keeps the column's whole spans ("All Time"): no year to compare, so each is kept for
    any years asked, and its row says what it covers (period_span_sql)."""
    spans = [label for label, _ in column.period_spans]
    if not (spans and where):
        return where, params
    holds = ", ".join("?" for _ in spans)
    return [f"(({' AND '.join(where)}) OR {_q(column.name)} IN ({holds}))"], [*params, *spans]


def _span_marks(ds: Dataset, dims: Mapping[str, Any], group_by: Sequence[str]) -> list[str]:
    """The period_mark of each time dimension grouped by that holds whole spans."""
    columns = (ds.contract.column(dims[g].column) for g in group_by if g in dims and dims[g].type == "time")
    return [period_span_sql(c, _q(c.name)) + " AS period_mark" for c in columns if c.period_spans]


def period_span_sql(column: Column, expr: str) -> str:
    """SQL for what a whole-span period covers, from the contract's periodSpans, else NULL."""
    whens = " ".join(
        f"WHEN CAST({expr} AS VARCHAR) = {_lit(label)} THEN "
        f"{_lit(f'one total for the whole period {label!r} ({covers}), not a figure for any one year or range of years')}"
        for label, covers in column.period_spans
    )
    return f"CASE {whens} END"


# The label for a value in no declared group (below the first, or empty): shown on its own row, never dropped or
# put in a neighbouring group. The dbt marts that label the same column use the same words.
NOT_IN_A_BAND = "not in a declared group"


def value_band_sql(column: Column) -> str:
    """SQL for the declared group (valueBands) a whole-number value falls in: its label, or NOT_IN_A_BAND for a
    value in no group. The stored value is never changed; a metric grouped or filtered by the column reads the
    label."""
    col = _q(column.name)
    whens = " ".join(
        f"WHEN {col} BETWEEN {low} AND {high} THEN {_lit(label)}"
        if high is not None
        else f"WHEN {col} >= {low} THEN {_lit(label)}"
        for label, low, high in column.value_bands
    )
    return f"(CASE {whens} ELSE {_lit(NOT_IN_A_BAND)} END)"


def period_through_sql(column: Column, *, aggregated: bool) -> str:
    """SQL for a year whose figure covers only part of it: "provisional: covers only through <date>, not the whole
    year" when the contract's periodThrough date (the last day the row's figure covers) falls before 31 December of
    the row's year, and PERIOD_END_UNSTATED when that date is empty; else NULL. In a summed group the earliest date
    decides, so a row that stops early is never hidden by one that runs further. The year is never changed."""
    end = _q(str(column.period_through))
    year = f"try_cast(CAST({_q(column.name)} AS VARCHAR) AS INTEGER)"
    last, unstated = end, f"{end} IS NULL"
    if aggregated:
        year, last, unstated = f"any_value({year})", f"min({end})", f"bool_or({end} IS NULL)"
    return (
        f"CASE WHEN {year} IS NULL THEN NULL WHEN {unstated} THEN {_lit(PERIOD_END_UNSTATED)} "
        f"WHEN {last} < make_date({year}, 12, 31) "
        f"THEN {_lit(PART_YEAR + ' ')} || strftime({last}, '%Y-%m-%d') || ', not the whole year' END"
    )


def _flag_text(flag: Column | None, code_sql: str) -> str:
    """SQL text for a publisher flag: its code and, where the contract quotes the codebook, what it means."""
    if flag is None or not flag.flag_codes:
        return f"'''' || {code_sql} || ''''"
    whens = " ".join(f"WHEN {_lit(c)} THEN {_lit(f"'{c}' = {m}")}" for c, m in flag.flag_codes)
    return f"CASE {code_sql} {whens} ELSE '''' || {code_sql} || '''' END"


# The status of a running figure read at its last week with no sign that its period has ended (no restatement):
# a running count, or a cumulative rate. Every analysis treats either as a period still in progress: the count
# methods (analysis._in_progress) through PART_COUNT_PERIODS, the published figures (published.incomplete_period)
# through PART_PERIODS, which adds the cumulative rate, a status only a published rate carries.
RUNNING_TOTAL_SO_FAR = "provisional: running total so far"
RUNNING_RATE_AS_PUBLISHED = "provisional: cumulative rate as last published"
PART_COUNT_PERIODS = (RUNNING_TOTAL_SO_FAR, *PART_YEARS)
PART_PERIODS = (*PART_COUNT_PERIODS, RUNNING_RATE_AS_PUBLISHED)


def picks_newest_release(metric: Metric, group_by: Sequence[str], filters: Mapping[str, FilterValue]) -> bool:
    """Whether a reading keeps only the newest release of each cell: the metric names its release dimension, and
    the question neither holds the release to one value nor asks for each release on its own row."""
    name = metric.newest_release
    return name is not None and name not in group_by and not is_single_value(filters.get(name))


def release_cell(metric: Metric, dimensions: Sequence[Dimension]) -> tuple[str, list[str]]:
    """The release column and the columns of a published cell, both quoted: every dimension's column but the
    release's own and those of the dimensions the newest release is chosen across (newest_release_across). The one
    definition newest_release_sql and newest_release_gaps_sql share, so the two always group the same cells."""
    by = {d.name: d for d in dimensions}
    rel = by[str(metric.newest_release)].column
    skip = {str(metric.newest_release), *metric.newest_release_across}
    return _q(rel), [_q(c) for c in sorted({d.column for d in dimensions if d.name not in skip} - {rel})]


def newest_release_sql(metric: Metric, dimensions: Sequence[Dimension], late: Sequence[str]) -> str:
    """The QUALIFY clause that keeps each row only if it is from the newest release of its published cell, then
    applies the `late` filters (on the dimensions the release is chosen across).

    A cell is every dimension but the release and those the semantic model chooses the newest release across
    (newest_release_across: CDC's variants, whose list changes from release to release). The window runs before
    the `late` filters, so asking for one variant never falls back to an older release that still listed it. Any
    other dimension the question neither pins nor groups by is still part of the cell, so its rows stay apart and
    the duplicate-figure refusal fires rather than one figure being picked (fail closed); with nothing grouped,
    each period is still its own cell.
    """
    rel, cell = release_cell(metric, dimensions)
    over = f"PARTITION BY {', '.join(cell)}" if cell else ""
    return f" QUALIFY {rel} = max({rel}) OVER ({over})" + "".join(f" AND {f}" for f in late)


def newest_release_gaps_sql(
    metric: Metric,
    dimensions: Sequence[Dimension],
    table: str,
    where: Sequence[str],
    select_dims: Sequence[str],
    mark_sel: Sequence[str],
    filters: Mapping[str, FilterValue],
    group_by: Sequence[str],
) -> tuple[str, list[Any]]:
    """The query for cells whose newest release doesn't list the value asked for, and its values; ("", []) if none.

    Only when every dimension the newest release is chosen across (newest_release_across: CDC's variants) is held
    to one value by the question and none is grouped by: then each cell (release_cell) whose newest release, over
    every value, has no row for the asked value, while an earlier release has one, gets one row, with that release,
    no figure, not_listed true and the period's own mark (mark_sel, read from a row of that newest release).

    Every row it reads is one `where` keeps (the metric's filters, total rows left out, the period asked), read
    once in a CTE, so its parameters are those of `where`, then the values returned here. The contract's SQL in
    `where` and `mark_sel` goes in as written, never re-rendered; the rest is built with sqlglot from quoted contract
    identifiers and bound values, like the query it is joined to.
    """
    across = list(metric.newest_release_across)
    if not across or any(a in group_by or not is_single_value(filters.get(a)) for a in across):
        return "", []
    values = [_one(filters[a]) for a in across]
    by = {d.name: d for d in dimensions}
    rel, cell = release_cell(metric, dimensions)
    same_cell = [f"t.{c} IS NOT DISTINCT FROM n.{c}" for c in cell]
    asked = [f"t.{_q(by[a].column)} = ?" for a in across]
    base = sqlglot.select("*").from_(_q(table))
    if where:
        base = base.where(exp.Var(this=" AND ".join(where)))
    # One row of each cell's newest release (any value of it): the cell, that release, and the columns the
    # period's mark is read from.
    over = (f"PARTITION BY {', '.join(cell)} " if cell else "") + f"ORDER BY {rel} DESC"
    newest = sqlglot.select("*").from_("base").qualify(f"row_number() OVER ({over}) = 1", dialect="duckdb")

    def listed(release: str) -> exp.Exists:
        # A row of the same cell, in the release compared with n's, for the value asked for.
        rows = sqlglot.select("1").from_("base AS t")
        return exp.Exists(this=rows.where(*same_cell, f"t.{rel} {release} n.{rel}", *asked, dialect="duckdb"))

    # Only a cell an earlier release did list the asked value for: a variant that never had a row for a period
    # (not yet named, or never above CDC's threshold there) gets no row.
    gaps = (
        sqlglot.select(
            *(exp.Var(this=c) for c in [*select_dims, *mark_sel]),
            f"{rel} AS release",
            "true AS not_published",
            "true AS not_listed",
            dialect="duckdb",
        )
        .from_(newest.subquery("n"))
        .where(exp.not_(listed("=")), listed("<"), dialect="duckdb")
        .with_("base", as_=base)
    )
    return sqlglot.select("*").from_(gaps.subquery()).sql(dialect="duckdb"), [*values, *values]


def _one(value: FilterValue) -> Any:
    """The one value a single-value filter holds, whether it came alone or as a one-item list."""
    return value[0] if isinstance(value, list | tuple) else value


def _with_table_status(status: str, contract: Contract) -> str:
    """A running total's status, then the publisher's statement for the whole table, when it makes one."""
    wide = period_status_sql(contract)
    return f"{status} || '; ' || {wide}" if wide else status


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
    # A running rate (RESP-NET's cumulative rate) is described as a rate, never as a count of cases.
    is_rate = sem.measure(metric.measure).kind == "running_rate"
    total = "cumulative rate" if is_rate else "running total"
    time_dims = [d.name for d in sem.dimensions if d.type == "time" and d.name != metric.order_by]
    tname = period_col or (time_dims[0] if time_dims else None)
    if tname is None:
        raise QueryRefused(
            "needs_period",
            "This figure is a running total read once per period, and this source has no period to read it by.",
        )
    if tname == metric.order_by:
        raise QueryRefused(
            "needs_period",
            f"This running total can't be grouped by {_dimension_words(sem.dimension(tname))}: it is the order the "
            "total runs along within each period. Ask for one period at a time.",
        )
    # A running total is read once per group (place, condition, period). Asked for several at once, each group's
    # figure is read on its own, then they are added up, with a note (ADR 0018).
    pinned = filter_pins(metric.filters, sem.dimensions)  # the metric's own reviewed filters fix these
    loose = [
        d.name
        for d in sem.dimensions
        if d.type == "categorical"
        and d.name not in group_by
        and d.name not in pinned
        and not is_single_value(filters.get(d.name))
    ]
    if tname not in group_by or loose:
        each = [*group_by, *([tname] if tname not in group_by else []), *loose]
        inner = _compile_cumulative(
            ds, metric, where, params, period_where, period_params, period_col, each, filters
        )
        if is_rate:
            # A rate is never added up: each group's cumulative rate comes back on its own row, as published,
            # with the breakdown that tells the rows apart after the columns callers read by position (ADR 0018).
            extra = each[len(group_by) :]
            lead = [c for c in inner.columns if c not in extra]
            told = [BREAKDOWN_PREFIX + d for d in extra]
            sel = [*(_q(c) for c in lead), *(f"{_q(d)} AS {_q(t)}" for d, t in zip(extra, told, strict=True))]
            return CompiledMetric(
                sql=_select(sel, f"({inner.sql})") + " ORDER BY ALL",
                params=inner.params,
                columns=[*lead, *told],
                method=inner.method
                + f" Each {', '.join(extra)} value's cumulative rate is on its own row, as published ({', '.join(told)}"
                " say which is which): rates are never added up.",
            )
        return _added_across(
            ds, metric, inner, group_by, [*([tname] if tname not in group_by else []), *loose]
        )
    order_by = str(metric.order_by)
    col = {d.name: d.column for d in sem.dimensions}
    ob = _q(col[order_by])
    unit = "week" if "week" in order_by else order_by.replace("_", " ")
    span = sem.dimension(tname).grain or ("year" if "year" in tname else "period")
    final_words = f"; the publisher gives no sign the {span} is final" if is_rate else ""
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
        f" WHEN c.v_at < c.last_at THEN 'incomplete: {total} last published at {unit} ' || c.v_at"
        f" || ' of ' || c.last_at || {gap} || ', so this is not the {span} total'"
        f" WHEN {{ended}} THEN 'provisional: as published at {span} end (through {unit} ' || c.v_at || ')'"
        f" ELSE '{RUNNING_RATE_AS_PUBLISHED if is_rate else RUNNING_TOTAL_SO_FAR} (through {unit} ' || c.v_at || ')"
        f"{final_words}' END"
    )
    status = _with_table_status(status, ds.contract)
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
        f"{total.capitalize()} ({sem.measure(metric.measure).name}) read at the last {unit} of each {span} that has a "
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
        + (
            f". It reads the publisher's own cumulative rate rather than adding up weekly rates into a {span} rate."
            if is_rate
            else ". It reads the running total rather than adding up weekly counts, because late reports land in "
            "the running total, not the week."
        )
    )
    return CompiledMetric(sql=sql, params=[*params, *period_params], columns=columns, method=method)


def _added_across(
    ds: Dataset, metric: Metric, inner: CompiledMetric, group_by: Sequence[str], across: Sequence[str]
) -> CompiledMetric:
    """Add up the running total read for each value of `across`, one row per value of `group_by`, with a note
    on what the sum is and, for a non-additive dimension, the semantic model's reason it may mislead."""
    sem = ds.semantic
    cols = [_q(g) for g in group_by]
    v = _q(metric.name)
    # Each row keeps what its parts say: a part that is not its period's total makes the sum incomplete, and the
    # parts' own statuses and the publisher's flags come along, so a provisional figure or a '-' is never lost.
    statuses = "string_agg(DISTINCT period_status, '; ' ORDER BY period_status DESC)"
    status = (
        f"CASE WHEN count({v}) = 0 THEN {statuses}"
        " WHEN bool_or(starts_with(period_status, 'incomplete')) THEN 'incomplete: at least one figure added is "
        f"not its period''s total; ' || {statuses} FILTER (WHERE {v} IS NOT NULL)"
        f" ELSE {statuses} FILTER (WHERE {v} IS NOT NULL) END"
    )
    sel = [
        *cols,
        f"sum({v}) AS {v}",
        f"count(*) FILTER (WHERE {v} IS NULL) AS suppressed_rows",
        f"{status} AS period_status",
        "string_agg(DISTINCT flag, ', ' ORDER BY flag) AS flag",
    ]
    # The next table's restated figures, added up the same way beside the sum, with their own count of parts with no
    # number (#545, ADR 0018): never merged into the sum, as year_to_date_at_last_week sits beside a weekly sum.
    beside, restated_said = _restated_beside(inner.columns)
    sel += [expr for expr, _ in beside]
    sql = _select(sel, f"({inner.sql})")
    if cols:
        sql += " GROUP BY ALL ORDER BY ALL"

    def misleads(d: str) -> bool:
        # The same predicate as non_additive_columns: an undeclared categorical dimension fails closed.
        dim = sem.dimension(d)
        return bool(dim.non_additive) or (dim.non_additive is None and dim.type == "categorical")

    warn = [
        f"{d} ({sem.dimension(d).non_additive_reason or _undeclared(sem.dimension(d))})"
        for d in across
        if misleads(d)
    ]
    note = (
        f" Then added up across {', '.join(across)}: each {', '.join(across)} value's own figure, read as above "
        f"{restated_said}. A figure with no number is not counted as 0: "
        "suppressed_rows says how many had none, and period_status and flag carry what each part's own status "
        "and the publisher's flags say."
        + (
            f" This adds values the semantic model for {ds.id} declares non-additive: {'; '.join(warn)}, so the "
            "total may count the same cases twice or mix different things."
            if warn
            else ""
        )
    )
    return CompiledMetric(
        sql=sql,
        params=inner.params,
        columns=[*group_by, metric.name, "suppressed_rows", "period_status", "flag", *(c for _, c in beside)],
        method=inner.method + note,
    )


# The restated figures added up beside a running total's sum across years or places (_added_across), how many
# parts had no restated figure, how many have one that covers only part of its period, and the publisher's flags.
RESTATED_ADDED_UP = "restated_added_up"
RESTATED_NO_NUMBER = "restated_parts_with_no_number"
RESTATED_PART = "restated_parts_not_the_whole_period"
RESTATED_FLAGS = "restated_flags"


def _restated_beside(columns: Sequence[str]) -> tuple[list[tuple[str, str]], str]:
    """The (expression, column) pairs that sum the restated figures beside a sum, and the method's words on them."""
    if "restated" not in columns:
        return [], "(the next table's restated figure is not in the sum)"
    value, status, flag = _q("restated"), _q("restated_status"), _q("restated_flag")
    pairs = [
        (f"sum({value})", RESTATED_ADDED_UP),
        (f"count(*) FILTER (WHERE {value} IS NULL)", RESTATED_NO_NUMBER),
        (
            f"count(*) FILTER (WHERE {value} IS NOT NULL AND contains({status}, 'not the whole'))",
            RESTATED_PART,
        ),
        (f"string_agg(DISTINCT {flag}, ', ' ORDER BY {flag})", RESTATED_FLAGS),
    ]
    return [(f"{expr} AS {_q(name)}", name) for expr, name in pairs], (
        f"(the next table's restated figures are not in the sum: they are added up beside it, in "
        f"{RESTATED_ADDED_UP}. {RESTATED_NO_NUMBER} says how many parts had no restated figure, so that sum "
        f"covers only the parts that have one; {RESTATED_PART} says how many of the figures added cover only part "
        "of their period, so where it is above 0 the two sums don't cover the same time and their difference is "
        f"not a revision; {RESTATED_FLAGS} carries the publisher's flags on them)"
    )


def _undeclared(dim: Any) -> str:
    if dim.non_additive is None:
        return "the semantic model doesn't say whether these values can be added"
    return "the semantic model declares it non-additive"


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


def _host_key(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _one_worker_each(datasets: Sequence[Dataset]) -> list[list[Dataset]]:
    """The live sources grouped so that each group is read by one worker, one source after another: sources that
    share any host (every host each is fetched from, spelled as the network sees it: lower case, no trailing dot),
    so two workers never read one host at once; and every source read with the browser together, so the server
    never runs two browsers at once."""
    groups: list[tuple[set[str], list[Dataset]]] = []
    for ds in datasets:
        keys = {_host_key(h) for h in ds.entry.source.hosts} | (
            {"(browser)"} if ds.entry.source.browser else set()
        )
        joined = [g for g in groups if g[0] & keys]
        merged: tuple[set[str], list[Dataset]] = (set(keys), [])
        for g in joined:
            merged[0].update(g[0])
            merged[1].extend(g[1])
            groups.remove(g)
        merged[1].append(ds)
        groups.append(merged)
    return [g[1] for g in groups]


def _narrower_years(ds: Dataset, manifests: Sequence[Mapping[str, Any]]) -> set[str]:
    """The partitions of a store read by search term that were read before the term or the record shape last
    changed (private.read_under_older)."""
    from health_data_registry.private import read_under_older

    return {str(m.get("partition")) for m in manifests if read_under_older(ds, m)}


def _read_in_full(manifests: Sequence[Mapping[str, Any]], narrower: set[str]) -> dict[str, bool]:
    return {
        (p := str(m.get("partition"))): m.get("complete") is True and p not in narrower for m in manifests
    }


def _narrower_notes(ds: Dataset, narrower: set[str]) -> list[str]:
    if not narrower:
        return []
    return [
        f"{len(narrower)} of the years in this copy of {ds.entry.title} were read before it was widened, so "
        "those years don't yet hold everything it covers."
    ]


def _no_private_rows(lake: Path, ds: Dataset, step: str | None) -> QueryRefused:
    """Why a private store gave no rows: reached and still empty, or not reached."""
    from health_data_registry import private

    e = ds.entry
    if not e.models_in_memory and private.reached_and_empty(lake, ds):
        return QueryRefused(
            "private_store_empty",
            f"{e.title} is kept in a private store, and nothing is stored in it yet: the first copy isn't "
            f"finished, so no rows are shown. Open {e.publisher}'s own page, {e.source.landing_url}, instead.",
            step,
        )
    return QueryRefused(
        "private_store_unavailable",
        f"{e.title} is kept in a private store because its terms don't allow a public copy, and this "
        f"setup can't reach that store, so no rows are shown. Open {e.publisher}'s own page, "
        f"{e.source.landing_url}, instead, or ask the maintainer to connect the private store.",
        step,
    )


def _why_left_out(ds: Dataset, left_out: Mapping[str, str], places: Collection[str] | None = None) -> str:
    """Why a private copy of the publisher's tables wasn't used, in words that follow "The private copy ...": of the
    partitions of `places`, else of those the catalog declares (of all left out when it declares none of them)."""
    from health_data_registry import private
    from health_data_registry.private_fill import parts

    wanted = {p.name for p in parts(ds) if places is None or (p.place or p.name) in places}
    reasons = {why for name, why in left_out.items() if name in wanted} or set(left_out.values())
    if reasons == {private.SAVED_EARLIER}:
        return "was saved before the registry changed how it reads these tables"
    return "couldn't be opened"


def _copy_left_out(ds: Dataset, left_out: Mapping[str, str]) -> QueryRefused:
    """Why a private store of the publisher's tables gave no rows although it holds copies of them."""
    e = ds.entry
    return QueryRefused(
        "private_store_left_out",
        f"The registry's private copy of {e.title} {_why_left_out(ds, left_out)}, so no figures are shown from it until "
        f"the tables have been read again from {e.publisher}.",
        f"Open the tables on the publisher's page, {e.source.landing_url}, or ask suggest_datasets which other "
        "sources cover the question.",
    )


def _part_places(ds: Dataset, partitions: Iterable[str]) -> list[str]:
    """Those partitions as the places they hold, in the catalog's order, then any the catalog no longer declares."""
    from health_data_registry.private_fill import parts

    asked = set(partitions)
    named = {p.name: p.place or p.name for p in parts(ds)}
    return [v for k, v in named.items() if k in asked] + sorted(asked - named.keys())


def _left_out_notes(ds: Dataset, skipped: Sequence[tuple[str, str]]) -> list[str]:
    """One note for each partition of a private copy that wasn't used, the last left out first."""
    notes = []
    for partition, why in reversed(skipped):
        name = partition if ds.entry.history is not None else _part_places(ds, [partition])[0]
        notes.append(f"Part of the private copy ({name}) was not used: {why}.")
    return notes


def _dashboard_live(ds: Dataset, refused: QueryRefused) -> str:
    """What an answer says when it reads a dashboard live because no stored read is usable. A dashboard the catalog
    marks blocked isn't read: the question is told the figures aren't available here."""
    e = ds.entry
    if e.history is not None and (e.history.blocked or history.of_report_files(e)):
        raise QueryRefused(
            "private_store_unavailable",
            f"The figures from {e.title} aren't available here. See {e.publisher}'s own page, {e.source.landing_url}.",
            f"Open {e.publisher}'s page named above, or ask suggest_datasets which other sources cover the question.",
        ) from refused
    return (
        f"This answer read {e.publisher}'s dashboard live, in memory only: it shows what the dashboard showed "
        "today, without earlier reads, and nothing was kept."
    )


def _unusable_words(ds: Dataset, why: Exception) -> str:
    """Why an answer the publisher did send was not used: it isn't as the catalog describes it (a changed page, a
    page of another place, a report too large to read), or it reads as one row per person (hard rule 4)."""
    from health_data_registry.adapters.row_guard import RowLevelRefused

    said = f"{ds.entry.title}: {ds.entry.publisher} answered, but "
    if isinstance(why, RowLevelRefused):
        return said + "what it sent reads as one row per person, and only population counts are shown here."
    return (
        said
        + "what it sent could not be read the way this registry expects (a page or file may have changed), so "
        "no numbers are shown. Trying again won't help until a maintainer has looked at it."
    )


def _unreached_words(ds: Dataset, fallback: str | None) -> str:
    """Why a live read gave nothing. `fallback` says why a private store's source was read live."""
    publisher, title = ds.entry.publisher, ds.entry.title
    if fallback is None:
        return (
            f"{publisher} could not be reached for {title}, which is read live from the publisher because its terms "
            "don't allow us to republish a copy."
        )
    if ds.entry.history is not None:
        return f"{publisher}'s dashboard could not be reached for {title}, so there are no figures to show."
    return f"{fallback.split(', so ')[0]}, and {publisher} could not be reached either."


HASHES_IN_ROWS = "in the stored rows; get_provenance lists them"


def _not_loaded_refusal(ds: Dataset, places: Sequence[str] = ()) -> QueryRefused:
    """The hosted server's answer for a source it holds no usable copy of (it never reads a publisher for a
    question): plain words, the publisher's page and the other sources."""
    e = ds.entry
    if e.history is not None and e.history.blocked:
        said = f"The figures from {e.title} aren't available here."
    else:
        wanted = f" for {', '.join(places)}" if places else ""
        said = f"The figures from {e.title}{wanted} aren't loaded here yet."
    return QueryRefused(
        "not_loaded",
        f"{said} {e.publisher}'s own page shows them: {e.source.landing_url}.",
        NEXT_STEPS["not_loaded"],
    )


def _not_covered_refusal(ds: Dataset) -> QueryRefused:
    """The years asked are ones the source never covers, by its declared years: not something still to load."""
    e, y = ds.entry, ds.entry.years
    covers = f"{y.start} only" if y.end == y.start else f"{y.start} to {y.end or 'the present'}"
    return QueryRefused(
        "not_covered",
        f"{e.title} doesn't cover the years asked: it covers {covers}.",
        NEXT_STEPS["not_covered"],
    )


def _places_note(ds: Dataset, lacking: Sequence[str], always: Sequence[str]) -> str:
    """What an answer says first when it holds some of the places asked, not these."""
    e, named = ds.entry, "; ".join(lacking)
    said = f"{named} {'is' if len(lacking) == 1 else 'are'} not loaded here yet from {e.title}."
    if always:
        said += (
            f" The {'; '.join(always)} rows are {'; '.join(always)}'s own figures, not figures for {named}."
        )
    return f"{said} {e.publisher}'s own page shows {named}: {e.source.landing_url}."


def _store_partial(ds: Dataset, got: Any) -> bool:
    """Whether an answer from this store would call itself part of the source (_private_pages_manifest)."""
    from health_data_registry.private_fill import missing_places

    if not got.complete or got.skipped:
        return True
    if ds.entry.history is not None or not ds.entry.models_in_memory:
        return False
    return bool(missing_places(ds, [str(m.get("partition")) for m in got.manifests]))


def _store_summary(ds: Dataset, got: Any) -> Manifest:
    """A private store's manifest from its partition manifests (private.read_summary). A store of records names every
    page it was read from; a store of abstracts keeps each address and hash in its rows, so none is listed here."""
    pages = [pg for m in got.manifests for pg in (m.get("pages") or []) if isinstance(pg, dict)]
    times = sorted(str(pg.get("retrieved_at") or "") for pg in pages if pg.get("retrieved_at"))
    if times:  # as _private_pages_manifest dates them
        when = times[-1] if ds.entry.history is not None else times[0]
    else:  # a store of rows: the latest row's read, as its answers date it; none where a partition doesn't record it
        read = [str(m.get("rows_retrieved_at") or "") for m in got.manifests]
        when = max(read) if read and all(read) else ""
    return Manifest(
        dataset=ds.id,
        snapshot_id=f"private-{got.version}",
        contract_version=ds.contract.version,
        semantic_version=ds.semantic.version,
        catalog_status=ds.entry.status,
        retrieved_at=when,
        source_urls=[str(pg.get("url")) for pg in pages],
        raw_sha256=[str(pg.get("sha256")) for pg in pages],
        row_count=sum(int(m.get("rows") or 0) for m in got.manifests),
        licence=ds.entry.licence.id,
        redistribution=False,
        partial=_store_partial(ds, got),
        origin="private",
        notes=[] if pages else [HASHES_IN_ROWS],
    )


def _look_up_live(engine: Engine, group: Sequence[Dataset]) -> None:
    from health_data_registry import kept_live

    try:
        got = kept_live.newest_manifests(engine.lake, group)
        for d in group:
            if d.id not in got:
                engine._not_learned(d.id)
            else:
                m = got[d.id]
                engine._learned(d.id, None if m is None else kept_live.summary(d, m))
    except Exception:  # noqa: BLE001 - a listing never fails for a copy it can't look at
        _ops_log.error("the saved copies couldn't be listed")
        for d in group:  # an earlier download is better than saying nothing
            if (old := kept_live.cached(engine.lake, d)) is None:
                engine._not_learned(d.id)
            else:
                engine._learned(d.id, kept_live.summary(d, old))
    finally:
        engine._looking.difference_update(d.id for d in group)


def _look_up_store(engine: Engine, ds: Dataset) -> None:
    from health_data_registry import private

    try:
        got = private.read_summary(engine.lake, ds)
        engine._learned(ds.id, None if got is None else _store_summary(ds, got))
    except Exception:  # noqa: BLE001 - as above
        _ops_log.error("the private store of %s couldn't be listed", ds.id)
        engine._not_learned(ds.id)
    finally:
        engine._looking.discard(ds.id)


def _look_up_each(engine: Engine, wanted: Sequence[Dataset]) -> None:
    """Each private store on a thread of its own, the live sources together, and all of them waited for."""
    workers = [
        threading.Thread(target=_look_up_store, args=(engine, d), daemon=True)
        for d in wanted
        if d.entry.tier == "private"
    ]
    if group := [d for d in wanted if d.entry.tier == "live"]:
        workers.append(threading.Thread(target=_look_up_live, args=(engine, group), daemon=True))
    for w in workers:
        w.start()
    for w in workers:
        w.join()


@dataclass(frozen=True)
class _Built:
    """A private or restricted source's table as built and checked from `rows`, kept while those rows are held."""

    rows: list[dict[str, Any]] | None  # None: the table is in `file`, and the rows are let go
    table: Any  # isolation.Table, or None when the table is in `file`
    manifest: Manifest
    file: Path | None = None  # a private store's table as Parquet (built_files.py)


def _addresses(
    rows: Sequence[Mapping[str, Any]], cols: Sequence[tuple[str, str]], own_url: str
) -> tuple[list[str], list[str]]:
    """Each distinct response the rows were read from: its address and its sha256, by ``cols``' (address, hash)
    pairs. ``own_url`` stands in where a row holds no address in a pair's column: stored before request_url."""
    urls: list[str] = []
    shas: list[str] = []
    seen: set[str] = set()  # a list to look through took a minute on a few hundred thousand rows
    for r in rows:
        for u, h in cols:
            url = r.get(u) or (r.get(own_url) if u == "request_url" else None)
            if url and r.get(h) and r[h] not in seen:
                seen.add(r[h])
                urls.append(str(url))
                shas.append(str(r[h]))
    return urls, shas


def _listing_store(ds: Dataset) -> bool:
    """Whether a source is a listing crawled into its private store, year by year (private_listing.py)."""
    return ds.entry.tier == "private" and getattr(ds.entry.source.config(), "shape", None) == "listing"


def _years_so_far(
    ds: Dataset, manifests: Sequence[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]]
) -> dict[int, tuple[int, int | None]]:
    """Per year of a listing's store that isn't complete: the abstracts held, and the listing's own total for it
    (None when it isn't known, or is fewer than are held)."""
    from health_data_registry import private

    if not _listing_store(ds):
        return {}
    held = Counter(str(r.get("year")) for r in rows)
    out = {}
    for m in manifests:
        year = private.partition_year(str(m.get("partition")))
        if year is None or m.get("complete") is True:
            continue
        n, total = held[str(year)], m.get("listing_total")
        out[year] = (n, total if isinstance(total, int) and total >= n else None)
    return out


def _missing_pages(manifests: Sequence[Mapping[str, Any]]) -> dict[int, int]:
    """Per year of a private store of rows, the listed pages its manifest records as missing."""
    from health_data_registry import private

    return {
        y: len(m["missing_pages"])
        for m in manifests
        if m.get("missing_pages") and (y := private.partition_year(str(m.get("partition")))) is not None
    }


@dataclass
class Engine:
    """One in-memory DuckDB connection with every available source attached read-only, then locked down.

    A redistributable source comes from the local lake when it holds a snapshot (maintainers, CI), else from the
    published hub release (downloaded on first use, checked against its sha256, bounded cache). A restricted
    source (e.g. WHO GHO) is served live: fetched from the publisher per request, held in memory for at most
    live.LIVE_TTL_S (live.DASHBOARD_TTL_S for a dashboard read with the browser, stated in its provenance), and the
    server stores nothing from a live read; where a saved mart exists, it answers instead (kept_live.py).

    The hosted server never reads a publisher (reads_publishers): it answers from the hub release, the private stores
    and the saved marts, and says a source without one of these isn't loaded yet.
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
    # dataset id -> a fresh live read set aside because a question named places it lacks: the next read of the source
    # reads only those places' pages and keeps both (live.extend_live), within the catalog's live_max_pages
    _live_partial: dict[str, Any] = field(default_factory=dict)
    _live_failed: set[str] = field(default_factory=set)  # live tables that could not be loaded (refused once)
    _live_layout: set[str] = field(default_factory=set)  # ...of which the publisher's fields no longer match
    # ...of which this server's compiled models don't fit the installed contract
    _live_models_stale: set[str] = field(default_factory=set)
    # Reads (a private store or a live publisher) that failed in this question's prefetched_live (dataset id -> its failure): raised when the source is read.
    _prefetch_refused: dict[str, Exception] = field(default_factory=dict)
    _lake_refused: dict[str, QueryRefused] = field(
        default_factory=dict
    )  # lake snapshots that failed their checks
    _private: dict[str, Any] = field(default_factory=dict)  # dataset id -> (records, Manifest), memory only
    # dataset id -> each partition of a private store of rows last read, and whether it was read in full
    _private_complete: dict[str, dict[str, bool]] = field(default_factory=dict)
    _private_missing: dict[str, dict[int, int]] = field(default_factory=dict)
    # dataset id -> the years of its store read before its search term last changed
    _private_narrower: dict[str, set[int]] = field(default_factory=dict)
    # dataset id -> each unfinished year of a listing's store: (abstracts held, the listing's total)
    _private_so_far: dict[str, dict[int, tuple[int, int | None]]] = field(default_factory=dict)
    # dataset id -> the partitions its private store held when last read (a store of the publisher's pages)
    _private_parts: dict[str, frozenset[str]] = field(default_factory=dict)
    _private_at: dict[str, float] = field(
        default_factory=dict
    )  # dataset id -> when its private copy was read
    unread_files: dict[str, tuple[str, ...]] = field(default_factory=dict)  # by source: files not read
    store_notes: dict[str, str] = field(
        default_factory=dict
    )  # about a private copy's state: get_provenance only
    # Live or private tables whose data checks did not all run (dataset id -> why): refused once, never answered.
    _unchecked: dict[str, str] = field(default_factory=dict)
    # A private store of the publisher's tables: the partitions its last read left out, each with why.
    _private_left_out: dict[str, dict[str, str]] = field(default_factory=dict)
    _marts_read: set[str] = field(default_factory=set)  # marts over stored reads query_sql has asked for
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
    # Whether this engine may keep a private store's table as a file. An engine pinned to an older copy doesn't,
    # so it never replaces the file the serving engine reads.
    keeps_files: bool = True
    # The hosted server (hosted.build_hosted): it reads only the hub release and the private stores and saved marts.
    hosted: bool = False
    # Told each source a hosted question asked for and found no usable copy of (hosted.Metrics, by source id only).
    on_not_loaded: Callable[[str], None] | None = None
    _saved_summaries: dict[str, tuple[float, Manifest | None]] = field(default_factory=dict)
    _looking: set[str] = field(
        default_factory=set
    )  # sources a look_up is still on, so none is looked up twice
    # What this call's answer must say first, by source: places asked for that a private store doesn't hold.
    call_notes: dict[str, str] = field(default_factory=dict)
    _sources: list[Any] = field(default_factory=list)  # isolation.Source per table, as connect() set them up
    # dataset id -> its finished table: connect() loads it again instead of rerunning the models and checks
    _built: dict[str, _Built] = field(default_factory=dict)
    _sum_rules: dict[str, SumRules] = field(default_factory=dict)  # built once, on the first query_sql
    # Distinct values of a place or subgroup column by (dataset, column, snapshot, release, the pinned `where`
    # pairs), kept while the connection is (distinct_values).
    _distinct: dict[
        tuple[str, str, str, str | None, tuple[tuple[str, str], ...], str | None], tuple[Any, ...]
    ] = field(default_factory=dict)
    # Row profiles by (dataset, "", snapshot, release), kept while the connection is (row_profile).
    _profiles: dict[tuple[str, str, str, str | None], dict[str, Any]] = field(default_factory=dict)

    @property
    def reads_publishers(self) -> bool:
        """Whether a question may read a publisher: never on the hosted server."""
        return self.fetch_at_run_time and not self.hosted

    def _not_loaded(self, ds: Dataset, places: Sequence[str] = ()) -> QueryRefused:
        from health_data_registry.live import asked_year_spans

        spans, years = asked_year_spans(), ds.entry.years
        last = 9999 if years.end is None else years.end
        if spans and all(start > last or end < years.start for start, end in spans):
            return _not_covered_refusal(ds)
        if self.on_not_loaded is not None:
            self.on_not_loaded(ds.id)
        return _not_loaded_refusal(ds, places)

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

        con = duckdb.connect(":memory:")
        parquet: list[str] = []
        self._lake_refused.clear()
        sources: list[Source] = []
        for ds in self.registry:
            if ds.entry.tier == "private" and ds.id not in self._live:  # held live: the branch below
                self._private_table(con, ds, sources, parquet)
                continue
            elif not ds.entry.licence.redistribution:
                self._live_table(con, ds, sources)
                continue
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
        self._built = {
            s.dataset_id: self._built[s.dataset_id] for s in sources if s.dataset_id in self._built
        }
        sources += self._mart_views(con)
        harden(con, allowed_paths=parquet)
        self._con = con
        self._sources = sources
        return con

    def _private_table(
        self, con: duckdb.DuckDBPyConnection, ds: Dataset, sources: list[Any], parquet: list[str]
    ) -> None:
        """Put a private store's table on the connection, built and checked, when its rows are held."""
        from health_data_registry.live import LiveModelsUnavailable, live_provenance, load_live
        from health_data_registry.quality import expected_ids, unchecked_message

        held = self._private.get(ds.id)
        if held is None:
            return  # read from its private store (private.read_rows) when first asked
        if not held[0] and self._private_left_out.get(ds.id):
            del self._private[ds.id]  # every copy was left out: manifest() says why, never an empty table
            return
        if self._load_private_built(con, ds.id, held[0], sources, parquet):
            return
        try:  # in memory only, like a live table; a store with models runs them as a live read does
            prov = live_provenance(held[1]) if ds.entry.models_in_memory else None
            staged = load_live(con, ds, held[0], provenance=prov)
        except LiveModelsUnavailable:  # as for a live table below
            del self._private[ds.id]
            self._mark_models_stale(ds)
            return
        except Exception:  # noqa: BLE001 - one bad store must not break the other sources
            del self._private[ds.id]
            return
        # A check that did not run is never answered (#222); run_rules reports on every rule, so this
        # holds against a rule error, and against a missing result as defence in depth.
        if why := unchecked_message(ds.id, staged.quality.as_dict(), expected=expected_ids(ds.contract)):
            con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
            del self._private[ds.id]
            self._unchecked[ds.id] = why
            return
        self._unchecked.pop(ds.id, None)  # checked cleanly now: an older refusal no longer applies
        manifest = replace(  # its data checks reach answers as caveats, as a live table's do
            held[1],
            notes=[*held[1].notes, *staged.notes()],
            silver=staged.staging.as_dict(),
            quality=staged.quality.as_dict(),
        )
        if not (
            self._keep_private_file(con, ds, manifest, sources, parquet)
            or self._keep_built(con, ds.id, held[0], manifest, sources)
        ):
            del self._private[ds.id]

    def _keep_private_file(
        self,
        con: duckdb.DuckDBPyConnection,
        ds: Dataset,
        manifest: Manifest,
        sources: list[Any],
        parquet: list[str],
    ) -> bool:
        """Where queries run in a child (the hosted server), keep a freshly built store of rows as a file the child
        reads, and let its rows go from memory. False leaves the table to be kept in memory: no child, a store of
        the publisher's pages, or a file that couldn't be written."""
        from health_data_registry import built_files
        from health_data_registry.isolation import Source

        if self.isolation is None or ds.entry.models_in_memory or not self.keeps_files:
            return False
        try:
            path = built_files.replace_table(con, self.lake, ds.id)
        except (duckdb.Error, OSError):
            _ops_log.warning("the table of %s couldn't be kept as a file, so it is kept in memory", ds.id)
            return False
        if path is None:
            return False
        self._private[ds.id] = (None, manifest)  # the file is what is held now, never an empty list of rows
        self._built[ds.id] = _Built(None, None, manifest, path)
        self.manifests[ds.id] = manifest
        parquet.append(str(path))
        sources.append(Source("parquet", ds.id, path=str(path)))
        return True

    def _load_private_built(
        self,
        con: duckdb.DuckDBPyConnection,
        dataset_id: str,
        rows: list[dict[str, Any]] | None,
        sources: list[Any],
        parquet: list[str],
    ) -> bool:
        """_load_built for a private store, whose table may be kept as a file instead (`rows` is then None). A file
        that has gone or can't be read is forgotten with its source, which the next question reads afresh: a table
        is never built from no rows."""
        from health_data_registry import built_files
        from health_data_registry.isolation import Source

        if rows is not None:
            return self._load_built(con, dataset_id, rows, sources)
        built = self._built.get(dataset_id)
        if built is not None and built.file is not None and built.file.is_file():
            try:
                built_files.view(con, dataset_id, built.file)
            except duckdb.Error:
                _ops_log.warning("the file kept for %s couldn't be read, so it is built again", dataset_id)
            else:
                self.manifests[dataset_id] = built.manifest
                parquet.append(str(built.file))
                sources.append(Source("parquet", dataset_id, path=str(built.file)))
                return True
        self._forget_file(dataset_id)
        return True

    def _forget_file(self, dataset_id: str) -> None:
        self._built.pop(dataset_id, None)
        self._private.pop(dataset_id, None)

    def _drop_gone_file(self, dataset_id: str) -> None:
        """Forget a source whose kept file has gone, so this question reads its store again."""
        built = self._built.get(dataset_id)
        if built is not None and built.file is not None and not built.file.is_file():
            self._forget_file(dataset_id)
            self._reconnect()

    def _mark_models_stale(self, ds: Dataset) -> None:
        """Keep why a held read couldn't be run, for the refusal when the source is read (_failed_live_read)."""
        self._live_failed.add(ds.id)
        self._live_models_stale.add(ds.id)
        self._unchecked.pop(ds.id, None)

    def _live_table(self, con: duckdb.DuckDBPyConnection, ds: Dataset, sources: list[Any]) -> None:
        """Put a restricted source's live read on the connection, built and checked, when one is held."""
        from health_data_registry.live import LiveModelsUnavailable, live_provenance, load_live
        from health_data_registry.quality import expected_ids, unchecked_message

        table = self._live.get(ds.id)
        if table is None:
            return  # a live source comes from disk only as a saved copy (kept_live)
        if table.saved is not None:
            self._saved_table(con, ds, table, sources)
            return
        if self._load_built(con, ds.id, table.records, sources):
            return
        try:
            report = load_live(con, ds, table.records, provenance=live_provenance(table.manifest))
        except ContractLayoutRefused:  # the publisher's fields changed: trying again won't help
            del self._live[ds.id]
            self._live_failed.add(ds.id)
            self._live_layout.add(ds.id)
            self._unchecked.pop(ds.id, None)
            return
        except LiveModelsUnavailable:  # this server's compiled models don't fit the installed contract
            del self._live[ds.id]
            self._mark_models_stale(ds)
            return
        except Exception:  # noqa: BLE001 - one bad publisher table must not break the other sources
            del self._live[ds.id]
            self._live_failed.add(ds.id)
            self._unchecked.pop(ds.id, None)  # this load's own refusal, not an older one
            return
        if why := unchecked_message(  # as for a private table above
            ds.id,
            report.quality.as_dict(),
            expected=expected_ids(ds.contract),
            publisher=ds.entry.publisher,
        ):
            con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
            del self._live[ds.id]
            self._unchecked[ds.id] = why
            return
        self._unchecked.pop(ds.id, None)  # checked cleanly now: an older refusal no longer applies
        manifest = replace(
            table.manifest,
            notes=[*table.manifest.notes, *report.notes()],
            silver=report.staging.as_dict(),
            quality=report.quality.as_dict(),
        )
        if not self._keep_built(con, ds.id, table.records, manifest, sources):
            del self._live[ds.id]
            self._live_failed.add(ds.id)

    def _saved_table(
        self, con: duckdb.DuckDBPyConnection, ds: Dataset, table: Any, sources: list[Any]
    ) -> None:
        """Put a saved copy's mart on the connection (kept_live), with the checks recorded when it was saved."""
        from health_data_registry import kept_live
        from health_data_registry.quality import expected_ids, unchecked_message

        if self._load_built(con, ds.id, table.records, sources):
            return
        if why := unchecked_message(  # held back exactly as a stored copy with a check that did not run
            ds.id, table.manifest.quality, expected=expected_ids(ds.contract), publisher=ds.entry.publisher
        ):
            del self._live[ds.id]
            self._unchecked[ds.id] = why
            return
        try:
            kept_live.load(con, ds, table.saved)
        except Exception:  # noqa: BLE001 - an unreadable copy is as if there were none
            con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
            del self._live[ds.id]
            self._live_failed.add(ds.id)
            return
        if not self._keep_built(con, ds.id, table.records, table.manifest, sources):
            del self._live[ds.id]
            self._live_failed.add(ds.id)

    def _saved_copy(self, ds: Dataset) -> Any:
        """The registry's saved copy of a live source (kept_live), as a read to hold; None when there is none."""
        from health_data_registry import kept_live

        if ds.entry.tier != "live":
            return None
        try:
            copy = kept_live.newest(self.lake, ds)
            return None if copy is None else kept_live.as_read(self.registry, ds, copy)
        except Exception:  # noqa: BLE001 - only a fallback: the publisher's own refusal stands
            _ops_log.error("the saved copy of %s couldn't be read", ds.id)
            return None

    def _load_built(
        self, con: duckdb.DuckDBPyConnection, dataset_id: str, rows: list[dict[str, Any]], sources: list[Any]
    ) -> bool:
        """Put a table already built from exactly these rows on the connection; False when there is none."""
        from health_data_registry.isolation import Source, load_table

        built = self._built.get(dataset_id)
        if built is None or built.rows is not rows:
            return False
        load_table(con, dataset_id, built.table)
        self.manifests[dataset_id] = built.manifest
        sources.append(Source("table", dataset_id, table=built.table))
        return True

    def _keep_built(
        self,
        con: duckdb.DuckDBPyConnection,
        dataset_id: str,
        rows: list[dict[str, Any]],
        manifest: Manifest,
        sources: list[Any],
    ) -> bool:
        """Keep a freshly built and checked table (_load_built), in the form a child is handed, which also replaces
        it here when that holds a repeated column once. False, leaving nothing, when it can't be kept."""
        from health_data_registry.isolation import Source, load_table, read_table

        try:
            table = read_table(con, dataset_id)
            if table.fixed:
                con.execute(f"DROP TABLE {_q(dataset_id)}")
                load_table(con, dataset_id, table)
        except (duckdb.Error, ValueError):  # one bad table must not break the other sources
            con.execute(f"DROP TABLE IF EXISTS {_q(dataset_id)}")
            return False
        self._built[dataset_id] = _Built(rows, table, manifest)
        self.manifests[dataset_id] = manifest
        sources.append(Source("table", dataset_id, table=table))
        return True

    def _mart_views(self, con: duckdb.DuckDBPyConnection) -> list[Any]:  # isolation.Source each
        """A view for each mart over stored reads that query_sql asked for and whose sources are all loaded."""
        from health_data_registry.isolation import Source

        views = []
        for name, mart in derived_marts.marts().items():
            if name in self._marts_read and all(source in self.manifests for source in mart["sources"]):
                derived_marts.create_view(con, name, mart["sql"])
                views.append(Source("view", name, path=mart["sql"]))
        return views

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
                result = run_guarded(con, guarded)
                return result.columns, result.rows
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

    def run_guarded(self, q: GuardedQuery) -> GuardedResult:
        """Run a query that passed sql_guard (in a child process when this engine has an Isolation) and return its
        rows with the guard's notes on it, so the notes travel with the rows on both paths (issue #546)."""
        cols, rows = self._run(q.sql, guarded=q)
        return GuardedResult(columns=list(cols), rows=list(rows), notes=q.notes)

    def _reconnect(self) -> None:
        self._distinct.clear()
        self._profiles.clear()
        if self._con is not None:
            self._con.close()
        self._con = None
        self.manifests.clear()
        self.connect()

    def _obtain(self, ds: Dataset) -> bool:
        """Bring one source in: from the hub release, or live from the publisher (memory only)."""
        from health_data_registry.hub import HubError

        if (refused := self._prefetch_refused.pop(ds.id, None)) is not None:
            raise refused  # read just now beside the question's other sources (prefetched_live), and failed
        fallback: str | None = None  # why a private store's source is read live for this question
        if ds.entry.tier == "private":
            if not (ds.entry.models_in_memory and self.reads_publishers):
                self._hold_private(ds, self._read_private(ds))
                return True
            fallback = self._store_or_why_live(ds)
            if fallback is None:
                return True
        if ds.entry.licence.redistribution:
            if self.hub is None:
                return False
            try:
                self._hub_files[ds.id] = self.hub.snapshot(ds)
            except HubError as e:
                raise QueryRefused(e.code, str(e)) from e
            return True
        if (saved := self._saved_copy(ds)) is not None:  # answered as any stored source is, with no wait
            self._live[ds.id] = saved
            return True
        if self.hosted:
            raise self._not_loaded(ds)
        if not self.fetch_at_run_time:
            return False
        self._live[ds.id] = self._fetch_live(ds, fallback)
        return True

    def _needs_live_read(self, ds: Dataset) -> bool:
        """A source read live from its publisher (a restricted licence, not a private store) that this question
        would read afresh: nothing in memory, or what is held is stale or lacks the places asked."""
        if not self.reads_publishers or ds.entry.licence.redistribution or ds.entry.tier == "private":
            return False
        held = self._live.get(ds.id)
        if held is not None and held.fresh() and self._live_covers(ds, held):
            return False
        return self._saved_copy(ds) is None

    def _needs_store_read(self, ds: Dataset) -> bool:
        """A private store's source this question would read afresh (its store, else its pages live): nothing in
        memory, or what manifest() would let go of."""
        if ds.entry.tier != "private":
            return False
        if (live := self._live.get(ds.id)) is not None:
            return not live.fresh() or not self._live_covers(ds, live) or self._store_answers_now(ds)
        return ds.id not in self._private or self._private_outdated(ds)

    @contextlib.contextmanager
    def prefetched_live(self, datasets: Sequence[Dataset]) -> Iterator[None]:
        """Read the private stores and live sources among `datasets` at the same time, then run the body (a question
        reading its sources one by one), so one slow read costs its own time, not the sum of all.

        No limit of its own (the maintainer's decisions of 12 Dec 2026): every read runs within the call's deadline
        only, as one read alone would. Each private store is read by its own worker, at the same time as the
        restricted sources' publishers. If a store can't answer and its source must be read live instead, that read
        comes after. A host's
        sources are read one after another by one worker, so two sources on one host never race its pace
        (crawl.Robots), and every source read with the browser shares one worker, so the server runs one browser at
        a time; different hosts are read at once.

        With fewer than two sources to read nothing is read here: _obtain reads one as before. Any failure of a
        read (a refusal or an unexpected error) is that source's alone: it is raised when that source is read
        (_obtain), so each tool reports it beside the others' rows, and it is forgotten when the body ends, so it
        never reaches a later question. The call's own deadline running out is raised at once, and nothing read
        live for this call is kept then.
        """
        self._prefetch_refused.clear()
        try:
            self._prefetch(datasets)
            yield
        finally:
            self._prefetch_refused.clear()

    def _prefetch(self, datasets: Sequence[Dataset]) -> None:
        wanted = list({d.id: d for d in datasets}.values())
        stores = [ds for ds in wanted if self._needs_store_read(ds)]
        live = [ds for ds in wanted if self._needs_live_read(ds)]
        if len(stores) + len(live) < 2:
            return
        fallbacks: dict[str, str] = {}  # why a store's source is read live for this question
        tables: dict[str, Any] = {}

        def read_store(ds: Dataset) -> None:
            if not (ds.entry.models_in_memory and self.reads_publishers):
                self._hold_private(ds, self._read_private(ds))
            elif (why := self._store_or_why_live(ds)) is not None:
                fallbacks[ds.id] = why
                return
            self._live.pop(ds.id, None)  # an earlier live fallback: the store answers now

        def read_publisher(ds: Dataset) -> None:
            tables[ds.id] = self._fetch_live(ds, fallbacks.get(ds.id))

        def read(ds: Dataset) -> None:
            (read_store if ds.entry.tier == "private" else read_publisher)(ds)

        try:
            self._read_side_by_side([[ds] for ds in stores] + _one_worker_each(live), read)
            # Only a store's answer says which of its sources must be read live, so those are read after it.
            late = [ds for ds in stores if ds.id in fallbacks]
            self._read_side_by_side(_one_worker_each(late), read_publisher)
            self._live.update(tables)
        finally:
            if stores or tables:  # what the connection serves is what is held now
                self._reconnect()

    def _read_side_by_side(
        self, groups: Sequence[Sequence[Dataset]], read: Callable[[Dataset], None]
    ) -> None:
        """`read` each source, one worker per group. A source's failure is kept for its own read
        (_prefetch_refused); the call's deadline running out is raised, and no further read starts."""
        from concurrent.futures import ThreadPoolExecutor
        from contextvars import copy_context

        failed: dict[str, Exception] = {}

        def work(sources: Sequence[Dataset]) -> None:
            for ds in sources:
                try:
                    deadline.check()
                    read(ds)
                except Exception as e:  # noqa: BLE001 - one source's failure is its own, never the whole answer's
                    failed[ds.id] = e

        if not groups:
            return
        with ThreadPoolExecutor(max_workers=len(groups), thread_name_prefix="live-read") as pool:
            # Each worker runs in its own copy of the caller's context: the deadline and the places asked.
            futures = [pool.submit(copy_context().run, work, g) for g in groups]
            for f in futures:
                f.result()
        for error in failed.values():
            if isinstance(error, deadline.DeadlineExceeded):
                raise error  # the call's own budget ran out: its own plain message
        self._prefetch_refused.update(failed)

    def _fetch_live(self, ds: Dataset, fallback: str | None = None) -> Any:
        """One live read of a source from its publisher, in memory (live.LiveTable); every failure but the call's
        own deadline becomes a plain refusal (QueryRefused). `fallback` says why a private store's source is read
        live instead."""
        from health_data_registry.adapters.errors import LayoutError, LiveReadTooLarge, PageScopeRefused
        from health_data_registry.adapters.row_guard import RowLevelRefused
        from health_data_registry.crawl import fetcher, shared_robots
        from health_data_registry.deadline import DeadlineExceeded
        from health_data_registry.live import asked_places, extend_live, fetch_live, page_scope

        _check_live_models(ds)
        # One access policy per server process: two live sources on one host keep its pace between them.
        get = self.getter or fetcher(self.registry, None, robots=shared_robots(self.registry))
        # Only the pages the question's places need, where the source declares a page per place.
        scope = page_scope(ds, asked_places(), place_match_key)
        # A fresh read of other places of this source (set aside by manifest, or still held when the question's
        # sources are read together): only the pages it lacks are read, while the two stay within live_max_pages.
        held = self._live_partial.pop(ds.id, None) or self._live.get(ds.id)
        try:
            table = extend_live(ds, get, held, scope) if held is not None and scope is not None else None
            if table is None:
                table = fetch_live(ds, get, scope=scope)
            if fallback is not None:  # the answer says why it read the publisher rather than the private copy
                table = replace(
                    table, manifest=replace(table.manifest, notes=[fallback, *table.manifest.notes])
                )
            return table
        except DeadlineExceeded:
            raise  # the hosted call's budget ran out: its own plain message, not "unreachable"
        except LiveReadTooLarge as e:
            if scope is None and place_set_declared(ds):
                # The source is read a place at a time and this call named none: "fewer places" can't be followed.
                raise QueryRefused(
                    e.code,
                    f"{ds.entry.title} is read from the publisher one place at a time, and this question names no "
                    f"place, so it would need all {e.needed} of its pages; one answer has time for "
                    f"{e.allowed}, so nothing was read.",
                    "Ask again naming the places you want, for example a county and its state; for where the "
                    "numbers came from, ask about a place first, then ask where its numbers came from.",
                ) from e
            raise QueryRefused(
                e.code, str(e), e.next_step
            ) from e  # refused before any page is read: its own words
        except PageScopeRefused as e:
            # Refused before any request, for a reason the question can change: its own words and next step.
            raise QueryRefused(e.code, str(e), e.next_step) from e
        except ProvenanceClash as e:
            # A fixed defect in how this source is read, not the publisher being down: a retry fails the same way.
            raise QueryRefused(
                e.code,
                f"{ds.entry.title} from {ds.entry.publisher} could not be read here: how this server reads it needs "
                "a maintainer's fix, so no numbers are shown.",
            ) from e
        except (LayoutError, RowLevelRefused) as e:
            # The publisher answered; asking again gives the same answer until a maintainer looks.
            raise QueryRefused(
                "publisher_layout_changed",
                _unusable_words(ds, e),
                _publisher_page_step(ds, "publisher_layout_changed"),
            ) from e
        except Exception as e:  # noqa: BLE001 - any publisher failure becomes one plain refusal
            why = _unreached_words(ds, fallback)
            raise QueryRefused("publisher_unreachable", f"{why} Try again in a few minutes.") from e

    def _store_rows(self, ds: Dataset, step: str | None) -> Any:
        """private.read_rows, with each way it can't be read as a plain-words refusal."""
        from health_data_registry import private

        _check_live_models(ds)
        e = ds.entry
        try:
            got = private.read_rows(self.lake, ds)
        except ResearchTagsError as err:  # the rules that select what is served can't be read: serve nothing
            _ops_log.error("the word rules for %s can't be used, so its store was not read", ds.id)
            raise QueryRefused(
                err.code,
                f"{e.title} shows only abstracts about an infection, and the word rules that pick them can't be used "
                f"right now, so none are shown. Open {e.publisher}'s own page, {e.source.landing_url}, instead, and "
                "tell the maintainer.",
            ) from err
        except private.PrivateRefused as err:
            # The ops logger passes the hosted privacy filter: a catalog id and a code, never a path or a question.
            _ops_log.error("the private store of %s was refused (%s), so it was not read", ds.id, err.code)
            raise QueryRefused(
                # A refused read token keeps its own code, so the hosted counters show it apart from other store
                # settings (#769); the clinician's words are the same either way.
                "private_store_token_refused" if err.code == "hub_token_refused" else "private_store_refused",
                f"{e.title} is kept in a private store, and that store isn't set up safely right now, so "
                f"nothing was read from it. Open {e.publisher}'s own page, {e.source.landing_url}, instead, and "
                "tell the maintainer so they can fix the store's settings.",
                step,
            ) from err
        if got is None:
            if self.hosted and e.models_in_memory:  # figures; an abstract store keeps its own words
                raise self._not_loaded(ds)
            raise _no_private_rows(self.lake, ds, step)
        return got

    def _read_private(self, ds: Dataset) -> tuple[list[dict[str, Any]], Manifest]:
        """A private-tier source's rows from its own store (local, then its private hub dataset), with a manifest
        that carries its version and provenance; plain-words refusals when it can't be read."""
        from health_data_registry import private

        e = ds.entry
        # A store of the publisher's own tables (its models run in memory) has no abstracts or papers to point to.
        step = (
            f"Open the tables on {e.publisher}'s page named above, and tell the maintainer so the private copy can "
            "be filled or reconnected."
            if e.models_in_memory
            else None
        )
        got = self._store_rows(ds, step)
        records = [{k: (None if v is None else str(v)) for k, v in r.items()} for r in got.rows]
        if e.models_in_memory:
            return records, self._private_pages_manifest(ds, got)
        narrower = _narrower_years(ds, got.manifests)
        self._private_complete[ds.id] = _read_in_full(got.manifests, narrower)
        self._private_narrower[ds.id] = {y for p in narrower if (y := private.partition_year(p))}
        # A store of contract rows (private.write_rows) holds each column under its own name; staging reads each
        # from the field its sourceField names, so hand each value on under that field (the same name, unless the
        # contract maps a printed label such as CROI's "Abstract Number" to it), each read from the one column the
        # dbt raw source reads it from too (Contract.stored_columns).
        from health_data_registry.staging import raw_fields

        # A staging step may make some columns, so only what the store holds is handed to it.
        stored = ds.contract.stored_columns
        fields = {f: stored.get(f, f) for f in raw_fields(e, list(stored))}
        records = [{f: r.get(col) for f, col in fields.items()} for r in records]
        # Each row's bytes and the address they came from: source_url, or in a store that has none (CROI's text
        # store) the page each row was read from, page_url (hard rule 8: its provenance is read like any other's).
        names = ds.contract.column_names
        own_url = "source_url" if "source_url" in names or "page_url" not in names else "page_url"
        # Where a row keeps the request its bytes came from apart from its own page, the hash is that request's.
        asked_url = "request_url" if "request_url" in names else own_url
        cols = [(asked_url, "raw_sha256")] + [
            (f"{api}_source_url", f"{api}_raw_sha256") for api in ("openalex", "europepmc")
        ]
        urls, shas = _addresses(got.rows, cols, own_url)
        when = max((str(r.get("retrieved_at") or "") for r in got.rows), default="")
        notes = private.notes(ds)
        notes = self._shortfall_notes(ds, got.manifests, got.rows, notes)
        # A listing store is never a sample: an incomplete year of one is a year so far, said above.
        if got.manifests and not got.complete and not _listing_store(ds):
            notes.insert(
                0, "These rows come from a sample harvest, not the whole supplement, so some are missing."
            )
        notes[:0] = _narrower_notes(ds, narrower)
        for partition, why in reversed(
            got.skipped
        ):  # a partition of another kind than the store holds (#768)
            notes.insert(0, f"Part of the private copy ({partition}) was not used: {why}.")
        from health_data_registry.hub import full_commit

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
            partial=not got.complete or bool(got.skipped) or bool(narrower),
            origin="private",
            release_ref=got.revision,
            release_commit=full_commit(got.revision),  # a private store is read at its commit (private.py)
            notes=notes,
        )
        return records, m

    def _shortfall_notes(
        self,
        ds: Dataset,
        manifests: Sequence[Mapping[str, Any]],
        rows: Sequence[Mapping[str, Any]],
        notes: list[str],
    ) -> list[str]:
        """``notes`` with what a private store of rows lacks: first each year still being read, last the pages
        gone from the publisher's site. Keeps both for find_prior_work (private_so_far, private_missing)."""
        so_far = self._private_so_far[ds.id] = _years_so_far(ds, manifests, rows)
        missing = self._private_missing[ds.id] = _missing_pages(manifests)
        conference = str(ds.entry.source.conference_name or ds.entry.title).split(" (")[0]
        reading = [
            f"{n}{'' if total is None else f' of the {total}'} abstracts listed for {conference} {y} so far: that "
            "year is still being read, so it is not complete."
            for y, (n, total) in sorted(so_far.items())
        ]
        gone = [
            f"{n} of the pages listed for {y} are not in this copy: the publisher's site no longer had them."
            for y, n in sorted(missing.items())
        ]
        return [*reading, *notes, *gone]

    def search_stores(self) -> list[str]:
        """The private stores of rows find_prior_work reads: the sources it searches (the research area) and the
        text stores kept apart from them."""
        from health_data_registry import research_tags

        area = research_tags.tables()["PRIOR_WORK_AREA"]
        return [
            d.id
            for d in self.registry
            if d.entry.private_store == "rows"
            and (area in d.entry.research_areas or d.entry.research_columns is not None)
        ]

    def load_store(self, dataset_id: str) -> None:
        """Read, build and check one private store now, ahead of the question that would."""
        self.manifest(dataset_id)

    def private_partitions(self, dataset_id: str) -> dict[str, bool]:
        """Each partition of a private store of rows (e.g. year=2024) as last read, and whether it was read in full
        (its manifest says complete); empty until the store is read."""
        return dict(self._private_complete.get(dataset_id, {}))

    def private_missing(self, dataset_id: str) -> dict[int, int]:
        """Per year of a private store of rows as last read, how many listed pages it lacks because the publisher's
        site no longer had them (the manifest's missing_pages); empty until the store is read."""
        return dict(self._private_missing.get(dataset_id, {}))

    def private_narrower(self, dataset_id: str) -> set[int]:
        """The years of a store as last read that were read before its search term last changed."""
        return set(self._private_narrower.get(dataset_id, ()))

    def private_so_far(self, dataset_id: str) -> dict[int, tuple[int, int | None]]:
        """Per unfinished year of a listing's private store as last read, the abstracts held and the listing's
        total; empty until the store is read."""
        return dict(self._private_so_far.get(dataset_id, {}))

    def held_manifest(self, dataset_id: str) -> Manifest | None:
        """The manifest of a copy already read this session, else what look_up found of a saved one, without reading
        anything; None when neither."""
        self.connect()
        held = self.manifests.get(dataset_id)
        return held if held is not None else self._saved_summaries.get(dataset_id, (0.0, None))[1]

    def look_up(self, datasets: Sequence[Dataset]) -> None:
        """On the hosted server, find each saved copy of these sources (a live source's saved tables, a private
        store) from its index or manifests alone, so a listing gives its read date without loading it. One that
        isn't back in time goes on by itself, counted by the straggler guard (deadline.bounded), and records what it
        finds; meanwhile it is not looked up again."""
        from health_data_registry import kept_live, private

        if not self.hosted:
            return
        self.connect()
        now = time.monotonic()
        wanted = [
            d
            for d in datasets
            if d.id not in self.manifests
            and d.id not in self._looking
            and (d.entry.tier in ("live", "private"))
            and now - self._saved_summaries.get(d.id, (-private.HUB_TTL_S, None))[0] >= private.HUB_TTL_S
        ]
        if not wanted:
            return
        ids = [d.id for d in wanted]
        self._looking.update(ids)
        started = threading.Event()

        def every() -> None:
            started.set()
            _look_up_each(self, wanted)

        try:
            with deadline.call_deadline(kept_live.HUB_CAP_S):
                deadline.bounded(every)
        except deadline.DeadlineExceeded as e:
            if not started.is_set():
                self._looking.difference_update(ids)
            if isinstance(e, deadline.HelpersBusy):
                raise
            deadline.check()  # the whole call's time is spent; else list without the ones still coming

    def _learned(self, dataset_id: str, m: Manifest | None) -> None:
        self._saved_summaries[dataset_id] = (time.monotonic(), m)

    def _not_learned(self, dataset_id: str) -> None:
        """One that failed is looked for again sooner than one that was found (kept_live.HUB_RETRY_S)."""
        from health_data_registry import kept_live, private

        again = time.monotonic() - private.HUB_TTL_S + kept_live.HUB_RETRY_S
        self._saved_summaries[dataset_id] = (again, None)

    def open_saved(self, dataset_id: str) -> None:
        """On the hosted server, load a source's saved copy so it is described from it (rows, periods, filter
        values); with none, the description says what it can without one."""
        ds = self.registry.get(dataset_id)
        if not self.hosted or ds.entry.tier not in ("live", "private"):
            return
        try:
            self.manifest(dataset_id)
        except deadline.DeadlineExceeded:
            raise
        except (QueryRefused, duckdb.Error, OSError):
            return

    def _lacking_places(self, ds: Dataset) -> list[str]:
        """The current question's places whose pages the private store last read doesn't hold, in catalog order (none
        when the question names no place, or the source declares no page per place)."""
        from health_data_registry.live import asked_places, page_scope
        from health_data_registry.private_fill import parts

        scope = page_scope(ds, asked_places(), place_match_key)
        if scope is None:
            return []
        have = self._private_parts.get(ds.id, frozenset())
        return [
            p.place or p.name
            for p in parts(ds)
            if p.scope is not None
            and all(v <= scope.get(f, frozenset()) for f, v in p.scope.items())
            and p.name not in have
        ]

    def _no_asked_place_held(self, ds: Dataset) -> list[str]:
        """The question's places, when the private store holds none of their pages; else none (an answer that holds
        some names the missing places in its notes)."""
        from health_data_registry.live import asked_places, page_scope
        from health_data_registry.private_fill import parts

        if (
            ds.id not in self._private_parts
            or (scope := page_scope(ds, asked_places(), place_match_key)) is None
        ):
            return []
        lacking = self._lacking_places(ds)
        asked = [
            p
            for p in parts(ds)
            if p.scope is not None and all(v <= scope.get(f, frozenset()) for f, v in p.scope.items())
        ]
        return lacking if len(lacking) == len(asked) else []

    def _store_answers_now(self, ds: Dataset) -> bool:
        """A live read held for a private-store source is a fallback for places the store lacked. Does the store
        answer the current question instead: it names no place, or only places the store holds?"""
        return (
            ds.entry.tier == "private"
            and ds.entry.models_in_memory
            # A store that holds nothing readable answers nothing: a live read held for places stays.
            and bool(self._private_parts.get(ds.id))
            and not self._lacking_places(ds)
        )

    def _store_lacks_asked(self, ds: Dataset) -> bool:
        """Does the private store held lack a page the current question's places need (so they are read live)?"""
        if not (ds.entry.models_in_memory and self.reads_publishers) or ds.id not in self._private_parts:
            return False
        return bool(self._lacking_places(ds))

    def _store_or_why_live(self, ds: Dataset) -> str | None:
        """Hold a private store of the publisher's pages for this question (None), or say why the question's places
        are read live instead: the store holds no copy of their pages, or can't be reached. The store answers
        whenever it holds every page the question's places need; a question naming no place is answered from the
        store whatever it holds (its notes name the places missing), or refused in plain words when it can't be
        reached, since a live read of every page would be refused too."""
        from health_data_registry.live import asked_places

        try:
            held = self._read_private(ds)
        except QueryRefused as e:
            if e.code != "private_store_unavailable":  # a refused token or a store that isn't private refuses
                raise
            # An expired copy still held would answer in the live read's place (prefetched_live doesn't go through
            # manifest(), which lets it go), and its page list would call the store able to answer.
            self._private.pop(ds.id, None)
            self._private_parts.pop(ds.id, None)
            if ds.entry.history is not None:
                return _dashboard_live(ds, e)
            if asked_places() is None:
                raise
            return (
                f"The private copy of {ds.entry.title} couldn't be reached, so this answer read {ds.entry.publisher}'s "
                "pages for its places live, in memory only, and kept nothing."
            )
        lacking = self._lacking_places(ds)
        if not lacking:
            self._hold_private(ds, held)
            return None
        self._private.pop(ds.id, None)  # an earlier copy lacks these places too, and must not answer for them
        left = self._private_left_out.get(ds.id, {})
        unread = set(_part_places(ds, left))
        why = []
        if earlier := [p for p in lacking if p in unread]:
            why.append(
                f"The private copy of {ds.entry.title} for {', '.join(earlier)} {_why_left_out(ds, left, earlier)}"
            )
        if absent := [p for p in lacking if p not in unread]:
            why.append(f"The private copy of {ds.entry.title} doesn't hold {', '.join(absent)} yet")
        return (
            f"{'. '.join(why)}, so this answer read {ds.entry.publisher}'s pages for its places live, in memory "
            "only, and kept nothing."
        )

    def _hold_private(self, ds: Dataset, held: tuple[list[dict[str, Any]], Manifest]) -> None:
        self._private[ds.id] = held
        self._private_at[ds.id] = time.monotonic()

    def _one_crawl(self, ds: Dataset) -> list[Dataset]:
        """The stores one listing crawl fills (an index and the text kept apart from it), or the source alone."""
        from health_data_registry.private_listing import group

        return group(self.registry, ds) if _listing_store(ds) else [ds]

    def _renew_private(self, ds: Dataset) -> None:
        """Let go of an outdated private copy, so the store is read again, or this question's places live. A
        listing's store is read again here, with the other stores of its crawl that are held: an index and its text
        are searched together, so they are held from the same time. One that can't be reached now leaves the copy
        held to answer until the next try; one refused for any other reason is let go of, and its own read says
        why."""
        if not _listing_store(ds):
            del self._private[ds.id]
            self._reconnect()
            return
        for d in [d for d in self._one_crawl(ds) if d.id in self._private]:
            try:
                self._hold_private(d, self._read_private(d))
            except QueryRefused as e:
                if e.code == "private_store_unavailable":
                    self._private_at[d.id] = time.monotonic()
                else:
                    del self._private[d.id]
        self._reconnect()

    def _private_outdated(self, ds: Dataset) -> bool:
        """Must the private copy held be let go: it lacks a page the question's places need, or its store is one a
        scheduled job adds to (a dashboard's dated reads, a listing read a slice at a time) and it, or another store
        of its crawl, has been held as long as a downloaded copy is (private.HUB_TTL_S)?"""
        from health_data_registry.private import HUB_TTL_S

        if self._store_lacks_asked(ds):
            return True
        if ds.entry.history is None and not _listing_store(ds):
            return False
        held = [self._private_at.get(d.id, 0.0) for d in self._one_crawl(ds) if d.id in self._private]
        return time.monotonic() - min(held, default=0.0) >= HUB_TTL_S

    def _private_pages_manifest(self, ds: Dataset, got: Any) -> Manifest:
        """The manifest of a private store of the publisher's pages (private.write_records): every stored page's
        URL and sha256 (hard rule 8), the latest fetch time, and which declared places the store doesn't hold yet."""
        from health_data_registry import private
        from health_data_registry.private_fill import missing_places

        e = ds.entry
        self._private_parts[ds.id] = frozenset(str(m.get("partition")) for m in got.manifests)
        self.store_notes.pop(ds.id, None)
        self.unread_files[ds.id] = got.unread_files
        if got.overdue:
            self.store_notes[ds.id] = got.overdue
        stored = [pg for m in got.manifests for pg in (m.get("pages") or []) if isinstance(pg, dict)]
        times = sorted(str(pg.get("retrieved_at") or "") for pg in stored if pg.get("retrieved_at"))
        when = times[0] if times else ""  # the oldest page: never a newer date than some of the figures carry
        notes = [*got.history_notes, *private.notes(ds)]
        if e.history is not None:
            # Dated reads of one dashboard: each row says which read it is from, and the notes give the dates.
            when = times[-1] if times else ""
        elif times and times[0][:10] != times[-1][:10]:
            notes.insert(
                0,
                f"The private copy's pages were read from {e.publisher} at different times, between {times[0][:10]} "
                f"and {times[-1][:10]}, so places compared here may come from different updates of its tables.",
            )
        if e.history is None:
            self._private_left_out[ds.id] = dict(got.skipped)
        notes[:0] = _left_out_notes(ds, got.skipped)
        have = [str(m.get("partition")) for m in got.manifests]
        # A copy left out is held, so it is named above with why, never as not yet read.
        missing = [] if e.history is not None else missing_places(ds, [*have, *dict(got.skipped)])
        if missing:
            shown = ", ".join(missing[:5]) + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
            notes.insert(
                0,
                f"The private copy doesn't hold every place yet: {shown} not yet read from {e.publisher}, so "
                "those places have no rows here.",
            )
        from health_data_registry.hub import full_commit

        return Manifest(
            dataset=ds.id,
            snapshot_id=f"private-{got.version}",
            contract_version=ds.contract.version,
            semantic_version=ds.semantic.version,
            catalog_status=e.status,
            retrieved_at=when,
            source_urls=[str(pg.get("url")) for pg in stored],
            raw_sha256=[str(pg.get("sha256")) for pg in stored],
            row_count=len(got.rows),
            licence=e.licence.id,
            redistribution=False,
            partial=bool(missing) or bool(got.skipped) or not got.complete,
            origin="private",
            release_ref=got.revision,
            release_commit=full_commit(got.revision),  # a private store is read at its commit (private.py)
            notes=notes,
        )

    def _live_covers(self, ds: Dataset, live: Any) -> bool:
        """Does the live read in memory hold every page the current question's places need? A call that names no
        place (get_provenance, query_sql, a series for every place) uses the read held, whatever pages it holds:
        its manifest says which places those are (live.scope_note). Only a question naming places the read lacks
        reads again."""
        from health_data_registry.live import ask_by, asked_places, covers, narrows_years, page_scope

        places = asked_places()
        if places is None:
            # A read narrowed to some states or years never answers a question that names no state.
            return ask_by(ds) is None and not narrows_years(live.scope, ds)
        return covers(live.scope, page_scope(ds, places, place_match_key))

    def manifest(self, dataset_id: str) -> Manifest:
        self.connect()
        self._drop_gone_file(dataset_id)
        ds = self.registry.datasets.get(dataset_id)
        live = self._live.get(dataset_id)
        if ds is not None and live is not None and not live.fresh():
            del self._live[dataset_id]  # past the in-memory limit: read the publisher again
            self._reconnect()
        elif ds is not None and live is not None and not self._live_covers(ds, live):
            # The read in memory lacks this question's places: set it aside, so the read below fetches only the
            # missing pages and keeps both (Engine._fetch_live).
            self._live_partial[dataset_id] = self._live.pop(dataset_id)
            self._reconnect()
        elif ds is not None and live is not None and self._store_answers_now(ds):
            del self._live[
                dataset_id
            ]  # a fallback read of a few places: the private copy answers this question
            self._reconnect()
        elif ds is not None and dataset_id in self._private and self._private_outdated(ds):
            self._renew_private(ds)
        m = self.manifests.get(dataset_id)
        if m is None and dataset_id in self._lake_refused:
            raise self._lake_refused[dataset_id]  # never fall back quietly from a copy that failed its checks
        if m is None and ds is not None and self._obtain(ds):
            self._reconnect()
            m = self.manifests.get(dataset_id)
        self._refuse_no_place_held(ds, m)
        if m is None and (why := self._unchecked.pop(dataset_id, None)):
            raise QueryRefused("quality_not_run", why)  # the next question reads the table afresh
        if m is None and (refused := self._why_not_held(dataset_id, ds)) is not None:
            raise refused
        if m is not None:
            self.touched[dataset_id] = None
        if m is None:
            raise QueryRefused(
                "no_snapshot",
                f"This setup has reading data turned off for {dataset_id} (neither the open data hub nor the "
                "publisher is read), so there are no numbers to show.",
            )
        return m

    def _refuse_no_place_held(self, ds: Dataset | None, m: Manifest | None) -> None:
        """On the hosted server, a private store holding none of the question's places is not loaded for them; one
        holding some (the source's `always` places among them) has the answer name the others first, and counts."""
        from health_data_registry.live import always_places

        if not self.hosted or m is None or ds is None or ds.id not in self._private_parts:
            return
        if not (lacking := self._lacking_places(ds)):
            return
        always = always_places(ds)
        others = [p for p in lacking if p not in always]
        if self._no_asked_place_held(ds):
            raise self._not_loaded(ds, others or lacking)
        if others and ds.id not in self.call_notes:
            self.call_notes[ds.id] = _places_note(ds, others, [p for p in always if p not in lacking])
            if self.on_not_loaded is not None:
                self.on_not_loaded(ds.id)

    def _why_not_held(self, dataset_id: str, ds: Dataset | None) -> QueryRefused | None:
        """The reason a source's table isn't held, where there is one to give."""
        if dataset_id in self._live_failed:
            return self._failed_live_read(dataset_id, ds)
        if ds is not None and (left := self._private_left_out.get(dataset_id)):
            return self._not_loaded(ds) if self.hosted else _copy_left_out(ds, left)
        return None

    def _failed_live_read(self, dataset_id: str, ds: Dataset | None) -> QueryRefused:
        """Why the source's live table could not be loaded; the next question reads the publisher afresh."""
        self._live_failed.discard(dataset_id)
        if self.hosted and ds is not None:  # a saved copy that can't be opened is no copy
            return self._not_loaded(ds)
        publisher = ds.entry.publisher if ds else "The publisher"
        if dataset_id in self._live_layout:
            self._live_layout.discard(dataset_id)
            return QueryRefused(
                "publisher_layout_changed",
                f"{publisher} no longer sends every field the contract for "
                f"{dataset_id} reads (the table's layout has changed), so no numbers are shown for it. Trying "
                "again won't help until a maintainer updates the contract; other sources are not affected.",
                _publisher_page_step(ds, "publisher_layout_changed") if ds else None,
            )
        if dataset_id in self._live_models_stale:
            self._live_models_stale.discard(dataset_id)
            return _stale_models_refusal(self.registry.get(dataset_id))
        return QueryRefused(
            "publisher_bad_table",
            f"{publisher} sent a table for {dataset_id} that could not be "
            "read (a value did not match its column), so no numbers are shown for it. Other sources are not "
            "affected. Try again later; if it keeps happening, run the Something's wrong helper.",
        )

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
            alt = Engine(registry=self.registry, lake=self.lake, keeps_files=False, hub=hub, cache=self.cache, fetch_at_run_time=False,
                         getter=self.getter, isolation=self.isolation, hosted=self.hosted, on_not_loaded=self.on_not_loaded,
                         lake_pins={i: s for i, (s, r) in pins.items() if r is None})  # fmt: skip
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

    def not_served_reason(self, dataset_id: str) -> str | None:
        """Why this server can't read a source at all, in plain words, or None when it can (or it can't tell
        without reading the publisher). Never downloads data: at most the hub release's manifest, which a hosted
        server reads anyway."""
        ds = self.registry.get(dataset_id)
        try:
            self.connect()
        except (duckdb.Error, OSError, QueryRefused):
            return None
        if dataset_id in self.manifests or ds.entry.tier == "private":
            return None
        if not ds.entry.licence.redistribution:
            return (
                None
                if self.fetch_at_run_time or self.hosted
                else "isn't served by this server (reading it live is turned off)"
            )
        if self.hub is None:
            return "isn't served by this server (no local copy and no open data release is set up)"
        from health_data_registry.hub import HubError

        try:
            why = self.hub.why_unreadable(ds)
        except deadline.DeadlineExceeded:
            raise  # out of time is not "servable" (DeadlineExceeded is an OSError)
        except (
            HubError,
            OSError,
            ValueError,
        ):  # an unreadable release is told when a figure is asked, not here
            return None
        return None if why is None else (why.phrase or NOT_SERVED_OTHERWISE)

    def _origin_label(self, ds: Dataset, m: Manifest | None) -> str:
        if m is not None:
            if m.snapshot_id.startswith("saved-"):
                return (
                    f"the registry's saved copy, read from {ds.entry.publisher} at {m.retrieved_at[:16]} UTC"
                )
            return {
                "lake": "the local lake (a maintainer's copy)",
                "hub": f"the open data hub, release {m.release_ref} ({m.release_id})",
                "publisher": f"{ds.entry.publisher}, read live at {m.retrieved_at[:16]} UTC and not stored",
                "private": f"the source's private store, copy {m.snapshot_id} (never published)",
            }.get(m.origin, m.origin)
        if ds.entry.tier == "private":
            return "not loaded yet: the source's private store, read when asked (never published)"
        if ds.entry.licence.redistribution:
            return (
                f"not loaded yet: the open data hub ({self.hub.url}) on first use"
                if self.hub is not None
                else "not loaded yet: no open data hub is configured (HDR_HUB)"
            )
        if self.hosted:
            return "not loaded yet: the registry's saved copy, opened when asked (never published)"
        saved = "not loaded yet: the registry's saved copy where there is one"
        return (
            f"{saved}, otherwise {ds.entry.publisher}, read live when asked (never published)"
            if self.fetch_at_run_time
            else f"{saved}; reading this publisher live is turned off"
        )

    def provenance(self, dataset_id: str) -> dict[str, Any]:
        """Where a source's numbers come from, without downloading anything: origin, contract, product, release."""
        from health_data_registry.product import load_ports
        from health_data_registry.publish import HF_PREFIX, add_to_claude

        ds = self.registry.get(dataset_id)
        m = self.held_manifest(dataset_id)
        port = load_ports(self.registry.root).get(ds.contract.id)
        origin = self._origin_label(ds, m)
        return {
            "data_from": origin,
            "contract_id": ds.contract.id,
            "contract_version": ds.contract.version,
            "release_contract_version": m.release_contract_version if m else None,
            "data_product": port.product_id if port else None,
            "output_port": port.name if port else None,
            "release_id": m.release_id if m else None,
            "release_ref": m.release_ref if m else None,
            "release_commit": m.release_commit if m else None,
            "run_date": m.run_date if m else None,
            "release_files": dict(m.release_files) if m else {},
            "build_id": m.build_id if m else None,
            "build_manifest_sha256": m.build_manifest_sha256 if m else None,
            "quality": {k: v for k, v in m.quality.items() if k != LOAD_RESULTS}
            if m and m.quality
            else {"tool": None, "results": []},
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
        compile_one = partial(compile_metric, ds, metric, group_by=group_by, period=period)
        cm = _by_spelling(ds, compile_one, filters, group_by)
        finished = _note_read((ds.id,))
        _, rows = self._run(cm.sql, cm.params, tables=(dataset_id,))
        finished(len(rows))
        m = ds.semantic.metric(metric)
        cm_method = cm.method
        keys = [tuple(r[: len(group_by)]) for r in rows]
        if m.aggregation == "none" and len(keys) != len(set(keys)):
            # Every published figure is shown, each on its own row; none is added to, averaged with or picked over
            # another (ADR 0018). The breakdown columns say which row is which.
            told = [c for c in cm.columns if c.startswith(BREAKDOWN_PREFIX)]
            cm_method += (
                " More than one published figure matches some of the groups asked for: each is shown on its own row "
                "as published, never added up or averaged, because they differ by a breakdown that wasn't chosen "
                f"(the semantic model for {ds.id} reads this figure as published, never summed)."
                + (" The columns whose names start with breakdown_ say which row is which." if told else "")
                + " describe_dataset lists that breakdown's values."
            )
        cm = replace(cm, method=cm_method + _spellings_said(cm, rows, len(group_by)))
        method = (
            f"{manifest.notes[0]} {cm.method}" if manifest.origin in ("publisher", "private") else cm.method
        )
        return envelope(ds, manifest, cm.columns, rows, sql=cm.sql, params=cm.params, method=method)

    def select(self, dataset_id: str, sql: str, params: Sequence[Any] = ()) -> tuple[list[str], list[Any]]:
        """Run trusted SQL a tool built (quoted contract identifiers, bound values) over one source, loading the
        source first (its hub release, live read or private store) and recording that the call read it."""
        ds = self.registry.get(dataset_id)
        self.manifest(dataset_id)
        finished = _note_read((ds.id,))
        cols, rows = self._run(sql, params, tables=(dataset_id,))
        finished(len(rows))
        return cols, rows

    def distinct_values(
        self,
        dataset_id: str,
        column: str,
        where: Mapping[str, str] | None = None,
        *,
        metric: str | None = None,
    ) -> list[Any]:
        """Every value a dimension column takes in the snapshot (for matching place names and subgroups), only in
        the rows where each column of `where` holds its value when given (a breakdown's own grouping rows), and,
        given a metric's name, only in that metric's own rows: its reviewed filters and its total-row exclusion,
        looked up here from the semantic model (checked by check_predicate when the registry loads) and put in SQL
        as compile_metric puts them, so a series' subgroup labels are read from its own rows only (#818). No caller
        passes SQL text: only a metric name, which must be one of the dataset's own.

        Kept per snapshot for the life of the connection: one question reads the same place column once for each
        series it matches (a condition can match a dozen), and a large table makes each read slow under load."""
        ds = self.registry.get(dataset_id)
        m = self.manifest(dataset_id)
        pinned = sorted((where or {}).items())
        held = [ds.label_spellings(c, v) for c, v in pinned]
        for c in [column, *(c for c, _ in pinned)]:
            if c not in ds.contract.column_names:
                raise QueryRefused("unknown_column", f"{dataset_id} has no column {c}")
        predicates: list[str] = []
        if metric is not None:
            met = ds.semantic.metric(metric)  # raises on a name the semantic model doesn't declare
            predicates = [f"({f})" for f in met.filters]
            if (
                met.exclude_total_rows and ds.contract.total_rows
            ):  # as compile_metric leaves the total rows out
                predicates.append(f"NOT coalesce(({ds.contract.total_rows}), false)")
        key = (dataset_id, column, m.snapshot_id, m.release_ref, tuple(pinned), metric)
        if key in self._distinct:
            return list(self._distinct[key])
        sql = f"SELECT DISTINCT {_q(column)} FROM {_q(dataset_id)} ORDER BY 1"  # noqa: S608 - quoted contract identifiers
        # Quoted contract identifiers again, each value bound; the metric's reviewed predicates as compiled.
        conditions = [_one_of(c, v) for (c, _), v in zip(pinned, held, strict=True)] + predicates
        if conditions:
            sql = sql.replace(" ORDER BY", " WHERE " + " AND ".join(conditions) + " ORDER BY")
        finished = _note_read((ds.id,))
        _, rows = self._run(sql, list(chain.from_iterable(held)), tables=(dataset_id,))
        finished(None)
        values = [r[0] for r in rows if r[0] is not None]
        self._distinct[key] = tuple(values)  # in memory only, and dropped with the table (_reconnect)
        return values

    def loaded_values(
        self, dataset_id: str, column: str, timeout_s: float = LOADED_VALUES_TIMEOUT_S
    ) -> list[Any] | None:
        """The values a column takes in a copy that is already on this computer, or None when there is none.

        Never downloads or reads the publisher (describe_dataset is a catalog lookup), and gives up after
        timeout_s, so a slow or broken copy can't hold up the answer."""
        ds = self.registry.get(dataset_id)
        if column not in ds.contract.column_names:
            return None
        sql = f"SELECT DISTINCT {_q(column)} FROM {_q(dataset_id)} ORDER BY 1"  # noqa: S608 - quoted contract identifiers
        rows = self._read_loaded(dataset_id, sql, timeout_s)
        return None if rows is None else [r[0] for r in rows if r[0] is not None]

    def row_profile(
        self, dataset_id: str, timeout_s: float = LOADED_VALUES_TIMEOUT_S
    ) -> dict[str, Any] | None:
        """What a copy already on this computer holds, counted, or None when there is none: its total rows, the
        rows under each value of each flag column (NULL and '' together under NO_FLAG), and each date or number
        time dimension's first and last value and how many distinct values it has. A text time dimension (a
        season such as '2024-25') is left to dimension_values' list: its first and last by letter mean nothing.
        Read from the data, never downloaded, like loaded_values; one query for the rows and periods and one per
        flag column, kept per snapshot like distinct_values; a column the copy can't count is left out."""
        ds = self.registry.get(dataset_id)
        m = self.manifests.get(dataset_id)
        key = (dataset_id, "", m.snapshot_id, m.release_ref) if m is not None else None
        if key is not None and key in self._profiles:
            return self._profiles[key]
        table = exp.Table(this=exp.to_identifier(dataset_id, quoted=True))
        dims = [
            d
            for d in ds.semantic.dimensions
            if d.type == "time"
            and d.column in ds.contract.column_names
            and ds.contract.column(d.column).logical_type in PERIOD_TYPES
        ]
        got: list[exp.Expression] = [exp.Count(this=exp.Star())]
        for d in dims:
            c = exp.column(d.column, quoted=True)
            got += [
                exp.Min(this=c),
                exp.Max(this=c.copy()),
                exp.Count(this=exp.Distinct(expressions=[c.copy()])),
            ]
        first_row = self._read_loaded(dataset_id, exp.select(*got).from_(table).sql("duckdb"), timeout_s)
        if not first_row:
            return None
        total, *rest = first_row[0]
        periods = {
            d.name: {
                "first": _plain_value(rest[3 * i]),
                "last": _plain_value(rest[3 * i + 1]),
                "count": int(rest[3 * i + 2]),
            }
            for i, d in enumerate(dims)
        }
        flags: dict[str, dict[str, int]] = {}
        for col in ds.contract.columns:
            if not (col.flag_codes or col.flag_for):
                continue
            column = exp.column(col.name, quoted=True)
            sql = (
                exp.select(column, "count(*)")
                .from_(table)
                .group_by("1")
                .order_by("2 DESC", "1")
                .sql("duckdb")
            )
            if (rows := self._read_loaded(dataset_id, sql, timeout_s)) is not None:
                counts: dict[str, int] = {}
                for v, n in rows:  # NULL and '' are both "no flag": added together, never one over the other
                    k = NO_FLAG if v in (None, "") else str(v)
                    counts[k] = counts.get(k, 0) + int(n)
                flags[col.name] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
        profile = {"total_rows": int(total), "rows_by_flag": flags, "periods": periods}
        m = self.manifests.get(dataset_id)
        # A live or private copy is read afresh, never kept.
        if m is not None and m.origin not in ("publisher", "private"):
            self._profiles[(dataset_id, "", m.snapshot_id, m.release_ref)] = profile
        return profile

    def _read_loaded(self, dataset_id: str, sql: str, timeout_s: float) -> list[tuple[Any, ...]] | None:
        """Rows of one read-only query over a copy already on this computer, or None when there is no copy or it
        can't be read in timeout_s. Never downloads or reads the publisher."""
        try:
            con = self.connect()
        except (duckdb.Error, OSError):
            return None
        if dataset_id not in self.manifests:
            return None
        if self.isolation is not None:
            try:
                _, rows = self._run(sql, timeout_s=timeout_s, tables=(dataset_id,))
            except QueryRefused as e:
                if e.code == "busy":  # a poisoned engine: the clinician is told, and no further child starts
                    raise
                return None  # slow, too big or broken here: the answer carries on without it
            except OSError:
                return None
            # A DeadlineExceeded isn't caught: the call's whole budget is gone, so the call ends with its message.
            return [tuple(r) for r in rows]
        timer = threading.Timer(timeout_s, con.interrupt)
        timer.start()
        try:
            return [tuple(r) for r in con.execute(sql).fetchall()]
        except (duckdb.Error, OSError):
            return None
        finally:
            timer.cancel()

    def query_sql(self, sql: str) -> dict[str, Any]:
        self.connect()
        available = {ds.id: ds.contract.column_names for ds in self.registry}
        # Marts over sources' stored reads are tables too (derived_marts.py), read once their sources are loaded.
        marts = derived_marts.marts()
        available |= {name: frozenset(m["columns"]) for name, m in marts.items()}
        never = {name: frozenset(m["never_added_across"]) for name, m in marts.items()}
        q: GuardedQuery = guard_sql(
            sql,
            allowed_tables=available,
            declared_joins=self.declared_joins,
            max_rows=None,  # every row (the maintainer's decision of 12 Dec 2026); a LIMIT the clinician wrote stays
            ordered=True,
            non_additive={ds.id: non_additive_columns(ds) for ds in self.registry} | never,
            additive={ds.id: additive_across(ds) for ds in self.registry},
            sum_rules=self.sum_rules(),
        )
        read_marts = sorted(q.tables & marts.keys())
        q = replace(q, tables=q.tables | {source for name in read_marts for source in marts[name]["sources"]})
        mart_notes = [f"{name}: {marts[name]['note']}" for name in read_marts]
        self._marts_read.update(read_marts)
        for t in sorted(q.tables):
            if t in self.registry.datasets:
                self.manifest(t)  # brings a hub or run-time source onto this computer on first use
        if read_marts and not set(read_marts) <= {s.dataset_id for s in self._sources}:
            self._reconnect()  # its sources were already loaded, so the view is not set up yet
        finished = _note_read(
            [t for t in q.tables if t in self.registry.datasets]
        )  # every catalogued table read
        result = self.run_guarded(q)
        finished(len(result.rows))
        cols, rows, guard_notes = result.columns, result.rows, result.notes
        ids = sorted(t for t in q.tables if t in self.manifests)
        if len(ids) == 1:
            ds = self.registry.get(ids[0])
            out = envelope(
                ds, self.manifests[ids[0]], cols, rows, sql=q.sql, params=[],
                method=" ".join(["Read-only SQL.", *guard_notes]),
            )  # fmt: skip
            out["caveats"] += mart_notes + not_incidence_caveats(ds, q.sql)
            return out
        caveats: list[str] = [*mart_notes]
        for i in ids:  # each source's review state, licence and caveats travel with a joined answer, named
            ds = self.registry.get(i)
            m = self.manifests[i]
            printed = other_notes(m) if m.origin in ("publisher", "private") else []
            printed += said_of(ds, m)
            caveats += [f"{i}: {n}" for n in printed]
            caveats += [f"{i}: {n}" for n in data_notes(ds)]
            caveats += [f"{i}: {c}" for c in _caveats_not_in_notes(ds, printed)]
            caveats += [f"{i}: {c}" for c in not_incidence_caveats(ds, q.sql)]
        return {
            "columns": cols,
            "rows": [list(r) for r in rows],
            "sql": q.sql,
            "sources": [_source(self.registry.get(i), self.manifests[i]) for i in ids],
            "method": " ".join(["Read-only SQL across datasets.", *guard_notes]),
            "caveats": caveats,
        }

    def _tables(self) -> dict[str, frozenset[str]]:
        self.connect()
        return {i: self.registry.get(i).contract.column_names for i in self.manifests}


def not_incidence_caveats(ds: Dataset, sql: str) -> list[str]:
    """For a query_sql answer that may read rows of a label the contract declares notIncidence (NNDSS: C. auris
    screening), that declaration's reason, so it travels with any SQL figure from those rows, a rate over a Census
    population included (issue #217). A query is taken to read them unless every SELECT that reads the table keeps
    its condition column to other labels (= or IN with quoted labels); the reason is never guessed, only read from
    the contract (registry.Dataset.not_incidence)."""
    dim = ds.entry.conditions.dimension
    if dim is None:
        return []
    column = ds.semantic.dimension(dim).column
    declared = [label for label in ds.entry.conditions.labels if ds.not_incidence(label)]
    if not declared:
        return []
    state = _label_read_state(sql, ds.id, column, {label_key(x) for x in declared})
    if state == "no":
        return []
    out: list[str] = []
    for label in declared:
        beside = ds.incidence_counterpart(label)
        if state == "named":
            also = f" The incidence figure is '{beside}'; ask for it beside this one." if beside else ""
            out.append(
                f"'{label}' counts {ds.not_incidence(label)} ({ds.not_incidence_label(label)}; the {ds.id} "
                "contract's notIncidence), so a figure worked out from these rows, such as a rate per 100,000 "
                f"people, is not new cases of disease.{also}"
            )
        else:
            also = f" If your figure includes them, ask for '{beside}' as well." if beside else ""
            out.append(
                f"This query isn't limited to named conditions, so it may include '{label}' rows. Those count "
                f"{ds.not_incidence(label)} ({ds.not_incidence_label(label)}; the {ds.id} contract's "
                f"notIncidence), not new cases of disease.{also} To leave them out, name the conditions with "
                f"{column} = '...' or {column} IN (...)."
            )
    return out


def _label_read_state(sql: str, table: str, column: str, labels: set[str]) -> str:
    """'named' when a SELECT explicitly names a label in `labels`, 'may' when a reference is unrestricted, else 'no'."""
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return "may"
    saw_may = False
    for select in tree.find_all(exp.Select):
        all_tables = [t for t in select.find_all(exp.Table) if t.find_ancestor(exp.Select) is select]
        reads = [t for t in all_tables if t.name.casefold() == table.casefold()]
        if not reads:
            continue
        single = len(all_tables) == 1
        where = select.args.get("where")
        cond = where.this if where is not None else None
        for ref in reads:
            alias = (ref.alias or ref.name).casefold()
            kept = _kept_labels(cond, column, alias, single)
            if kept is None:
                saw_may = True
            elif kept & labels:
                return "named"
    return "may" if saw_may else "no"


def _may_read_labels(sql: str, table: str, column: str, labels: set[str]) -> bool:
    """Whether some SELECT that reads `table` may take in rows whose `column` holds one of `labels` (label keys)."""
    return _label_read_state(sql, table, column, labels) != "no"


def _eq_or_in_labels(c: exp.Expr, column: str, alias: str, single_source: bool) -> set[str] | None:
    if isinstance(c, exp.EQ):
        col, values = (c.left, [c.right]) if isinstance(c.left, exp.Column) else (c.right, [c.left])
    elif isinstance(c, exp.In) and not c.args.get("query"):
        col, values = c.this, list(c.expressions)
    else:
        return None
    if not (isinstance(col, exp.Column) and col.name.casefold() == column.casefold() and values):
        return None
    qualifier = col.table.casefold()
    if qualifier:
        if qualifier != alias:
            return None
    elif not single_source:
        return None
    if not all(isinstance(v, exp.Literal) and v.is_string for v in values):
        return None
    return {label_key(v.name) for v in values}


def _kept_labels(
    condition: exp.Expr | None, column: str, alias: str = "", single_source: bool = True
) -> set[str] | None:
    """The label keys an AND of conditions keeps `column` to (column = 'x', or column IN ('x', 'y')), or None."""
    if condition is None:
        return None
    kept: set[str] | None = None
    parts = [condition]
    while parts:
        c = parts.pop().unnest()
        if isinstance(c, exp.And):
            parts += [c.left, c.right]
            continue
        these = _eq_or_in_labels(c, column, alias, single_source)
        if these is not None:
            kept = these if kept is None else kept & these
    return kept


# The key a row profile counts unflagged rows under (NULL and '' alike).
NO_FLAG = "(no flag)"
# The logical types whose first and last value mean something: a date, a time or a number such as a year.
PERIOD_TYPES = frozenset({"date", "timestamp", "integer", "number"})


def _plain_value(v: Any) -> Any:
    """A value as JSON and CSV show it: numbers and text as they are, a date or time as ISO text."""
    return v if v is None or isinstance(v, int | float | str) else str(v)


def _caveats_not_in_notes(ds: Dataset, printed: Sequence[str]) -> list[str]:
    """The catalog's caveats that the notes printed beside them don't already say. A private source's notes carry
    each one as "Note: <caveat>" (private.notes), so adding the catalog's list again printed every caveat twice
    (#166). Pass only the notes the answer prints, so a caveat is never dropped in favour of a line not shown."""
    from health_data_registry.private import CAVEAT_NOTE

    said = {n.removeprefix(CAVEAT_NOTE) for n in printed}
    return [c for c in ds.entry.labelled_caveats() if c not in said]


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
        "partial_snapshot": m.partial,
        "licence": ds.entry.licence.id,
        "terms_url": ds.entry.licence.terms_url,
        "citation": ds.entry.citation,
        "data_from": m.origin,
        "release_id": m.release_id,
        "release_ref": m.release_ref,
        "release_commit": m.release_commit,
        "release_contract_version": m.release_contract_version,
        "release_files": dict(m.release_files),
    }


def envelope(
    ds: Dataset,
    m: Manifest,
    columns: list[str],
    rows: Sequence[Sequence[Any]],
    *,
    sql: str,
    params: list[Any],
    method: str,
) -> dict[str, Any]:
    out = [list(r) for r in rows]
    notes = _caveats_not_in_notes(ds, m.notes)  # envelope prints every one of m.notes below
    notes[:0] = data_notes(ds)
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
        if not _listing_store(ds):  # a listing's year so far is said in its own words (m.notes)
            notes.insert(0, "This snapshot is a partial sample, not the full dataset.")
    notes = (
        other_notes(m) + said_of(ds, m) + notes
    )  # e.g. a hub release built with another contract version comes first
    return {
        "columns": columns,
        "rows": out,
        "row_count": len(out),
        "sql": sql,
        "params": params,
        "method": method,
        "source": _source(ds, m),
        "caveats": notes,
        "uncertainty": "Observed counts carry no uncertainty interval."
        if ds.entry.shape in ("surveillance_series", "frequency_table")
        else "Uncertainty bounds are shown only where the publisher gives them.",
    }
