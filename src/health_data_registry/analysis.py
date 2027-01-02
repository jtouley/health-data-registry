"""Analysis tools: rates, comparisons, trends, age adjustment and signals, computed from the loaded tables.

Each result gives the number, its 95% uncertainty range, the method in one plain sentence, what the data can't
say, and the source's own flags carried through: a suppressed or missing count is never treated as zero, and
an unreliable-rate rule is applied only when the source's contract records one (never a hard-coded threshold).
The statistics themselves live in stats.py, with their published sources.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from health_data_registry import coverage, geo, published, stats
from health_data_registry.live import asks_places
from health_data_registry.paging import paged
from health_data_registry.period_status import (
    MARKED_STATUS,
    PART_YEAR,
    PART_YEARS,
    row_status,
    year_not_over,
)
from health_data_registry.publisher_advice import (
    TREND,
    YEARS,
    Figures,
    Read,
    beside_series,
    compared_uses,
    same_figure,
    same_figure_notes,
    shown_uses,
    without_years,
    years_out_of_trends,
)
from health_data_registry.query import (
    BREAKDOWN_PREFIX,
    PART_COUNT_PERIODS,
    Engine,
    QueryRefused,
    breakdown_notes,
    next_step_for,
)
from health_data_registry.registry import (
    BREAKDOWN_AGE_GROUP,
    AgeBand,
    Column,
    Dataset,
    Registry,
    Series,
    breakdown_words,
    data_notes,
)
from health_data_registry.tools import (
    BREAKDOWN_KIND,
    NEXT_STEP_HEADING,
    Fmt,
    Out,
    Result,
    _match_places,
    elsewhere,
    finding_notes,
    link_notes,
    linked_labels,
    message,
    missing_year_notes,
    named_advice_notes,
    plain,
    provenance_notes,
    refusal,
    series_for,
    sources,
    spelling_notes,
    split_unconfirmed,
    subgroups_asked,
    synonym_notes,
    unconfirmed_clause,
    unknown_condition,
    with_breakdowns,
    years_fitted_note,
)

PER = 100_000.0
# The observation types of a running total (query._compile_cumulative), as get_series names them.
YEAR_END = "year_end_ytd"
RESTATEMENT = "subsequent_year_restatement"
RESTATED_STATUS = "unverified_restatement"  # the status of a restated figure that was published (query.py)
NATION = "United States"
NATION_LEVEL = "nation"  # the catalog's geography level and geo.Place.level for a whole country
GBD_WARNING = (
    "Never compare this with GBD's age-standardised rates: GBD standardises to its own world population, not the "
    "2000 US standard, and models its numbers, so the two are not on the same scale."
)
_CANT_SAY_SURVEILLANCE = (
    "Case definitions can differ or change between places and years; ascertainment (who gets tested, how "
    "thoroughly cases are found and reported) differs by place and over time; and coverage can differ (which "
    "jurisdictions, facilities or residents a count includes, and whether the population matches it)."
)
CRUDE_WARNING = (
    "This is a crude rate, not age-standardised, so don't compare it with age-standardised GBD or CDC rates."
)


# ---------------------------------------------------------------------------------- reading the tables


@dataclass(frozen=True)
class Obs:
    place: str  # the place name (GBD location name where geo.py knows it)
    raw_place: str  # the publisher's own label
    year: int
    value: float | None  # None: suppressed or missing in the source, never zero
    status: str  # the source's period status ('' when it has none)
    extra: tuple[Any, ...] = ()  # the week or age group, for weekly and age-specific series
    flag: Any = None  # the publisher's flag carried through (a suppression or missing-data code)
    # For a running total: why this figure is not the period's own total ('' when it is), e.g. later weeks
    # have no number. Such a figure is never used as a year's count.
    not_total: str = ""
    suppressed: int = 0  # how many source values in this group were empty (suppressed or missing)
    # as_published; or, for a running total, year_end_ytd (the year's own running total at its last week) and
    # subsequent_year_restatement (next year's table's figure for the same year, which the metric declares with
    # restated_by): the same observation types get_series shows, each worked out on its own, never merged.
    observation: str = "as_published"
    # A published figure's breakdown (the dimensions the question neither grouped by nor fixed), as (dimension,
    # value): what can tell two figures for one place and year apart (#548).
    breakdown: tuple[tuple[str, str], ...] = ()
    # The publisher's suppression marker (e.g. '<16') and how many of the values with no number carry it (#543).
    marked: tuple[str, int] = ("", 0)


def _place_name(text: str) -> str:
    p = geo.place(text)
    return p.name if p else str(text)


def _unlocated_place(ds: Dataset, s: Series) -> str:
    """A series with no location dimension: the source's country (the catalog's `country`, as geo.py names it)
    for a population series of a source that covers the nation, or for a series of a source whose catalog declares
    the nation as its only geography when the series declares no narrower coverage; else 'as published'.

    A series' place_coverage (e.g. "the Emerging Infections Program sites combined") says its figure covers less
    than the whole country, so it is never keyed to the nation or divided by the nation's population: the
    catalog's geography level is not a declaration about any one figure's area (hard rule 1)."""
    if s.place_is is not None:
        return s.place_is
    nation = geo.place(ds.entry.country or "")
    if (
        nation is not None
        and nation.level == NATION_LEVEL
        and (
            (s.measure == "population" and NATION_LEVEL in ds.entry.geography)
            or (list(ds.entry.geography) == [NATION_LEVEL] and not s.place_coverage)
        )
    ):
        return nation.name
    return "as published"


def _shown_place(s: Series, area: str) -> str:
    """What a row of a one-figure series says in its place column: what the figure covers, where the series
    declares it, so a row is never read as the nation's or left as only 'as published' (#771)."""
    return s.place_coverage or area if area == "as published" else area


def _not_answered(ds: Dataset, s: Series, locations: Sequence[str]) -> list[str]:
    """The places asked that a series with one figure for the publisher's whole area doesn't answer: any other place.
    When the place asked is that whole area (the nation, for a national source, or the city the figure is declared
    for), or the area's own name ("FoodNet sites"), the figure is read for it. None for a series by place, whose
    labels are matched instead."""
    if s.location_dimension is not None:
        return []
    if s.place_is is not None:
        return elsewhere(s, locations)
    area = _unlocated_place(ds, s)
    return (
        list(locations)
        if any(_place_name(p) != area and not _names_the_area(s, p) for p in locations)
        else []
    )


def _names_the_area(s: Series, asked: str) -> bool:
    """Whether words that name no known place are the series' own name for its area ("FoodNet sites"): every one is a
    word of its place_coverage. A misspelt or foreign place ("Michgan", "Toronto") is not, and gets no figure."""
    said = coverage.words(asked)
    return geo.key_for(asked) is None and bool(said) and said <= coverage.words(s.place_coverage or "")


def _days_by_year(out: dict[str, Any], time_col: Column, when: int, keys: int) -> dict[str, Any]:
    """The rows as read, or, for a series by day, a daily count's rows added up by year, as the analysis tools read one: a day with no number is counted in
    suppressed_rows and never as 0, and a year the source holds only part of says so."""
    if time_col.physical_type != "DATE":
        return out
    columns = list(out["columns"])
    at = {c: i for i, c in enumerate(columns)}
    years: dict[tuple[Any, ...], list[Sequence[Any]]] = {}
    for r in out["rows"]:
        years.setdefault((*r[:when], int(str(r[when])[:4]), *r[when + 1 : keys]), []).append(r)
    rows = []
    for key, got in years.items():
        values = [r[keys] for r in got if r[keys] is not None]
        flags = [r[at["flag"]] for r in got if "flag" in at and r[keys] is None]
        first, last = min(str(r[when])[:10] for r in got), max(str(r[when])[:10] for r in got)
        part = f"{PART_YEAR} {last}" if last < f"{key[when]}-12-31" else ""
        if not part and first > f"{key[when]}-01-01":
            part = f"covers only from {first}"
        rows.append([*key, sum(values) if values else None, len(got) - len(values),
                     flags[0] if flags and not values else None, part or None, _summed_status(got, at),
                     tuple(flags)])  # fmt: skip
    cols = [*columns[: keys + 1], "suppressed_rows", "flag", "period_mark", "period_status", "empty_flags"]
    return {**out, "columns": cols, "rows": rows}


def _summed_status(got: Sequence[Sequence[Any]], at: Mapping[str, int]) -> str | None:
    """How final the publisher says a year added up from its days or weeks is, from each row's period_status
    (period_status.py): the one status they share, else how many of them the publisher marks provisional, as
    summed_period_status_sql says it for a total read in SQL. None where the source declares no status."""
    if "period_status" not in at:
        return None
    said = [str(r[at["period_status"]] or "") for r in got]
    if len(set(said)) == 1:
        return said[0] or None
    marked = sum(1 for s in said if s.startswith(MARKED_STATUS))
    return f"provisional: the publisher marks {marked} of the {len(said)} rows in this total provisional"


def _one_year(s: Series, period: str) -> int:
    """The year a row's period is; a figure for a whole span ("All Time") is for no one year, so it is declined."""
    if period.isdigit():
        return int(period)
    raise QueryRefused(
        "no_time_dimension",
        f"{s.label} is one figure for its whole period ('{period}'), not one for each year, so no yearly rate or "
        "trend can be worked out from it. What to do next: Use get_series to see the figure as "
        "published.",
    )


