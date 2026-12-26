"""Dated reads of a dashboard the publisher overwrites (catalog ``history``), and what an answer reads from them.

A private store of such a source holds one partition per read that found something different: the publisher's
records exactly as read, never rewritten by a later read. A read that found the same records is noted in the
newest partition's manifest (``checked``) and stored once. This module turns those dated reads into the rows the
source's models read, adding two declared metadata fields (hard rule 15) and never changing a value:

- ``hdr_read_date``: the date (UTC) of the stored read the row comes from;
- ``hdr_revised_after``: the date of the last earlier read that showed something else for the same row (empty when
  no read did).

``History.keep`` says which rows are served: ``latest_of_each`` (for each row's key, the newest read that had it,
so a week that drops off a dashboard stays), ``latest_read`` (only the newest read: a table replaced whole) or
``every_read`` (every read's rows: a running total, where each read is an observation). Pure functions: no file,
network or clock is read here.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from itertools import product
from typing import Any, Final

from health_data_registry.registry import Dataset, History, TableauView

READ_DATE: Final = "hdr_read_date"
REVISED_AFTER: Final = "hdr_revised_after"
METADATA: Final = frozenset({READ_DATE, REVISED_AFTER})

Record = Mapping[str, Any]


@dataclass(frozen=True)
class Read:
    """One stored read: its date and records, and the later dates a read found them unchanged."""

    read_date: str  # YYYY-MM-DD
    records: Sequence[Record]
    checked: Sequence[str] = ()


def body(records: Sequence[Record]) -> list[str]:
    """The records as sorted canonical lines: two reads that hold the same rows, in any order, give the same."""
    return sorted(json.dumps(dict(r), ensure_ascii=False, sort_keys=True) for r in records)


def _keyed(rule: History, records: Sequence[Record]) -> dict[tuple[str, int], Record]:
    """Each record under its declared key. Rows that share a key are numbered in the order of their content, so
    none is ever lost to another (hard rule 2)."""
    out: dict[tuple[str, int], Record] = {}
    seen: Counter[str] = Counter()
    for line in body(records):
        record = json.loads(line)
        key = json.dumps([record.get(f) for f in rule.key], ensure_ascii=False)
        out[key, seen[key]] = record
        seen[key] += 1
    return out


def _replaced(
    rule: History, held: Mapping[tuple[str, int], Record], now: Mapping[tuple[str, int], Record]
) -> list[tuple[str, int]]:
    """The held rows a new read takes out: those of a published table it has (history.replaced_whole_by) that it no
    longer lists."""
    if not rule.replaced_whole_by:
        return []
    tables = {tuple(r.get(f) for f in rule.replaced_whole_by) for r in now.values()}
    return [
        k
        for k, r in held.items()
        if k not in now and tuple(r.get(f) for f in rule.replaced_whole_by) in tables
    ]


def _row(record: Record, read_date: str, revised_after: str | None) -> dict[str, Any]:
    return {**record, READ_DATE: read_date, REVISED_AFTER: revised_after}


def views_to_read(
    tableau: Sequence[TableauView], fetched: Collection[str], url_of: Callable[[str, Mapping[str, str]], str]
) -> list[TableauView]:
    """The views a scheduled read opens: all but each view read once whose every address the stored reads already
    fetched. The address names the filter values, so a season the current view happened to show is still read once
    through its own view after the catalog lists it."""

    def held(v: TableauView) -> bool:
        return all(
            url_of(v.view, dict(zip(v.filters, values, strict=True))) in fetched
            for values in product(*v.filters.values())
        )

    return [v for v in tableau if not (v.once and held(v))]


def reported_values(tableau: Sequence[TableauView], records: Sequence[Record]) -> dict[str, set[str]]:
    """For each filter the views report (a season the page opens on), the values these records hold."""
    fields = {f for v in tableau for f in v.reports}
    return {f: {str(r[f]) for r in records if r.get(f) not in (None, "")} for f in fields}


def unlisted(tableau: Sequence[TableauView], stored: Sequence[Record], now: Sequence[Record]) -> list[str]:
    """Values the page no longer opens on that no view read once lists: a season that ended, whose final figures
    are read only once the catalog lists it."""
    shown = reported_values(tableau, now)
    out = []
    for field, held in reported_values(tableau, stored).items():
        listed = {value for v in tableau if v.once for value in v.filters.get(field, ())}
        out += sorted(held - shown[field] - listed) if shown[field] else []
    return out


def _behind_filter(record: Record, shown: Mapping[str, set[str]]) -> bool:
    """Whether a row is of a value the newest read's pages didn't open on: its not being listed says nothing about
    the dashboard."""
    return any(
        record.get(f) not in (None, "") and values and str(record[f]) not in values
        for f, values in shown.items()
    )


def _differs(rule: History, earlier: Record, now: Record) -> bool:
    """Whether a row changed between two reads: a field the registry began to write after the earlier one (empty
    there) is not a change the publisher made."""
    skip = {f for f in rule.added_fields if earlier.get(f) in (None, "")}
    return {k: v for k, v in earlier.items() if k not in skip} != {
        k: v for k, v in now.items() if k not in skip
    }


def reading(ds: Dataset, views: list[TableauView]) -> Dataset:
    """``ds`` with its dashboard read through these views alone: what one read of it opens."""
    spec = ds.entry.source.tableau
    if spec is None:
        return ds
    source = ds.entry.source.model_copy(update={"tableau": spec.model_copy(update={"views": views})})
    return replace(ds, entry=ds.entry.model_copy(update={"source": source}))


def last_checked(reads: Sequence[Read]) -> str | None:
    """The newest date any read was made, whether or not it was stored."""
    return max((d for r in reads for d in (r.read_date, *r.checked)), default=None)


def is_due(rule: History, checked: str | None, today: date) -> bool:
    """Is the next read due? Never read, or the last one is at least the declared number of days old (so a missed
    or failed run is made up the next day)."""
    return checked is None or (today - date.fromisoformat(checked)).days >= rule.read_every_days


@dataclass(frozen=True)
class Served:
    rows: list[dict[str, Any]]
    dropped: int = 0  # rows served that the newest read no longer showed
    revised: int = 0  # rows served that an earlier read showed differently


def serve(rule: History, reads: Sequence[Read], views: Sequence[TableauView] = ()) -> Served:
    """The rows an answer reads from dated reads, oldest first by date. ``views`` are the source's dashboard views:
    a row of a season the newest read's pages didn't open on isn't counted as dropped by the dashboard."""
    ordered = sorted(reads, key=lambda r: r.read_date)
    if rule.added_fields:  # a read stored before a field began to be written holds it empty
        empty = dict.fromkeys(rule.added_fields)
        ordered = [Read(r.read_date, [{**empty, **rec} for rec in r.records], r.checked) for r in ordered]
    if rule.keep == "every_read":
        return _observations(rule, ordered)
    return _latest(rule, ordered, views)


