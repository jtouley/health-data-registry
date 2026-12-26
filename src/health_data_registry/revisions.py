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
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from health_data_registry import stats
from health_data_registry.deadline import DeadlineExceeded
from health_data_registry.live import asks_places
from health_data_registry.paging import paged
from health_data_registry.publisher_advice import Read
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import (
    Column,
    Contract,
    Dataset,
    GenericSeries,
    Registry,
    Series,
    label_key,
    label_key_sql,
)
from health_data_registry.tools import (
    Fmt,
    Out,
    Result,
    SeriesRow,
    _dataset_notes,
    _failure_note,
    _match_places,
    _place_of,
    _sql,
    message,
    named_advice_notes,
    row_case_status,
    series_for,
    spelled_years,
    spelling_note,
    unknown_condition,
)

NUMBER = "a number"
# A pair's status, as a plain sentence (CSV and JSON); every reporting area has exactly one, and the summary counts
# each. Its short code (STATUS_CODES) goes to fmt="json" only: doctors never see an engineering label (the user's
# standing product rule for #932).
MATCHED = "both tables have a figure"
ORIGINAL_MISSING = "the first table has no row for this area"
LATER_MISSING = "the later table has no row for this area"
LATER_NOT_YET = "the registry's copy of the later tables doesn't reach this week yet"
NO_LATER_WEEK = "the later year has no such week"
NO_LATER_TABLE = "the registry's copy has no tables for the later year"
LABEL_NOT_PRINTED = "the later tables print this condition under another name"
AMBIGUOUS = "the area appears more than once in a table, so its figures are not paired"
STATUSES = (
    MATCHED, ORIGINAL_MISSING, LATER_MISSING, LABEL_NOT_PRINTED, LATER_NOT_YET, NO_LATER_WEEK, NO_LATER_TABLE,
    AMBIGUOUS,
)  # fmt: skip
STATUS_CODES = dict(zip(STATUSES, (
    "matched", "original_missing", "later_missing", "label_not_printed", "later_not_yet", "no_later_week",
    "no_later_table", "ambiguous_key",
), strict=True))  # fmt: skip
# Each row's role in the counts: reporting areas are counted; the national row and the other summary rows are shown
# but never counted with them (a summary row adds up areas already counted).
# A row that is its own printed heading but adds up nothing (NNDSS's non-US residents) is a group of patients, not a
# place: shown, never counted as a reporting area (#932's review).
AREA, NATIONAL, SUMMARY, GROUP = (
    "reporting area",
    "national row",
    "summary row",
    "group of patients, not a place",
)
_ROLE_ORDER = {NATIONAL: 0, AREA: 1, GROUP: 2, SUMMARY: 3}

COLUMNS = [
    "reporting_area", "row_role", "place_level", "condition", "reference_year", "through_week",
    "weeks_in_reference_year", "covers", "original_table", "original_value", "original_flag", "original_state",
    "original_case_status", "later_table", "later_value", "later_flag", "later_state", "later_case_status",
    "pairing_status", "what_changed", "difference", "absolute_difference", "direction", "final_table", "final_value",
    "final_flag", "final_state", "final_minus_original", "final_minus_later", "final_in_words", "final_source_id",
    "final_retrieved_at", "source_id", "retrieved_at",
]  # fmt: skip
# The machine-readable parts, in fmt="json" only: the status code, the publisher's column names and row keys.
JSON_COLUMNS = ["pairing_code", "original_source_column", "later_source_column", "trace"]
# Every column by name, so a row is read and filled by name, never by a position that shifts when one is added.
IX = {c: i for i, c in enumerate([*COLUMNS, *JSON_COLUMNS])}
_FINAL_COLS = [c for c in COLUMNS if c.startswith("final_")]


def _set(row: list[Any], **values: Any) -> None:
    for name, value in values.items():
        row[IX[name]] = value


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
    label_key: str  # the series filter the condition label is read from (never the location filter)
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
    from health_data_registry.transform_gen import pair_spec

    if (
        pair_spec(ds) is None
    ):  # no pair model for this source (no running count, or no calendar for its periods)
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
        label_key=pinned[0],
        original=original,
        later=later,
        original_flag=oflag.name if oflag else None,
        later_flag=lflag.name if lflag else None,
        order=printed.order_by if printed else None,
    )


@functools.cache
def _place_level_sql(root: Path, dataset_id: str) -> str | None:
    """The place_level expression of the weekly mart built from this source (its model contract's derivedBy over
    the intermediate columns), so pairs use the place kinds the marts use; None when no mart declares one."""
    from health_data_registry.transform_gen import hand_written_derived_sql, model_contracts

    found: list[tuple[int, str, str]] = []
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
            if not isinstance(derived, Mapping):
                continue
            try:  # a derivedBy that reads a source fact compiles only in its own mart, never here
                sql = hand_written_derived_sql(derived)
            except ValueError:
                continue
            weekly = isinstance(time, Mapping) and time.get("grain") == "week"
            found.append((0 if weekly else 1, mc.id, sql))
    # The weekly mart first, then by contract id: never by the text of the expression.
    return min(found)[2] if found else None


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


class Fetched(NamedTuple):
    """The pair model's rows for one condition label and reference year, as compare_publications reads them."""

    rows: list[dict[str, Any]]
    level_ok: bool  # whether the weekly mart's place_level could be read here
    later_table_last: int | None  # the later year's tables' last week, over every condition
    weeks: list[int]  # the reference year's weeks that print this condition, in any place
    spellings: list[tuple[int, str]]  # (year, the label as printed) read as this condition, in year order


