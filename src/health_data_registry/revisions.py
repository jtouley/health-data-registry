"""compare_publications: one year's running total as two of the publisher's weekly tables printed it (#903).

NNDSS prints each week's table with two running totals per reporting area: the year's own cases to date (m3) and
the previous year's cases to the same week (m4). So year Y's figure through week w is printed twice: in year Y's
week-w table (m3) and again in year Y+1's week-w table (m4, CDC's revised provisional figure). A clinician asks
whether the figure for their area changed between the two. This pairs them, one row per reporting area, from
declarations only: the semantic model's running-total metric (a cumulative_latest metric's measure, its restated_by
measure and its order_by dimension), the contract's total rows, flag columns and codes, place keys and printed-under
heading, and the place kind (place_level) the weekly mart's contract derives from them. No column name, place name or
dataset id is written here (hard rule 16).

What it never does (ADR 0018; hard rules 1 and 2):
- add running totals across weeks, or pair two different weeks as one: a 53-week year's week 53 has no counterpart in
  a 52-week table, and the row says so;
- call either figure final, or the later one final because the two match: both are weekly provisional tables;
- read a cause into a revision from its direction;
- turn a flag into 0: a value with no number keeps its flag, and a pair with one is its own transition;
- join a key that names more than one row on a side: the pair is shown as ambiguous, with every row it names in the
  trace, so rows are never multiplied.
"""

from __future__ import annotations

import datetime as dt
import functools
import statistics
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from health_data_registry import stats
from health_data_registry.deadline import DeadlineExceeded
from health_data_registry.live import asks_places
from health_data_registry.paging import paged
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Dataset, Registry, Series, label_key, standing_notes
from health_data_registry.tools import (
    Fmt,
    Out,
    Result,
    SeriesRow,
    _failure_note,
    _match_places,
    _sql,
    message,
    provenance_notes,
    row_case_status,
    series_for,
    unknown_condition,
)

NUMBER = "number"
# A pair's status: every reporting area has exactly one, and the summary counts each.
MATCHED = "matched"
ORIGINAL_MISSING = "no row in the original table"
LATER_MISSING = "no row in the later table"
LATER_NOT_YET = "later table not yet at this week"
NO_LATER_WEEK = "later year has no such week"
NO_LATER_TABLE = "later table not loaded"
AMBIGUOUS = "ambiguous: more than one row for this area"
STATUSES = (MATCHED, ORIGINAL_MISSING, LATER_MISSING, LATER_NOT_YET, NO_LATER_WEEK, NO_LATER_TABLE, AMBIGUOUS)
# Each row's role in the counts: reporting areas are counted; the national row and the other summary rows are shown
# but never counted with them (a summary row adds up areas already counted).
AREA, NATIONAL, SUMMARY = "reporting area", "national row", "summary row"
_ROLE_ORDER = {NATIONAL: 0, AREA: 1, SUMMARY: 2}

COLUMNS = [
    "reporting_area", "row_role", "place_level", "condition", "reference_year", "through_week",
    "weeks_in_reference_year", "covers", "original_table", "original_value", "original_flag", "original_state",
    "original_case_status", "later_table", "later_value", "later_flag", "later_state", "later_case_status",
    "pairing_status", "transition", "difference", "absolute_difference", "direction", "trace", "source_id",
    "retrieved_at",
]  # fmt: skip


def weeks_in_mmwr_year(year: int) -> int:
    """52 or 53: the MMWR week of the last day of December that still falls in its own MMWR year (stats.mmwr_week,
    from CDC's MMWR Weeks fact sheet)."""
    day = dt.date(year, 12, 31)
    while True:
        y, w = stats.mmwr_week(day)
        if y == year:
            return w
        day -= dt.timedelta(days=7)


def covers(week: int, weeks: int) -> str:
    """What a running total through `week` covers, in words that never let a part year read as a whole one."""
    if week >= weeks:
        return f"the whole MMWR year (weeks 1-{weeks} of {weeks})"
    return f"part of the MMWR year (weeks 1-{week} of {weeks})"


class Roles(NamedTuple):
    """The columns a comparison reads, each found through a declaration."""

    area: str
    year: str
    week: str
    condition: str
    original: str
    later: str
    original_flag: str | None
    later_flag: str | None
    order: str | None


