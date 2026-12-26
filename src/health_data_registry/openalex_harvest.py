"""Look up in OpenAlex the works behind records other private stores hold (ADR 0032).

Run by ``health-data-registry ingest <source>`` (ingest.py), never inside the MCP server. The catalog entry names the
stores whose records are looked up (``openalex.seeds``). Each id not asked before, or not asked for
``recheck_days``, is asked once, many to a filter request. Two private stores are written:

- the works, one row per OpenAlex work as sent (``lake/private/<source>/part=NN.jsonl``);
- the lookups, one row per id asked: when, and which works came back, none included. So a run goes on from where
  the last one stopped, and "none found" always has the date it was looked.

**Stopping and going on.** Each answer is saved with the shared checkpoint (checkpoint.py) as it arrives. A run that
finds saved answers stores what they hold first, asking nothing, then asks only what is left.

**The daily limit.** Every request's cost is written to the shared host state before it is sent; an answer that states
a higher cost has the difference added. Nothing is asked that would take the last 24 hours past ``daily_budget_usd``, or once the
account's own free day has less than ``account_reserve_usd`` left, whoever spent it: a free budget is used up before
any prepaid credit, so stopping there never reaches paid use.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from health_data_registry import private
from health_data_registry.access import RequestBudget
from health_data_registry.adapters import openalex, set_aside
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import Dataset, Registry
from health_data_registry.source_config import OpenAlexConfig
from health_data_registry.store import FetchLog, RawFetch

Getter = Callable[[str], RawFetch]
MIN_INTERVAL_S: Final = 0.1  # OpenAlex allows 30 requests a second with a key; this is 10
ACCOUNT_CHECK_EVERY: Final = 100  # requests between two reads of /rate-limit, which costs nothing
# A work's partition is its id's number modulo this, which is why a partition is written without reading the others
# (private.write_rows keyed_partitions). Changing it would store a work twice: a test pins it.
_WORK_PARTS: Final = 32
# More than the fetcher ever sends one request again, so every retry is counted.
_ANY_RETRIES: Final = 1_000
# Spending is counted in the shared record this many requests ahead, and sent home, before the first of them goes:
# a run that is lost has then counted more than it spent, never less. What it didn't use is given back at its end.
_AHEAD: Final = 50
# What a publisher answers a cursor it no longer takes: the pages that led to it are asked again from the start.
_CURSOR_REFUSED: Final = frozenset({400, 404, 410})


class HarvestRefused(ValueError):
    """The harvest can't start; the message is for the maintainer."""


def config(ds: Dataset) -> OpenAlexConfig:
    cfg = ds.entry.source.config()
    if not isinstance(cfg, OpenAlexConfig) or cfg.store_of is not None:
        raise HarvestRefused(f"{ds.id} is not a source that looks works up in OpenAlex")
    return cfg


def stores(registry: Registry, ds: Dataset) -> list[Dataset]:
    """The stores one run writes: the works, then the lookups its entry names."""
    name = config(ds).lookups
    other = registry.get(str(name))
    held = other.entry.source.config()
    if not isinstance(held, OpenAlexConfig) or held.store_of != ds.id:
        raise HarvestRefused(f"{other.id}'s catalog entry doesn't say it is filled by {ds.id}")
    for store in (ds, other):
        private.require_private(store)
    return [ds, other]


def seed_stores(registry: Registry, ds: Dataset) -> list[str]:
    """The stores whose records are looked up, each a private store holding the column named."""
    out = []
    for seed in config(ds).seeds:
        held = registry.get(seed.source)
        private.require_private(held)
        if seed.column not in held.contract.column_names:
            raise HarvestRefused(f"{seed.source} has no column {seed.column}, so it can't be looked up")
        out.append(held.id)
    return list(dict.fromkeys(out))


def _held(lake: Path, ds: Dataset) -> dict[tuple[str, ...], dict[str, Any]]:
    out: dict[tuple[str, ...], dict[str, Any]] = {}
    for partition in private.partitions(lake, ds):
        out.update(private.stored_rows(lake, ds, partition))
    return out


