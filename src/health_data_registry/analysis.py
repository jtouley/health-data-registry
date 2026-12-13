"""Analysis tools: rates, comparisons, trends, age adjustment and signals, computed from the loaded tables.

Each result gives the number, its 95% uncertainty range, the method in one plain sentence, what the data can't
say, and the source's own flags carried through: a suppressed or missing count is never treated as zero, and
an unreliable-rate rule is applied only when the source's contract records one (never a hard-coded threshold).
The statistics themselves live in stats.py, with their published sources.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from health_data_registry import geo, published, stats
from health_data_registry.live import asks_places
from health_data_registry.paging import paged
from health_data_registry.query import (
    PART_COUNT_PERIODS,
    PART_YEAR,
    PERIOD_END_UNSTATED,
    Engine,
    QueryRefused,
)
from health_data_registry.registry import BREAKDOWN_AGE_GROUP, DRAFT_NOTE, AgeBand, Dataset, Registry, Series
from health_data_registry.tools import (
    Fmt,
    Out,
    Result,
    _match_places,
    link_notes,
    linked_labels,
    message,
    plain,
    provenance_notes,
    refusal,
    series_for,
    sources,
    spelling_notes,
    split_unconfirmed,
    unconfirmed_clause,
    unknown_condition,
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
    unmatched: list[str] = []
    filters: dict[str, Any] = dict(s.filters)
    group_by: list[str] = [s.time_dimension]
    if s.location_dimension:
        places, unmatched = _match_places(engine, ds, s, locations)
        if not places:
            return [], unmatched
        filters[s.location_dimension] = list(places)
        group_by = [s.location_dimension, s.time_dimension]
    elif locations and any(_place_name(p) != _unlocated_place(ds, s) for p in locations):
        # One figure for the publisher's whole area: it is not the figure for any other place asked about. When
        # the place asked is that whole area (the nation, for a national source), the figure is read for it.
        return [], list(locations)
    group_by += list(extra)
    out = engine.query_metric(
        ds.id,
        s.metric,
        filters=filters,
        group_by=group_by,
        period={"dimension": s.time_dimension, "start": year_start, "end": year_end},
    )
    at = {c: i for i, c in enumerate(out["columns"])}
    n = len(group_by)
    loc_col = (
        ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
        if s.location_dimension
        else None
    )
    by_key = {loc_col.canonical_label(str(k)): v for k, v in places.items()} if loc_col else {}
    # A period the publisher marks ('2024*') is read as its year; its status says what the mark means.
    time_col = ds.contract.column(ds.semantic.dimension(s.time_dimension).column)
    rows: list[Obs] = []
    for r in out["rows"]:
        status = str(r[at["period_status"]] or "") if "period_status" in at else ""
        if not status and "period_mark" in at:
            status = str(r[at["period_mark"]] or "")
        flag = r[at["flag"]] if "flag" in at else None
        if loc_col is not None:
            raw = str(r[0])
            p = geo.place(raw)
            place = places.get(r[0]) or by_key.get(loc_col.canonical_label(raw)) or (p.name if p else raw)
            year, rest = r[1], tuple(r[2:n])
        else:
            raw = place = _unlocated_place(ds, s)
            year, rest = r[0], tuple(r[1:n])
        value = r[n]
        not_total = status if status.startswith(("incomplete", "no number")) else ""
        suppressed = int(r[at["suppressed_rows"]] or 0) if "suppressed_rows" in at else 0
        running = "period_status" in at
        rows.append(
            Obs(
                place,
                raw,
                int(time_col.period_value(year)),
                None if value is None else float(value),
                status,
                rest,
                flag,
                not_total,
                suppressed,
                YEAR_END if running else "as_published",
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
                    int(time_col.period_value(year)),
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


def case_definition_years(ds: Dataset, condition: str) -> list[tuple[int, str]]:
    """(effective year, definition) for a condition, from the contract's caseDefinitions, oldest first."""
    out: list[tuple[int, str]] = []
    for item in contract_property(ds, CASE_DEFINITIONS) or []:
        if isinstance(item, Mapping) and str(item.get("condition")) == condition:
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


def _span_words(years: Sequence[int]) -> str:
    return f" ({min(years)}-{max(years)})" if years else ""


def _undeclared_definition_notes(ds: Dataset, years: Sequence[int]) -> list[str]:
    """For a source whose contract declares no case-definition change: its open questions about caseDefinitions
    (_open_definition_notes), or, when it has none, the one note that the answer assumes one definition throughout."""
    return _open_definition_notes(ds, years) or [
        f"{ds.id}: the contract records no change in case definition, so this answer assumes the definition "
        f"stayed the same over these years{_span_words(years)}."
    ]