def roles(ds: Dataset, s: Series) -> Roles | None:
    """The columns for a series whose metric is a running total that the next period's table prints again
    (cumulative_latest with restated_by and order_by, by place); None for any other series."""
    sem = ds.semantic
    m = sem.metric(s.metric)
    if m.aggregation != "cumulative_latest" or m.restated_by is None or m.order_by is None:
        return None
    if not s.location_dimension or not m.exclude_total_rows:
        return (
            None  # the comparison is by reporting area; a metric pinned to the national row alone is not one
        )
    pinned = [k for k in s.filters if k != s.location_dimension]
    if len(pinned) != 1:
        return None
    original = sem.measure(m.measure).column
    later = sem.measure(m.restated_by.measure).column
    oflag, lflag = ds.contract.flag_column(original), ds.contract.flag_column(later)
    area = sem.dimension(s.location_dimension).column
    printed = ds.contract.column(area).printed_under
    return Roles(
        area=area,
        year=sem.dimension(s.time_dimension).column,
        week=sem.dimension(m.order_by).column,
        condition=sem.dimension(pinned[0]).column,
        original=original,
        later=later,
        original_flag=oflag.name if oflag else None,
        later_flag=lflag.name if lflag else None,
        order=printed[1] if printed else None,
    )


@functools.cache
def _place_level_sql(root: Path, dataset_id: str) -> str | None:
    """The place_level expression of the weekly mart built from this source (its model contract's derivedBy over
    the intermediate columns), so pairs use the place kinds the marts use; None when no mart declares one."""
    from health_data_registry.transform_gen import hand_written_derived_sql, model_contracts

    found: list[tuple[int, str]] = []
    for _path, mc in model_contracts(root):
        obj = (mc.raw.get("schema") or [{}])[0]
        custom = {p.get("property"): p.get("value") for p in obj.get("customProperties") or []}
        conformed = custom.get("conformedDimensions")
        if custom.get("source") != dataset_id or not isinstance(conformed, Mapping):
            continue
        place, time = conformed.get("place") or {}, conformed.get("time") or {}
        level = place.get("level") if isinstance(place, Mapping) else None
        for prop in obj.get("properties") or []:
            if not level or prop.get("name") != level:
                continue
            derived = {p.get("property"): p.get("value") for p in prop.get("customProperties") or []}.get(
                "derivedBy"
            )
            if isinstance(derived, Mapping):
                weekly = isinstance(time, Mapping) and time.get("grain") == "week"
                found.append((0 if weekly else 1, hand_written_derived_sql(derived)))
    return min(found)[1] if found else None


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _fetch(
    registry: Registry, engine: Engine, ds: Dataset, r: Roles, label: str, years: tuple[int, int]
) -> list[dict[str, Any]]:
    """The source's rows for one condition label in two years, with the contract's derived columns (total rows,
    printed-under heading, partial places) and the weekly mart's place_level. Trusted SQL: quoted contract
    identifiers, the contract's own declared expressions, and bound values."""
    from health_data_registry.transform_gen import TOTAL_ROW, derived_columns

    derived = derived_columns(ds.contract)
    names = {name for name, *_ in derived}
    level = _place_level_sql(registry.root, ds.id)
    if level is not None and not _reads_only(level, names | ds.contract.column_names):
        level = None
    cols = [r.area, r.year, r.week, r.original, r.later, r.original_flag, r.later_flag]
    picked = ", ".join(dict.fromkeys(_q(c) for c in cols if c))
    trace = f"cast({_q(r.order)} as varchar)" if r.order else "NULL"
    exprs = ",\n  ".join(f"{sql} AS {_q(name)}" for name, _t, sql, _d in derived)
    # Trusted SQL from parts built here (tools._sql): quoted contract identifiers, the contract's own declared
    # expressions, and bound values.
    sql = _sql(
        "WITH t AS (SELECT * FROM", _q(ds.id), "WHERE", _q(r.condition), "= ? AND", _q(r.year), "IN (?, ?)),",
        "i AS (SELECT t.*,", exprs, "FROM t)",
        "SELECT", picked + ",", _q(TOTAL_ROW), "AS _total,", level or "NULL", "AS _level,", trace, "AS _trace",
        "FROM i ORDER BY ALL",
    )  # fmt: skip
    got_cols, rows = engine.select(ds.id, sql, [label, *years])
    return [dict(zip(got_cols, row, strict=True)) for row in rows]


