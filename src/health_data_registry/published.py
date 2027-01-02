"""Analysis of the figures a publisher computes itself: rates, percents and estimates, weekly or yearly.

The analysis tools (analysis.py) first try case counts. Every other series answers here, and each method is
chosen only from what the semantic model declares:

- the series' measure (rate, percent, estimate) and its metric's measure kind and unit;
- whether the metric declares the publisher's own interval (uncertainty bounds) or none, with the reason;
- the grain the time dimension declares (Dimension.grain: week, year, season, school_year, survey_cycle,
  period_end); a week's
  MMWR year and week come from its date by CDC's rule (stats.mmwr_week, tested against the dbt mmwr_calendar);
- a series' publisher_age_adjusted, where the publisher publishes its own age-adjusted figure.

Nothing here names a source, a condition, a place or a unit. A figure is always shown as published, with its
flag and status; where a method doesn't apply, the figures come back with the reason and a next step (ADR 0018).
The statistics are in stats.py, each with its published source.
"""

from __future__ import annotations

import functools
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

import duckdb

from health_data_registry import geo, groups, stats
from health_data_registry.period_status import row_status, year_not_over
from health_data_registry.publisher_advice import (
    TREND,
    YEARS,
    Read,
    compared_uses,
    group_change_notes,
    group_change_years,
    shown_uses,
    without_years,
    years_out_of_trends,
)
from health_data_registry.query import BREAKDOWN_PREFIX, PART_PERIODS, Engine, QueryRefused
from health_data_registry.registry import (
    AdviceUse,
    Breakdown,
    Column,
    Dataset,
    Dimension,
    GroupChange,
    PublisherAgeAdjusted,
    Registry,
    Series,
    Uncertainty,
    data_notes,
)
from health_data_registry.tools import (
    BREAKDOWN_KIND,
    Fmt,
    Out,
    Result,
    _match_places,
    _subgroup_phrase,
    elsewhere,
    failure_note,
    finding_notes,
    in_percent,
    is_share,
    left_out_of,
    message,
    missing_year_notes,
    named_advice_notes,
    not_listed_words,
    provenance_note,
    region_note,
    series_for,
    split_unconfirmed,
    synonym_notes,
    synonym_notes_in,
    unconfirmed_clause,
    with_breakdowns,
    with_groups,
    years_fitted_note,
)

# The series measures a publisher computes itself (registry.SeriesMeasure): the ones this module answers.
PUBLISHED = ("rate", "percent", "estimate")
# CDC's historical limits (Stroup et al. 1989): 4-week periods, the past 5 years.
WINDOW = 4
HISTORY_YEARS = 5
# A weekly trend is fitted over the latest weeks: by default the current and preceding 4-week periods of the
# historical-limits method, so "is it rising" and "is this week unusual" look at the same recent weeks.
TREND_WEEKS = 2 * WINDOW

# What the interval-overlap row is, in plain words, with its source (stats.py lists it too).
OVERLAP_NOT_A_TEST = (
    "not a significance test: two 95% intervals can overlap while the difference between the figures is still "
    "statistically significant (Schenker N, Gentleman JF. Am Stat 2001;55:182-186); read the difference's own "
    "interval for that"
)

# The count analyses' declines that mean "no case-count series matches these words" (analysis.py).
_NO_COUNT_SERIES = frozenset(
    {"unknown_condition", "served_as_other_measure", "no_weekly_series", "no_age_groups"}
)
_SPAN = re.compile(r"^(\d{4})\s*[-–/]\s*(\d{2}|\d{4})$")


# ---------------------------------------------------------------------------------- periods


@dataclass(frozen=True)
class Period:
    label: str
    day: date | None  # a week, by the date the publisher gives it (normally the week's last day)
    year: float | None  # a year, or the middle of a labelled span of years (a survey cycle, a school year)

    @property
    def weekly(self) -> bool:
        return self.day is not None

    @property
    def calendar_year(self) -> int | None:
        """The year a period belongs to: a week's MMWR year, or the first year of a labelled span."""
        if self.day is not None:
            return stats.mmwr_week(self.day)[0]
        return None if self.year is None else int(self.year)


def _week(value: Any, text: str, week_ends: str | None) -> Period:
    """A week by its date; one the publisher dates by the Sunday that ends it is read by the day before."""
    try:
        day = value.date() if isinstance(value, datetime) else value if isinstance(value, date) else None
        day = day or date.fromisoformat(text[:10])
        return Period(text, day - timedelta(days=1) if week_ends == "sunday" else day, None)
    except ValueError:
        return Period(text, None, None)


def period(value: Any, grain: str | None, week_ends: str | None = None) -> Period:
    """A period from the time dimension's value, read as the semantic model declares it (Dimension.grain): a week
    by its date, a year by its number, a season, school year or survey cycle by the years its label spans. A week
    the publisher dates by a Sunday that ends it (Dimension.week_ends) is read by the day before, so it falls in the
    MMWR week holding six of its seven days, never in the next one; its label stays the publisher's date. A value
    that doesn't read as its declared grain, or a dimension with no declared grain, is kept by its label only."""
    text = value.isoformat()[:10] if isinstance(value, date | datetime) else str(value).strip()
    if grain == "week":
        return _week(value, text, week_ends)
    if grain == "period_end":
        # A reporting period named by its last day (CMS's 12-month window): read as the year it ends in.
        try:
            day = value.date() if isinstance(value, datetime) else value if isinstance(value, date) else None
            return Period(text, None, float((day or date.fromisoformat(text[:10])).year))
        except ValueError:
            return Period(text, None, None)
    if grain == "year" and re.fullmatch(r"\d{4}", text):
        return Period(text, None, float(text))
    if grain in ("season", "school_year", "survey_cycle") and (m := _SPAN.match(text)):
        start, end = int(m.group(1)), m.group(2)
        stop = int(end) if len(end) == 4 else start // 100 * 100 + int(end)
        if len(end) == 2 and stop < start:  # a span across a century: 1999-00 ends in 2000
            stop += 100
        if stop >= start:
            return Period(text, None, (start + stop) / 2.0)
    return Period(text, None, None)


def _as_printed(column: Column, value: Any, grain: str | None, week_ends: str | None) -> Period:
    """`value` as a period, read without the footnote mark the contract declares for it (periodMarks: '2024*' is the
    year 2024), its label kept as the publisher printed it, mark included; what the mark means is in the status."""
    if column.period_mark(value) is None:
        return period(value, grain, week_ends)
    return replace(period(column.period_value(value), grain, week_ends), label=str(value).strip())


def incomplete_period(status: str) -> str:
    """Why a period's figure is not the whole period's ('' when it is), from the status the read gives it.

    Shared by every analysis: a period still in progress, or one whose total stops part way, is left out of a fit
    or a comparison and shown on its own row with this reason, never treated as a whole period.
    """
    low = status.lower()
    if low.startswith(("incomplete", "no number", *PART_PERIODS)):
        return status
    return ""


# ---------------------------------------------------------------------------------- reading


@dataclass(frozen=True)
class Point:
    place: str
    when: Period
    value: float | None  # None: suppressed or not published, never zero
    lower: float | None
    upper: float | None
    status: str
    flag: Any = None
    group: str = ""  # the value of an extra grouping (publisher_age_adjusted.by)
    not_listed: str = ""  # the newest release (a date) that doesn't list this value on its own for the period
    # The breakdowns the question neither grouped by nor fixed, as (dimension, value): what tells two figures of one
    # period apart (a group, a sampling site, units).
    apart: tuple[tuple[str, str], ...] = ()


def matches(
    registry: Registry, condition: str, source_id: str | None = None, *, limits: bool = True
) -> list[tuple[Dataset, Series]]:
    """Series of a measure the publisher computes itself whose name matches the words asked for (in one source,
    when source_id names it). `limits=False` leaves out series that are another figure's published confidence
    limit (Series.limit_of): a comparison, trend or signal reads the figure, never its limits."""
    return [
        (ds, s)
        for ds, s in series_for(registry, condition, None, source_id)
        if s.measure in PUBLISHED and (limits or s.limit_of is None)
    ]


def _whole_area(ds: Dataset) -> str | None:
    """The one place a series with no place breakdown covers, from the catalog's declarations: a source whose
    only geography level is the nation covers its declared country. Stopgap until the places builder declares a
    national label per source (then this reads that)."""
    if list(ds.entry.geography) != ["nation"] or not ds.entry.country:
        return None
    p = geo.place(str(ds.entry.country))
    return p.name if p else None


def _place_key(text: str) -> str:
    p = geo.place(text)
    return p.name if p else text


def unit(ds: Dataset, s: Series, metric: str | None = None) -> str:
    m = ds.semantic.metric(metric or s.metric)
    return ds.semantic.measure(m.measure).unit


def scale_kind(ds: Dataset, s: Series) -> str:
    """The declared measure kind of the series' metric: rate, percent or estimate."""
    return ds.semantic.measure(ds.semantic.metric(s.metric).measure).kind


def _points(unit: str) -> str:
    """What a change in a published share is counted in: percentage points, or, where the publisher's figures are
    shares of 1, their own unit, so a change of 0.01 is never read as 0.01 percentage points."""
    return unit if is_share(unit) else "percentage points"


def _interval_word(ds: Dataset, s: Series, metric: str | None = None) -> str:
    """A published interval, never called a 95% one where the publisher doesn't say so."""
    u = ds.semantic.metric(metric or s.metric).uncertainty
    unstated = isinstance(u, Uncertainty) and not u.level_stated
    return "range (its level isn't stated; read here as a 95% interval)" if unstated else "95% interval"


def interval_note(ds: Dataset, s: Series, metric: str | None = None) -> str:
    m = ds.semantic.metric(metric or s.metric)
    if isinstance(m.uncertainty, Uncertainty):
        return f"the publisher's own {_interval_word(ds, s, metric)}"
    return (m.uncertainty_reason or "the publisher gives no interval for this figure").rstrip(".")


def _other_places(s: Series, locations: Sequence[str], area: str | None) -> list[str]:
    """The places asked that a series with one figure for `area` is not the figure for."""
    if s.place_is is not None:
        return elsewhere(s, locations)
    return [p for p in locations if geo.key_for(p) is not None and _place_key(p) != area]


def _no_rows_for(ds: Dataset, asked: str) -> str:
    """Why a place asked has no figure, with the state to ask for where the source stops at states."""
    state = geo.containing_state(asked)
    if state is None or {"county", "city"} & set(ds.entry.geography) or "state" not in ds.entry.geography:
        return f"{asked} ({ds.id} has no rows for it)"
    return f"{asked} ({ds.id} has no figure for it: it reports by state, so ask for {state.name})"


def read(
    engine: Engine,
    ds: Dataset,
    s: Series,
    locations: Sequence[str],
    start: int | None,
    end: int | None,
    *,
    metric: str | None = None,
    by: str | None = None,
    pin: dict[str, Any] | None = None,
) -> tuple[list[Point], list[str]]:
    """The published figures of one series for the places and years asked: (points, places not found, with why).

    metric and by read the publisher's age-adjusted figure: the same filters, another metric, and the `by`
    dimension's filter dropped and grouped by instead. pin sets a declared dimension to one value in place of the
    series' own filter on it (one group of a comparison between groups).
    """
    filters: dict[str, Any] = {**{k: v for k, v in s.filters.items() if k != by}, **(pin or {})}
    group_by = [s.time_dimension]
    places: dict[Any, str] = {}
    unmatched: list[str] = []
    area = None
    if s.location_dimension:
        places, unmatched = _match_places(engine, ds, s, locations)
        unmatched = [_no_rows_for(ds, u) for u in unmatched]
        if not places:
            return [], unmatched
        filters[s.location_dimension] = list(places)
        group_by = [s.location_dimension, s.time_dimension]
    else:
        # One figure for the area the series declares (place_coverage). A place asked that is a known place other
        # than that area gets nothing; words that name no known place (e.g. the area's own name) read the figure.
        area = _whole_area(ds)
        other = _other_places(s, locations, area)
        elsewhere_why = [
            f"{p} ({ds.id} gives one figure for {s.place_coverage or 'its whole area'}, "
            + (
                f"so {unconfirmed_clause(maybe)})"
                if (maybe := split_unconfirmed([s], [p])[1])
                else f"not for {p})"
            )
            for p in other
        ]
        if other and (s.place_is is None or len(other) == len(locations)):
            return [], elsewhere_why
        unmatched = elsewhere_why
    if by:
        group_by.append(by)
    out = engine.query_metric(
        ds.id,
        metric or s.metric,
        filters=filters,
        group_by=group_by,
        period={"dimension": s.time_dimension, "start": start, "end": end},
    )
    at = {c: i for i, c in enumerate(out["columns"])}
    value_col = metric or s.metric
    time_dim = ds.semantic.dimension(s.time_dimension)
    grain = time_dim.grain
    column = ds.contract.column(time_dim.column)
    breakdown = [c for c in out["columns"] if c.startswith(BREAKDOWN_PREFIX)]

    def get(r: Sequence[Any], name: str) -> Any:
        return r[at[name]] if name in at else None

    # A running figure is read per label key (query._compile_cumulative: publishers re-case labels between years),
    # so its place comes back re-cased; it is named as asked.
    by_key = {str(k).casefold(): v for k, v in places.items()}
    # A year still running when the copy was fetched holds part of its figures, whether or not the publisher says so;
    # a running rate says so itself.
    fetched = fetched_for_years(engine, ds, value_col, out["rows"], by_year=grain == "year")
    points: list[Point] = []
    for r in out["rows"]:
        if s.location_dimension:
            raw = r[at[s.location_dimension]]
            place = places.get(raw) or by_key.get(str(raw).casefold()) or str(raw)
        else:
            place = s.place_coverage or area or "as published"
        v, lo, hi = get(r, value_col), get(r, "lower"), get(r, "upper")
        when = _as_printed(column, r[at[s.time_dimension]], grain, time_dim.week_ends)
        status = row_status(get(r, "period_mark"), get(r, "period_status"))
        points.append(
            Point(
                place,
                when,
                None if v is None else float(v),
                None if lo is None else float(lo),
                None if hi is None else float(hi),
                year_not_over(status, when.calendar_year, fetched),
                get(r, "flag"),
                "" if by is None else str(r[at[by]]),
                str(get(r, "release"))[:10] if get(r, "not_listed") else "",
                tuple(
                    (c.removeprefix(BREAKDOWN_PREFIX), str(r[at[c]]))
                    for c in breakdown
                    if r[at[c]] is not None
                ),
            )
        )
    points.sort(key=lambda p: (p.place, p.group, p.when.day or date.min, p.when.year or 0.0, p.when.label))
    return points, unmatched