def _fetch(
    registry: Registry,
    engine: Engine,
    ds: Dataset,
    r: Roles,
    label: str,
    year: int,
    places: Mapping[Any, str] | None = None,
    week: int | None = None,
) -> Fetched:
    """The source's pairs for one condition label, reference year `year`, from the dbt pair model's own SQL
    (transform_gen.publication_pairs, the SQL of int_<id>_publication_pairs) run over the engine's rows: the
    pairing is defined once, in the model (#926). Its input is the intermediate model's own columns where the
    contract derives them (derived_columns), and the weekly mart's place_level is carried from the chosen row.
    With `places`, only the rows printed under those labels are paired, as before the model (#986's review);
    whether the later tables print the condition, how far they reach and which weeks the year has are read over
    every place. Trusted SQL: quoted contract identifiers, the contract's own declared expressions, whole numbers
    computed here and bound values."""
    from health_data_registry.transform_gen import CALENDAR_COLUMNS, derived_columns, publication_pairs

    derived = derived_columns(ds.contract)
    names = {name for name, *_ in derived}
    have = names | ds.contract.column_names
    level = _place_level_sql(registry.root, ds.id)
    level_ok = level is not None and _reads_only(level, have)
    exprs = ",\n  ".join(f"{sql} AS {_q(name)}" for name, _t, sql, _d in derived)
    # The provenance columns int_<id> carries; the engine's rows don't, and the answer reads its own provenance.
    prov = "".join(f", NULL AS {c}" for c in ("_snapshot_id", "_raw_sha256") if c not in have)
    weeks = [(y, weeks_in_mmwr_year(y)) for y in (year, year + 1)]
    calendar = ", ".join(f"({int(y)}, {int(w)})" for y, w in weeks)
    cal_period, cal_order = CALENDAR_COLUMNS["mmwr_calendar"]
    asked = list(places or {})
    # What limits the rows whose pairs are shown: the two years, the condition and, when one is asked, the week.
    known: dict[str, Collection[Any]] = {r.year: (year, year + 1), r.condition: (label,)}
    if week is not None:
        known[r.week] = (week,)
    # Trusted SQL from parts built here (tools._sql): quoted contract identifiers, the contract's own declared
    # expressions, whole numbers computed here, and bound values.
    # The condition is matched as the pair model keys it (registry.label_key), so a label the publisher re-cased
    # between the two years is read from both (#435).
    same = label_key_sql(_q(r.condition))
    key = label_key(label)
    prelude = [
        _sql("t AS (SELECT * FROM", _q(ds.id), "WHERE", same, "= ? AND", _q(r.year), "IN (?, ?))"),
        *_headed(ds, exprs, prov, known),
        _sql("i2 AS (SELECT i.*,", level if level_ok and level else "NULL", "AS _level FROM i)"),
        _sql("i3 AS (SELECT * FROM i2", ("WHERE " + _q(r.area) + " IN (" + ", ".join("?" for _ in asked) + "))")
             if places is not None else ")"),
        _sql("rr AS (SELECT", _q(r.year) + ",", _q(r.week), "FROM", _q(ds.id), "WHERE", _q(r.year), "IN (?, ?))"),
        _sql("cc AS (SELECT * FROM (VALUES", calendar, ") AS c(" + _q(cal_period) + ",", _q(cal_order) + "))"),
    ]  # fmt: skip
    _cols, sql = publication_pairs(
        ds, rows="i3", reach="rr", calendar="cc", printed="i2", carry=["_level"], prelude=prelude,
        where=" where k.p = ?",
    )  # fmt: skip
    got_cols, got = engine.select(ds.id, sql, [key, year, year + 1, *asked, year, year + 1, year])
    rows = [dict(zip(got_cols, row, strict=True)) for row in got]
    # How far the later tables reach (every condition) and which weeks the year prints this condition (every
    # place): the default week and the answer's notes, whatever places were asked for.
    sql = _sql(
        "SELECT max(", _q(r.week), ") FILTER (WHERE", _q(r.year), "= ?), list(DISTINCT", _q(r.week),
        ") FILTER (WHERE", _q(r.year), "= ? AND", same, "= ?) FROM", _q(ds.id), "WHERE", _q(r.year),
        "IN (?, ?)",
    )  # fmt: skip
    _c, reach = engine.select(ds.id, sql, [year + 1, year, key, year, year + 1])
    last, own = reach[0] if reach else (None, None)
    return Fetched(
        rows,
        level_ok,
        int(last) if last is not None else None,
        sorted(int(w) for w in own or [] if w is not None),
        spelled_years(engine, ds, r.condition, r.year, key, (year, year + 1)),
    )


def _may_read_out_of_order(contract: Contract, known: Mapping[str, Collection[Any]]) -> bool:
    """Whether rows limited to `known` (column -> the values asked for) can come from a table some printedUnder
    column lists outOfOrder: a listed table is ruled out only by a column it names that the question limits to
    other values."""
    return any(
        all(value in known.get(name, (value,)) for name, value in table)
        for c in contract.columns
        if c.printed_under
        for table in c.printed_under.out_of_order
    )


def _headed(ds: Dataset, exprs: str, prov: str, known: Mapping[str, Collection[Any]]) -> list[str]:
    """The CTEs that end in `i`, the asked rows with the intermediate model's columns. A table printed out of heading
    order takes each area's heading from every table of the source, not only the two years asked about, as the
    model does (transform_gen.usual_heading_sql). That pass over the whole source runs only when the rows asked for
    (`known`) can come from such a table."""
    from health_data_registry.transform_gen import usual_heading_sql

    odd = _may_read_out_of_order(ds.contract, known)
    usual = usual_heading_sql(ds.contract, "_asked", "_every") if odd else None
    name = "_asked" if usual else "i"
    asked = _sql(name, "AS (SELECT t.*,", exprs + prov, "FROM t)")
    if usual is None:
        return [asked]
    every = _sql("_every AS (SELECT", _q(ds.id) + ".*,", exprs, "FROM", _q(ds.id) + ")")
    return [asked, every, _sql("i AS (", usual, ")")]


