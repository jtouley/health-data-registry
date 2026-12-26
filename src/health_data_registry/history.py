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
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Final

from health_data_registry.adapters import DOCUMENT_FIELDS
from health_data_registry.registry import Dataset, History, TableauView

READ_DATE: Final = "hdr_read_date"
REVISED_AFTER: Final = "hdr_revised_after"
METADATA: Final = frozenset({READ_DATE, REVISED_AFTER})
# When and from where an adapter fetched a row's document (adapters.DOCUMENT_FIELDS): facts about the read, not
# figures, so two reads that differ only in them hold the same rows.
FETCH_FIELDS: Final = frozenset(DOCUMENT_FIELDS)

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


def of_report_files(entry: Any) -> bool:
    """Whether a source's dated reads are of files a page links (`linked`), not of a dashboard's screen. Files can
    be fetched over several days and read from the saved copies, so a fill asks for them in small batches, and a
    question never fetches them."""
    return getattr(entry.source.config(), "linked", None) is not None


def figures(record: Record) -> dict[str, Any]:
    """What a row says, without when and from where it was fetched."""
    return {k: v for k, v in record.items() if k not in FETCH_FIELDS}


def _says(rule: History, record: Record) -> dict[str, Any]:
    """A row's figures without where it was printed (History.positions): what a revision is judged by."""
    return {k: v for k, v in figures(record).items() if k not in rule.positions}


def unchanged(before: Sequence[Record], now: Sequence[Record]) -> bool:
    """Whether two reads hold the same rows, in any order."""
    return body([figures(r) for r in before]) == body([figures(r) for r in now])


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


def reported_values(tableau: Sequence[TableauView], records: Sequence[Record]) -> dict[str, set[str]]:
    """For each filter the views report (a season the page opens on), the values these records hold."""
    fields = {f for v in tableau for f in v.reports}
    return {f: {str(r[f]) for r in records if r.get(f) not in (None, "")} for f in fields}


def _behind_filter(record: Record, shown: Mapping[str, set[str]]) -> bool:
    """Whether a row is of a value the newest read's pages didn't open on: its not being listed says nothing about
    the dashboard."""
    return any(
        record.get(f) not in (None, "") and values and str(record[f]) not in values
        for f, values in shown.items()
    )


def _differs(rule: History, earlier: Record, now: Record) -> bool:
    """Whether a row changed between two reads. A field the registry began to write later (added_fields) is never a
    change the publisher made."""
    skip = set(rule.added_fields)
    return {k: v for k, v in _says(rule, earlier).items() if k not in skip} != {
        k: v for k, v in _says(rule, now).items() if k not in skip
    }


def holding(ds: Dataset, urls: Collection[str]) -> Dataset:
    """``ds`` with its dashboard told which addresses the stored reads already fetched, so a past value of an
    each_past filter isn't read twice."""
    spec = ds.entry.source.tableau
    if spec is None:
        return ds
    source = ds.entry.source.model_copy(update={"tableau": spec.holding(urls)})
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
    if rule.added_fields:  # a read stored before a field began to be written: its declared value, else empty
        empty = {**dict.fromkeys(rule.added_fields), **rule.earlier_values}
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


def _relabelled(
    rule: History,
    held: Mapping[tuple[str, int], tuple[Record, str, str | None]],
    now: Mapping[tuple[str, int], Record],
) -> list[tuple[tuple[str, int], tuple[str, int]]]:
    """(held key, new key) for a row held from a read stored before a key field was written (added_fields), which the
    new read now holds with that field: the same figure, not a second one. One new row takes each held row, the
    first with the rest of the key, so a week at the edge of two seasons keeps both of its new rows."""
    added = [f for f in rule.key if f in rule.added_fields]
    out: list[tuple[tuple[str, int], tuple[str, int]]] = []
    taken: set[tuple[str, int]] = set()
    for was_key, (was, _read, _revised) in held.items():
        empty = {f for f in added if was.get(f) is None}
        if not empty or was_key in now:
            continue
        for key, record in now.items():
            if (
                key not in held
                and key not in taken
                and all(record.get(f) == was.get(f) for f in rule.key if f not in empty)
            ):
                out.append((was_key, key))
                taken.add(key)
                break
    return out


def _merge(
    rule: History,
    held: dict[tuple[str, int], tuple[Record, str, str | None]],
    seen: dict[tuple[str, int], str],
    read: Read,
    now: Mapping[tuple[str, int], Record],
) -> None:
    """Take one read into the rows held: each of its rows with the date of the last read that showed otherwise."""
    for was_key, key in _relabelled(rule, held, now):
        held[key], seen[key] = held.pop(was_key), seen.pop(was_key)
    for key in _replaced(rule, {k: record for k, (record, _, _) in held.items()}, now):
        del held[key]
    for key, record in now.items():
        was = held.get(key)
        revised_after = None if was is None else (seen[key] if _differs(rule, was[0], record) else was[2])
        held[key] = (record, read.read_date, revised_after)
        seen[key] = _last_seen(read)


def _latest(rule: History, ordered: Sequence[Read], views: Sequence[TableauView]) -> Served:
    """The newest value of each key (of the newest read's keys only, when a table is replaced whole)."""
    held: dict[tuple[str, int], tuple[Record, str, str | None]] = {}  # record, read date, revised after
    seen: dict[tuple[str, int], str] = {}  # the last date each row's record was seen
    newest: set[tuple[str, int]] = set()
    for read in ordered:
        now = _keyed(rule, read.records)
        newest = set(now)
        _merge(rule, held, seen, read, now)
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


def notes(
    rule: History, reads: Sequence[Read], served: Served, *, publisher: str, what: str = "dashboard"
) -> list[str]:
    """What an answer over stored reads says about their dates, in plain words."""
    if not reads:
        return []
    dates = sorted(r.read_date for r in reads)
    checked = str(last_checked(reads))
    out = [
        f"Read from a private copy of {publisher}'s {what}: {len(dates)} dated "
        f"read{'s' if len(dates) != 1 else ''} stored, from {dates[0]} to {dates[-1]}; last checked {checked}"
        + (f", when it was unchanged since {dates[-1]}." if checked > dates[-1] else ".")
    ]
    if served.dropped:
        out.append(
            f"{served.dropped} row{'s' if served.dropped != 1 else ''} come from an earlier read: the {what} no "
            "longer showed them at the latest one. The read_date column says which read each row is from."
        )
    if served.revised and rule.keep != "every_read":
        out.append(
            f"{publisher} revised {served.revised} row{'s' if served.revised != 1 else ''} between reads; the "
            "newest figure is shown, and revised_after is the date of the last read that showed the earlier one."
        )
    return out