# ---------------------------------------------------------------------------------- one series at a time


def _period_key(p: Point) -> Any:
    """The period a figure is for: its MMWR week, else its year, else its label."""
    if p.when.day is not None:
        return stats.mmwr_week(p.when.day)
    return p.when.label if p.when.year is None else p.when.year


def repeated(points: Sequence[Point]) -> bool:
    """Whether some period has more than one of these figures."""
    return len({_period_key(p) for p in points}) < len(points)


def one_series_each(ds: Dataset, points: Sequence[Point]) -> list[tuple[str, list[Point]]]:
    """One place's figures, apart by what tells them apart: (name, figures) per series, ('', figures) when there is
    only one. A computed figure never picks one of them or joins them (ADR 0018): a breakdown whose values name
    separate series (Dimension.separates: units, sites, targets) always sets them apart, any other one when two of
    its values share a period, and a fact of a single figure (Dimension.per_figure) never does."""
    values: dict[str, set[str]] = {}
    within: dict[tuple[str, Any], set[str]] = {}
    for p in points:
        for name, value in p.apart:
            values.setdefault(name, set()).add(value)
            within.setdefault((name, _period_key(p)), set()).add(value)
    clash = {name for (name, _), found in within.items() if len(found) > 1}
    dims = {d.name: d for d in ds.semantic.dimensions}
    by = [
        n
        for n, found in values.items()
        if not dims[n].per_figure and (n in clash or (dims[n].separates and len(found) > 1))
    ]
    series: dict[str, list[Point]] = {}
    for p in points:
        series.setdefault(", ".join(f"{n}: {v}" for n, v in p.apart if n in by), []).append(p)
    return sorted(series.items())


def _named(label: str, name: str) -> str:
    return f"{label} [{name}]" if name else label


REPEATED = (
    "more than one figure for one period, and nothing here chooses between them (get_series shows each); none is "
    "picked and none are combined"
)


# ---------------------------------------------------------------------------------- shared answer parts


def _no_value(p: Point, ds: Dataset) -> str:
    if p.not_listed:
        return f"no number: {not_listed_words(ds.entry.agency, p.not_listed)} (not zero)"
    code = "" if p.flag is None else str(p.flag)
    meaning = dict(pair for col in ds.contract.columns for pair in col.flag_codes).get(code) if code else None
    if meaning:
        return f"no number: publisher flag '{code}' = {meaning} (not zero)"
    return "no number: suppressed or not published (not zero)"


def _flags(p: Point, ds: Dataset) -> str:
    out = []
    if p.value is None:
        out.append(_no_value(p, ds))
    elif p.flag not in (None, "", False):  # a boolean flag column's False is no flag
        out.append(f"publisher flag: {p.flag}")
    if why := incomplete_period(p.status):
        out.append(f"not the whole period: {why}")
    return "; ".join(out)


def _marked(p: Point, ds: Dataset, s: Series) -> str:
    """The status of a figure whose period carries a declared mark, for an answer with no status column: the same
    words the count answers give such a row. "" where _flags already says the status, or there is no mark."""
    column = ds.contract.column(ds.semantic.dimension(s.time_dimension).column)
    return p.status if column.period_mark(p.when.label) and not incomplete_period(p.status) else ""


def _source_notes(
    engine: Engine,
    used: Sequence[Dataset],
    conditions: Mapping[str, Iterable[str]] | None = None,
    reads: Sequence[Read] = (),
) -> list[str]:
    notes: list[str] = []
    for ds in {d.id: d for d in used}.values():
        m = engine.manifest(ds.id)
        notes.append(provenance_note(ds, m))
        read_here = [r.series for r in reads if r.ds.id == ds.id]
        notes += finding_notes(ds, m, conditions=(conditions or {}).get(ds.id, ()), series=read_here or None)
        # Every general caveat, never the first few (#289), and every caveat about the conditions this source
        # answered for (#763), beside its figures.
        own = (conditions or {}).get(ds.id, ())
        notes += [f"{ds.id}: {c}" for c in ds.entry.caveats_for(own)]
        notes += [f"{ds.id}: {n}" for n in data_notes(ds, own)]
        if m.partial:
            notes.append(f"{ds.id}: the local copy is a partial sample, not the full dataset.")
        if any(x.newest_release for x in ds.semantic.metrics):
            # The figures worked out here may come from different releases of a table that restates every
            # period in each release: say so, since the answer's points don't each name their release.
            notes.append(
                f"{ds.id}: {ds.entry.agency} publishes every earlier period again in each release, often revised. "
                "Each period's figure here is read from the newest release that has that place and period, so "
                "periods can come from different releases; get_series names each period's release, and the "
                "earlier releases' figures are in the table (query_sql)."
            )
    return notes


def _a(word: str) -> str:
    return f"an {word}" if word[:1] in "aeiou" else f"a {word}"


def _what(ds: Dataset, s: Series) -> str:
    """The figure in the publisher's words: the metric's description, from the semantic model."""
    return ds.semantic.metric(s.metric).description.rstrip(".")


def _nothing(condition: str, where: str, when: str) -> str:
    """The lead note of an answer with no published figure: what was asked, and where to look next."""
    return (
        f"No published figures for '{condition}' in {where} {when}. describe_dataset lists the places and years "
        "each source covers, and get_series shows what it has."
    )


def _places_text(locations: Sequence[str]) -> str:
    return ", ".join(locations) or "the places asked"


class _Run:
    """Per-series work: a series whose source can't be read just now (analysis.SOURCE_UNAVAILABLE) becomes a
    note, and the others still answer. Any other refusal is the answer's own and any other error is never hidden,
    as in analysis.Unread; the hosted deadline (deadline.DeadlineExceeded, not a QueryRefused) always ends the
    call with its own refusal, never a partial answer."""

    def __init__(self) -> None:
        self.notes: list[str] = []
        self.regions: list[str] = []  # which HHS region to ask for, said first
        self.used: list[Dataset] = []
        # Each series' years an answer uses together, for what the publisher advises about using them so.
        self.reads: list[Read] = []
        # Each source's conditions whose series answered (their condition caveats), kept per source as get_series does.
        self.conditions: dict[str, set[str]] = {}

    def shows(self, ds: Dataset, s: Series, years: Collection[int], got: Sequence[object]) -> None:
        """Note the years of a series the answer uses together, unless it gave nothing."""
        if got:
            self.reads.append(Read(ds, s, frozenset(years)))

    def advice(
        self,
        registry: Registry,
        engine: Engine,
        condition: str,
        uses: Collection[AdviceUse],
        *,
        together: bool = False,
    ) -> list[str]:
        """How the words asked were read, by every source read (one shown with no fit or signal worked out too), then
        what the publisher advises and the contract's constraints, about the figures used together. These answers carry every general caveat (_source_notes), so a constraint those say is left
        out."""
        return named_advice_notes(
            registry,
            engine,
            condition,
            self.reads,
            uses,
            shown=self.used,
            together=together,
            caveats_told=True,
        )

    def all_notes(
        self, engine: Engine, advice: Sequence[str], notes: Sequence[str], prior: Sequence[str]
    ) -> list[str]:
        """An answer's notes in order: the publisher's advice first, then the method, then the sources."""
        said = [
            *advice,
            *self.regions,
            *notes,
            *prior,
            *self.notes,
            *_source_notes(engine, self.used, self.conditions, self.reads),
        ]
        return list(dict.fromkeys(said))  # prior may hold a note this answer gives too

    def read(
        self, engine: Engine, ds: Dataset, s: Series, locations: Sequence[str], start: int | None,
        end: int | None, **kw: Any,
    ) -> list[Point]:  # fmt: skip
        from health_data_registry.analysis import (  # analysis imports this module
            SOURCE_UNAVAILABLE,
            left_out_note,
        )

        try:
            got, missing = read(engine, ds, s, locations, start, end, **kw)
        except QueryRefused as e:  # one source that can't be read just now never ends the others' answers
            if e.code not in SOURCE_UNAVAILABLE:
                raise
            self.notes.append(left_out_note(f"'{s.label}' ({ds.id})", e))
            return []
        self.notes += left_out_of(engine, [ds])
        self.notes += [f"'{s.label}': no figures for {m}." for m in missing]
        if missing:
            self.regions += [n for loc in locations for n in region_note(engine, ds, s, loc)]
        if got:
            self.used.append(ds)
            self.conditions.setdefault(ds.id, set()).add(s.condition)
        return got


def fetched_for_years(
    engine: Engine, ds: Dataset, metric: str, rows: Sequence[object], *, by_year: bool
) -> str:
    """When the copy of a yearly read was fetched, so a year still running then is marked (year_not_over); "" for a
    read that isn't by year, holds no rows, or is of a running total, which says so itself."""
    if not by_year or not rows or ds.semantic.metric(metric).aggregation == "cumulative_latest":
        return ""
    return engine.manifest(ds.id).retrieved_at


def _years(points: Iterable[Point]) -> frozenset[int]:
    """The years some points are of."""
    return frozenset(y for p in points if (y := p.when.calendar_year) is not None)


def _answer(cols: list[str], rows: list[list[Any]], notes: list[str], label: str) -> Result:
    # Only the sources with a row are cited on a page (#1302): a source asked and empty is not one to name.
    at = cols.index("source_id") if "source_id" in cols else None
    shown = {str(r[at]) for r in rows} if at is not None and rows else None
    return Result([*cols, "computed"], [[*r, label] for r in rows], list(dict.fromkeys(notes)), shown=shown)


def _sig(x: float | None, digits: int = 4) -> float | None:
    if x is None:
        return None
    if x == 0:
        return 0.0
    from math import floor, log10

    return round(x, digits - 1 - floor(log10(abs(x))))


def _when_text(p: Point) -> str:
    if p.when.day is not None:
        y, w = stats.mmwr_week(p.when.day)
        return f"{p.when.label} (MMWR week {w} of {y})"
    return p.when.label


# ---------------------------------------------------------------------------------- dispatch


def _count_rows_note(condition: str, out: Result) -> str:
    """The count analysis' own rows, as a note beside the publisher's figures that answer in their place."""
    rows = " | ".join(
        ", ".join(f"{c}={v}" for c, v in zip(out.columns, r, strict=False) if v not in (None, ""))
        for r in out.rows[:5]
    )
    more = f" (and {len(out.rows) - 5} more)" if len(out.rows) > 5 else ""
    return (
        f"The counts held for '{condition}' don't give the figure asked for; the publisher's own figures follow. The "
        f"count rows, as the count analysis gave them: {rows}{more}"
    )