def seeds(registry: Registry, lake: Path, ds: Dataset) -> tuple[dict[str, list[str]], list[str]]:
    """({id kind: the ids the seed stores hold}, what to say about the stores). An id two stores hold is one id."""
    found: dict[str, set[str]] = {}
    said = []
    for seed in config(ds).seeds:
        rows = _held(lake, registry.get(seed.source))
        ids = [openalex.askable(seed.id, row.get(seed.column)) for row in rows.values()]
        found.setdefault(seed.id, set()).update(i for i in ids if i)
        said.append(
            f"{seed.source}: {len(rows)} records, {sum(1 for i in ids if i is None)} with no {seed.id} to ask for"
        )
    return {kind: sorted(ids) for kind, ids in found.items()}, said


def pending(
    ids: Mapping[str, Sequence[str]],
    lookups: Mapping[tuple[str, ...], Mapping[str, Any]],
    *,
    recheck_days: int,
    now: datetime,
) -> list[tuple[str, str]]:
    """(id kind, id) to ask now: those never asked, then those last asked longest ago and due again."""
    due = (now - timedelta(days=recheck_days)).isoformat(timespec="seconds")
    never, again = [], []
    for kind, values in sorted(ids.items()):
        for value in values:
            row = lookups.get((f"{kind}:{value}",))
            if row is None:
                never.append((kind, value))
            elif row["retrieved_at"] < due:
                again.append((row["retrieved_at"], kind, value))
    return never + [(kind, value) for _, kind, value in sorted(again)]


class Ledger(Protocol):
    """Where what is spent is kept and counted: the host state every job shares (ingest.HostState)."""

    def spending(self, usd: float) -> None: ...

    def spent_usd(self) -> float: ...

    def returning(self, usd: float) -> None: ...


class _Ahead:
    """Spending counted before it happens, a block of requests at a time."""

    def __init__(self, ledger: Ledger, cfg: OpenAlexConfig, send_home: Callable[[], None]) -> None:
        self.ledger, self.cfg, self.send_home = ledger, cfg, send_home
        self.left = 0.0

    def spent_usd(self) -> float:
        return self.ledger.spent_usd() - self.left

    def spending(self, usd: float) -> None:
        if self.left < usd - 1e-12:
            room = self.cfg.daily_budget_usd - self.ledger.spent_usd()
            block = max(min(self.cfg.request_cost_usd * _AHEAD, room), usd - self.left)
            self.ledger.spending(block)
            self.send_home()
            self.left += block
        self.left -= usd

    def release(self) -> None:
        if self.left > 0:
            self.ledger.returning(self.left)
            self.left = 0.0


def getter(registry: Registry, lake: Path, ds: Dataset) -> Getter:
    """The polite getter, held to this source's host."""
    from health_data_registry.crawl import Robots, fetcher

    hosts = ds.entry.source.hosts
    robots = Robots(hosts, api_intervals={openalex.HOST: MIN_INTERVAL_S})
    return fetcher(registry, FetchLog(lake, ds.id), robots=robots, hosts=hosts).for_source(ds.entry.source)