def _last_seen(read: Read) -> str:
    """The last date a stored read's records were seen: its own, or a later check that found them unchanged."""
    return max((read.read_date, *read.checked))


def partly_empty(rule: History, before: Sequence[Record], now: Sequence[Record]) -> str | None:
    """What a new read lacks that the newest stored read holds, or None: a worksheet with no rows at all, or,
    where answers read the newest read's rows (latest_read, every_read), a worksheet with fewer rows."""
    held = Counter((str(r.get("view")), str(r.get("worksheet"))) for r in before)
    have = Counter((str(r.get("view")), str(r.get("worksheet"))) for r in now)
    for (view, worksheet), rows in sorted(held.items()):
        found = have[view, worksheet]
        if found == 0 or (rule.keep != "latest_of_each" and found < rows):
            return f"{worksheet} of {view} has {found} rows, and {rows} in the newest stored read"
    return None


def _observations(rule: History, ordered: Sequence[Read]) -> Served:
    """Every read date is an observation of its own, saying when it differs from the one before."""
    # One observation a day: a second changed read on the same date is that date's figure.
    daily = list({r.read_date: r for r in ordered}.values())
    before: dict[tuple[str, int], tuple[Record, str]] = {}  # record, the last date it was seen
    rows: list[dict[str, Any]] = []
    for read in daily:
        for key, record in _keyed(rule, read.records).items():
            was = before.get(key)
            changed = was[1] if was is not None and _differs(rule, was[0], record) else None
            rows.append(_row(record, read.read_date, changed))
            before[key] = (record, _last_seen(read))
    return Served(rows, revised=sum(1 for r in rows if r[REVISED_AFTER] is not None))


def _latest(rule: History, ordered: Sequence[Read], views: Sequence[TableauView]) -> Served:
    """The newest value of each key (of the newest read's keys only, when a table is replaced whole)."""
    held: dict[tuple[str, int], tuple[Record, str, str | None]] = {}  # record, read date, revised after
    seen: dict[tuple[str, int], str] = {}  # the last date each row's record was seen
    newest: set[tuple[str, int]] = set()
    for read in ordered:
        now = _keyed(rule, read.records)
        newest = set(now)
        for key in _replaced(rule, {k: record for k, (record, _, _) in held.items()}, now):
            del held[key]
        for key, record in now.items():
            was = held.get(key)
            revised_after = None if was is None else (seen[key] if _differs(rule, was[0], record) else was[2])
            held[key] = (record, read.read_date, revised_after)
            seen[key] = _last_seen(read)
    keys = [k for k in held if rule.keep == "latest_of_each" or k in newest]
    shown = reported_values(views, ordered[-1].records) if ordered else {}
    rows = [_row(*held[k]) for k in keys]
    return Served(
        rows,
        dropped=sum(1 for k in keys if k not in newest and not _behind_filter(held[k][0], shown)),
        revised=sum(1 for r in rows if r[REVISED_AFTER] is not None),
    )


def overdue(rule: History, reads: Sequence[Read], today: date) -> str | None:
    """That the copy hasn't been checked for two of its cadences: for get_provenance, never an answer (hard rule
    2)."""
    checked = last_checked(reads)
    if checked is None or (today - date.fromisoformat(checked)).days <= 2 * rule.read_every_days:
        return None
    return f"The private copy was last checked on {checked}."


def notes(rule: History, reads: Sequence[Read], served: Served, *, publisher: str) -> list[str]:
    """What an answer over stored reads says about their dates, in plain words."""
    if not reads:
        return []
    dates = sorted(r.read_date for r in reads)
    checked = str(last_checked(reads))
    out = [
        f"Read from a private copy of {publisher}'s dashboard: {len(dates)} dated "
        f"read{'s' if len(dates) != 1 else ''} stored, from {dates[0]} to {dates[-1]}; last checked {checked}"
        + (f", when it was unchanged since {dates[-1]}." if checked > dates[-1] else ".")
    ]
    if served.dropped:
        out.append(
            f"{served.dropped} row{'s' if served.dropped != 1 else ''} come from an earlier read: the dashboard no "
            "longer showed them at the latest one. The read_date column says which read each row is from."
        )
    if served.revised and rule.keep != "every_read":
        out.append(
            f"{publisher} revised {served.revised} row{'s' if served.revised != 1 else ''} between reads; the "
            "newest figure is shown, and revised_after is the date of the last read that showed the earlier one."
        )
    return out