def _open_definition_notes(ds: Dataset, years: Sequence[int]) -> list[str]:
    """Each open question the contract marks as about its caseDefinitions, quoted, so an answer across years never
    claims the definition stayed the same while the contract says that is unconfirmed (ADR 0018: say so, never
    refuse). The numbers are not changed by it. Empty when the contract has no such question."""
    span = _span_words(years)
    asked = [q for about, q in ds.contract.open_questions_about if about == CASE_DEFINITIONS]
    return [
        f"{ds.id}: these years{span} may span a change of case definition. The contract records no year in which "
        f'it changed, but lists this as not yet confirmed with the publisher: "{q}" The figures are worked out '
        "across the years as one, so part of any change may be the case definition, not the disease; the "
        "publisher's technical notes say which definition applies each year."
        for q in asked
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
            f"{ds.id}: {unrecorded.rstrip('.')}. The contract doesn't yet record the years a definition changed, "
            "so this is one trend fitted across them and it may mix definitions. Use get_series to read each "
            "year with its case definition, and list_caveats for the open question."
        )
    return (
        f"{ds.id}: the contract records no change in case definition, so this trend assumes the definition "
        "stayed the same over these years."
    )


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
    """A year whose figure covers only part of it (a contract's periodThrough), or may."""
    return status.lower().startswith((PART_YEAR, PERIOD_END_UNSTATED))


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
        notes += [f"{ds.id}: {c}" for c in ds.entry.condition_caveats_of((conditions or {}).get(ds.id, ()))]
        if ds.entry.status != "reviewed":
            notes.append(f"{ds.id}: {DRAFT_NOTE}")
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


BandPopulations = dict[tuple[int, int | None], dict[tuple[str, int], tuple[float | None, Dataset]]]


def _band_populations(
    registry: Registry,
    engine: Engine,
    series: Sequence[tuple[Dataset, Series]],
    places: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    unread: Unread | None = None,
) -> BandPopulations:
    """For each age band the count series declare (`ages`), the population of those ages by (place, year), from
    the population series of the same ages: empty where none is loaded. A population source that can't be read just
    now goes to `unread` (when given) and its places take the whole population, as where none is loaded, so a
    missing copy never sinks a rate the whole population still gives."""
    out: BandPopulations = {}
    for _, s in series:
        if s.ages is None or s.ages.key in out:
            continue
        found = out.setdefault(s.ages.key, {})
        band = _population_series(registry, s.ages)
        for ds in {d.id: d for d, _ in band}.values():
            try:
                own = [(d, b) for d, b in band if d.id == ds.id]
                got, _ = populations(engine, own, places, year_start, year_end)
            except QueryRefused as e:
                if unread is None:
                    if e.code not in SOURCE_UNAVAILABLE:
                        raise
                else:
                    unread.add(ds, e)
                continue
            for k, v in got.items():
                found.setdefault(k, v)
    return out


def _band_denominator(
    band_pops: BandPopulations, ages: AgeBand, place: str, year: int
) -> tuple[float, Dataset] | None:
    """The population of `ages` for one place and year, when one is loaded and above 0: the one rule get_rate,
    compare_rates and get_trend share for whether a count of some ages takes the population of those ages."""
    value, ds = band_pops.get(ages.key, {}).get((place, year), (None, None))
    if value is None or value <= 0 or ds is None:
        return None
    return value, ds


def _ages_matched(ages: str) -> str:
    """The flag of a rate whose count of `ages` ("people aged 13 and over") was divided by the population of those
    ages."""
    return f"the count divided by the Census population of {ages}, the ages the count covers"


def _ages_unmatched(ages: AgeBand, where: str) -> str:
    return (
        f"the count is of {ages.words()}, and no Census population of those ages is loaded for {where}, so this "
        f"rate is the count divided by the whole population, and is lower than the rate among {ages.words()}; "
        "describe_dataset says whether the source publishes its own rate, and per which people"
    )


def populations(
    engine: Engine,
    pops: Sequence[tuple[Dataset, Series]],
    places: Sequence[str],
    year_start: int | None,
    year_end: int | None,
) -> tuple[dict[tuple[str, int], tuple[float | None, Dataset]], set[int]]:
    """Population by (place, year) from every population series, and the years any source covers."""
    want_nation = not places or any(_place_name(p) == NATION for p in places)
    found: dict[tuple[str, int], tuple[float | None, Dataset]] = {}
    years: set[int] = set()
    for ds, s in pops:
        if s.location_dimension is None and not want_nation:
            continue
        locs = [p for p in places if _place_name(p) != NATION]
        if s.location_dimension is not None and places and not locs:
            continue
        rows, _ = read_series(engine, ds, s, locs if s.location_dimension else [], year_start, year_end)
        for o in rows:
            years.add(o.year)
            if o.value is not None:  # an empty figure never hides a real one from another series
                found.setdefault((o.place, o.year), (o.value, ds))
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
                + ". Next step: ask again with one of them; each is its own series."
            )
            out += link_notes(registry, ds, [*asked, *others])
    return out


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
        (ds, s) for ds, s in series_for(registry, condition, None, source_id, kind=kind) if _is_count(ds, s)
    ]