def _age_groups_note(declined: dict[str, Any]) -> list[str]:
    """The publisher's own figures by age group (declared breakdowns) that the count decline named: they stay in the
    answer, so it never reads as if no source gives age groups."""
    if declined["refused"] != "no_age_groups" or not declined.get("nearest_served"):
        return []
    groups = "; ".join(declined["nearest_served"])
    return [f"The publisher's own figures by age group are read with get_series and age_group: {groups}."]


def either(
    fmt: Fmt,
    condition: str,
    pub: Sequence[tuple[Dataset, Series]],
    counts: Callable[[Fmt], Result | Out],
    published: Callable[[list[str]], Result | Out],
    answered: Callable[[Result], bool] = lambda r: True,
) -> Result | Out:
    """Run the case-count analysis; where it declines and a published series matches, answer from that series.

    The count answer's own message comes along as a note, so nothing it said is lost. When the counts answer and
    published series also match, a note names them. Without published series the count answer is unchanged.
    """
    if not pub:
        return counts(fmt)
    out = counts("json")
    if isinstance(out, dict) and out.get("refused"):
        # When no count series matches at all, the count analysis' decline says only that, and the answer below
        # says what the series is; any other decline is kept as a note, in its own words.
        none = out["refused"] in _NO_COUNT_SERIES
        answer = published(_age_groups_note(out) if none else [f"Counts for '{condition}': {out['message']}"])
        if none or not isinstance(answer, Result) or answer.rows:
            return answer
        # Neither answered: the count analysis' own refusal says what to do next (a source not loaded, say).
        text = out.pop("message", "")
        return message(text, fmt, **out)
    labels = list(dict.fromkeys(f"'{s.label}' ({ds.id})" for ds, s in pub))
    also = (
        f"The publisher's own figures also match '{condition}': {'; '.join(labels)}. Ask again with one of those "
        "names to analyse them."
    )
    if isinstance(out, Result) and not answered(out):
        # The count rows go along as a note, and so does how their source read the words asked.
        own = published([_count_rows_note(condition, out), *synonym_notes_in(out.notes, condition)])
        if isinstance(own, Result) and own.rows:
            own.shown = None  # the note quotes the count rows, so their sources are cited too (hard rule 8)
            return own  # with nothing of the publisher's own to give, the count rows below stand
    if isinstance(out, Result):
        out.notes.append(also)
        return out
    if isinstance(out, dict):
        text = out.pop("message", "")
        return message(text, fmt, **out)
    return out


# ---------------------------------------------------------------------------------- get_rate


def get_rate(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    year: int,
    locations: Sequence[str],
    fmt: Fmt,
    prior: Sequence[str] = (),
    source_id: str | None = None,
    year_end: int | None = None,
    asked: Mapping[str, str] | None = None,
) -> Result | Out:
    """The publisher's own figures from year through year_end (or the one year): every row, as published, with its
    interval where it has one. asked (breakdown kind: the group's words) reads the publisher's own figures for one
    subgroup, through the model's declared breakdowns, as get_series does."""
    last = year if year_end is None else max(year, year_end)
    span = str(year) if last == year else f"{year}-{last}"
    pub = matches(registry, condition, source_id)
    split_notes: list[str] = []
    if asked:
        pub, split_notes, available = with_groups(registry, engine, pub, asked, tool="get_rate")
        if not pub:
            _raise_if_unreadable(engine, matches(registry, condition, source_id), locations, year, last)
            said = " and ".join(_subgroup_phrase(k, v) for k, v in asked.items())
            return message(
                f"get_rate can't read '{condition}' for {said} yet"
                + (" (the groups it can read are listed below)." if available else "."),
                fmt,
                refused="no_breakdown",
                next_step=None
                if available
                else "Ask get_series for it, or compare_rates with group_by and the publisher's own group labels "
                "(describe_dataset lists them), or ask again without that subgroup.",
                available=available,
                nearest_served=[*prior, *split_notes][:8],
            )
    run = _Run()
    cols = ["location", "period", "condition", "value", "unit", "lower_95", "upper_95", "interval", "period_status",
            "flags", "source_id"]  # fmt: skip
    rows: list[list[Any]] = []
    notes: list[str] = []
    years_read: list[tuple[Dataset, Series, str, object]] = []
    for ds, s in pub:
        got = run.read(engine, ds, s, locations, year, last)
        years_read += _yearly(ds, s, got)
        run.shows(ds, s, _years(got), got)
        for p, label in _rate_figures(ds, s, got):
            rows.append([p.place, _when_text(p), label, p.value, unit(ds, s), p.lower, p.upper,
                         interval_note(ds, s), p.status, _flags(p, ds), ds.id])  # fmt: skip
        notes += _figures_note(ds, s, got)
    notes += missing_year_notes(engine, years_read, locations, year, last, group=bool(asked))
    if not rows:
        notes.insert(0, _nothing(condition, _places_text(locations), f"in {span}"))
    advice = run.advice(registry, engine, condition, shown_uses({y for r in run.reads for y in r.years}))
    return _answer(
        cols,
        rows,
        run.all_notes(engine, advice, [*notes, *split_notes], prior),
        "as published: the publisher's own figure, not computed here",
    )


def _figures_note(ds: Dataset, s: Series, got: Sequence[Point]) -> list[str]:
    """What the series' figures are, said beside them; nothing for a series that gave none."""
    if not got:
        return []
    return [
        f"'{s.label}' ({ds.id}) is published as {_a(scale_kind(ds, s))} ({unit(ds, s)}): {_what(ds, s)}. These "
        "are the publisher's own figures, one row per period it publishes, never added together; no Census "
        "population is applied here."
    ]


def _yearly(ds: Dataset, s: Series, points: Sequence[Point]) -> list[tuple[Dataset, Series, str, object]]:
    """Each yearly figure's place and year, for missing_year_notes."""
    return [(ds, s, p.place, p.when.calendar_year) for p in points if not p.when.weekly]


def _years_fitted(ds: Dataset, label: str, place: str, points: Sequence[Point]) -> list[str]:
    """years_fitted_note for a yearly fit; a weekly one names no years."""
    years = [p.when.calendar_year for p in points if not p.when.weekly]
    return years_fitted_note(ds, label, place, years)


def _raise_if_unreadable(
    engine: Engine,
    found: Sequence[tuple[Dataset, Series]],
    locations: Sequence[str],
    start: int,
    end: int,
) -> None:
    """Raise the first source's own refusal when none of the matched sources can be read just now: a source that
    can't be read is never said to lack a group."""
    from health_data_registry.analysis import SOURCE_UNAVAILABLE  # analysis imports this module

    failed: list[QueryRefused] = []
    for ds, s in found:
        try:
            read(engine, ds, s, locations, start, end)
        except QueryRefused as e:
            if e.code not in SOURCE_UNAVAILABLE:
                raise
            failed.append(e)
        else:
            return
    if failed:
        raise failed[0]


def _rate_figures(ds: Dataset, s: Series, points: Sequence[Point]) -> list[tuple[Point, str]]:
    """Each figure with its series' name, so two figures for one place and period are never read as one series."""
    return [
        (p, _named(s.label, name))
        for place in dict.fromkeys(p.place for p in points)
        for name, mine in one_series_each(ds, [p for p in points if p.place == place])
        for p in mine
    ]


MAX_OWN_RATES = 12  # publisher's rates named in one note


def add_own_rates(
    registry: Registry,
    engine: Engine,
    out: Result,
    condition: str,
    year: int,
    year_end: int | None,
    locations: Sequence[str],
    source_id: str | None,
) -> None:
    """Say, beside a count analysis' rows, the publisher's own yearly rate for each place and year it worked out none
    for (Census has no population for a health department's jurisdiction, say). Its rows, columns and other notes are
    left as they are."""
    place, when, rate = (out.columns.index(c) for c in ("location", "year", "rate_per_100k"))
    worked_out = {(r[place], str(r[when])) for r in out.rows if r[rate] is not None}
    if len(worked_out) == len(out.rows) and len({r[place] for r in out.rows}) >= max(1, len(set(locations))):
        return
    run = _Run()
    shown = [
        (ds, s, p)
        for ds, s in matches(registry, condition, source_id)
        if scale_kind(ds, s) == "rate"
        for p in run.read(engine, ds, s, locations, year, year if year_end is None else max(year, year_end))
        if p.value is not None and p.when.day is None and (p.place, _when_text(p)) not in worked_out
    ]
    told = [
        f"{p.place}, {_when_text(p)}: {p.value:g} {unit(ds, s)} ('{s.label}', {ds.id}"
        + (f"; {flags}" if (flags := _flags(p, ds)) else "")
        + ")"
        for ds, s, p in shown
    ]
    if not told:
        return
    more = f"; and {len(told) - MAX_OWN_RATES} more, in get_series" if len(told) > MAX_OWN_RATES else ""
    out.notes.append(
        "No rate was worked out here for every place and year asked. The publisher's own rate, where none was: "
        + "; ".join(told[:MAX_OWN_RATES])
        + more
        + ". These are the publisher's figures, not worked out here."
    )
    out.notes[:] = dict.fromkeys(
        [
            *out.notes,
            *synonym_notes(registry, condition, [ds for ds, _, _ in shown[:MAX_OWN_RATES]]),
            *_source_notes(engine, run.used, run.conditions, run.reads),
        ]
    )


# ---------------------------------------------------------------------------------- compare_rates


def _pick(points: Sequence[Point], week: int | None, key: int | None = None) -> dict[Any, Point]:
    """Each point by what identifies it inside a year: its MMWR week (weekly) or the year itself. With `key`, the
    one week asked for is filed under the other side's week, so two different weeks can be set side by side."""
    if week is not None and key is not None and week != key:
        found = _pick(points, week)
        return {key: found[week]} if week in found else {}
    out: dict[Any, Point] = {}
    for p in points:
        k = stats.mmwr_week(p.when.day)[1] if p.when.day else "year"
        if week is not None and k != week:
            continue
        out[k] = p
    return out


@dataclass(frozen=True)
class _Side:
    location: str
    year: int
    pin: dict[str, Any]
    group: str  # the group's value, '' for a comparison of places or years
    week: int | None = None  # the MMWR week asked of this side, for a weekly series


def _compare_one(
    run: _Run,
    engine: Engine,
    ds: Dataset,
    s: Series,
    a_side: _Side,
    b_side: _Side,
    metric: str | None,
    what: str,
) -> tuple[list[list[Any]], list[str]]:
    """Rows and notes comparing one metric of one series between two sides (places, years or groups). Where a side
    holds more than one figure for one period, each set the publisher tells apart is compared with the other side's
    figures of the same set, on its own rows, and none is picked over another (#548)."""
    a_pts, b_pts = (
        [
            p
            for p in run.read(
                engine, ds, s, [side.location], side.year, side.year, metric=metric, pin=side.pin
            )
            if p.when.calendar_year == side.year
        ]
        for side in (a_side, b_side)
    )
    a_at, b_at = _in_week(a_pts, a_side.week), _in_week(b_pts, b_side.week)
    dims = _split_dimensions(ds, (a_at, b_at))
    rows: list[list[Any]] = []
    notes: list[str] = []
    compared: list[str] = []  # which periods each comparison made was read at
    alone: dict[str, list[str]] = {}  # each side, and the sets of figures only it holds
    keys = dict.fromkeys(_split_key(p, dims) for p in [*a_at, *b_at]) if dims else {(): None}
    breakdowns = functools.cache(lambda: _breakdowns(engine, ds, s, (a_side, b_side), metric))
    for key in keys:
        a_mine, b_mine, a_held, b_held = (
            [p for p in pts if _split_key(p, dims) == key] if dims else pts
            for pts in (a_pts, b_pts, a_at, b_at)
        )
        told = ", ".join(f"{n.replace('_', ' ')}: {v}" for n, v in key)
        label = _named(s.label, told)
        if dims and not (a_held and b_held):
            mine, side = (a_held, a_side) if a_held else (b_held, b_side)
            got, said = _one_side(ds, s, label, what, metric, mine, side)
            rows += got
            notes += said
            where = " ".join(x for x in (mine[-1].place, side.group, str(side.year)) if x)
            alone.setdefault(where, []).append(told)
            continue
        got, said, read_at = _compare_points(
            _Compared(ds, s, label, what, metric, breakdowns), a_mine, b_mine, a_side, b_side
        )
        rows += got
        notes += said
        compared += read_at
    if dims:
        notes.insert(
            0,
            f"'{s.label}' ({ds.id}): the publisher prints more than one figure for one period here, told apart by "
            f"{', '.join(n.replace('_', ' ') for n in dims)}. Each is on its own rows, and none is picked over "
            "another.",
        )
    for where, sets in alone.items():
        notes.append(
            f"'{s.label}' ({ds.id}): no ratio or difference for {'; '.join(sets[:5])}"
            + (f"; and {len(sets) - 5} more" if len(sets) > 5 else "")
            + f": only {where} has a row for it, and the latest period is shown."
        )
    if compared:
        notes.append(
            f"'{s.label}' ({ds.id}): the publisher's own {scale_kind(ds, s)} figures ({unit(ds, s, metric)}) "
            f"compared as published: {'; '.join(dict.fromkeys(compared))}."
        )
    return rows, notes