class _Spec(NamedTuple):
    """The pair model's own column names for one source (its semantic model's dimensions and measures)."""

    period: str
    order_by: str
    original: str
    later: str


def _spec(ds: Dataset) -> _Spec:
    from health_data_registry.transform_gen import pair_spec

    spec = pair_spec(ds)
    if spec is None:  # roles() returns a series only where the source has a pair model
        raise ValueError(f"{ds.id}: no pair model")
    return _Spec(*spec)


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
        return "no number, and no reason given"
    if code in codes:
        return f"no number ('{code}': {codes[code]})"
    return f"no number ('{code}', a mark the publisher's notes don't explain)"


def _codes(ds: Dataset, flag_column: str | None) -> dict[str, str]:
    return dict(ds.contract.column(flag_column).flag_codes) if flag_column else {}


class Pair(NamedTuple):
    row: list[Any]
    role: str
    level: str
    status: str
    transition: str
    difference: float | None
    area_raw: str  # the area as the publisher wrote it (match_key reads it)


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
    """One Pair per row of the pair model at `week` (one per reporting area key): its status from the model,
    its words and figures from here."""
    col = ds.contract.column(r.area)
    spec = _spec(ds)
    area = s.location_dimension or ""
    nation = {label_key(p.label) for p in ds.contract.conformed_places if p.level == "nation" and p.label}
    weeks_ref = weeks_in_mmwr_year(year)
    statuses_by_code = {code: text for text, code in STATUS_CODES.items()}
    ocodes, lcodes = _codes(ds, r.original_flag), _codes(ds, r.later_flag)
    agency = ds.entry.agency
    original_table = f"{agency}'s {year} weekly table, week {week}: cases so far in {year}"
    later_table = f"{agency}'s {year + 1} weekly table, week {week}: cases in {year} to the same week"
    out: list[Pair] = []
    for x in rows:
        if int(x[spec.order_by]) != week:
            continue
        raw = x[f"{area}_as_printed"]  # the places asked for are filtered before pairing (_fetch)
        key = str(x[f"{area}_key"])
        printed_under = x.get(f"{area}_printed_under")
        own_heading = printed_under is not None and str(printed_under) == key
        role = NATIONAL if key in nation else SUMMARY if x["is_total_row"] else GROUP if own_heading else AREA
        level = str(x["_level"] or "")
        shown = x.get(area)
        name = (places or {}).get(raw) or (str(shown) if shown is not None else col.display_label(str(raw)))
        n_o, n_l = int(x["original_rows"]), int(x["later_rows"])
        o = Side(x[spec.original], x[f"{spec.original}_flag"], "") if n_o == 1 else None
        lt = Side(x[spec.later], x[f"{spec.later}_flag"], "") if n_l == 1 else None
        status = statuses_by_code[str(x["pair_status"])]
        o_state, l_state = _state(o, ocodes), _state(lt, lcodes)
        transition = f"{o_state}, then {l_state}" if status == MATCHED else ""
        diff = (
            float(lt.value) - float(o.value)
            if status == MATCHED and o is not None and lt is not None and o_state == l_state == NUMBER
            else None
        )
        trace = "; ".join(t for t in (x["original_trace"], x["later_trace"]) if t)
        statuses = (
            row_case_status(ds, s, SeriesRow(name, year, None, "", None, None)),
            row_case_status(ds, s, SeriesRow(name, year, None, "", None, None, observation_type="subsequent_year_restatement")),
        )  # fmt: skip
        out.append(
            Pair(
                [name, role, level, s.condition, year, week, weeks_ref, covers(week, weeks_ref), original_table,
                 o.value if o else None, o.flag if o else None, o_state if n_o <= 1 else f"{n_o} rows",
                 statuses[0], later_table, lt.value if lt else None, lt.flag if lt else None,
                 l_state if n_l <= 1 else f"{n_l} rows", statuses[1], status, transition,
                 _num(diff), _num(abs(diff)) if diff is not None else None,
                 ("up" if diff > 0 else "down" if diff < 0 else "unchanged") if diff is not None else "",
                 *([None] * len(_FINAL_COLS)),
                 ds.id, retrieved_at, STATUS_CODES[status], r.original, r.later, trace],
                role, level, status, transition, diff, str(raw),
            )
        )  # fmt: skip
    out.sort(key=lambda p: (_ROLE_ORDER[p.role], p.level, str(p.row[0])))
    return out