def _is_count(ds: Dataset, s: Series) -> bool:
    """A series whose metric reads a count of people (cases, deaths or hospitalized patients), the kind the count
    tools work from."""
    measure = ds.semantic.measure(ds.semantic.metric(s.metric).measure)
    return measure.kind in PEOPLE_COUNT_KINDS and s.measure != "population"


def _unknown(registry: Registry, condition: str, what: str, fmt: Fmt, source_id: str | None = None) -> Out:
    """No count series for the condition (in the source asked for, when one is): what is served under these words
    as other figures, from that source only, and never a count series said to be "not counts"."""
    return unknown_condition(registry, condition, fmt, what, source_id, needed=_is_count)


def no_rate_reason(ds: Dataset, s: Series) -> tuple[str, str] | None:
    """(refusal code, why in plain words) when a series' counts take no rate per 100,000 people, else None.

    From declarations only, never from the label's words: the catalog's not_a_human_case_count (animals), the
    contract's notIncidence on the condition column (NNDSS: C. auris screening, colonisation found by screening),
    and the series' count_of_group (cases in one published group, such as women, with no population of its own).
    """
    if why := ds.not_a_human_case_count(s.label):
        return "not_a_human_count", why
    if why := ds.not_incidence(s.condition) or ds.not_incidence(s.label):
        return "not_incidence", why
    if s.count_of_group is not None:
        return "no_population_by_group", (
            f"cases in one group only ('{s.count_of_group}'), and no population of that group is loaded: a group's "
            "count divided by the whole population would understate its rate"
        )
    return None


def _no_number_why(ds: Dataset, o: Obs) -> str:
    """Why a count has no number, in the publisher's words when its flag says (NNDSS '-': no reported cases)."""
    code = "" if o.flag is None else str(o.flag)
    meaning = dict(pair for col in ds.contract.columns for pair in col.flag_codes).get(code) if code else None
    return f"has no number (publisher flag '{code}' = {meaning})" if meaning else "suppressed or missing"


def _not_human(matches: Sequence[tuple[Dataset, Series]]) -> list[str]:
    """For each matched label whose counts take no rate per 100,000 people (a declaration says why), one line."""
    return list(
        dict.fromkeys(f"'{s.label}' counts {r[1]}" for ds, s in matches if (r := no_rate_reason(ds, s)))
    )


def _no_rate_code(matches: Sequence[tuple[Dataset, Series]]) -> str:
    codes = {r[0] for ds, s in matches if (r := no_rate_reason(ds, s))}
    return next(iter(codes)) if len(codes) == 1 else "not_incidence"


def _all_without_rate(matches: Sequence[tuple[Dataset, Series]]) -> bool:
    return all(no_rate_reason(ds, s) for ds, s in matches)