@dataclass
class Summary:
    source: str
    due: int = 0
    asked: int = 0
    found: int = 0  # ids at least one work came back for
    works: int = 0
    requests: int = 0
    resumed: int = 0  # ids stored from answers an earlier, stopped run had saved
    unread: int = 0  # works that came back and couldn't be read: not stored, kept in the raw answer
    spent_usd: float = 0.0  # in the last 24 hours, by every run
    stopped: str | None = None  # why ids are left for a later run
    authors_due: int = 0  # abstracts' first authors, each for one year, whose later works are to be asked
    authors_asked: int = 0
    unfinished: list[str] = field(default_factory=list)  # pages saved of a walk not read to its end
    short: int = 0  # first authors whose walk gave fewer works than it counted: not recorded, asked again
    said: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)  # what every run so far holds for the records, in counts

    def lines(self) -> list[str]:
        out = [
            *self.said,
            f"{self.source}: {self.asked} of {self.due} ids due were asked, {self.found} with a work, "
            f"{self.works} works stored, {self.requests} requests",
            f"{self.source}: the later works of {self.authors_asked} of {self.authors_due} first authors due "
            "were asked",
            f"spent in the last 24 hours: ${self.spent_usd:.4f}",
        ]
        if self.resumed:
            out.insert(-3, f"{self.resumed} ids stored from answers already saved, with nothing asked")
        out += self.held
        if self.unread:
            out.append(
                f"::warning::{self.source}: {self.unread} works couldn't be read; their answers are kept"
            )
        if self.short:
            out.append(
                f"::warning::{self.source}: OpenAlex gave fewer later works than it counted for {self.short} "
                "first authors; nothing is recorded for them, and they are asked again"
            )
        if self.stopped:
            left = self.due - self.asked
            authors = self.authors_due - self.authors_asked
            out.append(f"{left} ids and {authors} first authors are left for the next run: {self.stopped}")
        return out


def _provenance(got: RawFetch) -> dict[str, str]:
    return {
        "source_url": got.url,
        "raw_sha256": got.sha256,
        "retrieved_at": got.retrieved_at.astimezone(UTC).isoformat(timespec="seconds"),
    }


def first_authors(registry: Registry, lake: Path, ds: Dataset) -> dict[int, list[str]]:
    """{year of the abstract's record: the first authors of the abstracts found that year}, from the stores."""
    works_store, lookups_store = stores(registry, ds)
    lookups = _held(lake, lookups_store)
    works = _held(lake, works_store)
    found: dict[int, set[str]] = {}
    for key in _abstract_works(registry, lake, ds, lookups):
        work = works.get((key,))
        if work is None or not str(work.get("publication_year") or "").isdigit():
            continue
        first = {author for position, author in openalex.authors_of(work) if position == "first"}
        found.setdefault(int(work["publication_year"]), set()).update(first)
    return {year: sorted(authors) for year, authors in sorted(found.items()) if authors}


def _abstract_works(
    registry: Registry, lake: Path, ds: Dataset, lookups: Mapping[tuple[str, ...], Mapping[str, Any]]
) -> list[str]:
    """The works found for the records of the seeds that are abstracts (follow_on)."""
    out: list[str] = []
    for seed in config(ds).seeds:
        if seed.follow_on:
            for row in _held(lake, registry.get(seed.source)).values():
                value = openalex.askable(seed.id, row.get(seed.column))
                looked = lookups.get((f"{seed.id}:{value}",)) if value else None
                out += json.loads(looked["work_ids"]) if looked else []
    return out


def _follow_on(run: _Run, registry: Registry, ds: Dataset, now: datetime) -> None:
    """Ask for the later works of each abstract's first author: those never asked, or due again. A walk an earlier
    run left partway comes first, with the same authors, so its saved pages are used."""
    run.store()  # the abstracts' own records, which name their authors
    due = (now - timedelta(days=run.cfg.recheck_days)).isoformat(timespec="seconds")
    lookups = _held(run.lake, run.lookups)

    def is_due(year: int, author: str) -> bool:
        row = lookups.get((f"author:{author}@{year}",))
        return row is None or row["retrieved_at"] < due

    groups = _left_partway(run.summary.unfinished, is_due)
    run.summary.unfinished = [u for u in run.summary.unfinished if openalex.walk_of(u) in groups]
    taken = {(year, author) for year, authors in groups for author in authors}
    size = run.cfg.authors_per_request
    for year, theirs in first_authors(registry, run.lake, ds).items():
        ask = [a for a in theirs if (year, a) not in taken and is_due(year, a)]
        groups += [(year, tuple(ask[i : i + size])) for i in range(0, len(ask), size)]
    run.summary.authors_due = sum(len(authors) for _year, authors in groups)
    for i, (year, authors) in enumerate(groups, 1):
        run.walk(year, authors)
        if i % run.flush_every == 0:
            run.store()