def _reads_only(sql: str, columns: set[str] | frozenset[str]) -> bool:
    """Whether every quoted identifier in a derived expression is a column this query has (a mart's derivedBy may
    read a column of its own intermediate model that this read does not build)."""
    import re

    return all(name in columns for name in re.findall(r'"((?:[^"]|"")+)"', sql))


class Side(NamedTuple):
    """One table's row for one area and week."""

    value: Any
    flag: str | None
    trace: str


def _state(side: Side | None, codes: Mapping[str, str]) -> str:
    """What one side holds: a number (whatever flag sits beside it: through 2024 NNDSS prints '-' beside counts),
    the publisher's flag with its codebook meaning, or an empty cell with no flag."""
    if side is None:
        return "no row"
    if side.value is not None:
        return NUMBER
    code = (side.flag or "").strip()
    if not code:
        return "empty, no flag"
    return f"'{code}' ({codes[code]})" if code in codes else f"'{code}' (a code the contract doesn't list)"


def _codes(ds: Dataset, flag_column: str | None) -> dict[str, str]:
    return dict(ds.contract.column(flag_column).flag_codes) if flag_column else {}


class Pair(NamedTuple):
    row: list[Any]
    role: str
    level: str
    status: str
    transition: str
    difference: float | None


def _pairs(
    ds: Dataset,
    s: Series,
    r: Roles,
    rows: list[dict[str, Any]],
    *,
    year: int,
    week: int,
    places: Mapping[Any, str] | None,
    retrieved_at: str,
) -> list[Pair]:
    col = ds.contract.column(r.area)
    nation = {label_key(p.label) for p in ds.contract.conformed_places if p.level == "nation" and p.label}
    weeks_ref, weeks_next = weeks_in_mmwr_year(year), weeks_in_mmwr_year(year + 1)
    later_rows = [x for x in rows if x[r.year] == year + 1]
    later_last = max((int(x[r.week]) for x in later_rows), default=None)
    by: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    meta: dict[str, dict[str, Any]] = {}
    for x in rows:
        if int(x[r.week]) != week:
            continue
        raw = x[r.area]
        if places is not None and raw not in places:
            continue
        key = col.canonical_label(str(raw))
        by[(key, int(x[r.year]))].append(x)
        meta.setdefault(key, x)
    ocodes, lcodes = _codes(ds, r.original_flag), _codes(ds, r.later_flag)
    agency = ds.entry.agency
    original_table = f"{agency}'s {year} weekly table, week {week}: cases so far in {year} ({r.original})"
    later_table = (
        f"{agency}'s {year + 1} weekly table, week {week}: cases in {year} to the same week ({r.later})"
    )
    out: list[Pair] = []
    for key, x in meta.items():
        o_rows, l_rows = by.get((key, year), []), by.get((key, year + 1), [])
        role = NATIONAL if key in nation else SUMMARY if x["_total"] else AREA
        level = str(x["_level"] or "")
        name = (places or {}).get(x[r.area]) or col.display_label(str(x[r.area]))
        o = (
            Side(o_rows[0][r.original], o_rows[0].get(r.original_flag or ""), str(o_rows[0]["_trace"] or ""))
            if len(o_rows) == 1
            else None
        )
        lt = (
            Side(l_rows[0][r.later], l_rows[0].get(r.later_flag or ""), str(l_rows[0]["_trace"] or ""))
            if len(l_rows) == 1
            else None
        )
        if len(o_rows) > 1 or len(l_rows) > 1:
            status = AMBIGUOUS
        elif o is None:
            status = ORIGINAL_MISSING
        elif lt is None:
            status = (
                NO_LATER_TABLE
                if later_last is None
                else NO_LATER_WEEK
                if week > weeks_next
                else LATER_NOT_YET
                if week > later_last
                else LATER_MISSING
            )
        else:
            status = MATCHED
        o_state, l_state = _state(o, ocodes), _state(lt, lcodes)
        transition = f"{o_state} -> {l_state}" if status == MATCHED else ""
        diff = (
            float(lt.value) - float(o.value)
            if status == MATCHED and o is not None and lt is not None and o_state == l_state == NUMBER
            else None
        )
        trace = "; ".join(
            [f"{year} table row {t['_trace'] or '(no order key)'}" for t in o_rows]
            + [f"{year + 1} table row {t['_trace'] or '(no order key)'}" for t in l_rows]
        )
        statuses = (
            row_case_status(ds, s, SeriesRow(name, year, None, "", None, None)),
            row_case_status(ds, s, SeriesRow(name, year, None, "", None, None, observation_type="subsequent_year_restatement")),
        )  # fmt: skip
        out.append(
            Pair(
                [name, role, level, s.condition, year, week, weeks_ref, covers(week, weeks_ref), original_table,
                 o.value if o else None, o.flag if o else None, o_state if len(o_rows) <= 1 else f"{len(o_rows)} rows",
                 statuses[0], later_table, lt.value if lt else None, lt.flag if lt else None,
                 l_state if len(l_rows) <= 1 else f"{len(l_rows)} rows", statuses[1], status, transition,
                 _num(diff), _num(abs(diff)) if diff is not None else None,
                 ("up" if diff > 0 else "down" if diff < 0 else "unchanged") if diff is not None else "", trace,
                 ds.id, retrieved_at],
                role, level, status, transition, diff,
            )
        )  # fmt: skip
    out.sort(key=lambda p: (_ROLE_ORDER[p.role], p.level, str(p.row[0])))
    return out