def _in_week(points: list[Point], week: int | None) -> list[Point]:
    """The points of the MMWR week asked, or all of them when no week was asked."""
    return [p for p in points if week is None or (p.when.day and stats.mmwr_week(p.when.day)[1] == week)]


def _split_dimensions(ds: Dataset, sides: Iterable[Sequence[Point]]) -> list[str]:
    """The breakdown dimensions with two values for one period on one side, and those whose values name separate
    series (Dimension.separates) with two values on either side (never a fact of a single figure,
    Dimension.per_figure). An empty value counts as one of its own."""
    per_figure = {d.name for d in ds.semantic.dimensions if d.per_figure}
    separate = {d.name for d in ds.semantic.dimensions if d.separates} - per_figure
    sides = list(sides)
    every = [dict(p.apart) for points in sides for p in points]
    out: dict[str, None] = dict.fromkeys(
        n
        for n in dict.fromkeys(n for values in every for n in values)
        if n in separate and len({v.get(n, "not stated") for v in every}) > 1
    )
    for points in sides:
        periods: dict[Any, list[dict[str, str]]] = {}
        for p in points:
            periods.setdefault(_period_key(p), []).append(dict(p.apart))
        for held in periods.values():
            for name in dict.fromkeys(n for values in held for n in values):
                if name not in per_figure and len({v.get(name, "not stated") for v in held}) > 1:
                    out[name] = None
    return list(out)


def _split_key(p: Point, dims: Sequence[str]) -> tuple[tuple[str, str], ...]:
    values = dict(p.apart)
    return tuple((n, values.get(n, "not stated")) for n in dims)


def _side_name(p: Point, side: _Side) -> str:
    return " ".join(x for x in (p.place, side.group, _when_text(p)) if x)


def _figure_row(
    ds: Dataset, s: Series, label: str, what: str, metric: str | None, p: Point, name: str
) -> list[Any]:
    """One side's figure as published."""
    u = unit(ds, s, metric)
    said = "; ".join(
        filter(None, (in_percent(u, p.value, p.lower, p.upper), _marked(p, ds, s), _flags(p, ds)))
    )
    return [name, label, what, p.value, p.lower, p.upper, u, said, ds.id]


def _one_side(
    ds: Dataset,
    s: Series,
    label: str,
    what: str,
    metric: str | None,
    points: list[Point],
    side: _Side,
) -> tuple[list[list[Any]], list[str]]:
    """Every figure of the latest period of a set only one side holds, and a note where nothing tells two apart."""
    latest = [p for p in points if _period_key(p) == _period_key(points[-1])]
    rows = [_figure_row(ds, s, label, what, metric, p, _side_name(p, side)) for p in latest]
    return rows, [_told_apart_by_nothing(label, ds)] if len(latest) > 1 else []


def _told_apart_by_nothing(label: str, ds: Dataset) -> str:
    return (
        f"'{label}' ({ds.id}): more than one figure for the same period, and nothing the publisher prints tells "
        "them apart. Each is shown as published."
    )


def _repeated_periods(points: Sequence[Point]) -> set[Any]:
    counts = Counter(_period_key(p) for p in points)
    return {k for k, n in counts.items() if n > 1}


@dataclass(frozen=True)
class _Compared:
    """What is being compared: one metric of one set of one series."""

    ds: Dataset
    s: Series
    label: str
    what: str
    metric: str | None
    breakdowns: Callable[[], set[str]]

    def row(self, p: Point, side: _Side) -> list[Any]:
        return _figure_row(self.ds, self.s, self.label, self.what, self.metric, p, _side_name(p, side))


def _compare_points(
    c: _Compared, a_pts: list[Point], b_pts: list[Point], a_side: _Side, b_side: _Side
) -> tuple[list[list[Any]], list[str], list[str]]:
    """Rows and notes for two sides' figures that are one set, and which period they were compared at (empty when
    no comparison was made). Every figure of a period printed twice with nothing to tell them apart is shown, and
    that period is never compared."""
    a_at, b_at = _in_week(a_pts, a_side.week), _in_week(b_pts, b_side.week)
    twice = _repeated_periods(a_at) | _repeated_periods(b_at)
    shown = [
        c.row(p, side)
        for pts, side in ((a_at, a_side), (b_at, b_side))
        for p in pts
        if _period_key(p) in twice
    ]
    said = [_told_apart_by_nothing(c.label, c.ds)] if twice else []
    latest = {_period_key(pts[-1]) for pts in (a_at, b_at) if pts}
    if twice & latest:
        return shown, said, []
    a_pts, b_pts = ([p for p in pts if _period_key(p) not in twice] for pts in (a_pts, b_pts))
    rows, notes, read_at = _compare_unrepeated(c, a_pts, b_pts, a_side, b_side)
    return shown + rows, said + notes, read_at


def _compare_unrepeated(
    c: _Compared, a_pts: list[Point], b_pts: list[Point], a_side: _Side, b_side: _Side
) -> tuple[list[list[Any]], list[str], list[str]]:
    """_compare_points for figures with one per period."""
    ds, s, label, what, metric = c.ds, c.s, c.label, c.what, c.metric
    week = a_side.week
    if not a_pts and not b_pts:
        return [], [], []  # nothing read on either side; the run's notes say why
    a_by, b_by = _pick(a_pts, week), _pick(b_pts, b_side.week, key=week)
    both = [k for k in a_by if k in b_by and a_by[k].value is not None and b_by[k].value is not None]
    if not both:
        rows = [
            _figure_row(ds, s, label, what, metric, p, _side_name(p, side))
            for p, side in [*((p, a_side) for p in a_pts[-1:]), *((p, b_side) for p in b_pts[-1:])]
        ]
        if not (a_pts and b_pts):
            missing = a_side if not a_pts else b_side
            return rows, [_one_side_only(label, missing)], []
        return rows, [_no_shared_period(label, week, [*a_pts, *b_pts])], []
    key = max(both, key=lambda k: -1 if k == "year" else int(k))
    a, b = a_by[key], b_by[key]
    name_a, name_b, notes = _named_sides(ds, a, b, a_side, b_side, c.breakdowns)
    rows = [
        _figure_row(ds, s, label, what, metric, p, name) for p, name in ((a, name_a), (b, name_b))
    ]  # fmt: skip
    rows += _between_rows(ds, s, label, metric, what, (a, b), (name_a, name_b))
    read_at = _weeks_text(key, week, b_side.week) if key != "year" else "one figure per side"
    return rows, notes, [read_at]


def _one_side_only(label: str, missing: _Side) -> str:
    # The group and week are what tell the two sides apart in a comparison of groups or of weeks.
    who = " ".join(x for x in (missing.location, missing.group) if x)
    week = f", MMWR week {missing.week}" if missing.week is not None else ""
    return (
        f"'{label}': no comparison, because it has no figure for {who} in {missing.year}{week}. The figure "
        "for the other side is shown. Ask get_series to see which places and years it has."
    )


def _no_shared_period(label: str, week: int | None, points: Sequence[Point]) -> str:
    which = f"MMWR week {week}" if week is not None else "period"
    return (
        f"'{label}': no comparison, because the two sides share no {which} with a figure on both sides. The "
        "latest figure on each side is shown. Ask get_series to see every period"
        + (
            ", then ask again with week=<an MMWR week both sides have>."
            if any(p.when.weekly for p in points)
            else ", then ask again for a year both sides have."
        )
    )


def _breakdowns(
    engine: Engine, ds: Dataset, s: Series, sides: tuple[_Side, _Side], metric: str | None
) -> set[str]:
    """The dimensions the publisher's table tells figures apart by for these places, over every year it holds. A
    column that only restates the place or the period (a place code, a week number) is never one."""
    out: set[str] = {d.name for d in ds.semantic.dimensions if d.separates}
    first, last = ds.entry.years.start, ds.entry.years.end or max(side.year for side in sides)
    for side in sides:
        held = _Run().read(engine, ds, s, [side.location], first, last, metric=metric)
        out |= set(_split_dimensions(ds, [held]))
    return out


def _named_sides(
    ds: Dataset,
    a: Point,
    b: Point,
    a_side: _Side,
    b_side: _Side,
    breakdowns: Callable[[], set[str]],
) -> tuple[str, str, list[str]]:
    """Each side's name. Two sides that carry different breakdown values are each named by them, with a note that
    they differ (#548)."""
    name_a, name_b = _side_name(a, a_side), _side_name(b, b_side)
    da, db = dict(a.apart), dict(b.apart)
    differ = [
        n
        for n in dict.fromkeys([*da, *db])
        if not ds.semantic.dimension(n).per_figure and da.get(n, "not stated") != db.get(n, "not stated")
    ]
    differ = [n for n in differ if n in breakdowns()] if differ else []
    if not differ:
        return name_a, name_b, []
    told_a, told_b = (
        ", ".join(f"{n.replace('_', ' ')}: {v.get(n, 'not stated')}" for n in differ) for v in (da, db)
    )
    note = (
        f"The two sides are not the same breakdown in the publisher's table ({name_a}: {told_a}; {name_b}: "
        f"{told_b}), so part of any difference may be that, not the disease."
    )
    return f"{name_a} ({told_a})", f"{name_b} ({told_b})", [note]


def _between_rows(
    ds: Dataset,
    s: Series,
    label: str,
    metric: str | None,
    what: str,
    points: tuple[Point, Point],
    names: tuple[str, str],
) -> list[list[Any]]:
    """The ratio, difference, percent change and interval overlap of two published figures."""
    a, b = points
    name_a, name_b = names
    u = unit(ds, s, metric)
    # A difference of two percents is in percentage points, never a percent (get_trend says the same).
    diff_unit = _points(u) if scale_kind(ds, s) == "percent" else u
    part = [why for p in (a, b) if (why := incomplete_period(p.status))]
    has_ci = all(x is not None for x in (a.lower, a.upper, b.lower, b.upper))
    av, bv = float(a.value or 0), float(b.value or 0)
    a_ci = (float(a.lower or 0), float(a.upper or 0))
    b_ci = (float(b.lower or 0), float(b.upper or 0))
    why_none = f"no interval: {interval_note(ds, s, metric)}, and none is worked out here"
    diff_row: list[Any] = [f"difference ({name_a} - {name_b})", label, what, _sig(av - bv), None, None,
                           diff_unit, "", ds.id]  # fmt: skip
    bounds, said = _interval(stats.difference_of_estimates, (av, a_ci, bv, b_ci), has_ci, why_none)
    diff_row[4:6] = _rounded(bounds)
    ratio_row: list[Any] = [f"ratio ({name_a} / {name_b})", label, what, None, None, None, "", "", ds.id]
    ratio, bounds, ratio_row[7] = _ratio_cells((av, a_ci, bv, b_ci), has_ci, name_b, why_none)
    ratio_row[3:6] = [ratio, *_rounded(bounds)]
    diff_row[7] = "; ".join(filter(None, (in_percent(diff_unit, *diff_row[3:6], points=True), said)))
    for row in (ratio_row, diff_row):  # a part period on either side is said on both rows
        row[7] = "; ".join(x for x in (row[7], *part) if x)
    rows = [ratio_row, diff_row, _percent_row(ratio_row, names, (av, bv), bounds)]
    if has_ci:
        # Whether the two published intervals overlap, as read: never a test (Schenker and Gentleman 2001).
        overlap = a_ci[0] <= b_ci[1] and b_ci[0] <= a_ci[1]
        rows.append([f"95% intervals overlap ({name_a}, {name_b})", label, what, "yes" if overlap else "no",
                     None, None, "", f"{OVERLAP_NOT_A_TEST}; compared: {interval_note(ds, s, metric)}", ds.id])  # fmt: skip
    return rows


def _ratio_cells(
    figures: tuple[float, tuple[float, float], float, tuple[float, float]],
    has_ci: bool,
    name_b: str,
    why_none: str,
) -> tuple[float | None, tuple[float, float] | None, str]:
    """(ratio, its unrounded bounds, what is said) for two published figures and their intervals."""
    av, _, bv, _ = figures
    if bv <= 0 or av < 0:
        return None, None, f"not computed: {name_b} is {bv:g}, so a ratio has no meaning"
    bounds, said = _interval(stats.ratio_of_estimates, figures, has_ci and av > 0, why_none)
    return _sig(av / bv), bounds, said