def _left_partway(
    saved: Sequence[str], is_due: Callable[[int, str], bool]
) -> list[tuple[int, tuple[str, ...]]]:
    """The groups of the saved walk pages still to be read: those with an author still due, and not a half of
    another one (its walk halves it again)."""
    found = dict.fromkeys(openalex.walk_of(url) for url in saved)
    return [
        (year, authors)
        for year, authors in found
        if any(is_due(year, a) for a in authors)
        and not any(y == year and set(authors) < set(other) for y, other in found)
    ]


def held_counts(registry: Registry, lake: Path, ds: Dataset) -> list[str]:
    """Counted from the held rows, never an id: per seed store, its ids looked up with no work, and the ids that
    share a work with another id. An id two stores hold counts in each."""
    lookups = _held(lake, stores(registry, ds)[1])
    out = []
    ids_of_work: dict[str, set[str]] = {}
    for seed in config(ds).seeds:
        rows = _held(lake, registry.get(seed.source)).values()
        values = {openalex.askable(seed.id, row.get(seed.column)) for row in rows}
        looked = {f"{seed.id}:{v}": row for v in values if v and (row := lookups.get((f"{seed.id}:{v}",)))}
        without = sum(row["works_found"] == "0" for row in looked.values())
        out.append(f"{seed.source}: {without} of {len(looked)} ids looked up are without a work")
        for asked, row in looked.items():
            for key in json.loads(row["work_ids"]):
                ids_of_work.setdefault(key, set()).add(asked)
    shared = [ids for ids in ids_of_work.values() if len(ids) > 1]
    sharing = set().union(*shared)
    out.append(f"{ds.id}: {len(sharing)} ids share a work with another id ({len(shared)} works)")
    return out


class _Stop(Exception):
    """Nothing more is asked in this run; the message says why."""


def _shared_out(
    kind: str, values: Sequence[str], count: int, works: Sequence[Any]
) -> tuple[dict[str, list[Any]], bool]:
    """The works each asked id found, and whether any couldn't be given to one (or didn't fit the page)."""
    per_id: dict[str, list[Any]] = {v: [] for v in values}
    unplaced = count > len(works)
    for work in works:
        value = openalex.ids_of(work)[kind] if len(values) > 1 else values[0]
        if value in per_id:
            per_id[value].append(work)
        else:
            unplaced = True
    return per_id, unplaced


def _hides_an_author(work: Any, authors: Sequence[str]) -> bool:
    """Whether one of ``authors`` may be on ``work`` without its list saying so."""
    if work.get("is_authors_truncated") is True:
        return True
    return not {a for _position, a in openalex.authors_of(work)} & set(authors)