def _num(v: float | None) -> int | float | None:
    if v is None:
        return None
    return int(v) if float(v).is_integer() else v


def summary(pairs: Sequence[Pair], ds: Dataset, *, year: int, week: int) -> list[str]:
    """Counts by pairing status, place kind and transition over the reporting areas (summary rows and the national
    row never counted with them), and the national row on its own line. Differences are described, never added into
    a figure for a place: the absolute changes' total is a size of revision, not a count of cases."""
    areas = [p for p in pairs if p.role == AREA]
    lines = [
        f"{ds.id}, {year} through week {week}: {len(areas)} reporting areas (the publisher's summary rows and its "
        "national row are shown but not counted here)"
        + (
            "; by place kind: " + ", ".join(f"{k or 'not keyed'} {n}" for k, n in sorted(Counter(p.level for p in areas).items()))
            if areas
            else ""
        )
        + "."
    ]  # fmt: skip
    by_status = Counter(p.status for p in areas)
    lines.append(
        f"{ds.id}: by pairing: " + "; ".join(f"{s} {by_status[s]}" for s in STATUSES if by_status[s]) + "."
        if areas
        else f"{ds.id}: no reporting area has a row at this week."
    )
    numeric = [p.difference for p in areas if p.difference is not None]
    trans = Counter(p.transition for p in areas if p.status == MATCHED)
    if trans:
        parts = []
        for t, n in sorted(trans.items(), key=lambda kv: (-kv[1], kv[0])):
            if t == f"{NUMBER} -> {NUMBER}" and numeric:
                up, down = sum(d > 0 for d in numeric), sum(d < 0 for d in numeric)
                absd = [abs(d) for d in numeric]
                parts.append(
                    f"{t} {n} ({up} up, {down} down, {n - up - down} unchanged; median absolute change "
                    f"{_num(statistics.median(absd))}; absolute changes total {_num(sum(absd))})"
                )
            else:
                parts.append(f"{t} {n}")
        lines.append(
            f"{ds.id}: matched areas by what each table holds (original -> later): " + "; ".join(parts) + "."
        )
    for p in pairs:
        if p.role == NATIONAL:
            o, lt = p.row[9], p.row[14]
            lines.append(
                f"{ds.id}: the publisher's national row ({p.row[0]}), apart from the areas: {o if o is not None else p.row[11]} "
                f"in the {year} table, {lt if lt is not None else p.row[16]} in the {year + 1} table ({p.status}"
                + (f", difference {p.row[20]}" if p.row[20] is not None else "")
                + "). Areas' changes can offset one another, so a small national change can sit beside large local ones."
            )  # fmt: skip
    return lines