def _no_human_rate(condition: str, matches: Sequence[tuple[Dataset, Series]], fmt: Fmt) -> Out:
    return message(
        f"No rate per 100,000 people is given for '{condition}': " + "; ".join(_not_human(matches)) + ".",
        fmt,
        refused=_no_rate_code(matches),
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
    # The people the rate divides by, where not everyone ("people aged 13 and over"); None: the whole population.
    pop_ages: str | None = None
    # With pop_ages: the whole population of the place and year, so a comparison can also set both sides against it.
    whole_population: float | None = None
    condition: str = ""  # the series' condition, whose condition caveats the answer carries


# The refusals that mean a source can't be read right now (publisher unreachable, a stale or damaged release or
# local copy, a check that didn't run, a busy or slow reader): only these leave one source out of an answer that
# others give. Any other refusal (too many rows, a contract rule this server can't read) is about the question or
# the contract, so it is the answer's own refusal, with its own next step; any other error is never hidden.
SOURCE_UNAVAILABLE = frozenset({
    "publisher_unreachable", "publisher_bad_table", "quality_not_run", "no_snapshot", "lake_unverified",
    "private_store_refused", "private_store_token_refused", "private_store_unavailable", "too_slow", "busy", "hub_unreachable", "hub_missing_file",
    "hub_hash_mismatch", "hub_bad_manifest", "contract_mismatch", "not_a_release", "no_release", "not_on_hub",
    "not_reproducible", "not_live",
})  # fmt: skip


def left_out_note(title: str, e: QueryRefused, *, answered: bool = True, page: str = "") -> str:
    """Why one source was left out, in plain words: of an answer others give (answered), or beside a refusal. A
    source that isn't live on this server is named as such (hard rule 2: shown, never hidden), with no "just now":
    waiting won't change it. It matched the condition's name only; whether it covers the places and years asked
    isn't known, so it is never said to hold them (hard rule 1). `page` (golive.page_words) says where the
    publisher has its figures, and ends the note so the link ends it."""
    if e.code == "not_live":
        where = "it was left out of this answer" if answered else "it wasn't read"
        return (
            f"{title} also matches this condition, but isn't yet live on this server, so {where}; it is listed "
            "with list_sources, marked not yet live."
            + (f" If it covers what was asked, {page}" if page else "")
        )
    if not answered:
        return f"{title} couldn't be read just now: {plain(e)}"
    return f"{title} was left out of this answer because it couldn't be read just now: {plain(e)}"


def first_reason(kept: QueryRefused | None, e: QueryRefused) -> QueryRefused:
    """The refusal to give when no source answers: the first one, except that a reason that may clear on its own (a
    source unreachable just now) comes before "not live", so trying again is never hidden behind it."""
    if kept is None or (kept.code == "not_live" and e.code != "not_live"):
        return e
    return kept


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
        self.first = first_reason(self.first, e)
        from health_data_registry.golive import page_words_for

        page = page_words_for(ds)
        self.why.setdefault(ds.id, left_out_note(f"{ds.entry.title} ({ds.id})", e, page=page))
        self.refused.setdefault(
            ds.id, left_out_note(f"{ds.entry.title} ({ds.id})", e, answered=False, page=page)
        )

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
            + "get_series shows that figure as published, and list_caveats says what is not yet confirmed about it."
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
) -> tuple[list[RateRow], list[str], list[Dataset]]:
    """Rows for every case series the condition matches. A source that can't be read goes to `unread` (when
    given) and the others still answer; the second value is the places asked that no series matched."""
    cases = count_series(registry, condition, source_id=source_id)
    pop, pop_years = populations(engine, _population_series(registry), locations, year_start, year_end)
    band_pops = _band_populations(registry, engine, cases, locations, year_start, year_end, unread)
    covered: set[int] | None = None
    rows: list[RateRow] = []
    found: set[str] = set()
    used: list[Dataset] = []
    for ds, s in cases:
        try:
            got, miss = read_series(engine, ds, s, locations, year_start, year_end)
        except QueryRefused as e:
            if unread is None:
                raise
            unread.add(ds, e)
            continue
        found |= {loc for loc in locations if loc not in miss}
        rule = unreliable_rule(ds)
        if got:
            used.append(ds)
        for o in got:
            flags: list[str] = []
            denom, pds = pop.get((o.place, o.year), (None, None))
            # A count of some ages only (people aged 13 and over) is divided by the population of those ages where
            # one is loaded; elsewhere by the whole population, and the row says so (ADR 0018).
            pop_ages: str | None = None
            whole: float | None = None
            ages_flag: str | None = None
            if s.ages is not None:
                band = _band_denominator(band_pops, s.ages, o.place, o.year)
                if band is not None:
                    whole = denom
                    (denom, pds), pop_ages = band, s.ages.words()
                    ages_flag = _ages_matched(pop_ages)
                else:
                    ages_flag = _ages_unmatched(s.ages, f"{o.place} in {o.year}")
            est = None
            part = partial_area(ds, s, o.raw_place)
            no_rate = no_rate_reason(ds, s)
            if no_rate:
                flags.append(f"counts {no_rate[1]}, so no rate per 100,000 people")
            elif o.not_total:
                flags.append(f"{o.not_total}; no rate")
            elif o.value is None and o.suppressed:
                flags.append(
                    f"{o.suppressed} value{'s' if o.suppressed != 1 else ''} in this count suppressed or missing "
                    "in the source, so no total and no rate (it is not zero)"
                )
            elif o.value is None:
                flags.append(f"count {_no_number_why(ds, o)} in the source, so no rate (it is not zero)")
            elif not is_count(o.value):
                flags.append(
                    f"the source's count {o.value:g} is not a whole, non-negative number of cases, so no rate"
                )
            elif part:
                flags.append(
                    f"the count covers only part of {o.place} ({part}), so no rate against its population"
                )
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
                if ages_flag:
                    flags.append(ages_flag)
                if rule and rule.applies(o.value, est):
                    flags.append(f"unreliable by the source's own rule: {rule.text}")
            if o.flag:
                flags.append(f"source flag: {o.flag}")
            if _may_change(o.status, ds):
                flags.append("provisional: may change")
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
                    pop_ages,
                    whole,
                    s.condition,
                )
            )
            if pds is not None:
                used.append(pds)
    return rows, _not_found(locations, found), used