class _Run:
    def __init__(
        self,
        registry: Registry,
        lake: Path,
        ds: Dataset,
        send: Getter,
        wrap: Callable[[Getter], Getter],
        ledger: _Ahead,
        summary: Summary,
        flush_every: int,
    ) -> None:
        self.lake, self.send, self.ledger, self.summary = lake, send, ledger, summary
        self.get = wrap(self._paid)  # the checkpoint answers a saved request itself, and never reaches _paid
        self.free = wrap(send)  # a single record, which costs nothing
        self.works, self.lookups = stores(registry, ds)
        self.cfg = config(ds)
        self.base = ds.entry.source.api_url
        self.flush_every = flush_every
        self.new_works: dict[str, dict[str, Any]] = {}
        self.new_lookups: dict[str, dict[str, Any]] = {}
        self.done: set[str] = set()  # ids stored by this run, each once however often its answer is read
        self.found: set[str] = set()
        self._left = 0.0  # of the account's free day, as last read less what was spent since
        self._until_check = 0

    def _may_ask(self) -> None:
        cost = self.cfg.request_cost_usd
        if self.ledger.spent_usd() + cost > self.cfg.daily_budget_usd + 1e-12:
            raise _Stop(f"the daily limit of ${self.cfg.daily_budget_usd:.2f} is reached")
        if self._until_check <= 0:
            # Read and never saved: the answer shows part of the key.
            self._left = openalex.account_remaining(self.send(openalex.rate_limit_url(self.base)).content)
            self._until_check = ACCOUNT_CHECK_EVERY
        if self._left - cost < self.cfg.account_reserve_usd:
            raise _Stop(f"the account has less than ${self.cfg.account_reserve_usd:.2f} of its free day left")

    def _paid(self, url: str) -> RawFetch:
        """Send one request that costs money, counted first. It runs only once the request is really going. The
        fetcher's own retries are counted too: OpenAlex may have billed an attempt whose answer never arrived."""
        cost = self.cfg.request_cost_usd
        self.ledger.spending(cost)
        self.summary.requests += 1
        self._until_check -= 1
        retries = RequestBudget(_ANY_RETRIES)
        try:
            with retries.charging():
                return self.send(url)
        finally:
            if retries.sent:
                self.ledger.spending(cost * retries.sent)
                self._left -= cost * retries.sent

    def url(self, kind: str, values: Sequence[str]) -> str:
        return openalex.works_url(self.base, kind, values, self.cfg.select)

    def held(self, url: str) -> bool:
        """Whether the answer to ``url`` is already saved, so asking costs nothing and sends nothing."""
        has = getattr(self.get, "has", None)
        return bool(has and has(url))

    def answer(self, url: str) -> tuple[RawFetch, int, list[Any]]:
        """One works request's answer, saved or sent: how many match, and the works of this page."""
        paid = not self.held(url)
        if paid:
            self._may_ask()
        got = self.get(url)
        private.write_raw_private(self.lake, self.works, [got])
        try:
            count, cost, works = openalex.parse_works(got.content)
        except openalex.OpenAlexLayoutError as e:
            # Its bytes are kept; only this request is asked again, never the others saved beside it.
            if unanswered := getattr(self.get, "unanswered", None):
                unanswered(url, e.what)
            raise
        if paid:
            if cost > self.cfg.request_cost_usd:
                self.ledger.spending(cost - self.cfg.request_cost_usd)
            self._left -= cost
        return got, count, works

    def ask(self, kind: str, values: Sequence[str], *, saved_only: bool = False) -> None:
        """One request for these ids, stored with what each found. An answer that can't be shared out among them
        (a work found by another of its DOIs, or more works than a page holds) is asked for again in halves."""
        url = self.url(kind, values)
        if saved_only and not self.held(url):
            return
        got, count, works = self.answer(url)
        per_id, unplaced = _shared_out(kind, values, count, works)
        if unplaced and len(values) > 1:
            middle = len(values) // 2
            self.ask(kind, values[:middle], saved_only=saved_only)
            self.ask(kind, values[middle:], saved_only=saved_only)
            return
        self._keep(kind, per_id, got)

    def _keep(self, kind: str, per_id: Mapping[str, list[Any]], got: RawFetch) -> None:
        for value, works in per_id.items():
            asked = f"{kind}:{value}"
            unread = self._record(asked, [(work, got) for work in works], got)
            if asked not in self.done:
                self.summary.unread += unread
            self.done.add(asked)
            if works:
                self.found.add(asked)
        self.summary.asked, self.summary.found = len(self.done), len(self.found)

    def _record(self, asked: str, works: Sequence[tuple[Any, RawFetch]], first: RawFetch) -> int:
        """Store one id's works, each with the answer it came in, and the lookup itself with the first answer;
        how many couldn't be read."""
        stored: list[str] = []
        unread: list[dict[str, str]] = []
        for work, got in works:
            try:
                key, row = self._row(work)
            except (openalex.OpenAlexLayoutError, KeyError, TypeError, AttributeError) as e:
                # Set aside with why, kept in the raw answer and never guessed; asked again when the id is due.
                why = getattr(e, "what", "a field in a shape that isn't read")
                unread.append(set_aside(json.dumps(work, sort_keys=True), why))
                continue
            stored.append(key)
            self.new_works[key] = {**row, **_provenance(got)}
        self.new_lookups[asked] = {
            "asked_id": asked,
            "works_found": str(len(works)),
            "works_unread": str(len(unread)),
            "unread": json.dumps(unread, sort_keys=True),
            "work_ids": json.dumps(sorted(set(stored))),
            **_provenance(first),
        }
        return len(unread)

    def walk(self, year: int, authors: tuple[str, ...]) -> None:
        """Every page of the later works of these authors of abstracts of ``year``, then stored per author. Nothing
        of a walk is stored until its last page is read; a walk stopped partway keeps its pages for the next run.

        A work that names none of the authors asked (its list cut at 100, or an id OpenAlex has since merged) can't
        be given to one, so the group is halved until it holds one author, whose works they all are."""
        pages = self._pages(year, authors)
        read = [(work, got) for _url, got, _count, works in pages for work in works]
        if len(read) < pages[-1][2]:
            self.summary.short += len(authors)
        elif len(authors) > 1 and any(_hides_an_author(work, authors) for work, _got in read):
            middle = len(authors) // 2
            self.walk(year, authors[:middle])
            self.walk(year, authors[middle:])
        else:
            for author in authors:
                mine = [
                    (work, got)
                    for work, got in read
                    if len(authors) == 1 or author in {a for _position, a in openalex.authors_of(work)}
                ]
                self.summary.unread += self._record(f"author:{author}@{year}", mine, pages[0][1])
                self.summary.authors_asked += 1
        # Only now: until then a run that goes on must read these pages again.
        self.summary.unfinished = [
            u for u in self.summary.unfinished if openalex.walk_of(u) != (year, authors)
        ]

    def _pages(self, year: int, authors: tuple[str, ...]) -> list[tuple[str, RawFetch, int, list[Any]]]:
        """(address, answer, how many works match, this page's works) of each page of one walk. A walk that can't be
        followed drops its saved pages, or every later run would replay it and fail the same way."""
        first, last = f"{year - 1}-01-01", f"{year + self.cfg.follow_on_years}-12-31"
        cursor: str | None = "*"
        seen: set[str] = set()
        pages: list[tuple[str, RawFetch, int, list[Any]]] = []
        while cursor is not None:
            url = openalex.author_works_url(self.base, authors, first, last, self.cfg.select, cursor)
            seen.add(cursor)
            try:
                got, count, works = self.answer(url)
            except FetchRefused as e:
                if e.status in _CURSOR_REFUSED:
                    self._drop([p[0] for p in pages], "OpenAlex refused the page after it")
                raise
            pages.append((url, got, count, works))
            if url not in self.summary.unfinished:
                self.summary.unfinished.append(url)
            try:
                cursor = openalex.next_cursor(got.content)
                # A page holds 100 works, so more pages than the count allows, or one again, never ends.
                if cursor is not None and (cursor in seen or len(pages) > count // 100 + 1):
                    raise openalex.OpenAlexLayoutError("pages that don't come to an end")
            except openalex.OpenAlexLayoutError as e:
                self._drop([p[0] for p in pages], e.what)
                raise
        return pages

    def _drop(self, urls: Sequence[str], why: str) -> None:
        if unanswered := getattr(self.get, "unanswered", None):
            for url in urls:
                if self.held(url):
                    unanswered(url, why)

    def _row(self, work: Any) -> tuple[str, dict[str, Any]]:
        key = openalex.work_key(work["id"])
        row = openalex.record(work, self.cfg.select)
        return key, {"work_id": key, "authors_total": self._authors(key, work), **row}

    def _authors(self, key: str, work: Mapping[str, Any]) -> str | None:
        """How many authors the work has. A list holds the first 100 and no total, so a cut one is counted from
        the work's own record, which is free."""
        if work.get("is_authors_truncated") is not True:
            authors = work.get("authorships")
            return str(len(authors)) if isinstance(authors, list) else None
        got = self.free(openalex.work_url(self.base, key))
        private.write_raw_private(self.lake, self.works, [got])
        return str(openalex.author_count(got.content))

    def store(self) -> None:
        """Write what was read: the works first, so a lookup is never recorded without its works."""
        parts: dict[str, list[dict[str, Any]]] = {}
        for key, row in self.new_works.items():
            parts.setdefault(f"part={int(key[1:]) % _WORK_PARTS:02d}", []).append(row)
        _write(self.lake, self.works, parts)
        self.summary.works += len(self.new_works)
        parts = {}
        for key, row in self.new_lookups.items():
            parts.setdefault(f"part={hashlib.sha256(key.encode()).hexdigest()[0]}", []).append(row)
        _write(self.lake, self.lookups, parts)
        self.new_works, self.new_lookups = {}, {}


def _write(lake: Path, ds: Dataset, parts: Mapping[str, list[dict[str, Any]]]) -> None:
    for partition, rows in sorted(parts.items()):
        # Complete: each row is a whole answer. The partition is a function of the key, so no other holds it.
        private.write_rows(lake, ds, partition, rows, complete=True, keyed_partitions=True)


def harvest(
    registry: Registry,
    lake: Path,
    ds: Dataset,
    *,
    send: Getter,
    ledger: Ledger,
    flush_every: int,
    wrap: Callable[[Getter], Getter] = lambda get: get,
    saved: Sequence[str] = (),
    now: datetime | None = None,
    send_home: Callable[[], None] = lambda: None,
) -> Summary:
    """Ask for every id that is due, until done or the day's limit is reached. What was read is stored whatever
    stops the run."""
    cfg = config(ds)
    summary = Summary(source=ds.id)
    # Saved pages of walks are kept until their walk is stored, wherever this run stops.
    summary.unfinished = [url for url in saved if "cursor=" in url]
    ids, summary.said = seeds(registry, lake, ds)
    if not any(ids.values()):
        raise HarvestRefused(f"{ds.id}: the seed stores hold no id, so nothing was asked")
    _, lookups = stores(registry, ds)
    ahead = _Ahead(ledger, cfg, send_home)
    run = _Run(registry, lake, ds, send, wrap, ahead, summary, flush_every)
    try:
        _resume(run, saved)
        due = pending(ids, _held(lake, lookups), recheck_days=cfg.recheck_days, now=now or datetime.now(UTC))
        summary.due = len(due)
        for kind in dict.fromkeys(k for k, _ in due):
            values = [v for k, v in due if k == kind]
            for i, batch in enumerate(openalex.batches(values, cfg.ids_per_request), 1):
                run.ask(kind, batch)
                if i % flush_every == 0:
                    run.store()
        _follow_on(run, registry, ds, now or datetime.now(UTC))
    except _Stop as e:
        summary.stopped = str(e)
    finally:
        run.store()
        ahead.release()
        summary.spent_usd = ledger.spent_usd()
    summary.held = held_counts(registry, lake, ds)
    return summary


def _resume(run: _Run, saved: Sequence[str]) -> None:
    """Store what answers saved by a stopped run hold. Nothing is sent: an id whose answer wasn't saved (half of a
    batch asked again in halves) is left to be asked with the others."""
    for url in saved:
        # A walk's pages (cursor=) are read by the walk itself, which needs all of them.
        if "filter=" in url and "cursor=" not in url and run.held(url):
            run.ask(*openalex.asked_of(url), saved_only=True)
    run.store()
    run.summary.resumed = len(run.done)
    run.done.clear()
    run.found.clear()
    run.summary.asked = run.summary.found = 0