def _percent_row(
    ratio_row: list[Any],
    names: tuple[str, str],
    values: tuple[float, float],
    bounds: tuple[float, float] | None,
) -> list[Any]:
    """The percent change, from the ratio row: no ratio, no percent change."""
    name_a, name_b = names
    av, bv = values
    _, label, what, ratio, _, _, _, said, source = ratio_row
    pct_row: list[Any] = [f"percent change ({name_b} to {name_a})", label, what, None, None, None, "%",
                          said, source]  # fmt: skip
    if ratio is not None:
        pct_row[3] = _sig(100.0 * (av / bv - 1.0))
        if bounds is not None:  # from the unrounded bounds, never the ratio row's rounded text
            pct_row[4:6] = [_sig(100.0 * (x - 1.0)) for x in bounds]
    return pct_row


def _interval(
    method: Callable[..., Any], figures: tuple[Any, ...], has_ci: bool, why_none: str
) -> tuple[tuple[float, float] | None, str]:
    """(unrounded lower and upper, what is said) for a difference or ratio of two published figures."""
    if not has_ci:
        return None, why_none
    try:
        got = method(*figures)
    except stats.StatsError as e:
        return None, f"no interval: {e}"
    return (got.lower, got.upper), ""


def _rounded(bounds: tuple[float, float] | None) -> list[float | None]:
    return [None, None] if bounds is None else [_sig(x) for x in bounds]


def _group_key(ds: Dataset, s: Series, *dims: str) -> tuple[str, str, str, str]:
    """A series with its filters on ``dims`` left out: series of one condition that differ only in those filters."""
    rest = sorted((k, repr(v)) for k, v in s.filters.items() if k not in dims)
    return (ds.id, s.condition, s.metric, repr(rest))


def _changes_of_groups(
    found: Sequence[tuple[Dataset, Series]],
    key: tuple[str, str, str, str],
    dim: str,
    groups: Sequence[str | None],
) -> list[GroupChange]:
    """The dated group changes of the series pinned to the groups compared, where each group is its own series, each
    saying which group's series changed."""
    changes = {
        (c.year, s.label): c.model_copy(update={"change": f"in '{s.label}', {c.change}"})
        for ds, s in found
        if _group_key(ds, s, dim) == key and s.filters.get(dim) in groups
        for c in s.group_changes
    }
    return [changes[k] for k in sorted(changes)]


def _weeks_text(key: Any, week: int | None, other: int | None) -> str:
    """Which MMWR weeks a comparison sets side by side."""
    if week != other:
        return f"MMWR week {week} against week {other}"
    return f"MMWR week {key} on each side (the latest week both sides have, unless week= was given)"


def _nothing_to_compare(
    by_group: bool, same_side: bool, group: str | None, other_group: str | None, fmt: Fmt
) -> Out | None:
    """What is missing from a comparison that doesn't say what to compare, or None."""
    if by_group and not (group and other_group):
        return message(
            "To compare two groups, give group_by (a dimension describe_dataset lists), group and other_group; to "
            "compare one group between two places or two years, give group_by, group and other_location or "
            "other_year.",
            fmt,
            refused="nothing_to_compare",
            next_step="Ask again with group_by, group and other_group; describe_dataset lists each source's groups.",
        )
    if not by_group and same_side:
        return message(
            "Say what to compare with: another place (other_location), another year (other_year), another week "
            "(week and other_week, for a weekly series), or another "
            "group (group_by with group and other_group).",
            fmt,
            refused="nothing_to_compare",
            next_step="Ask again with other_location, other_year, or group_by with group and other_group.",
        )
    return None


def _printed_groups(found: Sequence[tuple[Dataset, Series]], group_by: str | None) -> list[str]:
    """What to ask for where a source prints a split only as joined groups (a breakdown's label_groups, e.g. each
    race group by sex): its own names for them, for a comparison by that split or by sex that found nothing."""
    out: dict[str, str] = {}
    for ds, _ in found:
        breakdowns = ds.semantic.breakdowns
        for b in breakdowns:
            joined = len(set(b.label_groups.values())) < len(b.label_groups)  # one group under several names
            if joined and group_by in (b.by, b.dimension, "sex"):
                why = "".join(f"{x.note} " for x in breakdowns if x.dimension == group_by == "sex" and x.note)
                names = ", ".join(f"'{x}'" for x in sorted(b.label_groups))
                out[ds.id] = (
                    f"{why}{ds.id} compares only the groups it prints: ask again with group_by='{b.dimension}', "
                    f"and two of these as group and other_group: {names}."
                )
    return list(out.values())


def _nothing_between(
    condition: str,
    places: tuple[str, str],
    years: tuple[int, int],
    found: Sequence[tuple[Dataset, Series]],
    group_by: str | None,
) -> list[str]:
    """What to say when neither side of a comparison has a published figure: the groups to ask for where a source
    prints the split only as joined groups, else that nothing is published."""
    where = " and ".join(dict.fromkeys(places))
    when = " and ".join(dict.fromkeys(str(y) for y in years))
    return _printed_groups(found, group_by) or [_nothing(condition, where, f"in {when}")]


def _compare_series(
    run: _Run,
    engine: Engine,
    ds: Dataset,
    s: Series,
    sides: tuple[_Side, _Side],
    metric: str | None,
    dimension: str | None,
    rows: list[list[Any]],
    notes: list[str],
) -> None:
    """One series between two sides, with what goes beside it: a case definition that changed between the years
    compared, and the publisher's age-adjusted figure for the same two groups (dimension: the one grouped)."""
    a_side, b_side = sides
    crude = (
        "the publisher's crude (not age-adjusted) figure"
        if s.publisher_age_adjusted is not None
        else f"the publisher's {scale_kind(ds, s)}"
    )
    got, said = _compare_one(run, engine, ds, s, a_side, b_side, metric, crude)
    rows += got
    notes += said
    run.shows(ds, s, (a_side.year, b_side.year), got)
    low, high = sorted((a_side.year, b_side.year))
    if got and low != high:
        notes += group_change_notes(ds, s, (a_side.year, b_side.year), split=False)
        if crossed := _crossed_note(ds, s, (low, high), "between the two years compared"):
            notes.insert(0, crossed)
    adj = s.publisher_age_adjusted
    if adj is not None and dimension is not None and adj.by in (None, dimension):
        # The publisher's age-adjusted figure for the same two groups, beside the crude comparison.
        got, said = _compare_one(
            run, engine, ds, s, a_side, b_side, adj.metric, "the publisher's age-adjusted figure"
        )
        rows += got
        notes += said


def _breakdown_of(ds: Dataset, s: Series, kind: str) -> Breakdown | None:
    """The breakdown of this kind that splits series s, or that s is one group's own figure of (own_groups)."""
    return next(
        (
            b
            for b in ds.semantic.breakdowns
            if b.by == kind
            and (b.applies_to(s) or (b.own_groups and isinstance(s.filters.get(b.dimension), str)))
        ),
        None,
    )


def _named_as_written(engine: Engine, ds: Dataset, s: Series, group_by: str, labels: Collection[str]) -> bool:
    """Whether group_by names a declared dimension and every group asked is one of its values as written, on the
    series' own metric: read as asked, never re-matched by words (MDHHS's "White" is its own label, though the
    words alone don't say non-Hispanic)."""
    splits = [
        b for k in BREAKDOWN_KIND.values() if (b := _breakdown_of(ds, s, k)) and b.dimension == group_by
    ]
    if not splits or any(b.metrics or b.filters for b in splits):
        return False
    try:
        values = engine.distinct_values(ds.id, ds.semantic.dimension(group_by).column, {}, metric=s.metric)
    except (QueryRefused, duckdb.Error, OSError):
        return False  # the read of each group says why
    return set(labels) <= {str(v) for v in values}


def _breakdown_caveats(found: Sequence[tuple[Dataset, Series]], group_by: str) -> list[str]:
    """The notes declared on the breakdowns of a dimension, once each: they hold however the group is typed."""
    said = [
        f"{ds.id}: {b.note}"
        for ds, s in found
        for k in BREAKDOWN_KIND.values()
        if (b := _breakdown_of(ds, s, k)) and b.dimension == group_by and b.note
    ]
    return list(dict.fromkeys(said))


def _breakdown_split(
    found: Sequence[tuple[Dataset, Series]], group_by: str
) -> tuple[dict[str, list[tuple[Dataset, Series]]], list[tuple[Dataset, Series]]]:
    """The series a declared breakdown splits by group_by, by kind, and the rest. group_by is the breakdown's kind
    (sex, age_group, race_ethnicity) or its dimension, the dimension only where one kind alone reads it (ABCs reads
    age and sex from one column, so "stratum" names neither)."""
    via: dict[str, list[tuple[Dataset, Series]]] = {}
    rest: list[tuple[Dataset, Series]] = []
    for ds, s in found:
        kinds = [k for k in BREAKDOWN_KIND.values() if _breakdown_of(ds, s, k) is not None]
        by_dimension = [k for k in kinds if (b := _breakdown_of(ds, s, k)) and b.dimension == group_by]
        kind = group_by if group_by in kinds else by_dimension[0] if len(by_dimension) == 1 else None
        if kind is None:
            rest.append((ds, s))
        else:
            via.setdefault(kind, []).append((ds, s))
    return via, rest


def _one_group(
    ds: Dataset, b: Breakdown, s: Series, asked: str, bound: Sequence[Series], notes: list[str]
) -> Series | None:
    """The one publisher's group the words asked for name: a comparison never picks among several or joins them."""
    if len(bound) > 1:
        said = asked.strip().casefold()
        exact = [
            x
            for x in bound
            if said
            in {str(x.filters[b.dimension]).casefold(), b.said(str(x.filters[b.dimension])).casefold()}
        ]
        if len(exact) != 1:
            names = ", ".join(f"'{b.said(str(x.filters[b.dimension]))}'" for x in bound)
            notes.append(
                f"'{s.label}' ({ds.id}): '{asked}' matches more than one of the publisher's groups ({names}), so "
                "nothing is compared for it; no group is picked and none are combined. What to do next: Ask again "
                "with one of these labels as written."
            )
            return None
        return exact[0]
    return bound[0] if bound else None  # none: with_breakdowns' own note says which groups there are


def _compare_breakdown(
    run: _Run,
    registry: Registry,
    engine: Engine,
    found: Sequence[tuple[Dataset, Series]],
    kind: str,
    sides: tuple[_Side, _Side],
    rows: list[list[Any]],
    notes: list[str],
) -> bool:
    """Compare two subgroups (kind) of each series a declared breakdown splits, each side the publisher's own figure
    for the one label its group's words match, never a group worked out here. False when no series had both groups
    to set side by side (the notes say why)."""
    figures: dict[tuple[str, str, str, str], list[tuple[Dataset, Series]]] = {}
    splits: dict[tuple[str, str, str, str], Breakdown] = {}
    for ds, s in found:  # series that are each one group's figure (own_groups) are one figure split by group
        if b := _breakdown_of(ds, s, kind):
            # The grouping columns a breakdown filters on (age and race rows of one table) don't make another
            # figure: each group may sit under its own, and binding would otherwise repeat one comparison.
            key = _group_key(ds, s, b.dimension, *(d for o in ds.semantic.breakdowns for d in o.filters))
            figures.setdefault(key, []).append((ds, s))
            splits[key] = b
    paired = [
        _compare_groups(run, registry, engine, series, kind, splits[key], sides, rows, notes)
        for key, series in figures.items()
    ]
    return any(paired)


def _own_filters(s: Series) -> dict[str, Any]:
    """A group's series pinned to its own rows: every single value it filters on."""
    return {d: v for d, v in s.filters.items() if not isinstance(v, list)}


def _compare_groups(
    run: _Run,
    registry: Registry,
    engine: Engine,
    series: Sequence[tuple[Dataset, Series]],
    kind: str,
    b: Breakdown,
    sides: tuple[_Side, _Side],
    rows: list[list[Any]],
    notes: list[str],
) -> bool:
    """One figure's two groups, compared; False when a side has no one group to read."""
    ds = series[0][0]
    chosen: list[Series] = []
    for side in sides:
        bound, said, _ = with_breakdowns(registry, engine, series, {kind: side.group}, tool="compare_rates")
        notes += said
        if (one := _one_group(ds, b, series[0][1], side.group, [x for _, x in bound], notes)) is not None:
            chosen.append(one)
    if len(chosen) < len(sides):
        return False
    a_side, b_side = sides
    sa, sb = chosen
    va, vb = str(sa.filters[b.dimension]), str(sb.filters[b.dimension])
    same_side = (_place_key(a_side.location), a_side.year, a_side.week) == (
        _place_key(b_side.location),
        b_side.year,
        b_side.week,
    )
    if va == vb and same_side:
        notes.append(
            f"'{sa.label}' ({ds.id}): '{a_side.group}' and '{b_side.group}' both name the publisher's group "
            f"'{b.said(va)}', so there is nothing to compare. What to do next: Ask again with two different groups."
        )
        return False
    base = sa if va == vb else sa.model_copy(update={"label": f"{sa.label} vs {b.said(vb)}"})
    pinned = (
        replace(a_side, pin=_own_filters(sa), group=b.said(va)),
        replace(b_side, pin=_own_filters(sb), group=b.said(vb)),
    )
    _compare_series(run, engine, ds, base, pinned, None, b.dimension, rows, notes)
    return True