def match_key(col: Column, raw: str, declared: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """How one table's area is matched to another table's, from declared and structural facts only: the area names
    a finalizes declaration ties together (`declared`: label key to the finalized name's key), the part of a place
    its contract declares (the same partialPlaces words in both, e.g. New York without New York City), or the place
    geo knows it as. None when none applies: such an area is left unmatched and named, never paired by spelling
    (#955's review)."""
    k = label_key(raw)
    if declared and k in declared:
        return ("declared area", declared[k])
    note = col.partial_note(raw)
    if note:
        return ("part of a place", note)
    p = _place_of(col, raw)
    return ("place", p.name) if p is not None else None


class Final(NamedTuple):
    """The finalized table's figure for one area: value, flag and how many rows its name matched."""

    value: Any
    flag: str | None
    n: int


class FinalSource(NamedTuple):
    dataset: Dataset
    series: GenericSeries
    header: str
    condition_column: str
    provisional_areas: dict[str, str]  # provisional area label key -> finalized area label key
    finalized_areas: dict[str, str]  # finalized area label key -> the same key (declared names on this side)


def _finalized_source(registry: Registry, ds: Dataset, label: str) -> FinalSource | None:
    """The finalized source, its by-area series, the header it prints for this provisional label and the area names
    it ties to the provisional source's, from a finalized metric's finalizes declaration (checked at load)."""
    for fds in registry:
        for m in fds.semantic.metrics:
            if m.finalizes is None or m.finalizes.dataset != ds.id:
                continue
            link = next((x for x in m.finalizes.labels if x.provisional == label), None)
            series = [g for g in fds.semantic.generic_series if g.metric == m.name and g.location_dimension]
            if link is not None and series:
                areas = {label_key(a.provisional): label_key(a.finalized) for a in m.finalizes.areas}
                return FinalSource(
                    fds, series[0], link.finalized, fds.semantic.dimension(m.finalizes.condition_dimension).column,
                    areas, {v: v for v in areas.values()},
                )  # fmt: skip
    return None


def _header_words(label: str) -> str:
    """A condition label with footnote marks, invisible characters, case, spacing and a trailing comma set aside."""
    return " ".join(label_key(label.translate(dict.fromkeys(map(ord, "†‡§¶*")))).split()).rstrip(", ")


def _unlinked_final(registry: Registry, ds: Dataset, label: str, year: int) -> tuple[str, list[str]]:
    """What to say where a source finalizes this one but no link is declared for this condition: the cell's words and
    the notes. A header is named where its words are the condition's; that alone never shows its figure."""
    for fds in registry:
        if not any(m.finalizes and m.finalizes.dataset == ds.id for m in fds.semantic.metrics):
            continue
        agency, held = fds.entry.agency, fds.entry.years
        if year < held.start or (held.end is not None and year > held.end):
            through = str(held.start) if held.end == held.start else f"{held.start} to {held.end or 'now'}"
            return f"no finalized table for {year} is in the registry", [
                f"{fds.id}: the registry lists {agency}'s finalized annual table for {through}, not for {year}."
            ]
        header = next(
            (h for h in fds.entry.conditions.labels if _header_words(h) == _header_words(label)), None
        )
        if header is None:
            return (
                f"not shown: no column of the finalized table is linked to this condition; look in {fds.id}",
                [
                    f"{fds.id}: no column of {agency}'s finalized annual table is linked to '{label}' here. The table may "
                    "print the condition under other words, or not at all: "
                    f"describe_dataset(source_id='{fds.id}') lists its columns."
                ],
            )
        return f"not shown: the finalized table is not linked to this condition yet; look in {fds.id}", [
            f"{fds.id}: {agency}'s finalized annual table prints a column '{header}', but the registry has not declared "
            f"that it counts the same condition as '{label}' here, so its figures are not shown beside these. Look "
            f"there: get_series(condition='{header}', source_id='{fds.id}', year_start={year}, year_end={year})."
        ]
    return "no finalized table for this condition in the registry", []


class FinalRows(NamedTuple):
    by_key: dict[tuple[str, str], Final]
    unmatched: list[tuple[str, Any, str | None]]  # (printed area, value, flag) for rows no key names
    names: dict[tuple[str, str], str]  # the printed area name for each key
    manifest: Any
    flag_name: str | None
    years: list[int]  # the years the copy holds for this header


def _final_rows(engine: Engine, src: FinalSource, year: int) -> FinalRows:
    """The finalized table's figures for one header and year, by match_key, from its declared dimensions and its
    contract's flag column; trusted SQL from quoted contract identifiers and bound values."""
    fds, fs = src.dataset, src.series
    sem = fds.semantic
    m = sem.metric(fs.metric)
    area = sem.dimension(fs.location_dimension or "").column
    time = sem.dimension(fs.time_dimension).column
    measure = sem.measure(m.measure).column
    flag = fds.contract.flag_column(measure)
    picked = ", ".join(_q(c) for c in (area, time, measure, flag.name if flag else None) if c)
    sql = _sql("SELECT", picked, "FROM", _q(fds.id), "WHERE", _q(src.condition_column), "= ?")
    names, got = engine.select(fds.id, sql, [src.header])
    col = fds.contract.column(area)
    by: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    unmatched: list[tuple[str, Any, str | None]] = []
    years: set[int] = set()
    for row in got:
        x = dict(zip(names, row, strict=True))
        years.add(int(x[time]))
        if int(x[time]) != year:
            continue
        key = match_key(col, str(x[area]), src.finalized_areas)
        if key is None:
            unmatched.append((str(x[area]), x[measure], x.get(flag.name) if flag else None))
        else:
            by[key].append(x)
    return FinalRows(
        {k: Final(v[0][measure], v[0].get(flag.name) if flag else None, len(v)) for k, v in by.items()},
        unmatched, {k: str(v[0][area]) for k, v in by.items()}, engine.manifest(fds.id),
        flag.name if flag else None, sorted(years),
    )  # fmt: skip


def _in_words(final: Any, first: Any, later: Any) -> str:
    """The finalized figure against each weekly printing, in words (two numbers only; a gap is said, never 0)."""

    def against(other: Any, which: str) -> str:
        if final is None or other is None:
            return f"not compared with the {which} printing (one has no number)"
        d = float(final) - float(other)
        if d == 0:
            return f"the same as the {which} printing"
        return f"{_num(abs(d))} {'more' if d > 0 else 'fewer'} than the {which} printing"

    return f"{against(first, 'first')}; {against(later, 'later')}"


def _attach_final(
    pairs: list[Pair], src: FinalSource, fr: FinalRows, ds_col: Column, *, year: int
) -> set[tuple[str, str]]:
    """Fill the finalized-table columns of each pair: the finalized figure beside the two weekly printings, never in
    place of either, the changes from each where both are numbers, and its own source and fetch time. Returns the
    keys the areas claimed, so the finalized rows no area claimed can be named."""
    fds = src.dataset
    codes = _codes(fds, fr.flag_name)
    table = f"{fds.entry.agency}'s finalized annual table for {year}"
    when = str(fr.manifest.retrieved_at)[:19]
    used: set[tuple[str, str]] = set()
    for p in pairs:
        row = p.row
        _set(row, final_table=table, final_source_id=fds.id, final_retrieved_at=when)
        key = match_key(ds_col, p.area_raw, src.provisional_areas)
        f = fr.by_key.get(key) if key is not None else None
        if key is None or f is None:
            _set(row, final_state="not matched: the finalized table names its areas differently, and the registry "
                 "has no reviewed link between this area and one of its rows")  # fmt: skip
            continue
        used.add(key)
        if f.n > 1:
            _set(
                row,
                final_state="the area appears more than once in the finalized table, so it is not compared",
            )
            continue
        first, later = row[IX["original_value"]], row[IX["later_value"]]
        _set(
            row, final_value=f.value, final_flag=f.flag, final_state=_state(Side(f.value, f.flag, ""), codes),
            final_minus_original=_num(float(f.value) - float(first)) if f.value is not None and first is not None else None,
            final_minus_later=_num(float(f.value) - float(later)) if f.value is not None and later is not None else None,
            final_in_words=_in_words(f.value, first, later),
        )  # fmt: skip
    return used


def _num(v: float | None) -> int | float | None:
    if v is None:
        return None
    return int(v) if float(v).is_integer() else v


def _area_count_line(ds: Dataset, year: int, week: int, areas: Sequence[Pair]) -> str:
    kinds = ", ".join(
        f"{k or 'no place kind declared'} {n}" for k, n in sorted(Counter(p.level for p in areas).items())
    )
    return (
        f"{ds.id}, {year} through week {week}: {len(areas)} reporting areas (the publisher's summary rows, its "
        "national row and any group of patients that is not a place are shown but not counted here)"
        + (f"; by place kind: {kinds}" if areas else "")
        + "."
    )


def _transition_part(t: str, n: int, numeric: Sequence[float]) -> str:
    if t != f"{NUMBER}, then {NUMBER}" or not numeric:
        return f"{t} {n}"
    up, down = sum(d > 0 for d in numeric), sum(d < 0 for d in numeric)
    absd = [abs(d) for d in numeric]
    return (
        f"{t} {n} ({up} up, {down} down, {n - up - down} unchanged; the typical change was "
        f"{_num(statistics.median(absd))} cases either way, and the changes come to "
        f"{_num(sum(absd))} cases in size, ignoring direction)"
    )


def _national_line(ds: Dataset, p: Pair, year: int) -> str:
    o, lt = p.row[IX["original_value"]], p.row[IX["later_value"]]
    return (
        f"{ds.id}: the publisher's national row ({p.row[0]}), shown separately from the areas: {o if o is not None else p.row[IX["original_state"]]} "
        f"in the {year} table, {lt if lt is not None else p.row[IX["later_state"]]} in the {year + 1} table ({p.status}"
        + (f", a change of {p.row[IX['difference']]}" if p.row[IX["difference"]] is not None else "")
        + "). Areas' changes can offset one another, so a small national change can sit beside large local ones."
    )  # fmt: skip


def summary(pairs: Sequence[Pair], ds: Dataset, *, year: int, week: int) -> list[str]:
    """Counts by pairing status, place kind and transition over the reporting areas (summary rows and the national
    row never counted with them), and the national row on its own line. Differences are described, never added into
    a figure for a place: the absolute changes' total is a size of revision, not a count of cases."""
    areas = [p for p in pairs if p.role == AREA]
    numeric = [p.difference for p in areas if p.difference is not None]
    by_status = Counter(p.status for p in areas)
    lines = [
        _area_count_line(ds, year, week, areas),
        f"{ds.id}: by pairing: " + "; ".join(f"{s} {by_status[s]}" for s in STATUSES if by_status[s]) + "."
        if areas
        else f"{ds.id}: no reporting area has a row at this week.",
    ]
    trans = Counter(p.transition for p in areas if p.status == MATCHED)
    if trans:
        parts = [
            _transition_part(t, n, numeric) for t, n in sorted(trans.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        lines.append(
            f"{ds.id}: areas where both tables have a row, by what each holds (first table, then later table): "
            + "; ".join(parts)
            + "."
        )
    lines.extend(_national_line(ds, p, year) for p in pairs if p.role == NATIONAL)
    return lines


def _method(
    ds: Dataset, r: Roles, *, year: int, week: int, default_week: bool, later_table_last: int | None
) -> str:
    weeks_ref, weeks_next = weeks_in_mmwr_year(year), weeks_in_mmwr_year(year + 1)
    said = (
        f"week {week}, the latest week of {year}'s tables in the registry's copy (no week was asked for; a "
        "yearly figure from get_series is read at the last week that has a number, which can be earlier, so the "
        "two can differ)"
        if default_week
        else f"week {week}, as asked"
    )
    agency = ds.entry.agency
    text = (
        f"{ds.id}: each reporting area's {year} cases through {said}, as {agency} printed them twice: in its {year} "
        f"weekly table and again in its {year + 1} weekly table. Both are provisional weekly figures and neither is "
        f"final. {agency} doesn't say the two count exactly the same cases, so a change is a difference between two "
        "printings, not a correction, and its size or direction doesn't say why it changed. A change is given only "
        "where both tables have a number; a figure with no number is never counted as zero. "
        f"MMWR year {year} has {weeks_ref} weeks and {year + 1} has {weeks_next}."
    )
    if later_table_last is None:
        text += f" The registry's copy has no {year + 1} tables."
    elif later_table_last < min(week, weeks_next):
        text += f" The registry's copy of the {year + 1} tables runs through week {later_table_last}."
    if week > weeks_next:
        text += f" The {year + 1} tables have no week {week}, so no area can be paired at it"
        # The week to ask for instead is one the later tables hold: their year may still be running.
        reached = weeks_next if later_table_last is None else min(weeks_next, later_table_last)
        text += (
            "."
            if later_table_last is None
            else f"; ask for week={reached} for a same-week pair, which covers weeks 1-{reached} of {year}'s "
            f"{weeks_ref}, not the whole year."
        )
    return text


def _with_final(
    registry: Registry,
    engine: Engine,
    ds: Dataset,
    r: Roles,
    label: str,
    pairs: list[Pair],
    *,
    year: int,
    week: int,
    default_week: bool,
) -> list[str]:
    """Attach the finalized table's figures where a source declares it finalizes this label; the notes it adds."""
    src = _finalized_source(registry, ds, label)
    if src is None:
        state, notes = _unlinked_final(registry, ds, label, year)
        for p in pairs:
            _set(p.row, final_state=state)
        return notes
    fds, weeks = src.dataset, weeks_in_mmwr_year(year)
    agency = fds.entry.agency
    if week < weeks:
        for p in pairs:
            _set(
                p.row,
                final_state="not shown: the finalized table counts the whole year, and this compares part of it",
            )
        how = (
            f"the registry's copy of {year}'s weekly tables runs through week {week}, so a whole-year comparison isn't "
            "available yet"
            if default_week
            else f"ask for week={weeks} to see it"
        )
        return [f"{fds.id}: {agency}'s finalized annual table counts the whole year, so it is shown only when the "
                f"comparison covers all {weeks} weeks of {year}; {how}."]  # fmt: skip
    try:
        fr = _final_rows(engine, src, year)
    except QueryRefused as e:
        for p in pairs:
            _set(p.row, final_state="the finalized table couldn't be read")
        return [_failure_note(fds, e)]
    if not fr.by_key and not fr.unmatched:
        held = ", ".join(str(y) for y in fr.years)
        for p in pairs:
            _set(p.row, final_state=f"the registry's copy has no finalized table for {year}")
        return [
            f"{fds.id}: the registry's copy has no finalized annual table for {year}"
            + (f"; it holds {agency}'s finalized table for {held}. Ask for year={fr.years[-1]} to see it beside the "
               "weekly figures." if fr.years else ".")
        ]  # fmt: skip
    used = _attach_final(pairs, src, fr, ds.contract.column(r.area), year=year)
    notes = [
        f"{fds.id}: {agency}'s finalized annual table is a separate publication from both weekly tables. Its figure "
        "is shown beside them, never in place of either; a weekly figure that equals the finalized one is still a "
        "provisional weekly figure. A change is given only where both are numbers."
    ]
    left = [(fr.names[k], f.value, f.flag) for k, f in fr.by_key.items() if k not in used] + fr.unmatched
    if left:
        said = "; ".join(
            f"{name} {v if v is not None else 'no number'}{' (' + repr(fl) + ')' if v is None and fl else ''}"
            for name, v, fl in sorted(left, key=lambda t: t[0])
        )
        notes.append(
            f"{fds.id}: the finalized table also prints these areas, not matched to a weekly area here (the registry "
            f"has no reviewed link between their names): {said}."
        )
    notes += _dataset_notes(fds, fr.manifest, "", [], [src.header])
    return notes


def _worksheet(
    ds: Dataset,
    s: Series,
    r: Roles,
    pairs: Sequence[Pair],
    *,
    year: int,
    week: int,
    drop_largest: Sequence[int],
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """The review worksheet's lines for one source (worksheet.py), its candidates for fmt="json" and the inputs a
    replay reads (the source, and the finalized table where the worksheet compares with it). A cutoff this
    source's areas can't take is skipped with a sentence saying so, never a refusal of the whole answer (#962's
    review)."""
    from health_data_registry.worksheet import Area, candidates, worksheet

    # What the finalized table holds for an area, in words, where it is compared (a whole year with a finalized
    # table for the condition); None where it is not (#909, second slice).
    not_compared = ("not shown", "no finalized table", "the finalized table couldn't be read")

    col = ds.contract.column(r.area)

    def area(p: Pair) -> Area:
        row = p.row
        return Area(
            key=p.area_raw,
            name=str(row[IX["reporting_area"]]),
            first=row[IX["original_value"]],
            later=row[IX["later_value"]],
            first_state=str(row[IX["original_state"]]),
            later_state=str(row[IX["later_state"]]),
            change=p.difference,
            paired=p.status == MATCHED,
            status=p.status,
            part_of=col.partial_note(p.area_raw),
            only_in="later" if p.status == ORIGINAL_MISSING else "first" if p.status == LATER_MISSING else None,
            final=row[IX["final_value"]],
            final_state=None if not row[IX["final_state"]] or str(row[IX["final_state"]]).startswith(not_compared)
            else str(row[IX["final_state"]]),
            trace=str(row[IX["trace"]] or ""),
        )  # fmt: skip

    areas = [area(p) for p in pairs if p.role == AREA]
    numeric = sum(a.change is not None for a in areas)
    usable = [k for k in drop_largest if k < numeric]
    skipped = [k for k in drop_largest if k >= numeric]
    national = next((area(p) for p in pairs if p.role == NATIONAL), None)
    area_rows = [p.row for p in pairs if p.role == AREA]
    statuses = (
        sorted(
            {str(row[IX["original_case_status"]]) for row in area_rows if row[IX["original_case_status"]]}
        ),
        sorted({str(row[IX["later_case_status"]]) for row in area_rows if row[IX["later_case_status"]]}),
    )
    scope = ds.contract.coverage.national_scope if ds.contract.coverage else None
    final_table = next(
        (
            str(p.row[IX["final_table"]])
            for p in pairs
            if p.row[IX["final_table"]] and area(p).final_state is not None
        ),
        None,
    )
    lines = worksheet(
        areas,
        condition=s.condition,
        source=ds.entry.title,
        agency=ds.entry.agency,
        year=year,
        week=week,
        covers=covers(week, weeks_in_mmwr_year(year)),
        statuses=statuses,
        national=national,
        national_scope=scope.includes if scope else None,
        drop_largest=usable,
        final_table=final_table,
    )
    if skipped:
        lines.append(
            f"drop_largest {', '.join(str(k) for k in skipped)} was not used for {ds.entry.title}: "
            + (
                f"{numeric} areas have a number in both tables, so drop_largest can be 1 to {numeric - 1} here."
                if numeric > 1
                else "fewer than 2 areas have a number in both tables, so there is nothing to leave out."
            )
        )
    inputs = [{"source_id": ds.id, "retrieved_at": str(engine_retrieved(pairs))}]
    if final_table:  # the finalized table the worksheet compares with is read too, with its own fetch time
        final = next(
            (p.row for p in pairs if p.row[IX["final_source_id"]] and p.row[IX["final_retrieved_at"]]), None
        )
        if final is not None:
            inputs.append({"source_id": str(final[IX["final_source_id"]]),
                           "retrieved_at": str(final[IX["final_retrieved_at"]])})  # fmt: skip
    return lines, [{"source_id": ds.id, **c} for c in candidates(areas, year=year)], inputs


def engine_retrieved(pairs: Sequence[Pair]) -> str:
    """The weekly source's fetch time, as each pair row carries it."""
    return next((str(p.row[IX["retrieved_at"]]) for p in pairs if p.row[IX["retrieved_at"]]), "")


def _prior_work(registry: Registry, engine: Engine, conditions: Sequence[str]) -> str:
    """The hand-off to prior work (#907): what find_prior_work holds for the conditions, in plain words. Where the
    abstract index isn't available it says so rather than suggest a search that returns nothing, and a failure to
    read it drops nothing else from the answer (#1008's review)."""
    from health_data_registry.tools import INDEX_INCOMPLETE, Result, find_prior_work

    what = _and(list(dict.fromkeys(conditions)))
    # find_prior_work is a paged tool of its own: it clears the sources the engine has read, which this answer's
    # pin and provenance are built from, so they are put back as they were, and the abstracts it read are not
    # this answer's sources.
    read = dict(engine.touched)
    found: list[Any] = []
    incomplete = False
    try:
        for c in dict.fromkeys(conditions):
            got = find_prior_work(registry, engine, condition=c, fmt="json")
            rows = (
                got.rows if isinstance(got, Result) else got.get("rows") if isinstance(got, Mapping) else None
            )
            if isinstance(got, Mapping) and got.get("refused") == INDEX_INCOMPLETE:
                incomplete = True
            elif rows is None:
                return _NO_INDEX.format(what=what)
            else:
                found += list(rows)
    except (
        QueryRefused,
        OSError,
        LookupError,
        ValueError,
    ):  # the index couldn't be read: say so, answer the rest
        return _NO_INDEX.format(what=what)
    finally:
        engine.touched.clear()
        engine.touched.update(read)
    if found:
        return (
            f"Prior work: find_prior_work lists {len(found)} conference "
            f"{'abstract' if len(found) == 1 else 'abstracts'} on {what}; read them before taking a pattern here as "
            "new."
        )
    if incomplete:
        return (
            f"Prior work: find_prior_work found no conference abstracts on {what} in the years it has fully indexed, "
            "and some years are only partly indexed (find_prior_work lists them), so this is not a finding of none; "
            "PubMed is the next place to look."
        )
    return (
        f"Prior work: find_prior_work found no conference abstracts on {what} in the conference years it covers "
        "(find_prior_work lists them); PubMed is the next place to look."
    )


_NO_INDEX = (
    "Prior work: the registry's conference abstract index isn't available here, so no abstracts on {what} are "
    "listed; PubMed is the next place to look."
)


def _and(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _ask_again(
    condition: str,
    year: int,
    week: int | None,
    locations: Sequence[str],
    drop_largest: Sequence[int],
    source: str | None,
) -> str:
    """How to ask the same question again, in plain words (no ids or codes)."""
    return (
        f"To ask the same question again, in this or a new session: compare_publications for '{condition}', year "
        f"{year}" + (f", week {week}" if week is not None else "")
        + (f", for {_and(list(locations))}" if locations else "")
        + (f", from {source}" if source else "")
        + ", with the worksheet"
        + (
            ", and its views without "
            + " and without ".join("the largest change" if k == 1 else f"the {k} largest changes" for k in drop_largest)
            if drop_largest
            else ""
        )
        + ". The same copy gives the same worksheet; if the registry's copy is refreshed, the figures can differ."
    )  # fmt: skip


def _matches(
    registry: Registry, condition: str, source_id: str | None
) -> list[tuple[Dataset, Series, Roles]]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[Dataset, Series, Roles]] = []
    asked = condition.strip()
    # The spelling asked for first: labels that differ only as registry.label_key ignores are one condition (#435),
    # so one series answers for them and no pair is shown twice.
    for ds, s in sorted(
        series_for(registry, condition, None, source_id), key=lambda m: m[1].condition != asked
    ):
        r = roles(ds, s)
        if r is None or (ds.id, label_key(s.condition)) in seen:
            continue
        seen.add((ds.id, label_key(s.condition)))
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
    worksheet: bool = False,
    drop_largest: Sequence[int] = (),
    fmt: Fmt = "csv",
) -> Result | Out:
    # Each cutoff once, smallest first: a repeated or reordered list gives the same worksheet.
    cutoffs = sorted(set(drop_largest))
    if worksheet and any(k < 1 for k in cutoffs):
        return message(
            f"drop_largest leaves out the areas with the largest changes, so each value is a whole number from 1: "
            f"{', '.join(str(k) for k in cutoffs if k < 1)} can't be used.",
            fmt,
            refused="bad_cutoff",
        )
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
            next_step=f"Ask for a week from 1 to {weeks_in_mmwr_year(year)}, or leave week out for the latest week in the "
            "registry's copy.",
        )
    rows: list[list[Any]] = []
    notes: list[str] = []
    summaries: list[str] = []
    sheets: list[str] = []
    candidates_: list[dict[str, Any]] = []
    replay_inputs: list[dict[str, Any]] = []
    weeks_asked: set[int] = set()
    sheet_conditions: list[str] = []
    sheet_sources: list[str] = []
    answered: list[Read] = []
    for ds, s, r in matches:
        try:
            places: dict[Any, str] | None = None
            if locations:
                places, unmatched = _match_places(engine, ds, s, locations)
                if unmatched:
                    notes.append(
                        f"{ds.id} has no reporting area for: {', '.join(unmatched)}. Its reporting areas are states, "
                        "some cities (such as New York City) and territories; describe_dataset lists them, and "
                        "leaving locations out shows every area."
                    )
                if not places:
                    continue
            label = str(s.filters[r.label_key])
            got, level_ok, later_table_last, own, spelled = _fetch(
                registry, engine, ds, r, label, year, places, week
            )
            m = engine.manifest(ds.id)
        except DeadlineExceeded:
            raise
        except QueryRefused as e:  # one source refusing must not hide another's pairs
            notes.append(_failure_note(ds, e))
            continue
        if not own:
            notes.append(
                f"{ds.id} has no rows for '{s.condition}' in {year}. Use get_series to see which years are loaded."
            )
            continue
        w = week if week is not None else max(own)
        pairs = _pairs(ds, s, r, got, year=year, week=w, places=places, retrieved_at=str(m.retrieved_at)[:19])
        final_note = _with_final(
            registry, engine, ds, r, label, pairs, year=year, week=w, default_week=week is None
        )
        rows += [p.row for p in pairs]
        answered.append(Read(ds, s, frozenset()))
        summaries += summary(pairs, ds, year=year, week=w)
        if worksheet:
            weeks_asked.add(w)
            lines, cands, inputs = _worksheet(ds, s, r, pairs, year=year, week=w, drop_largest=cutoffs)
            sheets += lines
            candidates_ += cands
            replay_inputs += inputs
            sheet_conditions.append(s.condition)
            sheet_sources.append(ds.entry.title)
        notes += final_note
        notes.append(
            _method(ds, r, year=year, week=w, default_week=week is None, later_table_last=later_table_last)
        )
        notes += spelling_note(ds, spelled)
        if any(p.status == LABEL_NOT_PRINTED for p in pairs):
            later_labels = [
                x
                for c in ds.contract.columns
                for link in c.label_links
                if link.earlier == label
                for x in link.later
            ]
            notes.append(
                f"{ds.id}: the registry's copy has {ds.entry.agency}'s {year + 1} tables, but they print no row "
                f"under '{label}'"
                + (
                    f"; they print {', '.join(repr(x) for x in later_labels)} instead, which "
                    f"{ds.entry.agency} doesn't count the same way, so the figures are not compared"
                    if later_labels
                    else ""
                )
                + ". Use get_series to read each label as published."
            )
        if not level_ok:
            notes.append(
                f"{ds.id}: what kind of place each area is (state, city, territory) can't be read here, so the "
                "areas are counted together."
            )
        if (
            len(
                {p.row[IX["original_case_status"]] for p in pairs}
                | {p.row[IX["later_case_status"]] for p in pairs}
            )
            > 1
        ):
            notes.append(
                f"{ds.id}: the two tables' case statuses differ for '{s.condition}' (original_case_status and "
                "later_case_status say what each counts), so part of a difference may be what is counted, not the "
                "disease."
            )
        # Every note an answer from this source carries (tools._dataset_notes, as get_series): provenance, the copy's
        # data checks, a partial copy, caveats, review state, place basis and flag codes (#932's review).
        notes += _dataset_notes(ds, m, "", [], [s.condition])
    if not rows:
        return message(
            " ".join(notes) if notes else f"No reporting area has rows for '{condition}' in {year}.",
            fmt,
            refused="no_rows",
            next_step="Use get_series to see which years and places are loaded, or leave locations out.",
        )
    # The contract constraints declared to travel with these series, as in get_series.
    notes[0:0] = named_advice_notes(registry, engine, condition, answered, (), caveats_told=True)
    extra: dict[str, Any] = {"pairing_summary": summaries} if summaries else {}
    # The worksheet goes on page 1 only (paging.Result.first_page_only): it would otherwise repeat on every page and
    # take the room the rows need (#962's review).
    first_only = frozenset({"review_worksheet"}) if worksheet and sheets else frozenset()
    if first_only:
        # Once per answer, after every source's worksheet: how to ask again, and the hand-off to prior work.
        one_week = next(iter(weeks_asked)) if len(weeks_asked) == 1 else week
        sheets.append(_ask_again(condition, year, one_week, locations, cutoffs,
                                 sheet_sources[0] if source_id and sheet_sources else None))  # fmt: skip
        sheets.append(_prior_work(registry, engine, sheet_conditions))
        extra["review_worksheet"] = sheets
    if fmt == "json":
        if first_only:
            # The worksheet per area, and the step a fresh client replays (study_manifest's own shapes, #905):
            # machine-readable, so fmt="json" only, and on page 1 with the worksheet.
            args: dict[str, Any] = {"condition": condition, "year": year}
            if len(weeks_asked) == 1:
                args["week"] = next(iter(weeks_asked))
            elif week is not None:
                args["week"] = week
            if locations:
                args["locations"] = list(locations)
            if source_id:
                args["source_id"] = source_id
            args["worksheet"] = True
            if cutoffs:
                args["drop_largest"] = list(cutoffs)
            extra["review_candidates"] = candidates_
            extra["review_replay"] = {"step": {"tool": "compare_publications", "arguments": args},
                                      "inputs": replay_inputs}  # fmt: skip
            first_only = frozenset({"review_worksheet", "review_candidates", "review_replay"})
        return Result([*COLUMNS, *JSON_COLUMNS], rows, notes, extra=extra, first_page_only=first_only)
    keep = len(COLUMNS)  # CSV: the plain-words columns only
    return Result(COLUMNS, [r[:keep] for r in rows], notes, extra=extra, first_page_only=first_only)