def _method(ds: Dataset, r: Roles, *, year: int, week: int, default_week: bool) -> str:
    weeks_ref, weeks_next = weeks_in_mmwr_year(year), weeks_in_mmwr_year(year + 1)
    said = (
        f"week {week}, the last week of {year}'s own tables (no week was asked for)"
        if default_week
        else f"week {week}, as asked"
    )
    text = (
        f"{ds.id}: each reporting area's running total for {year} through {said}, as two of {ds.entry.agency}'s "
        f"weekly tables printed it: the {year} table's own year-to-date ({r.original}) and the {year + 1} table's "
        f"prior-year year-to-date at the same week ({r.later}). Both are weekly provisional figures; neither is "
        "final, and the later one is not made final by matching or by being later. Each pair is one area at one "
        "week: nothing is added across weeks, and two different weeks are never paired. difference is later minus "
        "original, for two numbers only; a flag is never read as 0, and a pair with one keeps both sides as "
        "published (its transition says what each holds). Nothing here says why a figure changed: late reports, "
        "corrections, a change in what is counted or something else; the direction of a change is not a reason. "
        f"MMWR year {year} has {weeks_ref} weeks and {year + 1} has {weeks_next}."
    )
    if week > weeks_next:
        text += (
            f" The {year + 1} tables have no week {week}, so no area can be paired at it; ask for week={weeks_next} "
            f"for a same-week pair, which covers weeks 1-{weeks_next} of {year}'s {weeks_ref}, not the whole year."
        )
    return text


def _matches(
    registry: Registry, condition: str, source_id: str | None
) -> list[tuple[Dataset, Series, Roles]]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[Dataset, Series, Roles]] = []
    for ds, s in series_for(registry, condition, None, source_id):
        r = roles(ds, s)
        if r is None or (ds.id, s.condition) in seen:
            continue
        seen.add((ds.id, s.condition))
        out.append((ds, s, r))
    return out


@asks_places("locations")
@paged("compare_publications")
def compare_publications(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    year: int,
    week: int | None = None,
    locations: Sequence[str] = (),
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    matches = _matches(registry, condition, source_id)
    if not matches:
        if series_for(registry, condition, None, source_id):
            return message(
                f"'{condition}' is served here, but no source of it prints one year's running total again in the "
                "next year's table, so there are no two publications of the same figure to compare.",
                fmt,
                refused="no_publication_pairs",
                next_step="Use get_series to read its figures by year.",
            )
        return unknown_condition(registry, condition, fmt, "a running total printed in two tables", source_id)
    if week is not None and not 1 <= week <= weeks_in_mmwr_year(year):
        return message(
            f"MMWR year {year} has weeks 1-{weeks_in_mmwr_year(year)}, so there is no week {week} to compare.",
            fmt,
            refused="no_such_week",
            next_step=f"Ask for a week from 1 to {weeks_in_mmwr_year(year)}, or leave week out for the year's last week.",
        )
    rows: list[list[Any]] = []
    notes: list[str] = []
    summaries: list[str] = []
    for ds, s, r in matches:
        try:
            places: dict[Any, str] | None = None
            if locations:
                places, unmatched = _match_places(engine, ds, s, locations)
                if unmatched:
                    notes.append(f"{ds.id} has no reporting area for: {', '.join(unmatched)}.")
                if not places:
                    continue
            label = str(next(iter(s.filters.values())))
            got = _fetch(registry, engine, ds, r, label, (year, year + 1))
            m = engine.manifest(ds.id)
        except DeadlineExceeded:
            raise
        except QueryRefused as e:  # one source refusing must not hide another's pairs
            notes.append(_failure_note(ds, e))
            continue
        own = [int(x[r.week]) for x in got if x[r.year] == year]
        if not own:
            notes.append(f"{ds.id} has no rows for '{s.condition}' in {year}.")
            continue
        w = week if week is not None else max(own)
        pairs = _pairs(ds, s, r, got, year=year, week=w, places=places, retrieved_at=str(m.retrieved_at)[:19])
        rows += [p.row for p in pairs]
        summaries += summary(pairs, ds, year=year, week=w)
        notes.append(_method(ds, r, year=year, week=w, default_week=week is None))
        if len({p.row[12] for p in pairs} | {p.row[17] for p in pairs}) > 1:
            notes.append(
                f"{ds.id}: the two tables' case statuses differ for '{s.condition}' (original_case_status and "
                "later_case_status say what each counts), so part of a difference may be what is counted, not the "
                "disease."
            )
        notes += provenance_notes(ds, m)
        notes += [f"{ds.id}: {c}" for c in ds.entry.caveats_for([s.condition])]
        notes += [f"{ds.id}: {n}" for n in standing_notes(ds)]
    if not rows and not notes:
        return message(
            f"No reporting area has rows for '{condition}' in {year}.",
            fmt,
            refused="no_rows",
            next_step="Use get_series to see which years are loaded.",
        )
    return Result(COLUMNS, rows, notes, extra={"pairing_summary": summaries} if summaries else {})