def _compare_split(
    d: Dimension,
    sides: tuple[_Side, _Side],
    run: _Run,
    engine: Engine,
    ds: Dataset,
    s: Series,
    rows: list[list[Any]],
    notes: list[str],
) -> str:
    """Compare two groups of a split read at the publisher's "all" rows (groups.bind), once for each setting it
    prints them in; why not, when it prints them in none."""
    a_side, b_side = sides
    one = a_side.group.strip().casefold() == b_side.group.strip().casefold()
    settings, why = groups.bind(engine, ds, s, d, [a_side.group] if one else [a_side.group, b_side.group])
    shown: list[groups.Setting] = []
    for setting in settings:
        sa, sb = setting.series[0], setting.series[-1]
        va, vb = str(sa.filters[d.name]), str(sb.filters[d.name])
        named = va if va == vb else f"{va} vs {vb}"
        within = f", {setting.within}" if setting.within else ""
        base = sa.model_copy(update={"label": f"{s.label}, {groups.words(d)}: {named}{within}"})
        pinned = (
            replace(a_side, pin=_own_filters(sa), group=va),
            replace(b_side, pin=_own_filters(sb), group=vb),
        )
        before = len(rows)
        _compare_series(run, engine, ds, base, pinned, None, d.name, rows, notes)
        shown += [setting] if len(rows) > before else []
    notes += groups.within_note(ds, d, shown)
    return why


def _no_dimension(ds: Dataset, s: Series, group_by: str) -> str:
    return (
        f"'{s.label}' ({ds.id}) has no group dimension '{group_by}'; the ones it has: "
        + ", ".join(d.name for d in ds.semantic.dimensions if d.type == "categorical")
        + "."
    )


def _read_apart(
    run: _Run,
    engine: Engine,
    ds: Dataset,
    s: Series,
    d: Dimension,
    sides: tuple[_Side, _Side],
    rows: list[list[Any]],
    notes: list[str],
) -> str | None:
    """A series whose groups of d aren't compared the ordinary way: read at the publisher's "all" rows ("" once
    compared, else why not), a split this tool can't compare, or a source that can't be read just now (why). None:
    compare it the ordinary way."""
    try:
        if split := groups.split_at_all(ds, s, d.name):
            why = _compare_split(split, sides, run, engine, ds, s, rows, notes)
        elif d.name not in s.filters and not groups.comparable(engine, ds, s, d):
            why = groups.not_available(ds, s, d.name)
        else:
            return None
    except (QueryRefused, duckdb.Error, OSError) as e:
        why = failure_note(ds, e)
    if why:
        notes.append(why)
    return why


def _no_comparison(
    unpaired: bool,
    left_out: bool,
    found: Sequence[tuple[Dataset, Series]],
    group_by: str | None,
    condition: str,
    places: tuple[str, str],
    years: tuple[int, int],
) -> list[str]:
    """What leads a comparison with no rows. Where no two groups could be set side by side, or a split can't be
    compared here, the notes already say why: never "nothing published"."""
    if left_out:
        return []
    if unpaired:
        return _printed_groups(found, group_by)
    return _nothing_between(condition, places, years, found, group_by)


def compare_rates(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    other_location: str | None,
    other_year: int | None,
    week: int | None,
    fmt: Fmt,
    prior: Sequence[str] = (),
    source_id: str | None = None,
    group_by: str | None = None,
    group: str | None = None,
    other_group: str | None = None,
    other_week: int | None = None,
) -> Result | Out:
    """Two places, two years, two weeks (week vs other_week), or two groups of a dimension (group vs other_group)."""
    loc_b = other_location or location
    year_b = other_year if other_year is not None else year
    by_group = group_by is not None
    week_b = week if other_week is None else other_week
    same_side = _place_key(loc_b) == _place_key(location) and (year_b, week_b) == (year, week)
    other_group = other_group or (None if same_side else group)  # one group, between two places or two years
    if (unclear := _nothing_to_compare(by_group, same_side, group, other_group, fmt)) is not None:
        return unclear
    run = _Run()
    cols = ["what", "condition", "figure", "estimate", "lower_95", "upper_95", "unit", "flags", "source_id"]
    rows: list[list[Any]] = []
    notes: list[str] = []
    found = list(matches(registry, condition, source_id, limits=False))
    others, unpaired = found, False
    if by_group:
        # Two groups of a declared breakdown (group_by its kind, e.g. sex, or its dimension): each group's own
        # published figure, its label matched as get_series matches it. The rest go the way below (group_metric).
        written = [
            (ds, s)
            for ds, s in found
            if _named_as_written(engine, ds, s, str(group_by), [str(group), str(other_group)])
        ]
        notes += _breakdown_caveats(written, str(group_by))
        via, others = _breakdown_split([x for x in found if x not in written], str(group_by))
        others += written
        sides = (
            _Side(location, year, {}, str(group), week),
            _Side(loc_b, year_b, {}, str(other_group), week_b),
        )
        paired = [
            _compare_breakdown(run, registry, engine, ms, k, sides, rows, notes) for k, ms in via.items()
        ]
        unpaired = bool(via) and not any(paired)
    # Series pinned to one group of the grouped dimension, counted per source, condition, metric and other filters:
    # where one condition has a series per group, those series are one figure split by group.
    pinned = Counter(
        _group_key(ds, s, str(group_by)) for ds, s in others if by_group and group_by in s.filters
    )
    one_per_group: set[tuple[str, str, str, str]] = set()
    left_out = False  # a series whose group this tool can't compare: never then said to be unpublished
    for ds, s in others:
        if by_group:
            dim = groups.dimension_named(ds, s, str(group_by))
            if dim is None:
                notes.append(_no_dimension(ds, s, str(group_by)))
                left_out = True
                continue
            sides = (
                _Side(location, year, {}, str(group), week),
                _Side(loc_b, year_b, {}, str(other_group), week_b),
            )
            if (why := _read_apart(run, engine, ds, s, dim, sides, rows, notes)) is not None:
                left_out |= bool(why)
                continue
            key = _group_key(ds, s, dim.name)
            if dim.name in s.filters and pinned[key] > 1:
                # One condition with a series per group (where no breakdown declares the split): each series is
                # that group's figure alone, so the two groups asked are read once per source, condition, metric
                # and other filters, named for the condition and the grouping, never for the group the series was
                # pinned to. A series that is the only one of its condition pinned on the dimension (each group a
                # condition of its own, e.g. a virus network) keeps its own label, settings and case definition.
                if key in one_per_group:
                    continue
                one_per_group.add(key)
                rest = {k: v for k, v in s.filters.items() if k != dim.name}
                by = dim.name.replace("_", " ")
                s = s.model_copy(
                    update={
                        "filters": rest,
                        "label": f"{s.condition} {scale_kind(ds, s)} by {by}",
                        "group_changes": _changes_of_groups(found, key, dim.name, (group, other_group)),
                    }
                )
            a_side = _Side(location, year, {dim.name: group}, str(group), week)
            b_side = _Side(loc_b, year_b, {dim.name: other_group}, str(other_group), week_b)
        else:
            dim = None
            a_side, b_side = _Side(location, year, {}, "", week), _Side(loc_b, year_b, {}, "", week_b)
        metric = s.group_metric if dim is not None else None
        _compare_series(
            run, engine, ds, s, (a_side, b_side), metric, dim.name if dim is not None else None, rows, notes
        )
    if not rows:
        notes[:0] = _no_comparison(
            unpaired, left_out, found, group_by, condition, (location, loc_b), (year, year_b)
        )
    notes += [
        "Method: the ratio, the difference and the percent change (100 x (ratio - 1)) of two published figures. "
        "Where both are published with 95% "
        "intervals, the intervals come from Altman and Bland (BMJ 2003;326:219): each standard error is recovered "
        "from its published interval (on the log scale for the ratio) and combined as for independent estimates, "
        "which assumes each interval is symmetric on that scale. Without published intervals no interval is "
        "given.",
        "What this can't say: a difference between published figures can come from differences in testing, "
        "reporting, case definitions or the area and population each covers, not only from the disease."
        + (
            " Groups compared on crude figures can differ by age alone; where the publisher gives an age-adjusted "
            "figure it is compared too, on its own rows."
            if by_group
            else ""
        ),
    ]
    uses = compared_uses([_place_key(location), _place_key(loc_b)], [year, year_b])
    advice = run.advice(registry, engine, condition, uses, together=True)
    return _answer(
        cols,
        rows,
        run.all_notes(engine, advice, notes, prior),
        "computed here: ratio and difference of the publisher's own figures (method in the notes)",
    )


# ---------------------------------------------------------------------------------- get_trend


def get_trend(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year_start: int | None,
    year_end: int | None,
    weeks: int | None,
    include_provisional: bool,
    fmt: Fmt,
    prior: Sequence[str] = (),
    source_id: str | None = None,
    group_by: str | None = None,
    group: str | None = None,
) -> Result | Out:
    span = weeks if weeks is not None else TREND_WEEKS
    if span < 3:
        return message(
            "A trend needs at least 3 weeks.",
            fmt,
            refused="too_few_points",
            next_step="Ask again with weeks=3 or more.",
        )
    run = _Run()
    cols = ["location", "condition", "period", "points_used", "change", "lower_95", "upper_95", "change_is",
            "first_value", "last_value", "unit", "left_out", "source_id"]  # fmt: skip
    rows: list[list[Any]] = []
    notes: list[str] = []
    weekly_any = False
    uses: list[AdviceUse] = [TREND]
    years_read: list[tuple[Dataset, Series, str, object]] = []
    found, said, lead = _trend_series(registry, engine, condition, location, source_id, group_by, group)
    notes += said
    for ds, s in found:
        pts = run.read(engine, ds, s, [location], year_start, year_end)
        if not pts:
            continue
        years_read += _yearly(ds, s, pts)
        u = unit(ds, s)
        log_scale = scale_kind(ds, s) != "percent"
        # A dated change in who the series' group counts splits the fit as a case definition change does (#824).
        changes = sorted([*case_definition_years(ds, s.condition), *group_change_years(s)])
        fits = _Fits()
        for place in dict.fromkeys(p.place for p in pts):
            for name, every in one_series_each(ds, [p for p in pts if p.place == place]):
                weekly_any = weekly_any or all(p.when.weekly for p in every)
                for got, fitted in fits.of(
                    engine, ds, s, place, name, every, span, changes, include_provisional
                ):
                    rows += got
                    run.shows(ds, s, _years(fitted), fitted)
                    notes += _years_fitted(ds, _named(s.label, name), place, fitted)
                    uses += _sets_years_apart(fitted)
        notes += fits.marked(ds)
        notes += _change_notes(ds, s, fits)
        notes.append(
            f"'{s.label}' ({ds.id}) is published as {_a(scale_kind(ds, s))} ({u}): {_what(ds, s)}. "
            + (
                "Method: the percent change per period (per week for a weekly series, per year for a yearly one) "
                "from a least-squares line through the natural logarithm of the published figures, percent change "
                "per period = 100 (e^b - 1), with a t-distribution 95% interval (the method NCI SEER*Stat uses for "
                "the annual percent change of rates)."
                if log_scale
                else f"Method: the change in {_points(u)} per period from a least-squares line through the "
                "published percents, with a t-distribution 95% interval (the linear model of NCI's Joinpoint "
                "program). A percent is a bounded share, not a count of events, so a Poisson fit doesn't apply."
            )
        )
        if isinstance(ds.semantic.metric(s.metric).uncertainty, Uncertainty):
            notes.append(
                f"'{s.label}': the publisher gives a {_interval_word(ds, s)} with each figure, so each point is weighted by "
                "1 / SE^2, its standard error recovered from that interval on the fitted scale (Joinpoint's weighted "
                "least squares with given standard errors), and the interval of the change is widened when the "
                "points scatter more than their intervals allow."
                + (
                    " This is a modelled estimate: one year's figure is not independent of the next (the model "
                    "smooths across years), so read the interval as a lower bound on the uncertainty."
                    if s.measure == "estimate"
                    else ""
                )
            )
    notes += missing_year_notes(engine, years_read, [location], year_start, year_end)
    if weekly_any:
        notes.append(
            f"A weekly series is fitted over its latest {span} published weeks in the years asked (weeks=<n> "
            "changes this): a straight line through several seasons' waves would describe none of them. Weeks next "
            "to each other move together, so the interval, which treats them as independent, is too narrow; read "
            "it as a guide. Recent weeks are often provisional and can be revised."
        )
    notes.append(
        "What this can't say: it assumes a steady change over the points fitted, it is fragile with few points, "
        "and it can't separate a real change from changes in testing, reporting or coverage."
    )
    if not rows:
        notes[:0] = lead
    advice = run.advice(registry, engine, condition, uses, together=True)
    return _answer(
        cols,
        rows,
        run.all_notes(engine, advice, notes, prior),
        "computed here: a least-squares trend through the publisher's own figures (method in the notes)",
    )