def _breakdown_values(row: Sequence[Any], columns: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """A published figure's breakdown; an empty cell is a value of its own ("not stated"), so that figure is told
    apart from one that states it."""
    return tuple(
        (c.removeprefix(BREAKDOWN_PREFIX), "not stated" if row[i] is None else str(row[i]))
        for i, c in enumerate(columns)
        if c.startswith(BREAKDOWN_PREFIX)
    )


def _per_figure(ds: Dataset) -> set[str]:
    return {d.name for d in ds.semantic.dimensions if d.per_figure}


def _apart_dimensions(
    ds: Dataset, keyed: Iterable[tuple[tuple[Any, ...], tuple[tuple[str, str], ...]]]
) -> frozenset[str]:
    """The breakdown dimensions an analysis keeps figures apart by, never taking the first of two (#548): one whose
    value differs between figures that share a key (place, year, kind), or whose values name separate series
    (Dimension.separates: units, sites, targets). A fact of one figure (Dimension.per_figure) never does."""
    seen: dict[tuple[tuple[Any, ...], str], set[str]] = {}
    everywhere: dict[str, set[str]] = {}
    for key, values in keyed:
        for name, value in values:
            seen.setdefault((key, name), set()).add(value)
            everywhere.setdefault(name, set()).add(value)
    clash = {name for (_, name), values in seen.items() if len(values) > 1}
    separate = {d.name for d in ds.semantic.dimensions if d.separates}
    clash |= {name for name, values in everywhere.items() if name in separate and len(values) > 1}
    return frozenset(clash) - _per_figure(ds)


def _apart_key(values: tuple[tuple[str, str], ...], dims: frozenset[str]) -> tuple[tuple[str, str], ...]:
    return tuple((n, v) for n, v in values if n in dims)


def _words(key: tuple[tuple[str, str], ...]) -> str:
    return ", ".join(f"{n.replace('_', ' ')}: {v}" for n, v in key)


def _told(key: tuple[tuple[str, str], ...]) -> str:
    """A breakdown key beside a place, e.g. " (view: Age)" ('' for none)."""
    return f" ({_words(key)})" if key else ""


def _differing(ds: Dataset, breakdowns: Iterable[tuple[tuple[str, str], ...]]) -> frozenset[str]:
    """The breakdown dimensions whose value is not the same on all of these figures."""
    values: dict[str, set[str]] = {}
    for breakdown in breakdowns:
        for name, value in breakdown:
            values.setdefault(name, set()).add(value)
    return frozenset(name for name, found in values.items() if len(found) > 1) - _per_figure(ds)


def _marked(ds: Dataset, s: Series, row: Sequence[Any], at: Mapping[str, int]) -> tuple[str, int]:
    """(the suppression marker, how many of this row's values with no number carry it): ('', 0) where the contract
    declares no marker for the series' measure, or the row's flags aren't kept one by one."""
    marker = ds.contract.suppression_marker(ds.semantic.measure(ds.semantic.metric(s.metric).measure).column)
    if marker is None or "empty_flags" not in at:
        return "", 0
    return marker, sum(1 for flag in row[at["empty_flags"]] if flag == marker)


def read_series(
    engine: Engine,
    ds: Dataset,
    s: Series,
    locations: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    extra: Sequence[str] = (),
) -> tuple[list[Obs], list[str]]:
    """One series' rows for the places and years asked, grouped also by `extra` dimensions (week, age group).

    For a running total (NNDSS) only the year's own figure is read (observation_type year_end_ytd): next year's
    table's figure for the same year is an unverified restatement and is never used as a count.
    """
    places: dict[Any, str] = {}
    unmatched = _not_answered(ds, s, locations)
    filters: dict[str, Any] = dict(s.filters)
    group_by: list[str] = [s.time_dimension]
    if s.location_dimension:
        places, unmatched = _match_places(engine, ds, s, locations)
        if not places:
            return [], unmatched
        filters[s.location_dimension] = list(places)
        group_by = [s.location_dimension, s.time_dimension]
    elif locations and len(unmatched) == len(locations):
        return [], unmatched
    group_by += list(extra)
    out = engine.query_metric(
        ds.id,
        s.metric,
        filters=filters,
        group_by=group_by,
        period={"dimension": s.time_dimension, "start": year_start, "end": year_end},
    )
    # A period the publisher marks ('2024*') is read as its year; its status says what the mark means.
    time_col = ds.contract.column(ds.semantic.dimension(s.time_dimension).column)
    out = _days_by_year(out, time_col, group_by.index(s.time_dimension), len(group_by))
    at = {c: i for i, c in enumerate(out["columns"])}
    n = len(group_by)
    loc_col = (
        ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
        if s.location_dimension
        else None
    )
    by_key = {loc_col.canonical_label(str(k)): v for k, v in places.items()} if loc_col else {}
    rows: list[Obs] = []
    # A running total by its metric's aggregation: as-published and summed rows carry period_status too.
    running = ds.semantic.metric(s.metric).aggregation == "cumulative_latest"
    told = breakdown_notes(
        out["rows"], out["columns"], n, [d.name for d in ds.semantic.dimensions if d.said_always]
    )
    # A year still running when the copy was fetched holds part of its cases, whether or not the publisher says so.
    # A running total says so itself; a population is one day's estimate; a week or month is not the year.
    by_year = s.measure != "population" and s.week_dimension not in extra
    fetched = published.fetched_for_years(engine, ds, s.metric, out["rows"], by_year=by_year)
    for r, apart in zip(out["rows"], told, strict=True):
        status = row_status(
            r[at["period_mark"]] if "period_mark" in at else None,
            r[at["period_status"]] if "period_status" in at else None,
        )
        status = f"{status}{apart}".removeprefix("; ")  # which of two figures for one group
        flag = r[at["flag"]] if "flag" in at else None
        if loc_col is not None:
            raw = str(r[0])
            p = geo.place(raw)
            place = places.get(r[0]) or by_key.get(loc_col.canonical_label(raw)) or (p.name if p else raw)
            year, rest = r[1], tuple(r[2:n])
        else:
            raw = _unlocated_place(ds, s)
            place = _shown_place(s, raw)
            year, rest = r[0], tuple(r[1:n])
        the_year = _one_year(s, time_col.period_value(year))
        status = year_not_over(status, the_year, fetched)
        value = r[n]
        not_total = status if status.startswith(("incomplete", "no number")) else ""
        suppressed = int(r[at["suppressed_rows"]] or 0) if "suppressed_rows" in at else 0
        rows.append(
            Obs(
                place,
                raw,
                the_year,
                None if value is None else float(value),
                status,
                rest,
                flag,
                not_total,
                suppressed,
                YEAR_END if running else "as_published",
                _breakdown_values(r, out["columns"]),
                _marked(ds, s, r, at),
            )
        )
        if "restated" in at and str(r[at["restated_status"]] or "").startswith(RESTATED_STATUS):
            # Next year's table's figure for this year, beside the year-end one (ADR 0018). One that covers only
            # part of the year is shown, never used as the year's count.
            r_status = str(r[at["restated_status"]])
            restated = r[at["restated"]]
            rows.append(
                Obs(
                    place,
                    raw,
                    the_year,
                    None if restated is None else float(restated),
                    r_status,
                    rest,
                    r[at["restated_flag"]] if "restated_flag" in at else None,
                    r_status if "not the whole" in r_status else "",
                    0,
                    RESTATEMENT,
                )
            )
    return rows, unmatched


def _custom(items: Any) -> dict[str, Any]:
    return {
        str(i["property"]): i.get("value") for i in items or [] if isinstance(i, Mapping) and "property" in i
    }


def contract_property(ds: Dataset, name: str) -> Any:
    """A top-level customProperty of the source's contract (caseDefinitions)."""
    return _custom(ds.contract.raw.get("customProperties")).get(name)


@dataclass(frozen=True)
class UnreliableRule:
    """When a source calls its own rates unreliable, read from its contract (property unreliableRule).

    kind min_count: unreliable when the count is below `threshold`.
    kind max_relative_ci_width: unreliable when the 95% interval is wider than `threshold` times the rate.
    """

    kind: str
    threshold: float
    text: str

    def applies(self, count: float, est: stats.Estimate) -> bool:
        if self.kind == "min_count":
            return count < self.threshold
        if est.value <= 0:
            return True
        return (est.upper - est.lower) / est.value > self.threshold


def unreliable_rule(ds: Dataset) -> UnreliableRule | None:
    """The source's own rule for flagging a computed rate, from the contract's unreliableRule (registry-checked).

    Only min_count and max_relative_ci_width apply to a rate worked out here; none and publisher_suppressed
    (the publisher blanks the cells itself) flag nothing, and the answer's notes say which it is.
    """
    spec = ds.contract.unreliable
    if spec.kind not in ("min_count", "max_relative_ci_width") or spec.threshold is None:
        return None
    return UnreliableRule(spec.kind, spec.threshold, spec.description)


# The contract's customProperty for case-definition changes (ODCS customProperties, read by name like any other).
CASE_DEFINITIONS = "caseDefinitions"


def case_definition_years(ds: Dataset, condition: str, *, whole: bool = False) -> list[tuple[int, str]]:
    """(effective year, definition) for a condition, from the contract's caseDefinitions, oldest first. whole:
    only entries that give a whole definition, leaving out those that say what changed (change: true)."""
    out: list[tuple[int, str]] = []
    for item in contract_property(ds, CASE_DEFINITIONS) or []:
        if isinstance(item, Mapping) and str(item.get("condition")) == condition:
            if whole and item.get("change"):
                continue
            try:
                out.append((int(item["effectiveYear"]), str(item.get("definition") or "")))
            except (KeyError, TypeError, ValueError):
                raise QueryRefused(
                    "bad_contract_rule",
                    f"The contract for {ds.id} lists a case-definition change this server can't read (it needs a "
                    "whole effectiveYear), so no answer that depends on it is shown. Run the Something's wrong "
                    "helper to report it.",
                ) from None
    return sorted(out)


def definition_change_words(changes: Sequence[tuple[int, str]]) -> str:
    """Each dated change in the publisher's own words, as the contract declares it: what every answer that says a
    definition changed adds, so a reader knows what is counted differently."""
    return " ".join(
        f'{year}: "{words.rstrip(".")}."' if words.strip() else f"{year}." for year, words in changes
    )


def crossed_definition_note(
    ds: Dataset, condition: str, label: str, years: Iterable[int], of: str
) -> str | None:
    """The one sentence for figures of `years` (named by `of`) that fall on both sides of a definition change, with
    the publisher's words; None when they don't."""
    held = sorted(set(years))
    crossed = [c for c in case_definition_years(ds, condition) if held and held[0] < c[0] <= held[-1]]
    if not crossed:
        return None
    return (
        f"'{label}' ({ds.id}): the case definition changed in {', '.join(str(y) for y, _ in crossed)}, {of}: part of "
        "any difference may be the definition, not the disease. In the publisher's words: "
        f"{definition_change_words(crossed)}"
    )


def _span_words(years: Sequence[int]) -> str:
    return f" ({min(years)}-{max(years)})" if years else ""


def _undeclared_definition_notes(ds: Dataset, years: Sequence[int]) -> list[str]:
    """For a source whose contract declares no case-definition change: its open questions about caseDefinitions
    (_open_definition_notes), or, when it has none, the one note that the answer assumes one definition throughout."""
    return _open_definition_notes(ds, years) or [
        f"{ds.id}: this answer assumes the case definition stayed the same over these years{_span_words(years)}."
    ]


def _open_definition_notes(ds: Dataset, years: Sequence[int]) -> list[str]:
    """One note when the contract has a question about its caseDefinitions, so an answer across years never claims
    the definition stayed the same while the publisher doesn't say (ADR 0018: say so, never refuse). The numbers are
    not changed by it. Empty when the contract has no such question."""
    if not any(about == CASE_DEFINITIONS for about, _ in ds.contract.open_questions_about):
        return []
    return [
        f"{ds.id}: these years{_span_words(years)} may span a change of case definition, and the publisher's year of "
        "change isn't stated here. The figures are worked out across the years as one, so part of any change may be "
        "the case definition, not the disease; the publisher's technical notes say which definition applies each year."
    ]


def _case_definition_note(ds: Dataset, changes: Sequence[tuple[int, str]]) -> str:
    """What a trend's fit assumes about the case definition: split at each recorded change; one fit that may
    cross changes the contract says it can't date yet (caseDefinitionYearsUnrecorded); or, with neither, one
    definition throughout."""
    if changes:
        return (
            f"{ds.id}: the case definition changed in {', '.join(str(y) for y, _ in changes)}; the trend is split "
            "there and the parts are never joined."
        )
    unrecorded = str(contract_property(ds, "caseDefinitionYearsUnrecorded") or "").strip()
    if unrecorded:
        return (
            f"{ds.id}: {unrecorded.rstrip('.')}. This is one trend fitted across all the years, so it may mix "
            "definitions; the publisher's case definition page says which applies each year."
        )
    return f"{ds.id}: this trend assumes the case definition stayed the same over these years."


def is_count(value: float | None) -> bool:
    """A whole, non-negative number of cases; anything else is never truncated into one."""
    return value is not None and value >= 0 and float(value).is_integer()


def _count(value: float | None, what: str) -> int:
    if not is_count(value):
        raise QueryRefused(
            "bad_count",
            f"The source gives {value!r} as {what}, which is not a whole, non-negative number of cases, so nothing is worked "
            "out from it rather than rounding it.",
        )
    return int(value or 0)


def partial_area(ds: Dataset, s: Series, raw_place: str) -> str | None:
    """Why a source's count for this area covers only part of the place (e.g. New York State without NYC).

    Read from the one place the contract declares it: partialPlaces on the series' place column, the same note
    describe_dataset and get_series show, so the rate and the note can never disagree.
    """
    if s.location_dimension is None:
        return None
    col = ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
    return col.partial_note(raw_place)


# A row's flag for a figure that may still change, and the sentence a comparison says for it.
_CHANGE_NOTES = {
    "provisional: may change": "At least one count is provisional and may change.",
    "may be revised: the publisher says earlier figures may change": (
        "At least one figure may be revised: its publisher says earlier figures may change."
    ),
}


def _change_flag(status: str, ds: Dataset) -> str:
    """What a figure whose publisher may still change it is flagged with: nothing for a settled one, or one from a
    table its publisher stopped updating."""
    if _may_change(status, ds):
        return "provisional: may change"
    if status.lower().startswith("may be revised") and ds.entry.discontinued is None:
        return "may be revised: the publisher says earlier figures may change"
    return ""


def _provisional(status: str) -> bool:
    return status.lower().startswith("provisional")


def _may_change(status: str, ds: Dataset) -> bool:
    """A provisional figure that can still change: never one from a table its publisher stopped updating
    (catalog discontinued), whose figures stay as they were last published."""
    return _provisional(status) and ds.entry.discontinued is None


def _in_progress(status: str) -> bool:
    """A figure for a period that hasn't ended: a running total so far, or a year whose figure stops before its
    last day (or whose last day is not stated), never the whole period's count."""
    return status.lower().startswith(PART_COUNT_PERIODS)


def _part_year(status: str) -> bool:
    """A year whose figure covers only part of it, or may (period_status.PART_YEARS)."""
    return status.lower().startswith(PART_YEARS)


def _own_count(datasets: Sequence[Dataset]) -> str:
    """The method line's words on which figure is the year's count, for sources that publish running totals."""
    if not any(m.aggregation == "cumulative_latest" for ds in datasets for m in ds.semantic.metrics):
        return ""
    return (
        " Each year's year_end_ytd figure is that year's own running total at its last week with a number; next "
        "year's table's figure for it (subsequent_year_restatement) is worked out on its own beside it, never "
        "merged with it; and a running total that stops before the year's last week is not used at all."
    )


def _computed(cols: list[str], table: list[list[Any]], notes: list[str], label: str) -> Result:
    """Every row of an analysis answer says its numbers were computed here, and how (never a published figure)."""
    return Result([*cols, "computed"], [[*r, label] for r in table], notes)


def _sig(x: float | None, digits: int = 4) -> float | None:
    """Round to `digits` significant figures, so a small rate never rounds to zero."""
    if x is None:
        return None
    if x == 0:
        return 0.0
    from math import floor, log10

    return round(x, digits - 1 - floor(log10(abs(x))))


def _unique(datasets: Sequence[Dataset]) -> list[Dataset]:
    """Each dataset once, in first-seen order (datasets aren't hashable)."""
    seen: dict[str, Dataset] = {}
    for ds in datasets:
        seen.setdefault(ds.id, ds)
    return list(seen.values())


def _source_notes(
    engine: Engine, datasets: Sequence[Dataset], conditions: Mapping[str, Iterable[str]] | None = None
) -> list[str]:
    """What an answer carries for each source it read; with the caveats about the conditions that source answered
    for (conditions, by source id; #763). These answers carry no general caveats, so none is left out as said."""
    notes: list[str] = []
    for ds in _unique(datasets):
        m = engine.manifest(ds.id)
        notes += provenance_notes(ds, m)
        notes += finding_notes(ds, m, conditions=(conditions or {}).get(ds.id, ()))
        notes += [f"{ds.id}: {c}" for c in ds.entry.condition_caveats_of((conditions or {}).get(ds.id, ()))]
        notes += [f"{ds.id}: {n}" for n in data_notes(ds, (conditions or {}).get(ds.id, ()))]
        if m.partial:
            notes.append(f"{ds.id}: the local copy is a partial sample, not the full dataset.")
    return notes


def _merged(*by_source: Mapping[str, set[str]]) -> dict[str, set[str]]:
    """Several sources-to-conditions maps as one."""
    out: dict[str, set[str]] = {}
    for m in by_source:
        for k, v in m.items():
            out.setdefault(k, set()).update(v)
    return out


def _conditions(rows: Sequence[RateRow]) -> dict[str, set[str]]:
    """Each case source's conditions that gave these rows: the condition caveats an answer carries, per source."""
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(r.case_ds.id, set()).add(r.condition)
    return out


def _population_series(registry: Registry, ages: AgeBand | None = None) -> list[tuple[Dataset, Series]]:
    """The population series (one figure per place and year, not split by age group) of people of `ages`: every
    age when None, so a series of people aged 13 and over is never taken for the whole population."""
    key = ages.key if ages is not None else None
    return [
        (d, s)
        for d in registry
        for s in d.semantic.series
        if s.measure == "population"
        and not s.age_dimension
        and (s.ages.key if s.ages is not None else None) == key
    ]


BandPopulations = dict[tuple[int, int | None], dict[tuple[str, int], tuple[float | None, Dataset, int]]]


def _band_populations(
    registry: Registry,
    engine: Engine,
    series: Sequence[tuple[Dataset, Series]],
    places: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    unread: Unread | None = None,
    failed: set[tuple[int, int | None]] | None = None,
) -> BandPopulations:
    """For each age band the count series declare (`ages`), the population of those ages by (place, year), from
    the population series of the same ages: empty where none is loaded. A population source that can't be read just
    now goes to `unread` (when given), its band to `failed`, and its places take the whole population, as where none
    is loaded, so a missing copy never sinks a rate the whole population still gives."""
    out: BandPopulations = {}
    for _, s in series:
        if s.ages is None or s.ages.key in out:
            continue
        found = out.setdefault(s.ages.key, {})
        band = _population_series(registry, s.ages)
        for ds in {d.id: d for d, _ in band}.values():
            own = [(d, b) for d, b in band if d.id == ds.id]
            missed = Unread()
            got, _ = populations(engine, own, places, year_start, year_end, unread=missed)
            if missed.first is not None and failed is not None:
                failed.add(s.ages.key)
            missed.tell(unread or Unread())
            for k, v in got.items():
                found.setdefault(k, v)
    return out


def _band_denominator(
    band_pops: BandPopulations, ages: AgeBand, place: str, year: int
) -> tuple[float, Dataset, int] | None:
    """The population of `ages` for one place and year, when one is loaded and above 0: the one rule get_rate,
    compare_rates and get_trend share for whether a count of some ages takes the population of those ages."""
    value, ds, gaps = band_pops.get(ages.key, {}).get((place, year), (None, None, 0))
    if value is None or value <= 0 or ds is None:
        return None
    return value, ds, gaps


def _ages_matched(ages: str) -> str:
    """The flag of a rate whose count of `ages` ("people aged 13 and over") was divided by the population of those
    ages."""
    return f"the count divided by the Census population of {ages}, the ages the count covers"


def _no_band(ages: AgeBand, where: str, failed: set[tuple[int, int | None]]) -> str:
    """Why there is no population of a count's ages for `where`."""
    if ages.key in failed:
        return f"the Census population of those ages couldn't be read just now for {where}"
    return f"no Census population of those ages is loaded for {where}"


def _ages_unmatched(ages: AgeBand, why: str) -> str:
    return (
        f"the count is of {ages.words()}, and {why}, so this "
        f"rate is the count divided by the whole population, and is lower than the rate among {ages.words()}; "
        "describe_dataset says whether the source publishes its own rate, and per which people"
    )


def _rate_population(
    pop: Mapping[tuple[str, int], tuple[float | None, Dataset, int]],
    band_pops: BandPopulations,
    failed: set[tuple[int, int | None]],
    s: Series,
    o: Obs,
) -> tuple[float | None, Dataset | None, int, float | None, str | None, str | None]:
    """What one count is divided by: (population, its source, its gaps, everyone's population when another is
    used, the ages divided by, the flag saying so). A births count has none: residents are not what it is rated
    against. A count of some ages only (people aged 13 and over) is divided by the population of those ages where
    one is loaded; elsewhere by the whole population, and the row says so (ADR 0018)."""
    if s.per_live_births:
        return None, None, 0, None, None, None
    denom, pds, gaps = pop.get((o.place, o.year), (None, None, 0))
    if s.ages is None:
        return denom, pds, gaps, None, None, None
    band = _band_denominator(band_pops, s.ages, o.place, o.year)
    if band is None:
        flag = _ages_unmatched(s.ages, _no_band(s.ages, f"{o.place} in {o.year}", failed))
        return denom, pds, gaps, None, None, flag
    ages = s.ages.words()
    return *band, denom, ages, _ages_matched(ages)


def _read_or_note(
    engine: Engine,
    ds: Dataset,
    s: Series,
    locations: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    unread: Unread | None,
) -> tuple[list[Obs], list[str]]:
    """read_series, but a source that can't be read goes to `unread` (when given) and reads as no rows."""
    try:
        return read_series(engine, ds, s, locations, year_start, year_end)
    except QueryRefused as e:
        if unread is None:
            raise
        unread.add(ds, e)
        return [], list(locations)


def populations(
    engine: Engine,
    pops: Sequence[tuple[Dataset, Series]],
    places: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    *,
    unread: Unread | None = None,
) -> tuple[dict[tuple[str, int], tuple[float | None, Dataset, int]], set[int]]:
    """Population by (place, year) from every population series, and the years any source covers.

    Each figure comes with how many of the values added up into it had no number (0 when none): such a population
    is the sum of the reported values only, so it may be too low, and every rate on it says so (ADR 0018).
    A population source that can't be read goes to `unread` (when given), so it never stops an answer it isn't in.
    """
    want_nation = not places or any(_place_name(p) == NATION for p in places)
    found: dict[tuple[str, int], tuple[float | None, Dataset, int]] = {}
    years: set[int] = set()
    for ds, s in pops:
        if s.location_dimension is None and not want_nation:
            continue
        locs = [p for p in places if _place_name(p) != NATION]
        if s.location_dimension is not None and places and not locs:
            continue
        rows, _ = _read_or_note(
            engine, ds, s, locs if s.location_dimension else [], year_start, year_end, unread
        )
        for o in rows:
            years.add(o.year)
            if o.value is None:  # an empty figure never hides a real one from another series
                continue
            # A complete figure wins over one that is the sum of its reported values only, from whichever series:
            # a partial population is used only when no complete one is loaded.
            have = found.get((o.place, o.year))
            if have is None or (have[2] and not o.suppressed):
                found[(o.place, o.year)] = (o.value, ds, o.suppressed)
    return found, years


def _no_population(fmt: Fmt) -> Out:
    return message(
        "Population counts (Census) aren't loaded yet, so a rate can't be worked out here. Use get_series for the "
        "counts, or a published rate if the source has one (describe_dataset says).",
        fmt,
        refused="no_denominator",
    )


def _other_labels(registry: Registry, matches: Sequence[tuple[Dataset, Series]]) -> list[str]:
    """When a label has no counts for what was asked: the labels its contract links it to in other years
    (labelCrosswalk), with what the publisher says about each link, and the next step."""
    out = []
    for ds in sources(ds for ds, _ in matches):
        asked = [s.condition for d, s in matches if d.id == ds.id]
        others = linked_labels(registry, ds, asked)
        if others:
            out.append(
                f"{ds.id} publishes this condition under other labels in other years: "
                + "; ".join(f"'{x}'" for x in others)
                + ". What to do next: Ask again with one of them; each is its own series."
            )
            out += link_notes(registry, ds, [*asked, *others])
    return out


# Columns of an analysis answer that hold people or reports counted. A whole one is printed whole; an estimate with
# a fraction, and every rate, interval and statistic, is left as it is.
_COUNT_COLUMNS = frozenset({"cases", "population", "current_4_week_total"})


def _whole_counts[**P](body: Callable[P, Result | Out]) -> Callable[P, Result | Out]:
    """An analysis tool whose whole counts and populations read 420, not 420.0, in CSV and JSON."""

    @functools.wraps(body)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> Result | Out:
        got = body(*args, **kwargs)
        if isinstance(got, Result):
            at = {i for i, name in enumerate(got.columns) if name in _COUNT_COLUMNS}
            got.rows = [
                [
                    int(v) if i in at and isinstance(v, float) and v.is_integer() else v
                    for i, v in enumerate(row)
                ]
                for row in got.rows
            ]
        return got

    return wrapper


# The measure kinds a count of people comes in (registry.MeasureKind): a period's own count, or a running total
# whose year figure is read at its last period. A maximum, a rate, a percent or an estimate is not one.
PEOPLE_COUNT_KINDS = frozenset({"count", "running_count"})


def count_series(
    registry: Registry,
    condition: str,
    *,
    kind: Literal["plain", "weekly", "age"] = "plain",
    source_id: str | None = None,
) -> list[tuple[Dataset, Series]]:
    """The series for a condition that the rate, trend, age and signal methods can work from, chosen by what the
    semantic model declares: the measure its metric reads is a count (cases, deaths or hospitalized patients, as
    the series' measure says), never a population, rate, percent or estimate. No source or condition is named here."""
    return [
        (ds, s)
        for ds, s in series_for(registry, condition, None, source_id, kind=kind)
        if _is_count(ds, s) and not _why_not_by_year(ds, s)
    ]


def _why_not_by_year(ds: Dataset, s: Series) -> str | None:
    """Why the rate, trend and comparison methods, which work on a year's count, leave this count series to
    get_series, in plain words with what to ask instead; None when they can work from it."""
    if s.by_week_only or ds.semantic.dimension(s.time_dimension).bucket is not None:
        # Adding its weeks up again would lose how many days had no number.
        return (
            "Counts by week are shown by get_series only. The rate, trend and comparison tools work year by year, "
            "so ask them without 'weekly' for the yearly figure, or ask get_series for the weekly counts."
        )
    metric = ds.semantic.metric(s.metric)
    if metric.aggregation == "sum" and ds.semantic.measure(metric.measure).kind == "running_count":
        # Each date's figure is a total to date: a year's dates added up would count the same cases again.
        return (
            f"{s.label}: these are running totals as read on each date, not a year's count, and the source doesn't "
            "say which period they cover, so no rate, trend or comparison is worked out from them. Ask get_series "
            "for the total on each read date."
        )
    return None


def _is_count(ds: Dataset, s: Series) -> bool:
    """A series whose metric reads a count of people (cases, deaths or hospitalized patients), the kind the count
    tools work from."""
    measure = ds.semantic.measure(ds.semantic.metric(s.metric).measure)
    return measure.kind in PEOPLE_COUNT_KINDS and s.measure != "population"


def _unknown(registry: Registry, condition: str, what: str, fmt: Fmt, source_id: str | None = None) -> Out:
    """No count series for the condition (in the source asked for, when one is): what is served under these words
    as other figures, from that source only, and never a count series said to be "not counts"."""
    for ds, series in series_for(registry, condition, None, source_id):
        if _is_count(ds, series) and (why := _why_not_by_year(ds, series)):
            return message(why, fmt, refused="not_a_year_count")
    return unknown_condition(registry, condition, fmt, what, source_id, needed=_is_count)


def _pinned_labels(ds: Dataset, s: Series) -> list[str]:
    """The condition labels the series' filter pins on the catalog's condition dimension: one label, or each label
    of a list."""
    dim = ds.entry.conditions.dimension
    pinned = s.filters.get(dim) if dim else None
    values = pinned if isinstance(pinned, list) else [pinned]
    return [v for v in values if isinstance(v, str)]


def not_a_human_count(ds: Dataset, s: Series) -> str | None:
    """The catalog's not_a_human_case_count reason for this series, or None. The catalog keys it by the publisher's
    condition label (conditions.labels), so the series is looked up by its condition, its label, and the condition
    labels its filter pins on the condition dimension (#645): a series whose label is a longer description, or whose
    condition adds words to the publisher's label (CMS's '... SIR'), still carries it. A published confidence limit
    (limit_of) carries its figure's reason: the figure is the series of the same condition whose metric limit_of
    names, as the semantic model declares it."""
    figures = [x for x in ds.semantic.series if x.condition == s.condition and x.metric == s.limit_of]
    labels = [
        s.condition,
        s.label,
        *_pinned_labels(ds, s),
        *(p for f in figures for p in _pinned_labels(ds, f)),
    ]
    for label in labels:
        if label and (why := ds.not_a_human_case_count(label)):
            return why
    return None


def not_incidence_note(ds: Dataset, s: Series) -> str | None:
    """What a rate per 100,000 people from this series' counts is not, citing the declaration, or None.

    From declarations only, never from the label's words: the catalog's not_a_human_case_count (animals), the
    contract's notIncidence on the condition column (NNDSS: C. auris screening, colonisation found by screening),
    The rate is still worked out when asked; this is the note beside it (ADR 0018). A count of one published group
    with no population of its own is group_only_reason's, not this note's.
    """
    notes: list[str] = []
    if why := not_a_human_count(ds, s):
        notes.append(
            f"not a rate of disease in people: '{s.label}' counts {why} (the catalog's not_a_human_case_count for "
            f"{ds.id}), so this is that count per 100,000 people"
        )
    if label := next((x for x in (s.condition, s.label) if ds.not_incidence(x)), None):
        notes.append(
            f"{ds.not_incidence_label(label)}: '{s.label}' counts {ds.not_incidence(label)} (the contract's "
            f"notIncidence for {ds.id})"
        )
    return "; ".join(notes) or None


def group_only_reason(s: Series) -> str | None:
    """Why a count of one published group (the series' count_of_group, such as women, or per_live_births) takes no
    rate here: no population of that group, or no live births, is loaded, and such a count divided by the whole
    population would understate its rate. The publisher's own rate answers instead, where it has one (#816)."""
    if s.per_live_births:
        return (
            "infections passed from mother to child, which are rated per 100,000 live births, and no live births are "
            "loaded"
        )
    if s.count_of_group is None:
        return None
    return (
        f"cases in one group only ('{s.count_of_group}'), and no population of that group is loaded: a group's "
        "count divided by the whole population would understate its rate"
    )


def _all_births(matches: Sequence[tuple[Dataset, Series]]) -> bool:
    """Every series is rated per live births: get_rate shows their counts with no rate, after any rate the
    publisher gives."""
    return bool(matches) and all(s.per_live_births for _, s in matches)


def _all_group_only(condition: str, matches: Sequence[tuple[Dataset, Series]], fmt: Fmt) -> Out | None:
    """The refusal when every series the condition matches is a count of one group, so published.either answers
    with the publisher's own rate where there is one; None when any series takes a rate."""
    whys = [f"'{s.label}' counts {why}" for _, s in matches if (why := group_only_reason(s))]
    if len(whys) < len(matches):
        return None
    return message(
        f"No rate per 100,000 people is given for '{condition}': " + "; ".join(dict.fromkeys(whys)) + ".",
        fmt,
        refused="no_population_by_group",
        next_step="Use get_series to read the counts as published, or ask for the publisher's own rate per "
        "100,000 live births where it has one (describe_dataset says)."
        if _all_births(matches)
        else next_step_for("no_population_by_group"),
    )


def counterpart_series(ds: Dataset, s: Series) -> Series | None:
    """For a notIncidence series, the series of the label the contract's incidenceCounterpart names, read the same
    way (same metric), so its figure goes beside the qualified one; None when there is none."""
    other = ds.incidence_counterpart(s.condition) or ds.incidence_counterpart(s.label)
    if other is None:
        return None
    named = [c for c in ds.semantic.series if c.condition == other]
    found = named or (ds.condition_series(other) if other in ds.entry.conditions.labels else [])
    return next((c for c in found if c.metric == s.metric), None)


def _with_counterparts(matches: Sequence[tuple[Dataset, Series]]) -> list[tuple[Dataset, Series]]:
    """The matched series, then each notIncidence series' counterpart that isn't matched already."""
    out = list(matches)
    for ds, s in matches:
        c = counterpart_series(ds, s)
        if c is not None and not any(
            d.id == ds.id and x.label == c.label and x.metric == c.metric for d, x in out
        ):
            out.append((ds, c))
    return out


def _with_comparison_series(matches: Sequence[tuple[Dataset, Series]]) -> list[tuple[Dataset, Series]]:
    """The matched series, then each series the publisher points to instead of one of them (publisher_advice's
    beside) that isn't matched already."""
    out = list(matches)
    for ds, s in matches:
        c = beside_series(ds, s)
        if c is not None and not any(d.id == ds.id and x.label == c.label for d, x in out):
            out.append((ds, c))
    return out


def _beside_rate_rows(
    registry: Registry,
    engine: Engine,
    ds: Dataset,
    other: Series,
    places_years: Sequence[tuple[str, int]],
    observation: str,
    fmt: Fmt,
) -> tuple[list[list[Any]], list[str], Out | None]:
    """Rates of `other` for each place and year, as compare_rates rows, or a note if they couldn't be read.
    A busy engine is returned as a refusal; the comparison itself still stands if the beside figure fails."""
    try:
        beside = [
            r
            for place, y in places_years
            for r in _rate_rows(
                registry, engine, other.condition, [place], y, y, None, ds.id, counterparts=False
            )[0]
            if r.label == other.label and r.case_ds.id == ds.id and r.observation == observation
        ]
    except QueryRefused as e:
        if e.code == "busy":
            return [], [], refusal(e, fmt)
        return (
            [],
            [
                f"The rates for '{other.label}' that would go beside these couldn't be read ({plain(e)}); ask "
                f"get_rate for '{other.label}' to see them."
            ],
            None,
        )
    rows = [[f"rate per 100,000 of {r.label}: {r.place} {r.year}", *_rate_side_cells(r)] for r in beside]
    return rows, [], None


def _rate_side_cells(r: RateRow) -> list[Any]:
    """The estimate, interval, count, population, status and flags of one rate, as compare_rates prints them."""
    return [
        _sig(r.est.value) if r.est else None,
        _sig(r.est.lower) if r.est else None,
        _sig(r.est.upper) if r.est else None,
        r.cases,
        r.population,
        r.status,
        "; ".join(r.flags),
    ]


def _rate_reads(rows: Sequence[RateRow], matches: Sequence[tuple[Dataset, Series]]) -> list[Read]:
    """The series whose rates an answer shows, with the years each is shown for."""
    return [
        Read(ds, s, frozenset(years))
        for ds, s in matches
        if (years := {r.year for r in rows if r.case_ds.id == ds.id and r.label == s.label})
    ]


def _qualified_notes(matches: Sequence[tuple[Dataset, Series]]) -> list[str]:
    """For each matched series whose rate isn't one of disease incidence, the note saying so, citing the
    declaration, and where the incidence counterpart's figure is."""
    out: list[str] = []
    for ds, s in matches:
        if why := not_a_human_count(ds, s):
            out.append(
                f"A rate from '{s.label}' is not a rate of disease in people: it counts {why}, per 100,000 people "
                f"({ds.id} catalog, not_a_human_case_count)."
            )
        label = next((x for x in (s.condition, s.label) if ds.not_incidence(x)), None)
        if label is None:
            continue
        other = counterpart_series(ds, s)
        beside = f" The figure for '{other.label}' is beside it, on its own row." if other else ""
        out.append(
            f"A rate from '{s.label}' is labelled '{ds.not_incidence_label(label)}': its counts are "
            f"{ds.not_incidence(label)} ({ds.id} contract, notIncidence).{beside}"
        )
    return list(dict.fromkeys(out))


def _no_number_why(ds: Dataset, o: Obs) -> str:
    """Why a count has no number, in the publisher's words when its flag says (NNDSS '-': no reported cases)."""
    code = "" if o.flag is None else str(o.flag)
    meaning = dict(pair for col in ds.contract.columns for pair in col.flag_codes).get(code) if code else None
    return f"has no number (publisher flag '{code}' = {meaning})" if meaning else "suppressed or missing"


def _partial_population(place: str, year: int, n: int) -> str:
    """The note on a rate whose Census population is the sum of its reported values only."""
    return (
        f"the {place} population for {year} is the sum of the reported values only: {n} value"
        f"{'s' if n != 1 else ''} in it had no number in the source and are not counted (never as 0), so the "
        "population may be too low and this rate too high"
    )


def _partial_sum(o: Obs) -> str:
    """The note on a count that is the sum of its group's reported values only. Where some of the others carry the
    publisher's own suppression marker (e.g. Detroit's '<16'), the sum is a minimum, said as one (#543); only those
    are called suppressed, and no range is guessed for them (hard rule 1)."""
    n = o.suppressed
    marker, marked = o.marked
    if marked and o.value is not None:
        rest = (
            f", and {n - marked} more had no number in the source for no stated reason" if n > marked else ""
        )
        return (
            f"at least {o.value:g}: the publisher shows {marked} value{'s' if marked != 1 else ''} as '{marker}' "
            f"(the contract's unreliableRule, publisher_suppressed){rest}; none is in the sum, so the true count "
            "is this or more"
        )
    return (
        f"the count is the sum of the reported values only: {n} value{'s' if n != 1 else ''} in it had no number "
        "in the source and are not counted (never as 0), so the count may be too low"
    )


# ---------------------------------------------------------------------------------- get_rate


@dataclass(frozen=True)
class RateRow:
    place: str
    year: int
    label: str
    cases: float | None
    population: float | None
    est: stats.Estimate | None
    status: str
    flags: list[str]
    case_ds: Dataset
    pop_ds: Dataset | None
    observation: str = "as_published"
    measure: str = "cases"  # what the count counts, as the series declares it (cases, deaths or hospitalized)
    unit_note: str | None = None  # when a cases series counts something else (isolates): unit_note
    part: str | None = None  # the contract's partialPlaces note when the count covers only part of the place
    # The people the rate divides by, where not everyone ("people aged 13 and over"); None: the whole population.
    pop_ages: str | None = None
    # With pop_ages: the whole population of the place and year, so a comparison can also set both sides against it.
    whole_population: float | None = None
    condition: str = ""  # the series' condition, whose condition caveats the answer carries
    breakdown: tuple[tuple[str, str], ...] = ()  # as on Obs


# The refusals that mean a source can't be read right now (publisher unreachable, a stale or damaged release or
# local copy, a check that didn't run, a busy or slow reader): only these leave one source out of an answer that
# others give. Any other refusal (too many rows, a contract rule this server can't read) is about the question or
# the contract, so it is the answer's own refusal, with its own next step; any other error is never hidden.
SOURCE_UNAVAILABLE = frozenset({
    "not_loaded", "not_covered", "publisher_unreachable", "publisher_bad_table", "live_models_stale", "quality_not_run", "no_snapshot", "lake_unverified",
    "private_store_refused", "private_store_token_refused", "private_store_unavailable", "private_store_left_out",
    "too_slow", "busy", "hub_unreachable", "hub_missing_file",
    "hub_hash_mismatch", "hub_bad_manifest", "contract_mismatch", "not_a_release", "no_release", "not_on_hub",
    "not_reproducible", "not_checked_yet", "hub_bad_build", "release_not_found",
})  # fmt: skip


def left_out_note(title: str, e: QueryRefused, *, answered: bool = True) -> str:
    """Why one source was left out, in plain words: of an answer others give (answered), or beside a refusal."""
    text = plain(e)
    # A step the refusal carries apart from its message (a publisher's own page)
    # is printed after it, as tools.failure_note does; a code's generic step is already in the message's words.
    step = e.next_step if e.next_step != next_step_for(e.code) and e.next_step not in text else ""
    tail = f" {NEXT_STEP_HEADING} {step}" if step else ""
    if e.code in (
        "not_loaded",
        "not_covered",
    ):  # its own sentence says it all: nothing went wrong to speak of
        return f"{title} isn't in this answer. {text}{tail}" if answered else f"{title}: {text}{tail}"
    if not answered:
        return f"{title} couldn't be read just now: {text}{tail}"
    return f"{title} was left out of this answer because it couldn't be read just now: {text}{tail}"


class Unread:
    """The sources a question matched that could not be read just now (SOURCE_UNAVAILABLE), each with the plain
    reason: one such source never sinks an answer another source gives."""

    def __init__(self) -> None:
        self.why: dict[str, str] = {}
        self.refused: dict[str, str] = {}  # the same, worded for a refusal (sentences)
        self.first: QueryRefused | None = None

    def add(self, ds: Dataset, e: QueryRefused) -> None:
        """Keep a source that can't be read just now; re-raise any other refusal, which is the answer's own."""
        if e.code not in SOURCE_UNAVAILABLE:
            raise e
        self.first = self.first or e  # the refusal to give when no source answers: the first one
        self.why.setdefault(ds.id, left_out_note(f"{ds.entry.title} ({ds.id})", e))
        self.refused.setdefault(ds.id, left_out_note(f"{ds.entry.title} ({ds.id})", e, answered=False))

    def tell(self, to: Unread | None) -> None:
        """Add what couldn't be read here to the answer's own list; with no list to add it to, refuse with it."""
        if to is None:
            if self.first is not None:
                raise self.first
            return
        to.first = to.first or self.first
        to.why = {**to.why, **self.why}
        to.refused = {**to.refused, **self.refused}

    def with_population(self, no_pop: Unread, needed: bool, used: Sequence[Dataset]) -> QueryRefused | None:
        """Add the populations that couldn't be read, when rates were asked for and there were counts to divide by
        them, and give the refusal that stands if nothing could be worked out: a count source's when no counts were
        read, else the population's."""
        if not used:
            return self.first
        if needed:
            no_pop.tell(self)
        return no_pop.first if needed else None

    def notes(self) -> list[str]:
        return list(self.why.values())

    def sentences(self) -> str:
        """The same notes, each its own sentence, for a refusal's text (after its main reason)."""
        return "".join(f" {w}" for w in self.refused.values())


def _not_found(locations: Sequence[str], found: set[str]) -> list[str]:
    """The places asked for that no series matched (a place one series lacks but another has is found)."""
    return [loc for loc in dict.fromkeys(locations) if loc not in found]


def _whole_area_notes(matches: Sequence[tuple[Dataset, Series]], missing: Sequence[str]) -> list[str]:
    """For the nation, when no series matched it: each series published only as one figure for a whole area,
    said plainly, so a physician asking for the nation sees why a nationwide figure isn't used for it."""
    missing = [loc for loc in missing if (p := geo.place(loc)) is not None and p.level == NATION_LEVEL]
    if not missing:
        return []
    return list(
        dict.fromkeys(
            f"{ds.id}: '{s.label}' is published as one figure for {s.place_coverage or "the publisher's whole area"}, "
            + (
                # The figure may be the nation's, but the publisher doesn't say so: say only that it isn't used as it.
                f"so {unconfirmed_clause(maybe, 'used')}. "
                if (maybe := split_unconfirmed([s], missing)[1])
                else f"which this server doesn't yet treat as {', '.join(missing)}, so it is not used for "
                f"{'it' if len(missing) == 1 else 'them'}. "
            )
            + "get_series shows that figure as published."
            for ds, s in matches
            if s.location_dimension is None
        )
    )


def _rate_rows(
    registry: Registry,
    engine: Engine,
    condition: str,
    locations: Sequence[str],
    year_start: int,
    year_end: int,
    unread: Unread | None = None,
    source_id: str | None = None,
    *,
    counterparts: bool = True,
) -> tuple[list[RateRow], list[str], list[Dataset]]:
    """Rows for every case series the condition matches, and, with `counterparts`, each notIncidence series'
    incidence counterpart (ADR 0018). A source that can't be read goes to `unread` (when given) and the others
    still answer; the second value is the places asked that no series matched."""
    cases = count_series(registry, condition, source_id=source_id)
    if counterparts:
        cases = _with_comparison_series(_with_counterparts(cases))
    # A population that can't be read is told only when there are counts it was needed for.
    no_pop = Unread()
    pop, pop_years = populations(
        engine, _population_series(registry), locations, year_start, year_end, unread=no_pop
    )
    failed: set[tuple[int, int | None]] = set()
    band_pops = _band_populations(registry, engine, cases, locations, year_start, year_end, unread, failed)
    covered: set[int] | None = None
    rows: list[RateRow] = []
    found: set[str] = set()
    used: list[Dataset] = []
    for ds, s in cases:
        got, miss = _read_or_note(engine, ds, s, locations, year_start, year_end, unread)
        found |= {loc for loc in locations if loc not in miss}
        rule = unreliable_rule(ds)
        if got:
            used.append(ds)
        for o in got:
            flags: list[str] = []
            denom, pds, pop_gaps, whole, pop_ages, ages_flag = _rate_population(pop, band_pops, failed, s, o)
            est = None
            part = partial_area(ds, s, o.raw_place)
            qualified = not_incidence_note(ds, s)
            if group_only := group_only_reason(s):
                flags.append(f"counts {group_only}, so no rate per 100,000 people")
            elif o.not_total:
                flags.append(f"{o.not_total}; no rate")
            elif o.value is None and o.suppressed:
                flags.append(
                    f"{o.suppressed} value{'s' if o.suppressed != 1 else ''} in this count suppressed or missing "
                    "in the source, and none of them has a number, so no count and no rate (it is not zero)"
                )
            elif o.value is None:
                flags.append(f"count {_no_number_why(ds, o)} in the source, so no rate (it is not zero)")
            elif not is_count(o.value):
                flags.append(
                    f"the source's count {o.value:g} is not a whole, non-negative number of cases, so no rate"
                )
            elif denom is None and no_pop.first is not None:
                flags.append("the Census population couldn't be read just now, so no rate")
            elif denom is None and o.year not in pop_years:
                if covered is None:  # the years outside the question: read once, only when a year is missing
                    covered = populations(engine, _population_series(registry), locations, None, None)[1]
                flags.append(
                    f"no Census population estimate for {o.year} (the Census estimates loaded here cover "
                    f"{_span(covered)}), so no rate"
                )
            elif denom is None:
                flags.append(f"no Census population for {o.place}, so no rate")
            elif denom <= 0:
                flags.append(f"the Census population for {o.place} in {o.year} is {denom:g}, so no rate")
            else:
                est = stats.crude_rate(_count(o.value, "a case count"), denom, PER)
                if qualified:
                    flags.insert(0, qualified)
                if part:
                    flags.append(
                        f"catchment area only: the count covers only part of {o.place} ({part}; the contract's "
                        f"partialPlaces for {ds.id}), so the {o.place} population overstates the denominator and "
                        "this rate may be too low"
                    )
                if ages_flag:
                    flags.append(ages_flag)
                if pop_gaps:
                    flags.append(_partial_population(o.place, o.year, pop_gaps))
                if rule and rule.applies(o.value, est):
                    flags.append(f"unreliable by the source's own rule: {rule.text}")
            if (
                o.value is not None and o.suppressed
            ):  # said with or without a rate: the count itself may be too low
                flags.append(_partial_sum(o))
            if o.flag:
                flags.append(f"source flag: {o.flag}")
            if changing := _change_flag(o.status, ds):
                flags.append(changing)
            if est is not None and _part_year(o.status):
                flags.append(
                    "this rate sets the cases, deaths or hospitalized patients counted so far against the whole "
                    "year's population, so it is not comparable with a whole year's rate"
                )
            rows.append(
                RateRow(
                    o.place,
                    o.year,
                    s.label,
                    o.value,
                    denom,
                    est,
                    o.status,
                    flags,
                    ds,
                    pds,
                    o.observation,
                    s.measure,
                    unit_note(ds, s),
                    part,
                    pop_ages,
                    whole,
                    s.condition,
                    o.breakdown,
                )
            )
            if pds is not None:
                used.append(pds)
    if rows:
        no_pop.tell(unread)
    return rows, _not_found(locations, found), used


def _restatement_notes(observations: Sequence[str]) -> list[str]:
    """When an answer holds a running total's two observations of the same year, what each is (ADR 0018)."""
    if RESTATEMENT not in observations:
        return []
    return [
        f"Each year can have two figures, each worked out on its own and never merged (the Kind of figure column): "
        f"{YEAR_END} is the year's own running total at its last week, and {RESTATEMENT} is the publisher's "
        "figure for the same year in the next year's table. Neither is called final: the publisher doesn't say "
        "they count the same cases, or why they differ (late reports, a change in how cases are counted, or "
        "something else), and the gap differs from year to year, so compare years using the same kind of figure."
    ]


def _not_cases_notes(
    labels: Sequence[tuple[str, str]], figure: Literal["crude", "age-adjusted", "count"] = "crude"
) -> list[str]:
    """For each (label, measure) in an answer whose series counts deaths or hospitalized patients: what its figure
    is, said plainly, so a column or method line that says "cases" is never read as incidence for it. figure is the
    kind of figure the answer gives: "crude" (get_rate, compare_rates, get_trend), "age-adjusted" (age_adjust) or
    "count" (check_signal, which compares counts and computes no rate)."""
    return list(
        dict.fromkeys(
            _NOT_CASES[figure][measure].format(label=label)
            for label, measure in labels
            if measure in _NOT_CASES[figure]
        )
    )


# What each count series that is not of cases gives, by the kind of figure an answer shows (_not_cases_notes).
_NOT_CASES = {
    "crude": {
        "deaths": "'{label}' counts deaths, not cases, so its rate is a crude death rate (deaths per 100,000 "
        "people), not a case rate.",
        "hospitalized": "'{label}' counts only the patients who were hospitalized, so its rate is a crude rate of "
        "hospitalized patients per 100,000 people, not a case rate or an admission rate.",
    },
    "age-adjusted": {
        "deaths": "'{label}' counts deaths, not cases, so both its rates, age-adjusted and crude, are death rates "
        "(deaths per 100,000 people), not case rates.",
        "hospitalized": "'{label}' counts only the patients who were hospitalized, so both its rates, age-adjusted "
        "and crude, are rates of hospitalized patients per 100,000 people, not case rates or admission rates.",
    },
    "count": {
        "deaths": "'{label}' counts deaths, not cases, so the reports a flag is about are deaths: more (or fewer) "
        "deaths than usual for these weeks, not more (or fewer) cases.",
        "hospitalized": "'{label}' counts only the patients who were hospitalized, so the reports a flag is about "
        "are hospitalized patients: more (or fewer) hospitalized patients than usual for these weeks, not more (or "
        "fewer) cases or admissions.",
    },
}


# What a count series counts, in the words a refusal uses (_counts_of).
_COUNT_NOUN = {
    "cases": "case counts",
    "deaths": "counts of deaths",
    "hospitalized": "counts of hospitalized patients",
}


def _counts_of(measures: Iterable[str]) -> str:
    """The counts a refusal names, from the measures of the series it is about: "case counts" for
    cases only, "counts of deaths" or "counts of hospitalized patients" for one of those, and "counts of cases,
    deaths or hospitalized patients" when the series differ or none is known, so a deaths series is never
    described as case counts."""
    nouns = {_COUNT_NOUN[m] for m in measures if m in _COUNT_NOUN}
    return nouns.pop() if len(nouns) == 1 else "counts of cases, deaths or hospitalized patients"


def unit_note(ds: Dataset, s: Series) -> str | None:
    """For a cases series whose metric reads a measure with a declared unit other than cases (BEAM: isolates), one
    line saying its rate is per that unit, not a case rate, with the measure's own description; else None. From the
    semantic model's declarations only, never from the label's words."""
    if s.measure != "cases":
        return None
    m = ds.semantic.measure(ds.semantic.metric(s.metric).measure)
    unit = m.unit.strip()
    if not unit or "case" in unit:
        return None
    what = f" ({m.description.strip().rstrip('.')})" if m.description.strip() else ""
    return (
        f"'{s.label}' counts {unit}, not cases{what}, so its rate is {unit} per 100,000 people, not a case rate. "
        f"describe_dataset and list_caveats for {ds.id} say how they relate to cases."
    )


def _rule_notes(datasets: Sequence[Dataset]) -> list[str]:
    notes = []
    for ds in _unique(datasets):
        if not any(s.measure == "cases" for s in ds.semantic.series):
            continue
        rule = unreliable_rule(ds)
        notes.append(
            f"{ds.id}: unreliable rates are flagged by the source's own rule: {rule.text}"
            if rule
            else f"{ds.id}: no rate worked out here is flagged as unreliable "
            f"({ds.contract.unreliable.description}), so none is flagged; with small counts read the interval, "
            "which is wide."
        )
    return notes


def _rate_gap_notes(
    engine: Engine,
    matches: Sequence[tuple[Dataset, Series]],
    rows: Sequence[RateRow],
    locations: Sequence[str],
    year: int,
    year_end: int | None,
    unmatched: Sequence[str],
) -> list[str]:
    series = {(ds.id, s.label): s for ds, s in _with_comparison_series(_with_counterparts(list(matches)))}
    read = [
        (r.case_ds, series[(r.case_ds.id, r.label)], r.place, r.year)
        for r in rows
        if (r.case_ds.id, r.label) in series
    ]
    no_rows = {(ds.id, place) for ds, _, _, _ in read for place in unmatched}
    last = year if year_end is None else year_end
    return missing_year_notes(engine, read, locations, year, last, unmatched=no_rows)


def _rate_matches(
    registry: Registry, condition: str, source_id: str | None, fmt: Fmt
) -> tuple[list[tuple[Dataset, Series]], Out | None]:
    """The count series a rate or rate comparison divides, or why there is none to."""
    if not _population_series(registry):
        return [], _no_population(fmt)
    matches = count_series(registry, condition, source_id=source_id)
    if not matches:
        return [], _unknown(
            registry, condition, "counts of cases, deaths or hospitalized patients", fmt, source_id
        )
    return matches, None


def _get_rate_counts(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    year: int,
    locations: Sequence[str] = (),
    year_end: int | None = None,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    matches, declined = _rate_matches(registry, condition, source_id, fmt)
    if declined is not None:
        return declined
    if not _all_births(matches) and (only := _all_group_only(condition, matches, fmt)) is not None:
        return only
    unread = Unread()
    try:
        rows, unmatched, used = _rate_rows(
            registry,
            engine,
            condition,
            locations,
            year,
            year if year_end is None else year_end,
            unread,
            source_id,
        )
        notes = spelling_notes([r.label for r in rows]) + _source_notes(engine, used, _conditions(rows))
    except QueryRefused as e:
        return refusal(e, fmt)
    if not rows and unread.first is not None:
        return refusal(unread.first, fmt)  # the only sources that could answer couldn't be read
    # `cases` is the count the rate is worked out from; `measure` says what it counts (cases, deaths or hospitalized).
    cols = ["location", "year", "condition", "measure", "cases", "population", "rate_per_100k", "lower_95",
            "upper_95", "period_status", "flags", "case_source", "population_source", "observation_type"]  # fmt: skip
    table = [
        [r.place, r.year, r.label, r.measure, r.cases, r.population, _sig(r.est.value) if r.est else None,
         _sig(r.est.lower) if r.est else None, _sig(r.est.upper) if r.est else None, r.status,
         "; ".join(r.flags), r.case_ds.id, r.pop_ds.id if r.pop_ds else "", r.observation]
        for r in rows
    ]  # fmt: skip
    out_notes = [
        *named_advice_notes(
            registry,
            engine,
            condition,
            _rate_reads(rows, _with_comparison_series(_with_counterparts(matches))),
            shown_uses({r.year for r in rows}),
        ),
        "Method: crude rate = count / Census July 1 population x 100,000, with the exact Poisson (Garwood) 95% "
        "interval for the count divided by the population. The count is in the cases column; the measure column "
        "says whether it counts cases, deaths or hospitalized patients."
        + _own_count([r.case_ds for r in rows]),
        "What this can't say: the interval covers chance variation in the count only, not error in the population "
        "estimate. " + _CANT_SAY_SURVEILLANCE + " " + CRUDE_WARNING,
        *_rule_notes([r.case_ds for r in rows]),
        *_qualified_notes(matches),
        *_restatement_notes([r.observation for r in rows]),
        *_not_cases_notes([(r.label, r.measure) for r in rows]),
        *dict.fromkeys(n for r in rows if (n := r.unit_note)),
        *same_figure_notes(matches, _rate_figures(rows)),
    ]
    if unmatched:
        out_notes.append(f"No rows for: {', '.join(unmatched)}.")
        out_notes += _whole_area_notes(matches, unmatched)
    out_notes += _rate_gap_notes(engine, matches, rows, locations, year, year_end, unmatched)
    if not rows:
        when = str(year) if year_end in (None, year) else f"{year}-{year_end}"
        out_notes.append(
            f"No counts of cases, deaths or hospitalized patients for '{condition}' in {when} for the places asked."
        )
        out_notes += _other_labels(registry, matches)
    out_notes[0:0] = unread.notes()
    return _computed(
        cols,
        table,
        out_notes + notes,
        "computed here: crude rate per 100,000 = count / Census July 1 population x 100,000, with an exact Poisson "
        "(Garwood) 95% interval; count and population as published",
    )


# ---------------------------------------------------------------------------------- compare_rates


def _rate_figures(rows: Sequence[RateRow]) -> dict[tuple[str, str], Figures]:
    """Each series' counts as read, for figures two tables print (#882)."""
    out: dict[tuple[str, str], dict[tuple[object, ...], float | None]] = {}
    for r in rows:
        out.setdefault((r.case_ds.id, r.label), {})[(r.place, r.year, r.observation)] = r.cases
    return dict(out)


def _compared_once(
    matches: Sequence[tuple[Dataset, Series]], a_rows: list[RateRow], b_rows: list[RateRow]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[RateRow], list[RateRow]]:
    """(series left to compare, series set aside, each side's rows). Series that declare they print one figure
    (#882), and whose rows read the same counts here, are that figure once: compared from the first, never set
    against each other or refused as two counts."""
    found = sorted({(r.case_ds.id, r.label) for r in a_rows + b_rows})
    by_key = {(ds.id, s.label): (ds, s) for ds, s in matches}

    def counts(key: tuple[str, str]) -> set[tuple[str, int, str, float | None]]:
        rows = a_rows + b_rows
        return {(r.place, r.year, r.observation, r.cases) for r in rows if (r.case_ds.id, r.label) == key}

    once = [
        f
        for f in found[1:]
        if (same_figure(by_key[found[0]], f) or same_figure(by_key[f], found[0]))
        and counts(f) == counts(found[0])
    ]
    return (
        [f for f in found if f not in once],
        once,
        [r for r in a_rows if (r.case_ds.id, r.label) not in once],
        [r for r in b_rows if (r.case_ds.id, r.label) not in once],
    )


def _sides(
    a_rows: Sequence[RateRow], b_rows: Sequence[RateRow]
) -> list[tuple[str, tuple[tuple[str, str], ...], list[RateRow], list[RateRow]]]:
    """(kind of figure, breakdown, one side's rows with a rate, the other's) for each kind and breakdown."""
    both = [*a_rows, *b_rows]
    if not both:
        return []
    apart = _apart_dimensions(
        both[0].case_ds, (((r.place, r.year, r.observation), r.breakdown) for r in both)
    )
    keys = dict.fromkeys((r.observation, _apart_key(r.breakdown, apart)) for r in both)
    out = []
    for obs, key in keys:
        a, b = (
            [r for r in side if r.est and r.observation == obs and _apart_key(r.breakdown, apart) == key]
            for side in (a_rows, b_rows)
        )
        out.append((obs, key, a, b))
    return out


def _one_figure(rows: Sequence[RateRow]) -> RateRow | None:
    """The one figure these rows are, or None where there are none, or several that nothing printed tells apart."""
    return rows[0] if len({(r.cases, r.population) for r in rows}) == 1 else None


def _comparison_pairs(a_rows: Sequence[RateRow], b_rows: Sequence[RateRow]) -> list[tuple[RateRow, RateRow]]:
    """One comparison per kind of figure present on both sides (a running total's year-end figure and next year's
    restatement of it), each on its own: a ratio never sets one kind against the other. Figures for one side that
    differ by a breakdown (a label in two views) are each compared with the other side's figure of the same
    breakdown, never the first of them (#548). Where the two figures of a pair carry different breakdown values,
    each is named by them."""
    pairs = []
    for _, key, a_side, b_side in _sides(a_rows, b_rows):
        a, b = _one_figure(a_side), _one_figure(b_side)
        if a is None or b is None:
            continue
        differ = _differing(a.case_ds, (a.breakdown, b.breakdown))
        pairs.append(
            (
                replace(a, breakdown=(*key, *_apart_key(a.breakdown, differ - {n for n, _ in key}))),
                replace(b, breakdown=(*key, *_apart_key(b.breakdown, differ - {n for n, _ in key}))),
            )
        )
    return pairs


def _no_pair_reason(
    a_rows: Sequence[RateRow], b_rows: Sequence[RateRow], a_side: tuple[str, int], b_side: tuple[str, int]
) -> str:
    """Why two sides that both have a rate are not compared: different kinds of figure, breakdowns that don't match,
    or several figures that nothing tells apart."""
    sides = _sides(a_rows, b_rows)
    named = [f"{place} in {year}" for place, year in (a_side, b_side)]
    if any(len({(r.cases, r.population) for r in side}) > 1 for _, _, a, b in sides for side in (a, b)):
        return (
            "one side has more than one figure for the same place and year, and nothing the publisher prints tells "
            "them apart"
        )
    kinds = [list(dict.fromkeys(r.observation for r in rows if r.est)) for rows in (a_rows, b_rows)]
    if not set(kinds[0]) & set(kinds[1]):
        return (
            f"{named[0]} has a rate only as {', '.join(kinds[0])} and {named[1]} only as {', '.join(kinds[1])}, "
            "and a comparison uses the same kind of figure on both sides"
        )
    held = [
        " and ".join(dict.fromkeys(_words(key) or "no breakdown" for _, key, a, b in sides if (a, b)[i]))
        for i in (0, 1)
    ]
    return (
        f"{named[0]} is held only as {held[0]} and {named[1]} only as {held[1]}, and a comparison uses the same "
        "breakdown on both sides"
    )


def _differing_notes(pairs: Sequence[tuple[RateRow, RateRow]]) -> list[str]:
    """Said where the two figures compared carry different breakdown values."""
    return list(
        dict.fromkeys(
            f"The two sides are not the same breakdown in the publisher's table ({a.place} {a.year}: "
            f"{_words(a.breakdown)}; {b.place} {b.year}: {_words(b.breakdown)}), so part of any difference may be "
            "that, not the disease."
            for a, b in pairs
            if a.breakdown != b.breakdown
        )
    )


def _named_apart(a: RateRow, b: RateRow) -> tuple[RateRow, RateRow]:
    """The two sides with the breakdown that set them apart named beside each place."""
    return replace(a, place=a.place + _told(a.breakdown)), replace(b, place=b.place + _told(b.breakdown))


def _figure_notes(a: RateRow, once: Sequence[tuple[str, str]]) -> list[str]:
    """What a comparison says of its series: one figure printed twice (#882)."""
    return [
        f"'{a.label}' ({a.case_ds.id}) and '{label}' ({ds_id}) are one figure printed in two tables, so the "
        f"comparison is made once, from {a.case_ds.id}."
        for ds_id, label in once
    ]


def _compare_rates_counts(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    other_location: str | None = None,
    other_year: int | None = None,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    loc_b = other_location or location
    year_b = other_year if other_year is not None else year
    if _place_name(loc_b) == _place_name(location) and year_b == year:
        return message(
            "Say what to compare with: another place (other_location) or another year (other_year).",
            fmt,
            refused="nothing_to_compare",
        )
    matches, declined = _rate_matches(registry, condition, source_id, fmt)
    if declined is not None:
        return declined
    if (only := _all_group_only(condition, matches, fmt)) is not None:
        return only
    unread = Unread()
    try:
        a_rows, _, used_a = _rate_rows(
            registry, engine, condition, [location], year, year, unread, source_id, counterparts=False
        )
        b_rows, _, used_b = _rate_rows(
            registry, engine, condition, [loc_b], year_b, year_b, unread, source_id, counterparts=False
        )
        notes = unread.notes() + _source_notes(engine, used_a + used_b, _conditions(a_rows + b_rows))
    except QueryRefused as e:
        return refusal(e, fmt)
    if not (a_rows or b_rows) and unread.first is not None:
        return refusal(unread.first, fmt)  # the only sources that could answer couldn't be read
    asked_uses = compared_uses([_place_name(location), _place_name(loc_b)], [year, year_b])
    # Both sides come from one series (same source and label), so a ratio never mixes two kinds of count.
    found, once, a_rows, b_rows = _compared_once(matches, a_rows, b_rows)
    if len(found) > 1:
        return message(
            f"'{condition}' matches more than one series ("
            + "; ".join(f"{label} from {ds_id}" for ds_id, label in found)
            + "), and a comparison has to use the same one on both sides. Ask again with the full name of one "
            "of them as the condition.",
            fmt,
            refused="ambiguous_condition",
            next_step=(
                "Ask again with source_id set to one of "
                + ", ".join(dict.fromkeys(ds_id for ds_id, _ in found))
                + " (each source's series of this condition is its own), or with the full name of one series."
            )
            if len({ds_id for ds_id, _ in found}) > 1
            else None,
        )
    pairs = _comparison_pairs(a_rows, b_rows)
    if not pairs:
        # Nothing to divide: the closest data held comes back instead of a refusal, each row with why it has no
        # rate, and the question to ask next (ADR 0018, #283).
        kinds_a = list(dict.fromkeys(r.observation for r in a_rows if r.est))
        kinds_b = list(dict.fromkeys(r.observation for r in b_rows if r.est))
        if kinds_a and kinds_b:
            # Both sides have a rate, but none that can be set against the other.
            reason = _no_pair_reason(a_rows, b_rows, (location, year), (loc_b, year_b))
        else:
            side, missing = ((location, year), a_rows) if not kinds_a else ((loc_b, year_b), b_rows)
            why = "; ".join(missing[0].flags) if missing else "no count was found"
            reason = f"{side[0]} in {side[1]} has no rate ({why}), so there is nothing to divide on that side"
        cols = ["what", "estimate", "lower_95", "upper_95", "cases", "population", "period_status", "flags"]
        held: list[list[Any]] = []
        for (place, y), got in (((location, year), a_rows), ((loc_b, year_b), b_rows)):
            if not got:
                held.append([f"rate per 100,000: {place} {y}", None, None, None, None, None, "",
                             "no count was found in the loaded sources"])  # fmt: skip
            for r in got:
                kind = f" ({r.observation})" if r.observation != "as_published" else ""
                held.append([f"rate per 100,000: {r.place} {r.year}{kind}", *_rate_side_cells(r)])
        first = (a_rows + b_rows)[:1]
        notes = [
            *named_advice_notes(registry, engine, condition, _rate_reads(a_rows + b_rows, matches), asked_uses),
            f"No rate ratio or difference is worked out: {reason}. The rows above are what the loaded sources hold "
            "for each side.",
            "Next question: ask get_rate or get_series for the years and places that have both a count and a "
            "population, or compare with another year (other_year) or place (other_location).",
            *_qualified_notes([(ds, sr) for r in first for ds, sr in matches
                               if ds.id == r.case_ds.id and sr.label == r.label][:1]),
            *_not_cases_notes([(r.label, r.measure) for r in first]),
            *notes,
        ]  # fmt: skip
        return _computed(
            cols, held, notes, "computed here: crude rates where there is a count and a population"
        )
    cols = ["what", "estimate", "lower_95", "upper_95", "cases", "population", "period_status", "flags"]
    table: list[list[Any]] = []
    like_for_like = False
    for a, b in pairs:
        table += _comparison_rows(*_named_apart(a, b), len({x.observation for x, _ in pairs}) > 1)
        # Divided by different populations (people aged 13 and over on one side, everyone on the other): the same
        # comparison with both counts over the whole population, beside it (ADR 0018).
        if a.pop_ages != b.pop_ages and (wa := _on_whole_population(a)) and (wb := _on_whole_population(b)):
            table += _comparison_rows(
                *_named_apart(wa, wb),
                len({x.observation for x, _ in pairs}) > 1,
                " (both on the whole population)",
            )
            like_for_like = True
    a, b = pairs[0]
    qualified = [(ds, sr) for ds, sr in matches if ds.id == a.case_ds.id and sr.label == a.label]
    side_notes: list[str] = []
    beside_shown: list[str] = []
    for ds, sr in qualified[:1]:
        sides = ((location, year), (loc_b, year_b))
        for other in (counterpart_series(ds, sr), beside_series(ds, sr)):
            if other is None:
                continue
            # The counterpart's or the comparison series' rates beside the qualified ones (ADR 0018). Same source
            # only, so another source with the same condition can't stop this.
            rows, failed, refused = _beside_rate_rows(registry, engine, ds, other, sides, a.observation, fmt)
            if refused is not None:
                return refused
            table += rows
            beside_shown += [other.label] if rows else []
            side_notes += failed
    out_notes = [
        *named_advice_notes(
            registry,
            engine,
            condition,
            _rate_reads([a, b], qualified[:1]),
            asked_uses,
            together=True,
            beside=beside_shown,
        ),
        "Method: the rate ratio's 95% interval uses the log method on the two Poisson case counts (standard error "
        "sqrt(1/a + 1/b)), or the exact conditional (Clopper-Pearson) interval when either group has fewer than 5 "
        "cases; the rate difference's uses a normal approximation to the Poisson variances and is not given "
        "below 5 cases in a group." + _own_count([a.case_ds]),
        "What this can't say: an interval that excludes 1 (ratio) or 0 (difference) means chance alone is an "
        "unlikely explanation, not that risk differs. " + _CANT_SAY_SURVEILLANCE + " " + CRUDE_WARNING,
        *_rule_notes([a.case_ds]),
        *_restatement_notes([x.observation for pair in pairs for x in pair]),
        *_not_cases_notes([(a.label, a.measure)]),
        *(n for n in [a.unit_note] if n),
        *_qualified_notes(qualified[:1]),
        *side_notes,
        *dict.fromkeys(
            f"The two rates are divided by different populations ({x.place} {x.year}: "
            f"{x.pop_ages or 'the whole population'}; {y.place} {y.year}: {y.pop_ages or 'the whole population'}), "
            "so the ratio and difference partly reflect the denominators, not only the disease. "
            + (
                "The rows marked 'both on the whole population' set both counts against the whole population: "
                "the same denominator on both sides, and rates lower than the rates among the ages the count "
                "covers. "
                if like_for_like
                else ""
            )
            + "Compare years or places where both have a population of the ages the count covers."
            for x, y in pairs
            if x.pop_ages != y.pop_ages
        ),
    ]
    out_notes += [*_figure_notes(a, once), *_differing_notes(pairs)]
    if a.year != b.year:
        try:
            defs = case_definition_years(a.case_ds, _series_condition(a.case_ds, a.label))
        except QueryRefused as e:
            return refusal(e, fmt)
        changes = [y for y, _ in defs if min(a.year, b.year) < y <= max(a.year, b.year)]
        if changes:
            out_notes.insert(0, f"The case definition changed in {', '.join(map(str, changes))}, between the two "
                             "years compared: part of any difference may be the definition, not the disease. In the "
                             f"publisher's words: {definition_change_words([c for c in defs if c[0] in changes])}")  # fmt: skip
        elif not defs:
            out_notes[0:0] = _open_definition_notes(a.case_ds, sorted({a.year, b.year}))
    changing = {_change_flag(x.status, x.case_ds) for pair in pairs for x in pair} - {""}
    out_notes += [_CHANGE_NOTES[flag] for flag in sorted(changing)]
    out_notes += [
        f"{place} {yr} covers only part of the year ({status}): its rate, and the ratio and difference beside "
        "it, set a part year's count against a whole year's population."
        for place, yr, status in dict.fromkeys((x.place, x.year, x.status) for pair in pairs for x in pair)
        if _part_year(status)
    ]
    return _computed(
        cols,
        table,
        out_notes + notes,
        "computed here: rates, rate ratio and rate difference with 95% intervals (method in the notes)",
    )


def _on_whole_population(r: RateRow) -> RateRow | None:
    """A rate row with its count over the whole population: itself when it already is, None when that population
    isn't loaded. For a comparison whose two rates were divided by different populations."""
    if r.pop_ages is None:
        return r
    if r.whole_population is None or r.whole_population <= 0:
        return None
    return replace(
        r,
        population=r.whole_population,
        est=stats.crude_rate(_count(r.cases, "a case count"), r.whole_population, PER),
        pop_ages=None,
        whole_population=None,
        flags=[
            f"the count is of {r.pop_ages}, divided here by the whole population, as the other side's is"
            if f == _ages_matched(r.pop_ages)
            else f
            for f in r.flags
        ],
    )


def _comparison_rows(a: RateRow, b: RateRow, named: bool, basis: str = "") -> list[list[Any]]:
    """The two rates, their ratio and their difference; `named` adds which kind of figure the pair is, and `basis`
    what both were divided by, when it is not each one's own denominator."""
    kind = (f" ({a.observation})" if named else "") + basis
    name_a, name_b = f"{a.place} {a.year}{kind}", f"{b.place} {b.year}{kind}"
    # a and b were chosen for having a rate, so both have a whole count and a positive population.
    ca, cb = _count(a.cases, "a case count"), _count(b.cases, "a case count")
    pa, pb = float(a.population or 0), float(b.population or 0)
    if pa <= 0 or pb <= 0:  # pragma: no cover - a rate needs a positive population
        raise QueryRefused("no_denominator", "A population is missing, so the comparison can't be made.")
    rd = stats.rate_difference(ca, pa, cb, pb, PER)
    table: list[list[Any]] = []
    for r, nm in ((a, name_a), (b, name_b)):
        est = r.est
        if est is None:  # pragma: no cover - a and b were chosen for having a rate
            continue
        table.append([f"rate per 100,000: {nm}", _sig(est.value), _sig(est.lower), _sig(est.upper),
                      r.cases, r.population, r.status, "; ".join(r.flags)])  # fmt: skip
    small = min(ca, cb) < stats.SMALL_COUNT
    # A rate whose count covers only part of its place (partialPlaces) carries that into the ratio and the
    # difference, so each says so on its own row (ADR 0018).
    biased = "; ".join(
        f"{r.place}'s count covers only part of the place ({r.part}; the contract's partialPlaces for "
        f"{r.case_ds.id}), so its rate may be too low and this comparison is biased by it"
        for r in (a, b)
        if r.part
    )

    def with_bias(text: str) -> str:
        return "; ".join(t for t in (text, biased) if t)

    rr_label = f"rate ratio ({name_a} / {name_b})"
    if cb == 0:
        table.append([rr_label, None, None, None, "", "", "",
                      f"not computed: {name_b} has no cases, so the ratio has no upper limit"])  # fmt: skip
    else:
        rr = stats.rate_ratio_exact(ca, pa, cb, pb) if small else stats.rate_ratio(ca, pa, cb, pb)
        how = "exact conditional interval (fewer than 5 cases in a group)" if small else ""
        table.append([rr_label, _sig(rr.value), _sig(rr.lower), _sig(rr.upper), "", "", "", with_bias(how)])  # fmt: skip
    rd_label = f"rate difference per 100,000 ({name_a} - {name_b})"
    if small:
        table.append([rd_label, _sig(rd.value), None, None, "", "", "",
                      with_bias("no interval: with fewer than 5 cases in a group the normal approximation is not "
                                "trustworthy; use the rate ratio's exact interval")])  # fmt: skip
    else:
        table.append([rd_label, _sig(rd.value), _sig(rd.lower), _sig(rd.upper), "", "", "", with_bias("")])  # fmt: skip
    return table


def _series_condition(ds: Dataset, label: str) -> str:
    return next((s.condition for s in ds.semantic.series if s.label == label), label)


# ---------------------------------------------------------------------------------- get_trend


def _span(years: set[int]) -> str:
    return f"{min(years)}-{max(years)}" if years else "no years (no population source is loaded)"


def _places_and_years(missing: Mapping[str, Mapping[str, None]]) -> str:
    """Each place once, with its years in order, however many series were tried for it."""
    return "; ".join(f"{place} in {', '.join(sorted(years))}" for place, years in missing.items())


def _segments(years: Sequence[int], changes: Sequence[tuple[int, str]]) -> list[tuple[int | None, list[int]]]:
    """Split years where the case definition changed: [(effective year or None, years in that segment)]."""
    starts = [y for y, _ in changes]
    out: dict[int | None, list[int]] = {}
    for y in sorted(years):
        eff = max((s for s in starts if s <= y), default=None)
        out.setdefault(eff, []).append(y)
    return list(out.items())


@dataclass(frozen=True)
class _TrendRow:
    """What a fitted row of get_trend says besides its fit."""

    ds: Dataset
    series: Series
    fit_text: str
    definition_from: int | str
    observation: str
    told: str = ""  # the breakdown that sets this series apart, named beside its place (#548)

    def fit(self, pts: Sequence[Obs], denoms: Sequence[float] | None, left_out: Sequence[str]) -> list[Any]:
        fit = stats.poisson_trend(
            [o.year for o in pts], [float(_count(o.value, f"the {o.year} count")) for o in pts], denoms
        )
        return [
            pts[0].place + self.told, self.series.label, f"{min(o.year for o in pts)}-{max(o.year for o in pts)}", len(pts),
            _sig(fit.apc), _sig(fit.lower), _sig(fit.upper), self.fit_text, self.definition_from,
            "; ".join(left_out), _sig(fit.dispersion, 3), self.ds.id, self.observation,
        ]  # fmt: skip


def _fits(
    engine: Engine,
    row: _TrendRow,
    pts: Sequence[Obs],
    denoms: Sequence[float] | None,
    left_out: Sequence[str],
) -> tuple[list[list[Any]], list[str]]:
    """The fit through every whole year, then, where the publisher advises against putting some of those years in a
    trend, the same fit without them, beside it (hard rule 2). When the years left can't be fitted the first fit
    stands alone, and a note says why."""
    rows = [row.fit(pts, denoms, left_out)]
    skip = years_out_of_trends(engine, row.ds, row.series, [o.year for o in pts])
    keep = [i for i, o in enumerate(pts) if o.year not in skip]
    if not skip:
        return rows, []
    try:
        rows.append(
            row.fit(
                [pts[i] for i in keep],
                None if denoms is None else [denoms[i] for i in keep],
                [without_years(skip), *left_out],
            )
        )
    except stats.StatsError as e:
        why = "fewer than 3 years are left" if len(keep) < 3 else f"in the years left, {e}"
        return rows, [
            f"'{row.series.label}', {pts[0].place}: {without_years(skip)} is not shown, because {why}."
        ]
    return rows, []


def _obs_figures(got: Sequence[Obs]) -> Figures:
    return {(o.place, o.year, o.observation): o.value for o in got}


def _trend_series(ds: Dataset, got: Sequence[Obs]) -> list[tuple[str, str, list[Obs]]]:
    """(observation, breakdown words, rows) for each series a trend fits on its own: one per kind of figure, and
    one per breakdown that keeps figures apart (#548)."""
    apart = _apart_dimensions(ds, (((o.place, o.year, o.observation), o.breakdown) for o in got))
    series: dict[tuple[str, tuple[tuple[str, str], ...]], list[Obs]] = {}
    for o in got:
        series.setdefault((o.observation, _apart_key(o.breakdown, apart)), []).append(o)
    return [(observation, _told(key), _one_a_year(rows)) for (observation, key), rows in series.items()]


def _one_a_year(rows: Sequence[Obs]) -> list[Obs]:
    """One row for each place and year. Where several hold different values and nothing tells them apart, the year
    is marked as not usable, so none of them is fitted or picked."""
    years: dict[tuple[str, int], list[Obs]] = {}
    for o in rows:
        years.setdefault((o.place, o.year), []).append(o)
    return [
        got[0]
        if len({o.value for o in got}) == 1
        else replace(got[0], not_total="more than one figure, and nothing printed tells them apart")
        for got in years.values()
    ]


def _mixed_notes(ds: Dataset, label: str, sub: Sequence[Obs]) -> list[str]:
    """Said where the years of one fit carry different breakdown values."""
    fitted = [o for o in sub if o.value is not None and not o.not_total]
    if not (differ := _differing(ds, (o.breakdown for o in fitted))):
        return []
    held = dict.fromkeys(_words(_apart_key(o.breakdown, differ)) for o in fitted)
    return [
        f"'{label}' ({ds.id}): the trend joins figures the publisher's table tells apart ({'; '.join(held)}), so "
        "part of the change may be that, not the disease."
    ]


def _left_out_of_rates(matches: Sequence[tuple[Dataset, Series]], on_rates: bool) -> list[str]:
    """Each series a trend in rates leaves out, with why and what to ask instead; none for a trend in counts."""
    if not on_rates:
        return []
    return list(
        dict.fromkeys(
            f"'{s.label}' counts {why}, so it has no trend in rates; ask again with fit_on=\"counts\"."
            for _, s in matches
            if (why := group_only_reason(s))
        )
    )


def _get_trend_counts(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year_start: int | None = None,
    year_end: int | None = None,
    include_provisional: bool = False,
    fit_on: Literal["rates", "counts"] = "rates",
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    """Annual percent change. fit_on="rates" (the default) needs a population for every year fitted and refuses
    otherwise; fit_on="counts" fits case counts and ignores population change. Never one in place of the other.

    A year still in progress (a running total so far, with no later table to say the year ended) is never
    fitted, whatever include_provisional says: it is not the whole year's count. Its count so far is shown as a
    row of its own. include_provisional is kept so older calls still work, and the answer says it adds nothing.
    """
    if fit_on not in ("rates", "counts"):
        return message('fit_on must be "rates" or "counts".', fmt, refused="bad_fit_on")
    matches = count_series(registry, condition, source_id=source_id)
    if not matches:
        return _unknown(
            registry, condition, "counts of cases, deaths or hospitalized patients", fmt, source_id
        )
    asked = matches
    fitted: list[Read] = []  # each fit's own years: what the publisher advises about a trend through them
    on_rates = fit_on == "rates"
    if on_rates:
        if (only := _all_group_only(condition, matches, fmt)) is not None:
            return only
        matches = [(ds, s) for ds, s in matches if not group_only_reason(s)]
    # A series the publisher advises against reading this way still gets a trend, and the series the publisher
    # points to instead is fitted beside it (ADR 0018, #623).
    matches = _with_comparison_series(matches)
    if on_rates:
        # A notIncidence series' incidence counterpart is fitted beside it (ADR 0018).
        matches = _with_counterparts(matches)
    fit_text = "rates (counts per Census population)" if on_rates else "counts (population change ignored)"
    cols = ["location", "condition", "years", "points_used", "annual_percent_change", "lower_95", "upper_95",
            "fit_on", "case_definition_from", "left_out", "dispersion", "source_id", "observation_type"]  # fmt: skip
    table: list[list[Any]] = []
    so_far: list[list[Any]] = []  # a year in progress: its count so far, shown as its own row, never fitted
    notes: list[str] = []
    undeclared: dict[
        str, tuple[Dataset, set[int]]
    ] = {}  # sources with no declared definition change: years read
    used: list[Dataset] = []
    conditions: dict[str, set[str]] = {}  # each source's conditions whose series answered
    too_few: list[str] = []
    years_read: list[tuple[Dataset, Series, str, object]] = []
    read: dict[tuple[str, str], Figures] = {}  # what each series gave, for figures two tables print (#882)
    no_denominator: dict[str, dict[str, None]] = {}  # each place, and its years with no population
    unread = Unread()
    try:
        no_pop = Unread()  # told only when there are counts it was needed for
        pop, pop_years = populations(
            engine, _population_series(registry), [location], year_start, year_end, unread=no_pop
        )
        failed: set[tuple[int, int | None]] = set()
        band_pops = _band_populations(
            registry, engine, matches, [location], year_start, year_end, unread, failed
        )
        for ds, s in matches:
            try:
                got, _ = read_series(engine, ds, s, [location], year_start, year_end)
            except QueryRefused as e:
                unread.add(ds, e)
                continue
            changes = case_definition_years(ds, s.condition) if got else []
            if not got:
                continue
            used.append(ds)
            conditions.setdefault(ds.id, set()).add(s.condition)
            read[(ds.id, s.label)] = _obs_figures(got)
            years_read += [(ds, s, o.place, o.year) for o in got]
            for observation, told, sub in _trend_series(ds, got):
                notes += _mixed_notes(ds, s.label + told, sub)
                for eff, years in _segments([o.year for o in sub], changes):
                    seg = [o for o in sub if o.year in years]
                    left_out = [f"{o.year} not the year's total ({o.not_total})" for o in seg if o.not_total]
                    left_out += [
                        f"{o.year} {_no_number_why(ds, o)}"
                        for o in seg
                        if o.value is None and not o.not_total
                    ]
                    left_out += [
                        f"{o.year} count is the sum of the reported values only ({o.suppressed} had no number)"
                        for o in seg
                        if o.value is not None and o.suppressed and not o.not_total
                    ]
                    partial = [
                        o for o in seg if o.value is not None and not o.not_total and _in_progress(o.status)
                    ]
                    left_out += [
                        f"{o.year} still in progress (its count so far is its own row)" for o in partial
                    ]
                    so_far += [
                        [o.place + told, s.label, str(o.year), 0, None, None, None, fit_text, eff if eff is not None else "",
                         f"count so far {o.value:g} ({o.status}): a year still in progress is not a whole year, so "
                         "it is never fitted", None, ds.id, observation]
                        for o in partial
                    ]  # fmt: skip
                    pts = [
                        o
                        for o in seg
                        if o.value is not None
                        and not o.suppressed
                        and not o.not_total
                        and not _in_progress(o.status)
                    ]
                    part = partial_area(ds, s, seg[0].raw_place)
                    if part and on_rates:
                        notes.append(
                            f"{ds.id}, catchment area only: the counts for {seg[0].place} cover only part of the "
                            f"place ({part}; the contract's partialPlaces), so the {seg[0].place} population "
                            "overstates the denominator; the trend assumes that part stays the same share of the "
                            "place."
                        )
                    elif part:
                        notes.append(
                            f"{ds.id}: the counts for {seg[0].place} cover only part of it ({part})."
                        )
                    span = f"{min(years)}-{max(years)}" + (
                        f" {observation}" if observation == RESTATEMENT else ""
                    )
                    if len(pts) < 3:
                        too_few.append(f"{span} ({len(pts)} usable year{'s' if len(pts) != 1 else ''})")
                        continue
                    # A count of some ages only is fitted on the population of those ages when every year fitted has
                    # one, else on the whole population for every year, said in a note: one fit never mixes the two.
                    src_pop = pop
                    ages_note: str | None = None
                    if s.ages is not None:
                        no_band = [
                            o.year
                            for o in pts
                            if _band_denominator(band_pops, s.ages, o.place, o.year) is None
                        ]
                        if not no_band:
                            src_pop = band_pops[s.ages.key]
                        ages_note = (
                            f"'{s.label}': rates are {_ages_matched(s.ages.words())}."
                            if not no_band
                            else f"'{s.label}': the count is of {s.ages.words()}, and "
                            f"{_no_band(s.ages, f'{pts[0].place} in ' + ', '.join(map(str, no_band)), failed)}, so the "
                            "fit uses the whole population for every year: its rates are lower than the rates "
                            f"among {s.ages.words()}. The trend itself is off only as far as the share of "
                            f"{s.ages.words()} changes over those years."
                        )
                    denoms = [src_pop.get((o.place, o.year), (None, None, 0))[0] for o in pts]
                    missing = [str(o.year) for o, d in zip(pts, denoms, strict=True) if d is None or d <= 0]
                    if on_rates and missing:
                        no_denominator.setdefault(pts[0].place, {}).update(dict.fromkeys(missing))
                        continue
                    if on_rates:
                        used += [src_pop[(o.place, o.year)][1] for o in pts[:1]]
                        short = [str(o.year) for o in pts if src_pop[(o.place, o.year)][2]]
                        if short:
                            notes.append(
                                f"The {pts[0].place} population for {', '.join(short)} is the sum of the reported "
                                "values only (some values had no number in the source and are not counted, never as "
                                "0), so it may be too low and those years' rates too high, which can bend the trend."
                            )
                        # Said only of a fit that ran, so the note never describes one that was skipped.
                        if ages_note is not None and ages_note not in notes:
                            notes.append(ages_note)
                    row = _TrendRow(ds, s, fit_text, eff if eff is not None else "", observation, told)
                    rows, not_shown = _fits(
                        engine, row, pts, [float(d or 0) for d in denoms] if on_rates else None, left_out
                    )
                    table += rows
                    notes += not_shown
                    fitted.append(Read(ds, s, frozenset(o.year for o in pts)))
                    notes += years_fitted_note(ds, s.label + told, pts[0].place, [o.year for o in pts])
            if changes:
                notes.append(
                    f"{ds.id}: the case definition changed in {', '.join(str(y) for y, _ in changes)}; the trend is "
                    "split there and the parts are never joined. In the publisher's words: "
                    f"{definition_change_words(changes)}"
                )
            elif contract_property(ds, "caseDefinitionYearsUnrecorded"):
                notes.append(_case_definition_note(ds, changes))
            else:
                undeclared.setdefault(ds.id, (ds, set()))[1].update(o.year for o in got)
        notes += _source_notes(engine, used, conditions)
        blocker = unread.with_population(no_pop, needed=on_rates, used=used)
    except stats.StatsError as e:
        return message(
            f"The trend can't be estimated from these counts: {e}. Use get_series to see the yearly values.",
            fmt,
            refused="no_trend",
        )
    except QueryRefused as e:
        return refusal(e, fmt)
    if not table and blocker is not None:
        return refusal(blocker, fmt)  # the only sources that could answer couldn't be read
    if no_denominator and not table:
        return message(
            "A trend in rates needs a Census population for every year fitted, and it is missing for: "
            f"{_places_and_years(no_denominator)}. Census estimates here cover "
            f'{_span(pop_years)}. Ask for years inside that range, or ask again with fit_on="counts" for a trend '
            "in case counts that ignores population change.",
            fmt,
            refused="no_denominator",
        )
    if not table:
        detail = "; ".join(too_few) or f"no yearly counts for {location}"
        whole_area = [] if used else _whole_area_notes(asked, [location])
        return message(
            f"A trend needs at least 3 usable years of counts, and there are not enough here ({detail})."
            + unread.sentences()
            + "".join(f" {n}" for n in whole_area)
            + (" A year still in progress is never fitted; use" if so_far else " Use")
            + " get_series to see the yearly values.",
            fmt,
            refused="too_few_points",
        )  # fmt: skip
    table += so_far
    notes += missing_year_notes(engine, years_read, [location], year_start, year_end)
    out_notes = [
        "Method: annual percent change from a log-linear Poisson regression of yearly counts (cases, deaths or "
        "hospitalized patients, as the measure column says) on year (with the Census population as an offset for a trend in rates). When the "
        "counts vary more than chance allows (dispersion above 1), the interval is quasi-Poisson: the standard "
        "error is scaled by the square root of the dispersion (Pearson chi-square / (n - 2), the dispersion "
        "column) and the interval uses Student's t on n - 2 degrees of freedom, which is much wider than 1.96 with "
        "few years (McCullagh and Nelder 1989); otherwise it is the Poisson Wald interval. The switch at a "
        "dispersion of 1 is deliberate: at or below 1 the Poisson variance is taken as known, above it the "
        "variance is estimated from the data. With few years the interval can therefore widen sharply when the "
        "dispersion only just passes 1, so read the dispersion column beside the interval."
        + _own_count(used),
        "What this can't say: it assumes a steady percent change each year, it is fragile over few years, and it "
        "can't separate a real change from changes in testing, reporting or awareness. "
        + _CANT_SAY_SURVEILLANCE
        + " "
        + CRUDE_WARNING,
    ]
    if so_far or include_provisional:
        out_notes.append(
            "A year still in progress (a running total so far, or a year whose figure covers only part of it) is never "
            "fitted: it is not the whole year's count. Its count so far is shown as its own row, with "
            "no percent change. Year-end running totals are used and stay provisional."
            + (
                " include_provisional no longer adds a year in progress to the fit."
                if include_provisional
                else ""
            )
        )
    out_notes[0:0] = named_advice_notes(
        registry, engine, condition, fitted, [YEARS, TREND], together=True
    ) + [n for ds, years in undeclared.values() for n in _undeclared_definition_notes(ds, sorted(years))]
    out_notes += _restatement_notes([str(r[-1]) for r in table])
    # A series shown only by its count so far is in no fit, and its figure still says how the words were read.
    counted = synonym_notes(registry, condition, [registry.get(str(r[-2])) for r in so_far])
    out_notes += [n for n in counted if n not in out_notes]
    out_notes += unread.notes()
    out_notes += _left_out_of_rates(asked, on_rates)
    if too_few:
        out_notes.append("Not fitted (fewer than 3 usable years): " + "; ".join(too_few) + ".")
    if no_denominator:
        out_notes.append(f"Not fitted (no population for every year): {_places_and_years(no_denominator)}.")
    if on_rates:
        out_notes += _qualified_notes(matches)
    out_notes += _not_cases_notes(
        [(str(r[1]), s.measure) for ds, s in matches for r in table if r[1] == s.label]
    )
    out_notes += list(
        dict.fromkeys(
            n for ds, s in matches if any(r[1] == s.label for r in table) and (n := unit_note(ds, s))
        )
    )
    out_notes += spelling_notes([str(r[1]) for r in table])
    out_notes += same_figure_notes(matches, read)
    if fit_on == "counts":
        out_notes.append(
            "This is a trend in case counts: population growth or decline is not taken into account, so part of "
            "any change can be the population, not the disease."
        )
    return _computed(
        cols,
        table,
        out_notes + notes,
        "computed here: annual percent change from a log-linear Poisson fit, with its 95% interval",
    )


# ---------------------------------------------------------------------------------- age_adjust

_AGE_NUM = re.compile(r"\d+")


def parse_age_group(label: str) -> tuple[int, int | None] | None:
    """(lowest, highest) completed years of age for labels like '<1', 'Under 1 year', '01-04 years', '85+'."""
    text = str(label).strip().lower().replace("–", "-")
    nums = [int(n) for n in _AGE_NUM.findall(text)]
    if text.startswith(("<", "under")) and nums == [1]:
        return (0, 0)
    if len(nums) == 1 and ("+" in text or "over" in text or "older" in text):
        return (nums[0], None)
    if len(nums) == 1 and re.fullmatch(r"\d+( years?)?", text):
        return (nums[0], nums[0])
    if len(nums) == 2 and "-" in text:
        return (nums[0], nums[1])
    return None


def _standard_for(
    groups: set[tuple[int, int | None]],
) -> tuple[str, dict[tuple[int, int | None], int]] | None:
    for name, table in (
        ("2000 US standard population, 11 age groups (NCHS Healthy People 2010 Statistical Notes no. 20, "
         "table 2, distribution #1)", stats.US2000_STD_11),
        ("2000 US standard population, 19 age groups (NCI SEER standard populations, Census P25-1130)",
         stats.US2000_STD_19),
    ):  # fmt: skip
        weights = {(lo, hi): w for lo, hi, w in table}
        if groups == set(weights):
            return name, weights
    return None


def _crude_rate_call(condition: str, year: int, location: str, source_id: str | None) -> str:
    """The get_rate call for the same figures, from the source named where one was."""
    named = f", source_id={source_id!r}" if source_id else ""
    return f"get_rate(condition={condition!r}, year={year}, locations=[{location!r}]{named})"


def _age_adjust_counts(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    case_series = count_series(registry, condition, kind="age", source_id=source_id)
    pop_series = [
        (d, s) for d in registry for s in d.semantic.series if s.measure == "population" and s.age_dimension
    ]
    if case_series and not pop_series:
        return _counts_by_age(
            registry, engine, case_series, condition, location, year, source_id, fmt, _NO_AGE_POP_SOURCE
        )
    if not case_series or not pop_series:
        # What the condition's count series count (deaths, say), so the refusal never calls them case counts.
        counts_of = _counts_of(
            s.measure for _, s in case_series or count_series(registry, condition, source_id=source_id)
        )
        missing = f"{counts_of} by age group" if not case_series else "population by age group"
        # Age groups a source publishes as its own figures (its declared breakdowns) are named, so the refusal
        # never says no source has age groups when one does.
        by_age = list(
            dict.fromkeys(
                f"{s.label} ({ds.id}): get_series with {BREAKDOWN_AGE_GROUP}"
                for ds, s in series_for(registry, condition)
                if any(b.by == BREAKDOWN_AGE_GROUP and b.applies_to(s) for b in ds.semantic.breakdowns)
            )
        )
        return message(
            f"An age-adjusted rate needs {counts_of} and population for the same age groups, and no loaded source "
            f"has {missing} for '{condition}' that can be matched to the standard population's age groups."
            + (" The publisher's own figures by age group are listed below." if by_age else ""),
            fmt,
            refused="no_age_groups",
            next_step="Use get_rate for the crude rate, and say in your write-up that it is not age-adjusted"
            + (
                "; or read the age groups the publisher gives with get_series and age_group."
                if by_age
                else "."
            ),
            nearest_served=by_age[:8],
        )
    (cds, cs) = case_series[0]
    try:
        c_rows, _ = read_series(engine, cds, cs, [location], year, year, [str(cs.age_dimension)])
    except QueryRefused as e:
        return refusal(e, fmt)
    if not c_rows:
        return message(
            f"No age-specific {_counts_of([cs.measure])} for '{condition}' in {location} in {year}.",
            fmt,
            refused="no_rows",
        )
    # The first population-by-age series that has the place asked (a state series, or the nation's). One that
    # can't be read here (not on the hub release, say) is passed over; when none answers, the counts are shown.
    p_rows: list[Obs] = []
    pop_refused: QueryRefused | None = None
    pds = pop_series[0][0]
    for pds, ps in pop_series:
        try:
            p_rows, _ = read_series(engine, pds, ps, [location], year, year, [str(ps.age_dimension)])
        except QueryRefused as e:
            pop_refused = pop_refused or e
            continue
        if p_rows:
            break
    if not p_rows:
        # The age groups may well match; what's missing is a population by age for this place or year. Name what
        # each population-by-age source covers, from its catalog entry.
        covered = "; ".join(
            dict.fromkeys(
                f"{d.entry.title}: {', '.join(d.entry.geography)}, {d.entry.years.start}"
                f"-{d.entry.years.end or 'present'}"
                for d, _ in pop_series
            )
        )
        why = AgeFallback(
            f"no population by age group is loaded for {location} in {year}",
            "no population by age group is loaded for this place and year",
            pop_refused.next_step if pop_refused is not None else None,
            (f"{pop_refused} " if pop_refused is not None else "")
            + f"The population by age this server lists covers: {covered}.",
        )
        return _counts_by_age(registry, engine, case_series, condition, location, year, source_id, fmt, why)
    try:
        notes = _source_notes(engine, [cds, pds], {cds.id: [cs.condition]})
    except QueryRefused as e:
        return refusal(e, fmt)
    counts: dict[tuple[int, int | None], float | None] = {}
    pops: dict[tuple[int, int | None], float | None] = {}
    for rows, into in ((c_rows, counts), (p_rows, pops)):
        for o in rows:
            g = parse_age_group(str(o.extra[0]))
            if g is None or g in into:
                why = _groups_mismatch(c_rows, f"the age group '{o.extra[0]}' can't be matched to them")
                return _counts_by_age(
                    registry, engine, case_series, condition, location, year, source_id, fmt, why
                )
            into[g] = o.value
    if not counts:
        return message(
            f"No age-specific counts for '{condition}' in {location} in {year}.", fmt, refused="no_rows"
        )
    std = _standard_for(set(counts))
    if std is None or set(pops) != set(counts):
        why = _groups_mismatch(c_rows, "the counts and the population aren't split into those groups")
        return _counts_by_age(registry, engine, case_series, condition, location, year, source_id, fmt, why)
    name, weights = std
    groups = sorted(weights, key=lambda g: g[0])
    if any(counts[g] is None for g in groups) or any(not pops[g] for g in groups):
        return message(
            "At least one age group's count is suppressed or missing (or has no population), and treating it as "
            "zero would understate the rate, so no age-adjusted rate is shown.",
            fmt,
            refused="suppressed_age_group",
            next_step=f"Run {_crude_rate_call(condition, year, location, source_id)} for the crude rate, and say in "
            "your write-up that it is not age-adjusted.",
        )
    try:
        d = [_count(counts[g], "an age group's count") for g in groups]
    except QueryRefused as e:
        return refusal(e, fmt)
    n = [float(pops[g] or 0) for g in groups]
    est = stats.direct_standardize(d, n, [weights[g] for g in groups], PER)
    crude = stats.crude_rate(sum(d), sum(n), PER)
    # `measure` says what `cases` counts (cases, deaths or hospitalized), as in get_rate, so the column keeps one
    # name whatever the series counts.
    cols = ["location", "year", "condition", "measure", "age_group", "age_adjusted_rate_per_100k", "lower_95",
            "upper_95", "crude_rate_per_100k", "crude_lower_95", "crude_upper_95", "cases", "population", "standard",
            "case_source", "population_source"]  # fmt: skip
    place = c_rows[0].place
    table = [[place, year, cs.label, cs.measure, "All ages", _sig(est.value), _sig(est.lower), _sig(est.upper),
              _sig(crude.value), _sig(crude.lower), _sig(crude.upper), sum(d), sum(n), name, cds.id, pds.id]]  # fmt: skip
    # Each age group's own crude rate (its count over its population), the figures the adjusted rate weights.
    labels = {parse_age_group(str(o.extra[0])): str(o.extra[0]) for o in c_rows}
    for g, cases, pop in zip(groups, d, n, strict=True):
        band = stats.crude_rate(cases, pop, PER)
        table.append([place, year, cs.label, cs.measure, labels.get(g, ""), None, None, None, _sig(band.value),
                      _sig(band.lower), _sig(band.upper), cases, pop, None, cds.id, pds.id])  # fmt: skip
    part = next((o.status for o in c_rows if _part_year(o.status)), None)
    short = [
        f"{what} for {o.extra[0]} ({o.suppressed} value{'s' if o.suppressed != 1 else ''} with no number)"
        for what, rows in (("the count", c_rows), ("the population", p_rows))
        for o in rows
        if o.value is not None and o.suppressed
    ]
    out_notes = [
        *named_advice_notes(
            registry, engine, condition, [Read(cds, cs, frozenset({year}))], shown_uses([year])
        ),
        *(
            [
                f"{place} {year} covers only part of the year ({part}): this rate sets the cases, deaths or "
                "hospitalized patients counted in that part against the whole year's population, so it is not "
                "comparable with a whole year's rate."
            ]
            if part
            else []
        ),
        "Method: direct standardisation to the 2000 US standard population, with the gamma (Fay-Feuer) 95% "
        "interval that NCHS uses. The first row is all ages; each row after it is one age group's crude rate "
        "(its count over its population) with an exact Poisson 95% interval.",
        *(
            [
                "Some age groups' figures are the sum of the reported values only, because some values had no "
                "number in the source and are not counted (never as 0): "
                + "; ".join(short)
                + ". A count that "
                "is too low makes the rate too low, and a population that is too low makes it too high."
            ]
            if short
            else []
        ),
        *_not_cases_notes([(cs.label, cs.measure)], "age-adjusted"),
        "What this can't say: an age-adjusted rate is a summary for comparing places or years with different age "
        "structures, not the rate anyone actually experienced; it does not adjust for anything but age. "
        + _CANT_SAY_SURVEILLANCE
        + " "
        + GBD_WARNING,
    ]
    return _computed(
        cols,
        table,
        out_notes + notes,
        "computed here: direct age adjustment to the 2000 US standard, gamma (Fay-Feuer) 95% interval",
    )


@dataclass(frozen=True)
class AgeFallback:
    """Why no age-adjusted rate can be computed for counts by age: the reason in plain words for the first note, a
    short form for each age group's flags, and the next step where there is one."""

    reason: str
    flag: str
    next_step: str | None = None
    detail: str = ""


_NO_AGE_POP_SOURCE = AgeFallback(
    "no source this server lists has population by age group to divide them by",
    "no source here has population by age group",
)


def _groups_mismatch(c_rows: Sequence[Obs], detail: str) -> AgeFallback:
    """The counts' age groups aren't the 2000 US standard population's (11 or 19 groups)."""
    groups = ", ".join(dict.fromkeys(str(o.extra[0]) for o in c_rows))
    return AgeFallback(
        f"its age groups ({groups}) don't match the 2000 US standard population's 11 or 19 groups ({detail})",
        "these age groups don't match the 2000 US standard population's",
    )


def _counts_by_age(
    registry: Registry,
    engine: Engine,
    case_series: Sequence[tuple[Dataset, Series]],
    condition: str,
    location: str,
    year: int,
    source_id: str | None,
    fmt: Fmt,
    why: AgeFallback,
) -> Result | Out:
    """Counts by age group exist but no age-adjusted rate can be computed from them (`why` says which of the three
    reasons: no population-by-age source, none loaded for the place and year, or age groups that don't match the
    2000 US standard). The answer says so, and gives each age group's count as published (never added up) and the
    crude rate for all ages, from the same get_rate method: a qualified answer, not a refusal (ADR 0018)."""
    # `measure` says what `cases` counts (cases, deaths or hospitalized), as in the age-adjusted answer.
    cols = ["location", "year", "condition", "measure", "age_group", "cases", "population", "rate_per_100k",
            "lower_95", "upper_95", "flags", "case_source", "population_source"]  # fmt: skip
    table: list[list[Any]] = []
    unread = Unread()
    used: list[Dataset] = []
    shown: list[Read] = []
    answered: dict[str, set[str]] = {}  # each source's conditions whose series gave rows (their caveats)
    for ds, s in case_series:
        try:
            got, _ = read_series(engine, ds, s, [location], year, year, [str(s.age_dimension)])
        except QueryRefused as e:
            unread.add(ds, e)
            continue
        if got:
            used.append(ds)
            answered.setdefault(ds.id, set()).add(s.condition)
            shown.append(Read(ds, s, frozenset({year})))
        for o in got:
            empty = (
                ""
                if o.value is not None
                else f"count {_no_number_why(ds, o)} in the source (it is not zero); "
            )
            table.append([o.place, o.year, s.label, s.measure, o.extra[0], o.value, None, None, None, None,
                          f"{empty}{why.flag}, so no age-specific rate here", ds.id, ""])  # fmt: skip
    try:
        rows, _, pop_used = _rate_rows(registry, engine, condition, [location], year, year, unread, source_id)
    except QueryRefused as e:
        return refusal(e, fmt)
    for r in rows:
        table.append([r.place, r.year, r.label, r.measure, r.pop_ages or "all ages", r.cases, r.population,
                      _sig(r.est.value) if r.est else None, _sig(r.est.lower) if r.est else None,
                      _sig(r.est.upper) if r.est else None, "; ".join(["crude rate, not age-adjusted", *r.flags]),
                      r.case_ds.id, r.pop_ds.id if r.pop_ds else ""])  # fmt: skip
    if not table:
        if unread.first is not None:
            return refusal(unread.first, fmt)
        return message(
            f"No counts by age group for '{condition}' in {location} in {year}. Use get_series to see the years "
            "and places this source has.",
            fmt,
            refused="no_rows",
        )
    notes = [
        *named_advice_notes(registry, engine, condition, shown, shown_uses([year])),
        f"No age-adjusted rate: '{condition}' has counts by age group, but {why.reason}, so it can't be computed "
        f"here. {why.detail + ' ' if why.detail else ''}Shown instead: each age group's count as published (the groups are never added up here), and the "
        + (
            f"crude rate of each count over the population of the ages it covers ({', '.join(banded)}) where one is "
            "loaded, else over the whole population, as each row's flags say; not age-adjusted."
            if (banded := list(dict.fromkeys(r.pop_ages for r in rows if r.pop_ages)))
            else "crude rate for all ages: every count over the whole population, not age-adjusted."
        ),
        "Method for the all-ages row: crude rate = count / Census July 1 population x 100,000, with the exact "
        "Poisson (Garwood) 95% interval for the count divided by the population.",
        *_not_cases_notes([(r.label, r.measure) for r in rows]),
        "These are crude rates. What to do next: "
        + (f"{why.next_step} Otherwise, compare" if why.next_step else "Compare")
        + " crude rates only between places or years with similar age structures, and say in your write-up that "
        "they are not age-adjusted. The IHME GBD connector has age-standardised estimates.",
        *unread.notes(),
    ]
    return _computed(
        cols,
        table,
        notes + _source_notes(engine, [*used, *pop_used], _merged(answered, _conditions(rows))),
        "computed here: the all-ages row's crude rate per 100,000 with an exact Poisson (Garwood) 95% interval; "
        "age-group counts as published",
    )


# ---------------------------------------------------------------------------------- check_signal

HISTORY_YEARS = 5
WINDOW = 4


def _verdict(verdict: str, not_yet: Sequence[int], current_gap: str) -> str:
    """A signal's verdict, qualified by what the current period itself is missing."""
    if not_yet:
        # Weeks of the current period not in the data yet: the total so far can't be judged against whole periods.
        return (
            f"not judged: week{'s' if len(not_yet) > 1 else ''} {', '.join(map(str, not_yet))} of the current "
            f"4 weeks {'are' if len(not_yet) > 1 else 'is'} not in the data yet, so the current total covers part "
            f"of the period (it would read {verdict})"
        )
    if current_gap:
        return (
            f"{verdict}, on a current total that adds the reported weeks only ({current_gap.split(': ', 1)[-1]}), "
            "so it may be too low"
        )
    return verdict


def _second_row_note(current_gap: str) -> str:
    said = " The second row is the same check on the historical totals that have a number for every week"
    if not current_gap:
        return said + "."
    return (
        said
        + "; the current total misses a week too, so neither row is free of gaps: read the two together to "
        "see how far the historical gaps move the limits."
    )


def _baseline_definition_notes(
    ds: Dataset, s: Series, definitions: Sequence[tuple[int, str]], held: Sequence[int], year: int
) -> list[str]:
    """What check_signal's baseline years were counted under, where the contract dates a change (#927): a case
    definition (caseDefinitions, `definitions`) or what the label counts (caseStatusByCondition) that differs
    between a baseline year and the year checked. Said, citing the contract, never refused (ADR 0018). With no
    definition change declared, the contract's open questions about its case definitions, quoted."""
    years = sorted(held)
    out = [
        f"{ds.id}: the case definition changed in {eff}"
        + (f' ("{definition}")' if definition else "")
        + f", so the baseline's {', '.join(str(y) for y in years if y < eff)} counts were made under the earlier "
        f"definition and {year}'s under the later one (the contract's caseDefinitions): part of a flag may be the "
        "definition, not the disease."
        for eff, definition in definitions
        if years[0] < eff <= year
    ]
    now = ds.contract.case_status_in(s.condition, year)
    other = [
        f"{y}: {status}"
        for y in years
        if (status := ds.contract.case_status_in(s.condition, y)) is not None and status != now
    ]
    if other:
        out.append(
            f"{ds.id}: what '{s.condition}' counts is not the same across the baseline ({'; '.join(other)}; {year}: "
            f"{now or 'not stated'}; {ds.entry.agency}'s own notes, in the contract's caseStatusByCondition): the "
            "baseline counts something different from the weeks checked, so part of a flag may be that change."
        )
    if not definitions:
        out += _open_definition_notes(ds, [*years, year])
    return out


def _check_signal_counts(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    week: int,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    matches = count_series(registry, condition, kind="weekly", source_id=source_id)
    if not matches:
        return message(
            f"No loaded source has weekly counts of '{condition}', which this check needs. Use get_series for yearly "
            "counts.",
            fmt,
            refused="no_weekly_series",
        )
    if not 2 * WINDOW <= week <= 52 - WINDOW:
        return message(
            f"Week {week} is too close to the turn of the year: the comparison periods would cross into another "
            f"year, which this check doesn't handle yet. Ask for a week from {2 * WINDOW} to {52 - WINDOW}.",
            fmt,
            refused="week_out_of_range",
        )
    labels = list(dict.fromkeys(f"{s.label} ({ds.id})" for ds, s in matches))
    if len(labels) > 1:
        # Several labels match (e.g. "Q fever": Acute, Chronic and Total): one check has to use one of them.
        return message(
            f"'{condition}' matches {len(labels)} different weekly series, and a signal check uses one of them.",
            fmt,
            refused="ambiguous_condition",
            did_you_mean=labels,
        )
    # Every series of the one label is read (a source may keep its national rows in a series of their own, e.g.
    # NNDSS's US Residents rows beside the states), so the place asked finds its rows whichever series holds them.
    ds = matches[0][0]
    rows: list[Obs] = []
    answered: set[str] = set()  # the conditions of the series that gave rows
    unread = Unread()
    try:
        for _, s in matches:
            try:
                got, _ = read_series(
                    engine, ds, s, [location], year - HISTORY_YEARS, year, [str(s.week_dimension)]
                )
            except QueryRefused as e:
                unread.add(ds, e)
                continue
            rows += got
            if got:
                answered.add(s.condition)
    except QueryRefused as e:
        return refusal(e, fmt)
    if not rows and unread.first is not None:
        return refusal(unread.first, fmt)
    s = matches[0][1]
    if not rows:
        return message(
            f"No weekly counts of '{s.label}' for {location} are in {ds.entry.title} for {year - HISTORY_YEARS}-{year}, "
            "so there is nothing to check.",
            fmt,
            refused="no_rows",
            next_step="Use list_sources to see the places this source covers, or get_series for the counts it has "
            f"for {location}.",
        )
    try:
        definitions = case_definition_years(ds, s.condition)
        notes = _source_notes(engine, [ds], {ds.id: answered})
    except QueryRefused as e:
        return refusal(e, fmt)
    weekly = {(o.year, int(o.extra[0])): o.value for o in rows}
    flags = {(o.year, int(o.extra[0])): o.flag for o in rows}
    # A week's count that is itself the sum of reported values only (some rows in it had no number).
    short_weeks = {
        (o.year, int(o.extra[0])): o.suppressed for o in rows if o.value is not None and o.suppressed
    }
    place = rows[0].place if rows else location
    meaning = {c: m for col in ds.contract.columns for c, m in col.flag_codes}
    zero = next((c.no_cases_code for c in ds.contract.columns if c.no_cases_code), None)

    def total(y: int, first: int) -> tuple[float | None, str]:
        """A 4-week total of the weeks that have a number, and, when some have none, which and why."""
        span = range(first, first + WINDOW)
        label = f"{y} weeks {first}-{first + WINDOW - 1}"
        absent = [w for w in span if (y, w) not in weekly]
        empty = [w for w in span if (y, w) in weekly and weekly[(y, w)] is None]
        short = [w for w in span if (y, w) in short_weeks]
        nums = [float(v) for w in span if (v := weekly.get((y, w))) is not None]
        gaps: list[str] = []
        if absent:
            gaps.append(f"week{'s' if len(absent) > 1 else ''} {', '.join(map(str, absent))} not in the data")
        if empty:
            # An empty week is never a zero, whatever its flag ('-' included): say which flag it carries.
            codes = sorted({str(flags[(y, w)]) for w in empty if flags.get((y, w))})
            why = "; ".join(f"'{c}' = {meaning[c]}" if c in meaning else f"'{c}'" for c in codes)
            gaps.append(
                f"week{'s' if len(empty) > 1 else ''} {', '.join(map(str, empty))} with no number"
                + (f" (publisher flag {why})" if why else " (suppressed or missing)")
            )
        if short:
            gaps.append(
                f"week{'s' if len(short) > 1 else ''} {', '.join(map(str, short))} the sum of the reported values "
                "only (some had no number)"
            )
        return (float(sum(nums)) if nums else None), (f"{label}: {', '.join(gaps)}" if gaps else "")

    # The baseline is the past years the data holds, up to CDC's 5: a source that starts later gives a shorter
    # baseline, said plainly, rather than none.
    # Every year from the earliest the data holds up to last year is used: a year missing inside that span is a
    # gap ("not in the data"), never quietly left out of the baseline.
    first_held = min((o.year for o in rows if year - HISTORY_YEARS <= o.year < year), default=year)
    held = list(range(year - 1, first_held - 1, -1))
    current, current_gap = total(year, week - WINDOW + 1)
    current_span = range(week - WINDOW + 1, week + 1)
    not_yet = [w for w in current_span if (year, w) not in weekly]
    history = [
        total(y, first) for y in held for first in (week - 2 * WINDOW + 1, week - WINDOW + 1, week + 1)
    ]
    if not held:
        # No past year in the data for this place: there is no baseline to compare with. The weekly counts held
        # for the current weeks come back, with the question to ask next (ADR 0018, #283).
        return Result(
            ["location", "condition", "year", "week", "cases", "flag", "source_id"],
            [[place, s.label, year, w, weekly.get((year, w)), flags.get((year, w)), ds.id]
             for w in range(week - WINDOW + 1, week + 1) if (year, w) in weekly],
            [
                f"No signal is worked out: no year before {year} is in the data for {place}, so there is no "
                "historical baseline to compare with. The rows are the weekly counts held for the current 4 weeks.",
                "Next question: ask check_signal about a place with earlier years in the data, or get_series for "
                "the weekly counts.",
                *unread.notes(),
                *notes,
            ],
        )  # fmt: skip
    if current is None:
        # No week of the current period has a number: the weekly counts held for these weeks come back instead
        # of a refusal, with their flags, and the question to ask next (ADR 0018, #283). Never counted as 0.
        span = range(week - WINDOW + 1, week + 1)
        cols = ["location", "condition", "year", "week", "cases", "flag", "source_id"]
        weeks_held = [[place, s.label, year, w, weekly.get((year, w)), flags.get((year, w)), ds.id] for w in span
                if (year, w) in weekly]  # fmt: skip
        return Result(
            cols,
            weeks_held,
            [
                f"No signal is worked out: no week of {year} weeks {week - WINDOW + 1}-{week} has a number in the "
                f"data ({current_gap.split(': ', 1)[-1]}), so there is no current 4-week total to compare. A week "
                "with no number is never counted as 0"
                + (
                    f" ('{zero}' is {ds.entry.agency}'s 'no reported cases', read as not reported)"
                    if zero
                    else ""
                )
                + ". The rows are the weekly counts held for those weeks.",
                "Next question: ask check_signal about an earlier week that has counts, or get_series for the "
                "yearly figures.",
                *unread.notes(),
                *notes,
            ],
        )
    hist = [h for h, _ in history if h is not None]
    # Periods with no week that has a number are not in the baseline at all; they are named apart from the
    # periods that add up only some of their weeks.
    absent = [g for h, g in history if h is None]
    gaps = [g for g in [current_gap, *(g for h, g in history if h is not None)] if g]
    complete = [h for h, g in history if h is not None and not g]
    try:
        sig = stats.historical_limits(float(current), hist)
    except stats.StatsError as e:
        return message(
            f"The check can't be made: {e}. Use get_series to see the counts.", fmt, refused="no_signal"
        )
    # The same check on the complete 4-week periods only, beside it, where the current one is complete (ADR 0018).
    alt = None
    # Shown also when the current period misses a week (#308): the gaps in the history tilt the limits either way,
    # and both rows then carry the current period's own qualification.
    if gaps and len(complete) >= 2 and len(complete) < len(hist):
        try:
            alt = stats.historical_limits(float(current), complete)
        except stats.StatsError:
            alt = None
    words = {
        "above": "above historical limits",
        "below": "below historical limits",
        "within": "within limits",
    }
    cols = ["location", "condition", "year", "weeks", "current_4_week_total", "historical_mean", "historical_sd",
            "ratio", "lower_limit", "upper_limit", "signal", "periods_used", "source_id"]  # fmt: skip
    used = f"{len(hist)} historical 4-week totals" + (
        "; a total with weeks that have no number adds the reported weeks only" if gaps else ""
    )
    table = [[place, s.label, year, f"{week - WINDOW + 1}-{week}", sig.current, _sig(sig.mean), _sig(sig.sd),
              _sig(sig.ratio), _sig(sig.lower_limit), _sig(sig.upper_limit),
              _verdict(words[sig.flag], not_yet, current_gap), used, ds.id]]  # fmt: skip
    if alt is not None:
        table.append([place, s.label, year, f"{week - WINDOW + 1}-{week}", alt.current, _sig(alt.mean),
                      _sig(alt.sd), _sig(alt.ratio), _sig(alt.lower_limit), _sig(alt.upper_limit),
                      _verdict(words[alt.flag], not_yet, current_gap),
                      f"the {len(complete)} historical 4-week totals with a number for every week", ds.id])  # fmt: skip
    notes = (
        [
            "Some 4-week totals add up only the weeks that have a number, so they may be too low: "
            + "; ".join(gaps[:5])
            + (f"; and {len(gaps) - 5} more" if len(gaps) > 5 else "")
            + ". A week with no number is never counted as 0"
            + (
                f" ('{zero}' is {ds.entry.agency}'s 'no reported cases', read as not reported)"
                if zero
                else ""
            )
            + "."
            + (_second_row_note(current_gap) if alt is not None else "")
        ]
        if gaps
        else []
    ) + notes
    if absent:
        notes.insert(
            0,
            f"{len(absent)} of the {len(history)} historical 4-week periods have no week with a number in the data, so they are "
            "not in the baseline: "
            + "; ".join(absent[:5])
            + (f"; and {len(absent) - 5} more" if len(absent) > 5 else "")
            + ".",
        )
    out_notes = [
        *named_advice_notes(
            registry,
            engine,
            condition,
            [Read(ds, s, frozenset(y for y, _ in weekly))],
            [YEARS, TREND],
            together=True,
        ),
        "Method: CDC's historical limits for notifiable diseases (Stroup et al., Stat Med 1989; MMWR notifiable "
        f"disease tables): the current 4-week total over the mean of {len(hist)} historical 4-week totals (the "
        f"same, preceding and following 4 weeks in each past year the data holds, up to CDC's {HISTORY_YEARS}), "
        "flagged beyond 1 +/- 2 SD / mean.",
        "What this can't say: a flag means more (or fewer) reports than usual for these weeks, not an outbreak; "
        "reporting delays, changes in testing or reporting, and provisional recent weeks can all cause one. A "
        "case-definition change, a shift in ascertainment (more testing) or in coverage (a jurisdiction starting "
        "or stopping reporting) within the past 5 years makes the historical baseline a poor comparison. Check "
        "with the health department before acting on it.",
        "Weekly counts are provisional and can change as late reports arrive.",
        *_not_cases_notes([(m.label, m.measure) for _, m in matches], "count"),
    ]
    out_notes[2:2] = _baseline_definition_notes(ds, s, definitions, held, year)
    if len(held) < HISTORY_YEARS:
        out_notes.insert(
            1,
            f"Baseline: {len(held)} past year{'s' if len(held) != 1 else ''} ({', '.join(map(str, sorted(held)))}), "
            f"all the data holds before {year}, so {len(hist)} historical 4-week totals instead of CDC's "
            f"{3 * HISTORY_YEARS} from {HISTORY_YEARS} years: the limits are less stable than CDC's.",
        )
    out_notes += unread.notes()
    return _computed(
        cols,
        table,
        out_notes + notes,
        "computed here: CDC historical limits from the published weekly counts",
    )


# ---------------------------------------------------------------------------------- the tools
# Each tool tries case counts first (above). Where they don't answer and the condition names a series the
# publisher computes itself (a rate, a percent or an estimate), published.py answers from the declared measure.


def _group_rate(
    registry: Registry,
    engine: Engine,
    asked: dict[str, str],
    *,
    condition: str,
    year: int,
    locations: Sequence[str],
    year_end: int | None,
    source_id: str | None,
    fmt: Fmt,
) -> Result | Out:
    """get_rate for one subgroup: the publisher's own figure for it, read through the model's declared breakdowns as
    get_series reads it. A count is never divided by everyone's population for one group's rate (it would understate
    it), so counts get no rate per group here; the answer says so and where to read them."""
    said = " and ".join(breakdown_words(k) for k in asked)
    without = " and ".join(asked)
    every = count_series(registry, condition, source_id=source_id)
    split = with_breakdowns(registry, engine, every, asked, tool="get_series")[0] if every else []
    counted = ", ".join(dict.fromkeys(ds.id for ds, _ in split))
    if published.matches(registry, condition, source_id):
        return published.get_rate(
            registry, engine, condition=condition, year=year, locations=locations, fmt=fmt,
            prior=[
                f"The counts (cases, deaths or hospitalized patients) for '{condition}' ({counted}) get no rate "
                f"per {said} group here: a group's rate needs that group's own population. get_series reads each "
                "group's count as published."
            ] if counted else [],
            source_id=source_id, year_end=year_end, asked=asked,
        )  # fmt: skip
    if counted:
        return message(
            f"'{condition}' is published here as counts of cases, deaths or hospitalized patients ({counted}), and "
            f"no rate per {said} group is worked out from counts here: a group's rate needs that group's own "
            "population, and its count divided by the whole population would understate it.",
            fmt,
            refused="no_population_by_group",
            next_step=f"Use get_series with {without} to read the group's count as published, or get_rate without "
            f"{without} for the crude rate of the whole population.",
        )
    if every:
        return message(
            f"'{condition}' is published here as counts of cases, deaths or hospitalized patients "
            f"({', '.join(dict.fromkeys(ds.id for ds, _ in every))}), and none of those counts can be read for "
            f"that {said} group, so there is no figure for it here.",
            fmt,
            refused="no_breakdown",
            next_step=f"Ask get_rate without {without} for the crude rate of the whole population, or open "
            "describe_dataset to see the groups each source holds.",
        )
    return published.get_rate(
        registry, engine, condition=condition, year=year, locations=locations, fmt=fmt,
        source_id=source_id, year_end=year_end, asked=asked,
    )  # fmt: skip


@asks_places("locations")
@paged("get_rate")
@_whole_counts
def get_rate(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    year: int,
    locations: Sequence[str] = (),
    sex: str | None = None,
    age_group: str | None = None,
    race_ethnicity: str | None = None,
    year_end: int | None = None,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    asked = subgroups_asked(registry, sex, age_group, race_ethnicity)
    if asked:
        return _group_rate(
            registry, engine, asked, condition=condition, year=year, locations=locations, year_end=year_end,
            source_id=source_id, fmt=fmt,
        )  # fmt: skip
    births = _all_births(count_series(registry, condition, source_id=source_id))
    out = published.either(
        fmt,
        condition,
        published.matches(registry, condition, source_id),
        lambda f: _get_rate_counts(
            registry,
            engine,
            condition=condition,
            year=year,
            locations=locations,
            year_end=year_end,
            source_id=source_id,
            fmt=f,
        ),
        lambda prior: published.get_rate(
            registry,
            engine,
            condition=condition,
            year=year,
            locations=locations,
            fmt=fmt,
            prior=prior,
            source_id=source_id,
            year_end=year_end,
        ),
        answered=lambda _: not births,  # births counts have no rate: the publisher's own goes first
    )
    if isinstance(out, Result) and "rate_per_100k" in out.columns:
        published.add_own_rates(registry, engine, out, condition, year, year_end, locations, source_id)
    return out


def _count_group_dimension(
    registry: Registry, condition: str, group_by: str, source_id: str | None
) -> str | None:
    """The declared name of the categorical dimension `group_by` names in a count series of the condition (never
    its place or time), or of a declared breakdown that splits one by group_by (its kind, e.g. sex), or None when
    no such series declares one."""
    for ds, s in count_series(registry, condition, source_id=source_id):
        for bd in ds.semantic.breakdowns:
            if group_by in (bd.by, bd.dimension) and bd.applies_to(s):
                return bd.dimension
        for d in ds.semantic.dimensions:
            if (
                d.name == group_by
                and d.type == "categorical"
                and d.name not in (s.location_dimension, s.time_dimension)
            ):
                return d.name
    return None


@asks_places("location", "other_location")
@paged("compare_rates")
@_whole_counts
def compare_rates(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    other_location: str | None = None,
    other_year: int | None = None,
    source_id: str | None = None,
    week: int | None = None,
    group_by: str | None = None,
    group: str | None = None,
    other_group: str | None = None,
    other_week: int | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    if other_week is not None and week is None:
        return message(
            "To compare two weeks, give both: week and other_week (MMWR weeks).",
            fmt,
            refused="nothing_to_compare",
            next_step="Ask again with week and other_week; get_series lists the weeks there are.",
        )
    if group_by is not None or other_week is not None:
        # Two groups of one declared dimension (sex, race and ethnicity, age group): the publisher's own figures.
        # A condition published only as counts by group has no rate per group here: a group's rate needs that
        # group's own population, and a group's count is never divided by everyone's (it would understate it).
        # Only for a dimension a matched count series declares, with both groups named: anything else falls
        # through to published.compare_rates, which lists the dimensions there are and asks for both groups.
        dim = _count_group_dimension(registry, condition, group_by, source_id) if group_by else None
        if (
            dim is not None
            and group
            and other_group
            and not published.matches(registry, condition, source_id)
        ):
            by = breakdown_words(group_by) if group_by and group_by in BREAKDOWN_KIND.values() else dim
            return message(
                f"'{condition}' is published as counts (cases, deaths or hospitalized patients) by {by}, not as "
                "rates. A rate for one "
                f"group needs that group's own population, and no rate per group is worked out from counts here: "
                "a group's count divided by the whole population would understate its rate.",
                fmt,
                refused="no_population_by_group",
                next_step="Use get_series to read each group's count as published (describe_dataset lists the "
                "groups), or get_rate for the crude rate of the whole population.",
            )
        # Counts by that group get no rate per group here: said beside the publisher's own comparison.
        counted = [
            f"The counts (cases, deaths or hospitalized patients) for '{condition}' get no rate per group here, so only the publisher's own figures "
            "are compared: a group's rate needs that group's own population. get_series reads each group's count "
            "as published."
        ]
        return published.compare_rates(
            registry, engine, condition=condition, location=location, year=year, other_location=other_location,
            other_year=other_year, week=week, fmt=fmt, group_by=group_by, group=group, other_group=other_group, source_id=source_id,
            prior=counted if dim is not None else [],
            other_week=other_week,
        )  # fmt: skip
    return published.either(
        fmt,
        condition,
        published.matches(registry, condition, source_id),
        lambda f: _compare_rates_counts(
            registry, engine, condition=condition, location=location, year=year, other_location=other_location,
            other_year=other_year, source_id=source_id, fmt=f,
        ),
        lambda prior: published.compare_rates(
            registry, engine, condition=condition, location=location, year=year, other_location=other_location,
            other_year=other_year, week=week, fmt=fmt, prior=prior, source_id=source_id,
        ),
        # Counts that give no ratio (no population, or none for that year) never hide a rate the publisher gives.
        answered=lambda r: any(str(row[0]).startswith("rate ratio") for row in r.rows),
    )  # fmt: skip


def _group_needs_both(fmt: Fmt) -> Out:
    return message(
        "To read one group, give both group_by (a dimension describe_dataset lists) and group.",
        fmt,
        refused="nothing_to_compare",
        next_step="Ask again with group_by and group.",
    )


@asks_places("location")
@paged("get_trend")
@_whole_counts
def get_trend(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year_start: int | None = None,
    year_end: int | None = None,
    include_provisional: bool = False,
    fit_on: Literal["rates", "counts"] = "rates",
    source_id: str | None = None,
    weeks: int | None = None,
    group_by: str | None = None,
    group: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    """Annual percent change from case counts (fit_on rates or counts); for a series the publisher computes
    itself (a rate, percent or estimate, weekly or yearly), a least-squares trend through its own figures. With
    group_by and group, one group the publisher prints, from its own figures."""
    if (group_by is None) != (group is None):
        return _group_needs_both(fmt)
    if group_by is not None:
        if not published.matches(registry, condition, source_id, limits=False):
            return message(
                f"A trend for one group isn't available through this tool for '{condition}': it works from a "
                "publisher's own rates, percents and estimates, and none is loaded for this condition.",
                fmt,
                refused="group_not_available",
                next_step="Use get_series with sex, age_group or race_ethnicity to read the group's figures.",
            )
        return published.get_trend(
            registry, engine, condition=condition, location=location, year_start=year_start, year_end=year_end,
            weeks=weeks, include_provisional=include_provisional, fmt=fmt, source_id=source_id,
            group_by=group_by, group=group,
        )  # fmt: skip
    return published.either(
        fmt,
        condition,
        published.matches(registry, condition, source_id),
        lambda f: _get_trend_counts(
            registry, engine, condition=condition, location=location, year_start=year_start, year_end=year_end,
            include_provisional=include_provisional, fit_on=fit_on, source_id=source_id, fmt=f,
        ),
        lambda prior: published.get_trend(
            registry, engine, condition=condition, location=location, year_start=year_start, year_end=year_end,
            weeks=weeks, include_provisional=include_provisional, fmt=fmt, prior=prior, source_id=source_id,
        ),
    )  # fmt: skip


@asks_places("location")
@paged("age_adjust")
@_whole_counts
def age_adjust(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    return published.either(
        fmt,
        condition,
        published.matches(registry, condition, source_id),
        lambda f: _age_adjust_counts(
            registry, engine, condition=condition, location=location, year=year, source_id=source_id, fmt=f
        ),
        lambda prior: published.age_adjust(
            registry,
            engine,
            condition=condition,
            location=location,
            year=year,
            fmt=fmt,
            prior=prior,
            source_id=source_id,
        ),
    )


@asks_places("location")
@paged("check_signal")
@_whole_counts
def check_signal(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    location: str,
    year: int,
    week: int,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    return published.either(
        fmt,
        condition,
        published.matches(registry, condition, source_id),
        lambda f: _check_signal_counts(
            registry,
            engine,
            condition=condition,
            location=location,
            year=year,
            week=week,
            source_id=source_id,
            fmt=f,
        ),
        lambda prior: published.check_signal(
            registry,
            engine,
            condition=condition,
            location=location,
            year=year,
            week=week,
            fmt=fmt,
            prior=prior,
            source_id=source_id,
        ),
    )