def _restatement_notes(observations: Sequence[str]) -> list[str]:
    """When an answer holds a running total's two observations of the same year, what each is (ADR 0018)."""
    if RESTATEMENT not in observations:
        return []
    return [
        f"Each year can have two figures, each worked out on its own and never merged (observation_type): "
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
            else f"{ds.id}: the source's contract records no unreliable-rate rule for a computed rate "
            f"({ds.contract.unreliable.description}), so none is flagged; with small counts read the interval, "
            "which is wide."
        )
    return notes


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
    if not _population_series(registry):
        return _no_population(fmt)
    matches = count_series(registry, condition, source_id=source_id)
    if not matches:
        return _unknown(
            registry, condition, "counts of cases, deaths or hospitalized patients", fmt, source_id
        )
    if _all_without_rate(matches):
        return _no_human_rate(condition, matches, fmt)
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
        "Method: crude rate = count / Census July 1 population x 100,000, with the exact Poisson (Garwood) 95% "
        "interval for the count divided by the population. The count is in the cases column; the measure column "
        "says whether it counts cases, deaths or hospitalized patients."
        + _own_count([r.case_ds for r in rows]),
        "What this can't say: the interval covers chance variation in the count only, not error in the population "
        "estimate. " + _CANT_SAY_SURVEILLANCE + " " + CRUDE_WARNING,
        *_rule_notes([r.case_ds for r in rows]),
        *_restatement_notes([r.observation for r in rows]),
        *_not_cases_notes([(r.label, r.measure) for r in rows]),
        *dict.fromkeys(n for r in rows if (n := r.unit_note)),
    ]
    if unmatched:
        out_notes.append(f"No rows for: {', '.join(unmatched)}.")
        out_notes += _whole_area_notes(matches, unmatched)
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
    if not _population_series(registry):
        return _no_population(fmt)
    matches = count_series(registry, condition, source_id=source_id)
    if not matches:
        return _unknown(
            registry, condition, "counts of cases, deaths or hospitalized patients", fmt, source_id
        )
    if _all_without_rate(matches):
        return _no_human_rate(condition, matches, fmt)
    unread = Unread()
    try:
        a_rows, _, used_a = _rate_rows(registry, engine, condition, [location], year, year, unread, source_id)
        b_rows, _, used_b = _rate_rows(
            registry, engine, condition, [loc_b], year_b, year_b, unread, source_id
        )
        notes = unread.notes() + _source_notes(engine, used_a + used_b, _conditions(a_rows + b_rows))
    except QueryRefused as e:
        return refusal(e, fmt)
    if not (a_rows or b_rows) and unread.first is not None:
        return refusal(unread.first, fmt)  # the only sources that could answer couldn't be read
    # Both sides come from one series (same source and label), so a ratio never mixes two kinds of count.
    found = sorted({(r.case_ds.id, r.label) for r in a_rows + b_rows})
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
    # One comparison per kind of figure present on both sides (a running total's year-end figure and next year's
    # restatement of it), each on its own: a ratio never sets one kind against the other.
    pairs = []
    for obs in dict.fromkeys(r.observation for r in a_rows + b_rows):
        a_obs = next((r for r in a_rows if r.est and r.observation == obs), None)
        b_obs = next((r for r in b_rows if r.est and r.observation == obs), None)
        if a_obs is not None and b_obs is not None:
            pairs.append((a_obs, b_obs))
    if not pairs:
        kinds_a = list(dict.fromkeys(r.observation for r in a_rows if r.est))
        kinds_b = list(dict.fromkeys(r.observation for r in b_rows if r.est))
        if kinds_a and kinds_b:
            # Both sides have a rate, but of different kinds (a running total's year-end figure on one side, next
            # year's restatement on the other): neither side is to blame, and the two are never set against each other.
            reason = (
                f"{location} in {year} has a rate only as {', '.join(kinds_a)} and {loc_b} in {year_b} only as "
                f"{', '.join(kinds_b)}, and a comparison uses the same kind of figure on both sides"
            )
        else:
            side, rows = ((location, year), a_rows) if not kinds_a else ((loc_b, year_b), b_rows)
            why = "; ".join(rows[0].flags) if rows else "no count was found"
            reason = f"A rate for {side[0]} in {side[1]} can't be worked out ({why})"
        return message(
            f"{reason}, so the comparison can't be made."
            + unread.sentences()
            + " Try get_rate to see which years and places have counts and populations.",
            fmt,
            refused="no_rate",
        )
    cols = ["what", "estimate", "lower_95", "upper_95", "cases", "population", "period_status", "flags"]
    table: list[list[Any]] = []
    like_for_like = False
    for a, b in pairs:
        table += _comparison_rows(a, b, len(pairs) > 1)
        # Divided by different populations (people aged 13 and over on one side, everyone on the other): the same
        # comparison with both counts over the whole population, beside it (ADR 0018).
        if a.pop_ages != b.pop_ages and (wa := _on_whole_population(a)) and (wb := _on_whole_population(b)):
            table += _comparison_rows(wa, wb, len(pairs) > 1, " (both on the whole population)")
            like_for_like = True
    a, b = pairs[0]
    out_notes = [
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
    if a.year != b.year:
        try:
            defs = case_definition_years(a.case_ds, _series_condition(a.case_ds, a.label))
        except QueryRefused as e:
            return refusal(e, fmt)
        changes = [y for y, _ in defs if min(a.year, b.year) < y <= max(a.year, b.year)]
        if changes:
            out_notes.insert(0, f"The case definition changed in {', '.join(map(str, changes))}, between the two "
                             "years compared: part of any difference may be the definition, not the disease.")  # fmt: skip
        elif not defs:
            out_notes[0:0] = _open_definition_notes(a.case_ds, sorted({a.year, b.year}))
    if any(_may_change(x.status, x.case_ds) for pair in pairs for x in pair):
        out_notes.append("At least one count is provisional and may change.")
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
    rr_label = f"rate ratio ({name_a} / {name_b})"
    if cb == 0:
        table.append([rr_label, None, None, None, "", "", "",
                      f"not computed: {name_b} has no cases, so the ratio has no upper limit"])  # fmt: skip
    else:
        rr = stats.rate_ratio_exact(ca, pa, cb, pb) if small else stats.rate_ratio(ca, pa, cb, pb)
        how = "exact conditional interval (fewer than 5 cases in a group)" if small else ""
        table.append([rr_label, _sig(rr.value), _sig(rr.lower), _sig(rr.upper), "", "", "", how])  # fmt: skip
    rd_label = f"rate difference per 100,000 ({name_a} - {name_b})"
    if small:
        table.append([rd_label, _sig(rd.value), None, None, "", "", "",
                      "no interval: with fewer than 5 cases in a group the normal approximation is not "
                      "trustworthy; use the rate ratio's exact interval"])  # fmt: skip
    else:
        table.append([rd_label, _sig(rd.value), _sig(rd.lower), _sig(rd.upper), "", "", "", ""])  # fmt: skip
    return table


def _series_condition(ds: Dataset, label: str) -> str:
    return next((s.condition for s in ds.semantic.series if s.label == label), label)


# ---------------------------------------------------------------------------------- get_trend


def _span(years: set[int]) -> str:
    return f"{min(years)}-{max(years)}" if years else "no years (no population source is loaded)"


def _segments(years: Sequence[int], changes: Sequence[tuple[int, str]]) -> list[tuple[int | None, list[int]]]:
    """Split years where the case definition changed: [(effective year or None, years in that segment)]."""
    starts = [y for y, _ in changes]
    out: dict[int | None, list[int]] = {}
    for y in sorted(years):
        eff = max((s for s in starts if s <= y), default=None)
        out.setdefault(eff, []).append(y)
    return list(out.items())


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
    if fit_on == "rates" and _not_human(matches):
        if _all_without_rate(matches):
            return message(
                f"No trend in rates per 100,000 people is given for '{condition}': "
                + "; ".join(_not_human(matches))
                + ".",
                fmt,
                refused=_no_rate_code(matches),
                next_step='Ask again with fit_on="counts" for a trend in the counts themselves, or use get_series '
                "to read them as published.",
            )
        skipped = _not_human(matches)
        matches = [(ds, s) for ds, s in matches if not no_rate_reason(ds, s)]
    else:
        skipped = []
    on_rates = fit_on == "rates"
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
    no_denominator: list[str] = []
    unread = Unread()
    try:
        pop, pop_years = populations(engine, _population_series(registry), [location], year_start, year_end)
        band_pops = _band_populations(registry, engine, matches, [location], year_start, year_end, unread)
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
            for observation in dict.fromkeys(o.observation for o in got):
                sub = [o for o in got if o.observation == observation]
                for eff, years in _segments([o.year for o in sub], changes):
                    seg = [o for o in sub if o.year in years]
                    left_out = [f"{o.year} not the year's total ({o.not_total})" for o in seg if o.not_total]
                    left_out += [
                        f"{o.year} {_no_number_why(ds, o)}"
                        for o in seg
                        if o.value is None and not o.not_total
                    ]
                    partial = [
                        o for o in seg if o.value is not None and not o.not_total and _in_progress(o.status)
                    ]
                    left_out += [
                        f"{o.year} still in progress (its count so far is its own row)" for o in partial
                    ]
                    so_far += [
                        [o.place, s.label, str(o.year), 0, None, None, None, fit_text, eff if eff is not None else "",
                         f"count so far {o.value:g} ({o.status}): a year still in progress is not a whole year, so "
                         "it is never fitted", None, ds.id, observation]
                        for o in partial
                    ]  # fmt: skip
                    pts = [
                        o
                        for o in seg
                        if o.value is not None and not o.not_total and not _in_progress(o.status)
                    ]
                    part = partial_area(ds, s, seg[0].raw_place)
                    if part and on_rates:
                        no_denominator.append(
                            f"{seg[0].place}: {ds.id} counts cover only part of the place ({part})"
                        )
                        continue
                    if part:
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
                            else f"'{s.label}': the count is of {s.ages.words()}, and no Census population of "
                            f"those ages is loaded for {pts[0].place} in {', '.join(map(str, no_band))}, so the "
                            "fit uses the whole population for every year: its rates are lower than the rates "
                            f"among {s.ages.words()}. The trend itself is off only as far as the share of "
                            f"{s.ages.words()} changes over those years."
                        )
                    denoms = [src_pop.get((o.place, o.year), (None, None))[0] for o in pts]
                    missing = [str(o.year) for o, d in zip(pts, denoms, strict=True) if d is None or d <= 0]
                    if on_rates and missing:
                        no_denominator.append(f"{pts[0].place} in {', '.join(missing)}")
                        continue
                    fit = stats.poisson_trend(
                        [o.year for o in pts],
                        [float(_count(o.value, f"the {o.year} count")) for o in pts],
                        [float(d or 0) for d in denoms] if on_rates else None,
                    )
                    if on_rates:
                        used += [src_pop[(o.place, o.year)][1] for o in pts[:1]]
                        # Said only of a fit that ran, so the note never describes one that was skipped.
                        if ages_note is not None and ages_note not in notes:
                            notes.append(ages_note)
                    table.append([
                        pts[0].place, s.label, f"{min(o.year for o in pts)}-{max(o.year for o in pts)}", len(pts),
                        _sig(fit.apc), _sig(fit.lower), _sig(fit.upper), fit_text,
                        eff if eff is not None else "", "; ".join(left_out), _sig(fit.dispersion, 3), ds.id,
                        observation,
                    ])  # fmt: skip
            if changes:
                notes.append(
                    f"{ds.id}: the case definition changed in {', '.join(str(y) for y, _ in changes)}; the trend is "
                    "split there and the parts are never joined."
                )
            elif contract_property(ds, "caseDefinitionYearsUnrecorded"):
                notes.append(_case_definition_note(ds, changes))
            else:
                undeclared.setdefault(ds.id, (ds, set()))[1].update(o.year for o in got)
        notes += _source_notes(engine, used, conditions)
    except (QueryRefused, stats.StatsError) as e:
        if isinstance(e, stats.StatsError):
            return message(
                f"The trend can't be estimated from these counts: {e}. Use get_series to see the yearly values.",
                fmt,
                refused="no_trend",
            )
        return refusal(e, fmt)
    if not table and not used and unread.first is not None:
        return refusal(unread.first, fmt)  # the only sources that could answer couldn't be read
    if no_denominator and not table:
        return message(
            "A trend in rates needs a Census population for every year fitted (and counts that cover the whole "
            f"place), and it is missing for: {'; '.join(no_denominator)}. Census estimates here cover "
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
            "A year still in progress (running total so far) is never fitted: it is not the whole year's count. Its "
            "count so far is shown as its own row, with no percent change. Year-end running totals are used and stay "
            "provisional."
            + (
                " include_provisional no longer adds a year in progress to the fit."
                if include_provisional
                else ""
            )
        )
    out_notes[0:0] = [
        n for ds, years in undeclared.values() for n in _undeclared_definition_notes(ds, sorted(years))
    ]
    out_notes += _restatement_notes([str(r[-1]) for r in table])
    out_notes += unread.notes()
    if too_few:
        out_notes.append("Not fitted (fewer than 3 usable years): " + "; ".join(too_few) + ".")
    if no_denominator:
        out_notes.append("Not fitted (no population for every year): " + "; ".join(no_denominator) + ".")
    if skipped:
        out_notes.append("Not fitted on rates: " + "; ".join(skipped) + ".")
    out_notes += _not_cases_notes(
        [(str(r[1]), s.measure) for ds, s in matches for r in table if r[1] == s.label]
    )
    out_notes += list(
        dict.fromkeys(
            n for ds, s in matches if any(r[1] == s.label for r in table) and (n := unit_note(ds, s))
        )
    )
    out_notes += spelling_notes([str(r[1]) for r in table])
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
            "zero would understate the rate, so no age-adjusted rate is shown. Use get_rate for the crude rate.",
            fmt,
            refused="suppressed_age_group",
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
    out_notes = [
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
        *([f"Next step: {why.next_step}"] if why.next_step else []),
        "Next step: compare crude rates only between places or years with similar age structures, and say in your "
        "write-up that they are not age-adjusted. The IHME GBD connector has age-standardised estimates.",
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
    try:
        notes = _source_notes(engine, [ds], {ds.id: answered})
    except QueryRefused as e:
        return refusal(e, fmt)
    weekly = {(o.year, int(o.extra[0])): o.value for o in rows}
    flags = {(o.year, int(o.extra[0])): o.flag for o in rows}
    place = rows[0].place if rows else location
    meaning = {c: m for col in ds.contract.columns for c, m in col.flag_codes}
    no_cases = {c.no_cases_code for c in ds.contract.columns if c.no_cases_code}

    def total(y: int, first: int) -> float | str:
        span = range(first, first + WINDOW)
        vals = [weekly.get((y, w), "absent") for w in span]
        if "absent" in vals:
            return f"{y} weeks {first}-{first + WINDOW - 1} are not in the data"
        if any(v is None for v in vals):
            # An empty week is never a zero, whatever its flag: say which flag it carries, in the codebook's words.
            codes = sorted({str(flags[(y, w)]) for w in span if weekly[(y, w)] is None and flags.get((y, w))})
            why = "; ".join(f"'{c}' = {meaning[c]}" if c in meaning else f"'{c}'" for c in codes)
            return f"{y} weeks {first}-{first + WINDOW - 1} include a week with no number, " + (
                f"publisher flag {why}" if why else "suppressed or missing"
            )
        return float(sum(v for v in vals if isinstance(v, float)))

    # The baseline is the past years the data holds, up to CDC's 5: a source that starts later gives a shorter
    # baseline, said plainly, rather than none.
    # Every year from the earliest the data holds up to last year is used: a year missing inside that span is a
    # gap ("not in the data"), never quietly left out of the baseline.
    first_held = min((o.year for o in rows if year - HISTORY_YEARS <= o.year < year), default=year)
    held = list(range(year - 1, first_held - 1, -1))
    current = total(year, week - WINDOW + 1)
    history = [
        total(y, first) for y in held for first in (week - 2 * WINDOW + 1, week - WINDOW + 1, week + 1)
    ]
    problems = [t for t in [current, *history] if isinstance(t, str)]
    if not held:
        problems.insert(0, f"no year before {year} is in the data for {place}")
    if problems:
        flagged = [(y, w) for (y, w), v in weekly.items() if v is None and str(flags.get((y, w))) in no_cases]
        code_words = "; ".join(f"'{c}' ('{meaning.get(c, 'no number')}')" for c in sorted(no_cases))
        return message(
            f"CDC's historical-limits check needs complete weekly counts for this year and at least one past year "
            f"(CDC uses {HISTORY_YEARS}), and some weeks are not in the data or have no number: "
            f"{'; '.join(problems[:3])}"
            + ("; and more" if len(problems) > 3 else "")
            + ". A week with no number is never counted as 0, so no signal is shown."
            + (
                f" {len(flagged)} of the {len(weekly)} weeks read here are marked {code_words} by the publisher. "
                "They are read as no number, not as zero."
                if flagged
                else ""
            ),
            fmt,
            refused="incomplete_history",
            next_step="Use get_series for the weekly counts that are there, or ask about a place or week whose "
            "4-week windows all have numbers.",
        )
    hist = [h for h in history if isinstance(h, float)]
    try:
        sig = stats.historical_limits(float(current), hist)
    except stats.StatsError as e:
        return message(
            f"The check can't be made: {e}. Use get_series to see the counts.", fmt, refused="no_signal"
        )
    words = {
        "above": "above historical limits",
        "below": "below historical limits",
        "within": "within limits",
    }
    cols = ["location", "condition", "year", "weeks", "current_4_week_total", "historical_mean", "historical_sd",
            "ratio", "lower_limit", "upper_limit", "signal", "source_id"]  # fmt: skip
    table = [[place, s.label, year, f"{week - WINDOW + 1}-{week}", sig.current, _sig(sig.mean), _sig(sig.sd),
              _sig(sig.ratio), _sig(sig.lower_limit), _sig(sig.upper_limit), words[sig.flag], ds.id]]  # fmt: skip
    out_notes = [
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


@asks_places("locations")
@paged("get_rate")
def get_rate(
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
    return published.either(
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
    )


def _count_group_dimension(
    registry: Registry, condition: str, group_by: str, source_id: str | None
) -> str | None:
    """The declared name of the categorical dimension `group_by` names in a count series of the condition (never
    its place or time), or None when no such series declares one."""
    for ds, s in count_series(registry, condition, source_id=source_id):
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
    fmt: Fmt = "csv",
) -> Result | Out:
    if group_by is not None:
        # Two groups of one declared dimension (sex, race and ethnicity, age group): the publisher's own figures.
        # A condition published only as counts by group has no rate per group here: a group's rate needs that
        # group's own population, and a group's count is never divided by everyone's (it would understate it).
        # Only for a dimension a matched count series declares, with both groups named: anything else falls
        # through to published.compare_rates, which lists the dimensions there are and asks for both groups.
        dim = _count_group_dimension(registry, condition, group_by, source_id)
        if (
            dim is not None
            and group
            and other_group
            and not published.matches(registry, condition, source_id)
        ):
            return message(
                f"'{condition}' is published as counts (cases, deaths or hospitalized patients) by {dim}, not as "
                "rates. A rate for one "
                f"group needs that group's own population, and no rate per group is worked out from counts here: "
                "a group's count divided by the whole population would understate its rate.",
                fmt,
                refused="no_population_by_group",
                next_step="Use get_series to read each group's count as published (describe_dataset lists the "
                "groups), or get_rate for the crude rate of the whole population.",
            )
        return published.compare_rates(
            registry, engine, condition=condition, location=location, year=year, other_location=other_location,
            other_year=other_year, week=week, fmt=fmt, group_by=group_by, group=group, other_group=other_group, source_id=source_id,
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
    )  # fmt: skip


@asks_places("location")
@paged("get_trend")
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
    fmt: Fmt = "csv",
) -> Result | Out:
    """Annual percent change from case counts (fit_on rates or counts); for a series the publisher computes
    itself (a rate, percent or estimate, weekly or yearly), a least-squares trend through its own figures."""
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