def _trend_series(
    registry: Registry,
    engine: Engine,
    condition: str,
    location: str,
    source_id: str | None,
    group_by: str | None,
    group: str | None,
) -> tuple[list[tuple[Dataset, Series]], list[str], list[str]]:
    """The series a trend is asked of (read for one group when group_by is given), the notes on those left out, and
    what leads an answer with no rows: "nothing published", unless no series could be read for the group."""
    found = matches(registry, condition, source_id, limits=False)
    nothing = [_nothing(condition, location, "for the years asked")]
    if group_by is None:
        return found, [], nothing
    found, said = groups.of_group(registry, engine, found, group_by, str(group), "get_trend")
    return found, said, [] if said and not found else nothing


def _change_notes(ds: Dataset, s: Series, fits: _Fits) -> list[str]:
    """What a trend says of the dated changes inside the years it fitted: a case definition's, split at or (a weekly
    fit) crossed, and a change in who the series' group counts, in its own words. Each is read from its own list, so
    two in one year are both said."""
    changes = case_definition_years(ds, s.condition)
    defined = {y for y, _ in changes}
    split, crossed = fits.split_at & defined, (fits.crossed - fits.split_at) & defined

    def words(years: set[int]) -> str:
        return f" In the publisher's words: {_definition_words([c for c in changes if c[0] in years])}"

    notes = []
    if split:
        notes.append(
            f"{ds.id}: the case definition changed in {', '.join(map(str, sorted(split)))}; the trend is "
            f"split there and the parts are never joined.{words(split)}"
        )
    if crossed:
        notes.append(
            f"{ds.id}: the case definition changed in {', '.join(map(str, sorted(crossed)))}, "
            "within these weeks; this weekly trend is one fit across the change, so part of it may be the "
            f"definition, not the disease.{words(crossed)}"
        )
    for said in fits.beside:
        notes.append(f"{ds.id}: '{s.label}': {said}{words(fits.across)}")
    grouped = bool(fits.split_at & {y for y, _ in group_change_years(s)})
    return notes + group_change_notes(ds, s, fits.years, split=grouped)


def _series_rows(
    engine: Engine,
    ds: Dataset,
    s: Series,
    place: str,
    name: str,
    mine: Sequence[Point],
    weekly: bool,
    include_provisional: bool,
) -> tuple[list[list[Any]], list[Point]]:
    """One series' trend rows, named, and the points fitted; a series with two figures for one period is not fitted
    (nothing picks one of them)."""
    # Each fitted part lists only its own points left out, never another part's or place's.
    rows, fitted = _published_trend_rows(engine, ds, s, place, mine, weekly, include_provisional)
    if repeated(mine):
        rows, fitted = rows[:1], []
        rows[0][4:7] = [None, None, None]
        rows[0][7] = f"not fitted: {REPEATED}"
    for row in rows:
        row[1] = _named(row[1], name)
    return rows, fitted


class _Fits:
    """One series' fits: the years its case definition changed within, split there or (a weekly fit) crossed."""

    def __init__(self) -> None:
        self.split_at: set[int] = set()
        self.crossed: set[int] = set()
        self.years: set[int] = set()  # the calendar years of the figures fitted
        self.marks: dict[str, str] = {}  # a fitted period the publisher marks -> what the mark means
        # A percent fitted across definition changes, with a one-definition fit beside it: those years, and what
        # is said of each.
        self.across: set[int] = set()
        self.beside: dict[str, None] = {}

    def marked(self, ds: Dataset) -> list[str]:
        """What the publisher's marks on the periods fitted mean, for the notes."""
        return [f"{ds.id}: the trend includes {label}, where {said}." for label, said in self.marks.items()]

    def of(
        self,
        engine: Engine,
        ds: Dataset,
        s: Series,
        place: str,
        name: str,
        every: Sequence[Point],
        span: int,
        changes: Sequence[tuple[int, str]],
        include_provisional: bool,
    ) -> list[tuple[list[list[Any]], list[Point]]]:
        """The trend rows of one place's one series (`every`), each with the points it was fitted to."""
        weekly = all(p.when.weekly for p in every)
        mine_all = _latest_weeks(every, span) if weekly else every
        self.years.update(y for p in mine_all if (y := p.when.calendar_year) is not None)
        defined = {y for y, _ in case_definition_years(ds, s.condition)}
        inside = _changes_inside(changes, mine_all, weekly=weekly)
        # A published percent across a definition change keeps the trend asked, across it, with the one-definition
        # trend beside (ADR 0018). A change in who is counted still splits it.
        whole = (
            not weekly
            and scale_kind(ds, s) == "percent"
            and bool(inside & defined)
            and not inside & {y for y, _ in group_change_years(s)}
        )
        parts = _definition_parts(mine_all, changes, weekly=weekly)

        def fit(mine: Sequence[Point]) -> tuple[list[list[Any]], list[Point]]:
            return _series_rows(engine, ds, s, place, name, mine, weekly, include_provisional)

        if whole:
            out = self._across_and_beside(fit, mine_all, parts, inside)
        else:
            (self.split_at if len(parts) > 1 else self.crossed).update(inside)
            out = [fit(mine) for mine in parts]
        self.marks |= {p.when.label: said for _, used in out for p in used if (said := _marked(p, ds, s))}
        return out

    def _across_and_beside(
        self,
        fit: Callable[[Sequence[Point]], tuple[list[list[Any]], list[Point]]],
        mine: Sequence[Point],
        parts: Sequence[Sequence[Point]],
        inside: set[int],
    ) -> list[tuple[list[list[Any]], list[Point]]]:
        """The fit across every definition change in `mine`, then the fit of the latest stretch between changes
        (`parts`) that has figures enough for one, which is the latest definition's where it can be."""
        self.across |= inside
        said = f"the case definition changed in {', '.join(map(str, sorted(inside)))}"
        out = [fit(mine)]
        changed = "change" if len(inside) == 1 else "changes"
        _mark_rows(out[0][0], f"across the definition {changed} in {', '.join(map(str, sorted(inside)))}")
        fitted = [fit(p) for p in parts]
        usable = [i for i, (rows, _) in enumerate(fitted) if rows[0][4] is not None]
        latest = max(inside)
        first = (
            f"{said}, within these years, so part of the change fitted across all of them may be what is "
            "counted, not the disease."
        )
        if not usable:
            self.beside[
                f"{first} No stretch between changes has the 3 figures a trend needs; get_series shows each year."
            ] = None
            return out
        rows, used = fitted[usable[-1]]
        span = rows[0][2]
        if usable[-1] == len(parts) - 1:
            _mark_rows(rows, f"one definition only: since the change in {latest}")
            self.beside[
                f"{first} Beside it is the trend from {latest} onwards, under the latest definition."
            ] = None
        else:
            _mark_rows(rows, f"one definition only: {span}")
            self.beside[
                f"{first} {_none_since(latest, len(parts[-1]), fitted[-1][0])} Beside it is the trend for {span}, "
                "between changes."
            ] = None
        return [*out, (rows, used)]


def _none_since(latest: int, figures: int, rows: Sequence[Sequence[Any]]) -> str:
    """Why the years since the latest change have no trend of their own."""
    if figures < 3:
        said = f"there {'is' if figures == 1 else 'are'} {figures} figure{'' if figures == 1 else 's'}"
        return f"Since the latest change ({latest}) {said}, too few for a trend of its own (3 are needed)."
    return f"Since the latest change ({latest}) no trend of their own is worked out: {rows[0][7]}."


def _mark_rows(rows: list[list[Any]], said: str) -> None:
    """Say on each trend row (its change_is column) what years' definitions it covers."""
    for row in rows:
        row[7] += f"; {said}"


def _latest_weeks(points: Sequence[Point], span: int) -> list[Point]:
    """The figures of the latest `span` published weeks: weeks, however many figures each holds."""
    latest = set(sorted({_period_key(p) for p in points})[-span:])
    return [p for p in points if _period_key(p) in latest]


def _changes_inside(changes: Sequence[tuple[int, str]], points: Sequence[Point], *, weekly: bool) -> set[int]:
    """The years a case definition changed within these figures' years (a week by its MMWR year; a year, or a span's
    middle, as _definition_parts reads it)."""
    years = [y for p in points if (y := p.when.calendar_year if weekly else p.when.year) is not None]
    return {y for y, _ in changes if years and min(years) < y <= max(years)}


def case_definition_years(ds: Dataset, condition: str) -> list[tuple[int, str]]:
    """The contract's dated case-definition changes for a condition (analysis.case_definition_years; imported
    here when called, since analysis imports this module)."""
    from health_data_registry.analysis import case_definition_years as years

    return years(ds, condition)


def _definition_words(changes: Sequence[tuple[int, str]]) -> str:
    """analysis.definition_change_words, imported when called (analysis imports this module)."""
    from health_data_registry.analysis import definition_change_words

    return definition_change_words(changes)


def _crossed_note(ds: Dataset, s: Series, years: Iterable[int], of: str) -> str | None:
    """analysis.crossed_definition_note for one series."""
    from health_data_registry.analysis import crossed_definition_note

    return crossed_definition_note(ds, s.condition, s.label, years, of)


def _definition_parts(
    points: Sequence[Point], changes: Sequence[tuple[int, str]], *, weekly: bool
) -> list[list[Point]]:
    """A yearly series split where the contract's caseDefinitions say the case definition changed, so no line is
    fitted across a change (analysis._segments for counts); a weekly series (``weekly``, the caller's own test, so a
    fit and its split never disagree), or one with no recorded change, whole. A point whose year can't be read stays
    in the first part, where it is listed as left out."""
    if not changes or weekly:
        return [list(points)]
    starts = [y for y, _ in changes]
    parts: dict[int | None, list[Point]] = {}
    for p in points:
        y = p.when.year
        eff = None if y is None else max((st for st in starts if st <= y), default=None)
        parts.setdefault(eff, []).append(p)
    return [parts[k] for k in sorted(parts, key=lambda k: -1 if k is None else k)]


def _slope_in_points(unit: str, per: str, fit: Any, log_scale: bool, said: str) -> str:
    """The row's remarks, led by a share's change in percentage points (a log-linear change is a percent already)."""
    points = "" if log_scale else in_percent(unit, fit.change, fit.lower, fit.upper, points=True)
    return "; ".join(filter(None, (points and f"change per {per} {points}", said)))


def _sets_years_apart(fitted: Sequence[Point]) -> list[AdviceUse]:
    """The comparing of years a fit does as well: any yearly fit does, and one through weeks about a year apart."""
    days = [p.when.day for p in fitted if p.when.day is not None]
    return [YEARS] if fitted and (not days or (max(days) - min(days)).days >= 330) else []


def _published_trend_rows(
    engine: Engine,
    ds: Dataset,
    s: Series,
    place: str,
    mine: Sequence[Point],
    weekly: bool,
    include_provisional: bool,
) -> tuple[list[list[Any]], list[Point]]:
    """The fit through one place's points, then, where the publisher advises against putting some of its years in a
    trend, the same fit without them, beside it (hard rule 2); and the points the first one used."""
    row, use = _published_trend_row(ds, s, place, mine, weekly, include_provisional, [])
    rows = [row]
    skip = years_out_of_trends(engine, ds, s, _years(use))
    keep = [p for p in mine if p.when.calendar_year not in skip]
    if skip and row[4] is not None:
        other, _ = _published_trend_row(
            ds, s, place, keep, weekly, include_provisional, [without_years(skip)]
        )
        rows += [other] if other[4] is not None else []
    return rows, use


def _not_fitted_why(ds: Dataset, p: Point, weekly: bool, include_provisional: bool, log_scale: bool) -> str:
    """Why a point is left out of a fit, or "" when it is fitted."""
    if p.value is None:
        return _no_value(p, ds)
    if (why := incomplete_period(p.status)) and not (weekly and include_provisional):
        adds = "include_provisional=true adds it" if weekly else "not a whole year, so it is never fitted"
        return f"{why} (value {p.value:g}; {adds})"
    if log_scale and p.value <= 0:
        return f"{p.value:g}, which has no logarithm"
    if not weekly and p.when.year is None:
        return (
            "this period's date can't be read, so it is left out of the fit; get_series shows it as published"
        )
    return ""


def _not_fitted(why: stats.StatsError, points: int) -> str:
    """Why no line was fitted, with a next step that works when there were too few points."""
    said = f"not fitted: {why}"
    if points < 3:
        said += ". What to do next: ask for a span of years with at least three figures, or use get_series to read them"
    return said


def _published_trend_row(
    ds: Dataset,
    s: Series,
    place: str,
    mine: Sequence[Point],
    weekly: bool,
    include_provisional: bool,
    left: list[str],
) -> tuple[list[Any], list[Point]]:
    """One fitted row: the least-squares trend through one place's published figures (one definition's years), and
    the points it used; ``left`` collects the points of this row left out of the fit. A year that is not over, or
    whose figure stops part way, is never fitted as a whole one: include_provisional adds only weeks."""
    u = unit(ds, s)
    log_scale = scale_kind(ds, s) != "percent"
    use: list[Point] = []
    for p in mine:
        if why := _not_fitted_why(ds, p, weekly, include_provisional, log_scale):
            left.append(f"{p.when.label}: {why}")
        else:
            use.append(p)
    first = use[0].when.day if use and weekly else None
    times = [
        ((p.when.day - first).days / 7.0) if first and p.when.day else float(p.when.year or 0.0) for p in use
    ]
    per = "week" if weekly else "year"
    what = (
        f"percent change per {per} in the figure (log-linear least squares)"
        if log_scale
        else f"change per {per} in {u} (linear least squares; a percent is a share, not a count)"
    )
    row: list[Any] = [place, s.label, f"{mine[0].when.label} to {mine[-1].when.label}" if mine else "",
                      len(use), None, None, None, what, use[0].value if use else None,
                      use[-1].value if use else None, u, "; ".join(left), ds.id]  # fmt: skip
    with_ci = bool(use) and all(p.lower is not None and p.upper is not None for p in use)
    if with_ci:
        row[7] += f"; weighted by each figure's published {_interval_word(ds, s)}"
    try:
        fit = stats.least_squares_trend(
            times,
            [float(p.value or 0) for p in use],
            log_scale=log_scale,
            intervals=[(float(p.lower or 0), float(p.upper or 0)) for p in use] if with_ci else None,
        )
        row[4:7] = [_sig(fit.change), _sig(fit.lower), _sig(fit.upper)]
        row[11] = _slope_in_points(u, per, fit, log_scale, row[11])
    except stats.StatsError as e:
        row[7] = _not_fitted(e, len(use))
    return row, use


# ---------------------------------------------------------------------------------- age_adjust


def _adjusted_note(
    ds: Dataset, s: Series, adj: PublisherAgeAdjusted, location: str, year: int, *, shown: bool
) -> str:
    """What one series' age-adjusted rows are, or that the publisher gives none for this place and year."""
    if not shown:
        return (
            f"'{s.label}' ({ds.id}): the publisher's age-adjusted figure has no row for {location} in {year}, so "
            "none is shown here; any figure shown for it is crude (not age-adjusted)."
        )
    note = (
        f"'{s.label}' ({ds.id}): the publisher's own age-adjusted figure, beside its crude figure for the same "
        "group and period. Each is named for what it is; neither is computed here. The standard population is the "
        "publisher's (see describe_dataset), so never compare it with GBD's age-standardised rates, which use "
        "GBD's own world standard."
    )
    if adj.by:
        by = ds.semantic.dimension(adj.by).description.rstrip(".").lower()
        note += (
            f" The publisher gives its age-adjusted figure only by {by}, so every group is shown on its own rows, "
            "and none is the whole population's figure."
        )
    return note


def _age_adjust_method(found: Sequence[tuple[Dataset, Series]], beside: bool) -> str:
    """What the answer holds: the publisher's own age-adjusted figure, or why there is none. Never one computed here."""
    why = (
        "that needs counts of cases, deaths or hospitalized patients, and populations, by the standard population's "
        "age groups"
    )
    if beside:
        return (
            "The publisher's own age-adjusted rate is shown beside its crude rate; no age-adjusted rate is computed "
            f"here, because {why}."
        )
    declared = any(s.publisher_age_adjusted is not None for _, s in found)
    return f"No age-adjusted rate is computed here for these series: {why}" + (
        "." if declared else ", and these sources publish their own rates or percents instead."
    )


def age_adjust(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    fmt: Fmt,
    prior: Sequence[str] = (),
    source_id: str | None = None,
) -> Result | Out:
    """The publisher's own age-adjusted figure beside its crude one, where the series declares it; otherwise the
    published figures, with why no age-adjusted figure is shown."""
    run = _Run()
    cols = ["location", "period", "condition", "group", "figure", "value", "unit", "interval", "flags",
            "source_id"]  # fmt: skip
    rows: list[list[Any]] = []
    found = matches(registry, condition, source_id)
    notes: list[str] = []
    beside = False  # whether any publisher's age-adjusted figure is among the rows
    for ds, s in found:
        adj = s.publisher_age_adjusted
        u = unit(ds, s)
        before = len(rows)
        if adj is None:
            for p in run.read(engine, ds, s, [location], year, year):
                rows.append([p.place, _when_text(p), s.label, "", f"{scale_kind(ds, s)}, as published", p.value, u,
                             interval_note(ds, s), _flags(p, ds), ds.id])  # fmt: skip
            notes.append(
                f"'{s.label}' ({ds.id}): this publisher gives no age-adjusted figure for this series, so only its "
                "own figure is shown, which is not age-adjusted."
            )
            run.shows(ds, s, [year], rows[before:])
            continue
        adjusted = run.read(engine, ds, s, [location], year, year, metric=adj.metric, by=adj.by)
        crude = run.read(engine, ds, s, [location], year, year, by=adj.by) if adj.by else []
        crude += [] if adj.by else run.read(engine, ds, s, [location], year, year)
        a_desc = ds.semantic.metric(adj.metric).description.rstrip(".")
        c_desc = _what(ds, s)
        for p, what, desc, metric in [
            *((p, "the publisher's age-adjusted figure", a_desc, adj.metric) for p in adjusted),
            *((p, "the publisher's crude (not age-adjusted) figure", c_desc, s.metric) for p in crude),
        ]:
            rows.append([p.place, _when_text(p), s.label, p.group, f"{what}: {desc}", p.value, u,
                         interval_note(ds, s, metric), _flags(p, ds), ds.id])  # fmt: skip
        run.shows(ds, s, [year], rows[before:])
        rows.sort(key=lambda r: (r[0], r[1], r[3], r[4]))
        beside = beside or bool(adjusted)
        notes.append(_adjusted_note(ds, s, adj, location, year, shown=bool(adjusted)))
    notes.insert(0, _age_adjust_method(found, beside))
    if not rows:
        notes.insert(0, _nothing(condition, location, f"in {year}"))
    advice = run.advice(registry, engine, condition, shown_uses([year]))
    return _answer(
        cols,
        rows,
        run.all_notes(engine, advice, notes, prior),
        "as published: the publisher's own figures, not computed here",
    )


# ---------------------------------------------------------------------------------- check_signal


def _signal_row(row: list[Any], mine: Sequence[Point], year: int, week: int) -> list[Any]:
    """check_signal's row for one series: its 4 weeks against its own history, or why it isn't checked."""
    if not all(p.when.weekly for p in mine):
        row[11] = "not checked: this series is not published weekly; use get_trend or compare_rates"
        return row
    if repeated(mine):
        row[11] = f"not checked: {REPEATED}"
        return row
    by_week = {stats.mmwr_week(p.when.day): p for p in mine if p.when.day}
    if not by_week:
        row[11] = "not checked: no week of this series is in the data"
        return row

    def mean(y: int, first: int) -> float | str:
        got = [by_week.get((y, w)) for w in range(first, first + WINDOW)]
        if any(p is None for p in got):
            return f"{y} weeks {first}-{first + WINDOW - 1} are not all in the data"
        if any(p.value is None for p in got if p is not None):
            return f"{y} weeks {first}-{first + WINDOW - 1} include a week with no number (never read as 0)"
        return sum(float(p.value or 0) for p in got if p is not None) / WINDOW

    current = mean(year, week - WINDOW + 1)
    if isinstance(current, str):
        latest = max(by_week)
        row[11] = (
            f"not checked: {current}; the latest week published is MMWR week {latest[1]} of {latest[0]}, "
            f"so ask with year={latest[0]}, week={latest[1]}"
        )
        return row
    hist = [
        mean(year - k, first)
        for k in range(1, HISTORY_YEARS + 1)
        for first in (week - 2 * WINDOW + 1, week - WINDOW + 1, week + 1)
    ]
    usable = [h for h in hist if isinstance(h, float)]
    row[4] = _sig(current)
    row[10] = f"{len(usable)} of {len(hist)} historical 4-week periods"
    try:
        sig = stats.historical_limits(current, usable)
    except stats.StatsError as e:
        row[11] = f"not checked: {e}"
        return row
    row[5:10] = [_sig(sig.mean), _sig(sig.sd), _sig(sig.ratio), _sig(sig.lower_limit), _sig(sig.upper_limit)]
    words = {
        "above": "above historical limits",
        "below": "below historical limits",
        "within": "within limits",
    }
    row[11] = words[sig.flag] + (
        f" (fewer than the {len(hist)} periods CDC's method uses, so the limits are less stable)"
        if len(usable) < len(hist)
        else ""
    )
    return row


def check_signal(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    week: int,
    fmt: Fmt,
    prior: Sequence[str] = (),
    source_id: str | None = None,
) -> Result | Out:
    """CDC's historical limits on the 4-week mean of a weekly published rate or percent."""
    if not 2 * WINDOW <= week <= 52 - WINDOW:
        return message(
            f"Week {week} is too close to the turn of the year: the comparison periods would cross into another "
            f"year, which this check doesn't handle yet. Ask for a week from {2 * WINDOW} to {52 - WINDOW}.",
            fmt,
            refused="week_out_of_range",
        )
    run = _Run()
    cols = ["location", "condition", "year", "weeks", "current_4_week_mean", "historical_mean", "historical_sd",
            "ratio", "lower_limit", "upper_limit", "history_used", "signal", "unit", "source_id"]  # fmt: skip
    rows: list[list[Any]] = []
    for ds, s in matches(registry, condition, source_id, limits=False):
        pts = run.read(engine, ds, s, [location], year - HISTORY_YEARS - 1, year)
        u = unit(ds, s)
        for place in dict.fromkeys(p.place for p in pts):
            for name, mine in one_series_each(ds, [p for p in pts if p.place == place]):
                row: list[Any] = [place, _named(s.label, name), year, f"{week - WINDOW + 1}-{week}", None, None, None,
                                  None, None, None, "", "", u, ds.id]  # fmt: skip
                rows.append(_signal_row(row, mine, year, week))
                if row[5] is not None:  # a signal was worked out: the answer uses these years together
                    run.shows(ds, s, _years(mine), row)
    notes = [
        "Method: in the style of CDC's historical limits for notifiable diseases (Stroup et al., Stat Med 1989): "
        "the current 4 weeks against the same, preceding and following 4 weeks in each of the past 5 years, "
        "flagged beyond 1 +/- 2 SD / mean. CDC defined it for weekly counts; for a weekly published rate or percent "
        "it is applied here to the 4-week mean of the published figures (the ratio to the historical mean doesn't "
        "depend on the scale). Weeks are MMWR weeks, worked out from each week's date. A historical period with a "
        "missing week is left out, and the count used is shown.",
        "What this can't say: a flag means the figure is higher (or lower) than usual for these weeks, not an "
        "outbreak; changes in testing, reporting, or the facilities and area covered within the past 5 years can "
        "cause one, and recent weeks are provisional. Check with the health department before acting on it.",
    ]
    if not rows:
        notes.insert(
            0, _nothing(condition, location, f"for the weeks of {year} and the {HISTORY_YEARS} years before")
        )
    advice = run.advice(registry, engine, condition, [YEARS, TREND], together=True)
    return _answer(
        cols,
        rows,
        run.all_notes(engine, advice, notes, prior),
        "computed here: CDC-style historical limits on the publisher's own weekly figures",
    )
