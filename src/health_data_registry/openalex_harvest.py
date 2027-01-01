"""Look up in OpenAlex the works behind records other private stores hold (ADR 0032).

Run by ``health-data-registry ingest <source>`` (ingest.py), never inside the MCP server. The catalog entry names the
stores whose records are looked up (``openalex.seeds``). Each id not asked before, or not asked for
``recheck_days``, is asked once, many to a filter request. Two private stores are written:

- the works, one row per OpenAlex work as sent (``lake/private/<source>/part=NN.jsonl``);
- the lookups, one row per id asked: when, and which works came back, none included. So a run goes on from where
  the last one stopped, and "none found" always has the date it was looked.

**Stopping and going on.** Each answer is saved with the shared checkpoint (checkpoint.py) as it arrives. A run that
finds saved answers stores what they hold first, asking nothing, then asks only what is left.

**Later works.** For the seeds that are abstracts (``follow_on``), each first author's works of the following years
are asked for too, a page at a time. A walk is stored only when read to its end with every work accounted for;
otherwise its authors are recorded as not settled, with why, and asked again.

**The allowance.** The job sets no spending limit of its own (the maintainer's decision of 26 Dec 2026): it asks for
everything that is due. When OpenAlex refuses because the account's allowance is used up, the run stores what it has,
ends normally, and the next run goes on from there.

**Telemetry.** Each run says, in counts only, what it sent, what OpenAlex stated it cost and has left, and what was
refused (``Telemetry``).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from health_data_registry import private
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
# What a publisher answers a page address it won't take: that walk is set aside, and the others go on.
_PAGE_REFUSED: Final = frozenset({400, 404, 410})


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


def getter(registry: Registry, lake: Path, ds: Dataset) -> Getter:
    """The polite getter, held to this source's host."""
    from health_data_registry.crawl import Robots, fetcher

    hosts = ds.entry.source.hosts
    robots = Robots(hosts, api_intervals={openalex.HOST: MIN_INTERVAL_S})
    return fetcher(registry, FetchLog(lake, ds.id), robots=robots, hosts=hosts).for_source(ds.entry.source)


def held_counts(registry: Registry, lake: Path, ds: Dataset) -> list[str]:
    """Counted from the held rows, never an id: per seed store, its ids looked up with no work; the ids that share
    a work with another id; and the first authors whose later works are not settled."""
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
    out.append(f"{ds.id}: {len(set().union(*shared))} ids share a work with another id ({len(shared)} works)")
    unsettled = sum(k[0].startswith("author:") and bool(row.get("not_settled")) for k, row in lookups.items())
    out.append(f"{ds.id}: first authors whose later works are not settled: {unsettled}")
    return out


def first_authors(registry: Registry, lake: Path, ds: Dataset) -> dict[int, list[str]]:
    """{year of the abstract's record: the first authors of the abstracts found that year}, from the stores."""
    works_store, lookups_store = stores(registry, ds)
    wanted = {(key,) for key in _abstract_works(registry, lake, ds, _held(lake, lookups_store))}
    found: dict[int, set[str]] = {}
    # A partition at a time, keeping none: with later works in it the store is too large to hold whole.
    for partition in private.partitions(lake, works_store):
        rows = private.stored_rows(lake, works_store, partition)
        for key in wanted & rows.keys():
            work = rows[key]
            if str(work.get("publication_year") or "").isdigit():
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
    """Ask for the later works of each abstract's first author: those never asked, not settled, or due again.

    A walk an earlier run left partway comes first, with the same authors, so its saved pages are used. Then those
    never asked or due again, and last those an earlier run couldn't settle, the longest waiting first, each asked
    alone so one that fails takes no other with it."""
    run.store()  # the abstracts' own records, which name their authors
    due = (now - timedelta(days=run.cfg.recheck_days)).isoformat(timespec="seconds")
    lookups = _held(run.lake, run.lookups)

    def held(year: int, author: str) -> Mapping[str, Any] | None:
        return lookups.get((f"author:{author}@{year}",))

    def is_due(year: int, author: str) -> bool:
        row = held(year, author)
        return row is None or bool(row.get("not_settled")) or row["retrieved_at"] < due

    groups = _left_partway(run.summary.unfinished, is_due)
    run.summary.unfinished = [u for u in run.summary.unfinished if openalex.walk_of(u) in groups]
    taken = {(year, author) for year, authors in groups for author in authors}
    size = run.cfg.authors_per_request
    again: list[tuple[str, int, str]] = []
    for year, theirs in first_authors(registry, run.lake, ds).items():
        together = []
        for author in [a for a in theirs if (year, a) not in taken and is_due(year, a)]:
            row = held(year, author)
            if row and row.get("not_settled"):
                again.append((row["retrieved_at"], year, author))
            else:
                together.append(author)
        groups += [(year, tuple(together[i : i + size])) for i in range(0, len(together), size)]
    groups += [(year, (author,)) for _at, year, author in sorted(again)]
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


def _not_accounted(authors: Sequence[str], works: Sequence[Any]) -> bool:
    """Whether a walk of several authors leaves a doubt about whose a work is: one names none of them (a merged
    id), one has its list cut at 100, or one of them got none, not even their abstract."""
    named: set[str] = set()
    for work in works:
        theirs = {a for _position, a in openalex.authors_of(work)} & set(authors)
        if work.get("is_authors_truncated") is True or not theirs:
            return True
        named |= theirs
    return named != set(authors)


def account_getter(registry: Registry, lake: Path, ds: Dataset) -> Getter:
    """A getter of its own for reading the account's status, which is only reported: what it meets blocks no other
    request and is not recorded as the host's refusal, so it can't stop this run or a later one."""
    from health_data_registry.crawl import REFUSALS

    own = getter(registry, lake, ds)

    def get(url: str) -> RawFetch:
        token = REFUSALS.set(None)
        try:
            return own(url)
        finally:
            REFUSALS.reset(token)

    return get


@dataclass
class Summary:
    source: str
    due: int = 0
    asked: int = 0
    found: int = 0  # ids at least one work came back for
    works: int = 0
    resumed: int = 0  # ids stored from answers an earlier, stopped run had saved
    unread: int = 0  # works that came back and couldn't be read: not stored, kept in the raw answer
    stopped: str | None = None  # why ids are left for a later run
    authors_due: int = 0  # abstracts' first authors, each for one year, whose later works are to be asked
    authors_asked: int = 0
    not_settled: int = 0  # of those asked, how many couldn't be settled
    unfinished: list[str] = field(default_factory=list)  # pages saved of a walk not read to its end
    held: list[str] = field(default_factory=list)  # what every run so far holds, in counts
    unstored: bool = False  # stopped with a saved answer not wholly stored: the next run reads it again
    said: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [
            *self.said,
            f"{self.source}: {self.asked} of {self.due} ids due were asked, {self.found} with a work, "
            f"{self.works} works stored",
            f"{self.source}: the later works of {self.authors_asked} of {self.authors_due} first authors due "
            f"were asked, {self.not_settled} not settled",
            *self.held,
        ]
        if self.resumed:
            out.insert(
                -2 - len(self.held),
                f"{self.resumed} ids stored from answers already saved, with nothing asked",
            )
        if self.unread:
            out.append(
                f"::warning::{self.source}: {self.unread} works couldn't be read; their answers are kept"
            )
        if self.stopped:
            left = self.due - self.asked
            authors = self.authors_due - self.authors_asked
            out.append(
                f"{left if left > 0 else 'some'} ids and {authors} first authors are left for the next run: "
                f"{self.stopped}"
            )
        return out


def _attempted(lake: Path, source: str, since: datetime) -> tuple[int, Counter[str]]:
    """(attempts since ``since``, those refused or failed by kind), from the source's fetch log."""
    sent = 0
    refused: Counter[str] = Counter()
    for path in sorted((lake / "fetch_log" / f"source={source}").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if datetime.fromisoformat(row["attempted_at"]) < since:
                continue
            sent += 1
            if row["status"] == "error":
                status = row["http_status"]
                kind = f"status {status}" if status not in (None, 200) else row.get("code") or "no answer"
                refused[str(kind)] += 1
    return sent, refused


@dataclass
class Telemetry:
    """What one run's requests came to, every attempt of the run together: counts only, never an id, a title or a
    key, since this repository's run logs are public. The requests and refusals are read from the fetch log, which
    has a row for every attempt, the fetcher's retries included. A figure OpenAlex didn't state is left out."""

    since: datetime = field(default_factory=lambda: datetime.now(UTC))
    cost_usd: float | None = None  # the sum of what the answers stated (``meta.cost_usd``)
    left_usd: float | None = None  # of the day's allowance, as OpenAlex last stated it
    ids: set[str] = field(default_factory=set)  # ids stored by this run, each once; only their number is said
    waiting: int | None = None  # ids due that are still to be asked
    authors_done: int = 0  # first authors whose later works this run recorded
    authors_waiting: int = 0
    authors_not_settled: int = 0

    def add_cost(self, cost: float | None) -> None:
        if cost is not None:
            self.cost_usd = (self.cost_usd or 0.0) + cost

    def lines(self, lake: Path, source: str) -> list[str]:
        sent, refused = _attempted(lake, source, self.since)
        out = [f"{source}: requests sent: {sent}"]
        if self.cost_usd is not None:
            out.append(f"{source}: cost OpenAlex stated: ${self.cost_usd:.4f}")
        if self.left_usd is not None:
            out.append(f"{source}: allowance OpenAlex last said is left today: ${self.left_usd:.4f}")
        waiting = "" if self.waiting is None else f", still waiting: {self.waiting}"
        out.append(f"{source}: ids done: {len(self.ids)}{waiting}")
        out.append(
            f"{source}: first authors done: {self.authors_done}, still waiting: {self.authors_waiting}, "
            f"not settled: {self.authors_not_settled}"
        )
        kinds = ", ".join(f"{kind}: {n}" for kind, n in sorted(refused.items())) or "none"
        out.append(f"{source}: refused or failed requests by kind: {kinds}")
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


def _provenance(got: RawFetch) -> dict[str, str]:
    return {
        "source_url": got.url,
        "raw_sha256": got.sha256,
        "retrieved_at": got.retrieved_at.astimezone(UTC).isoformat(timespec="seconds"),
    }


class _Run:
    def __init__(
        self,
        registry: Registry,
        lake: Path,
        ds: Dataset,
        send: Getter,
        account: Getter,
        wrap: Callable[[Getter], Getter],
        telemetry: Telemetry,
        summary: Summary,
        flush_every: int,
    ) -> None:
        self.lake, self.send, self.telemetry, self.summary = lake, send, telemetry, summary
        self.account = account
        self.get = wrap(self._paid)  # the checkpoint answers a saved request itself, and never reaches _paid
        self.free = wrap(self._single)  # a single record, which costs nothing
        self.works, self.lookups = stores(registry, ds)
        self.cfg = config(ds)
        self.base = ds.entry.source.api_url
        self.flush_every = flush_every
        self.new_works: dict[str, dict[str, Any]] = {}
        self.new_lookups: dict[str, dict[str, Any]] = {}
        self.done: set[str] = set()  # ids stored by this run, each once however often its answer is read
        self.found: set[str] = set()
        self.paid_requests = 0  # filter requests sent by this run; each is billed

    def read_allowance(self) -> None:
        """Note what OpenAlex says is left of the day's allowance, for the run's telemetry alone: whatever goes wrong,
        the figure is left out and the run goes on."""
        self.telemetry.left_usd = None
        with contextlib.suppress(Exception):
            # Read and never saved: the answer shows part of the key.
            content = self.account(openalex.rate_limit_url(self.base)).content
            self.telemetry.left_usd = openalex.account_remaining(content)

    def _send(self, url: str) -> RawFetch:
        """Send a request for works. "Too many requests" that outlasts the fetcher's back-off ends the run normally:
        the job asks far slower than OpenAlex's rate limit, so it is the day's allowance."""
        try:
            return self.send(url)
        except FetchRefused as e:
            if e.status != 429:
                raise
            raise _Stop(
                "OpenAlex's allowance for the day is used up (it answered that there were too many requests)"
            ) from e

    def _paid(self, url: str) -> RawFetch:
        """Send one request that costs money. It runs only once the request is really going."""
        if self.paid_requests % ACCOUNT_CHECK_EVERY == 0:
            self.read_allowance()
        self.paid_requests += 1
        return self._send(url)

    def _single(self, url: str) -> RawFetch:
        """One work's own record. Refused, the answer that named the work is saved and not yet wholly stored."""
        try:
            return self._send(url)
        except _Stop:
            self.summary.unstored = True
            raise

    def url(self, kind: str, values: Sequence[str]) -> str:
        return openalex.works_url(self.base, kind, values, self.cfg.select)

    def held(self, url: str) -> bool:
        """Whether the answer to ``url`` is already saved, so asking costs nothing and sends nothing."""
        has = getattr(self.get, "has", None)
        return bool(has and has(url))

    def answer(self, url: str) -> tuple[RawFetch, int, list[Any]]:
        """One works request's answer, saved or sent: how many match, and the works of this page."""
        paid = not self.held(url)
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
            self.telemetry.add_cost(cost)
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
        provenance = _provenance(got)
        for value, works in per_id.items():
            asked = f"{kind}:{value}"
            unread = self._record(asked, [(work, got) for work in works], provenance)
            if asked not in self.done:
                self.summary.unread += unread
            self.done.add(asked)
            if works:
                self.found.add(asked)
            self.summary.asked, self.summary.found = len(self.done), len(self.found)

    def _record(
        self,
        asked: str,
        works: Sequence[tuple[Any, RawFetch]],
        provenance: Mapping[str, str | None],
        *,
        not_settled: str = "",
    ) -> int:
        """Store one id's works, each with the answer it came in, and the lookup itself; how many couldn't be
        read."""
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
        if unread and not not_settled:
            not_settled = "a work came back that couldn't be read"
        self.new_lookups[asked] = {
            "asked_id": asked,
            "works_found": str(len(works)),
            "works_unread": str(len(unread)),
            "unread": json.dumps(unread, sort_keys=True),
            "work_ids": json.dumps(sorted(set(stored))),
            "not_settled": not_settled,
            **provenance,
        }
        return len(unread)

    def walk(self, year: int, authors: tuple[str, ...]) -> None:
        """Every page of the later works of these authors of abstracts of ``year``, then stored per author. Nothing
        of a walk is stored until its last page is read; a walk stopped partway keeps its pages for the next run.

        Where it can't be said whose a work is, or an author got none, the group is halved until it holds one
        author, whose works they all are."""
        pages: list[tuple[RawFetch, int, list[Any]]] = []
        try:
            self._pages(year, authors, pages)
        except openalex.OpenAlexLayoutError as e:
            self._set_aside(year, authors, e.what, pages)
            return
        except FetchRefused as e:
            if e.status not in _PAGE_REFUSED:
                raise
            self._set_aside(year, authors, f"OpenAlex answered {e.status} to a page of this walk", pages)
            return
        read = [(work, got) for got, _count, works in pages for work in works]
        if len(read) < pages[-1][1]:
            self._set_aside(year, authors, "OpenAlex gave fewer works than it counted", pages)
            return
        if len(authors) > 1 and _not_accounted(authors, [work for work, _got in read]):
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
                why = "" if mine else "OpenAlex returned no work for this author, not even the abstract"
                self._author(year, author, mine, _provenance(pages[0][0]), why)
        # Only now: until then a run that goes on must read these pages again.
        self._finished(year, authors)

    def _author(
        self,
        year: int,
        author: str,
        works: Sequence[tuple[Any, RawFetch]],
        provenance: Mapping[str, str | None],
        not_settled: str,
    ) -> None:
        unread = self._record(f"author:{author}@{year}", works, provenance, not_settled=not_settled)
        self.summary.unread += unread
        self.summary.authors_asked += 1
        self.summary.not_settled += bool(not_settled or unread)

    def _finished(self, year: int, authors: tuple[str, ...]) -> None:
        self.summary.unfinished = [
            u for u in self.summary.unfinished if openalex.walk_of(u) != (year, authors)
        ]

    def _set_aside(
        self, year: int, authors: tuple[str, ...], why: str, pages: Sequence[tuple[RawFetch, int, list[Any]]]
    ) -> None:
        """A walk that can't be read whole: its authors are recorded as not settled, and its saved pages are dropped
        from the checkpoint (their bytes are kept), so a later run starts it afresh."""
        if drop := getattr(self.get, "drop", None):
            for url in [u for u in self.summary.unfinished if openalex.walk_of(u) == (year, authors)]:
                drop(url)
        provenance: Mapping[str, str | None] = (
            _provenance(pages[0][0])
            if pages
            else {
                "source_url": self._page_url(year, authors, "*"),
                "raw_sha256": None,  # refused: there is no answer to keep
                "retrieved_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
        )
        for author in authors:
            self._author(year, author, [], provenance, why)
        self._finished(year, authors)

    def _page_url(self, year: int, authors: tuple[str, ...], cursor: str) -> str:
        first, last = f"{year - 1}-01-01", f"{year + self.cfg.follow_on_years}-12-31"
        return openalex.author_works_url(self.base, authors, first, last, self.cfg.select, cursor)

    def _pages(
        self, year: int, authors: tuple[str, ...], pages: list[tuple[RawFetch, int, list[Any]]]
    ) -> None:
        """Read each page of one walk into ``pages``: (the answer, how many works match, this page's works)."""
        cursor: str | None = "*"
        seen: set[str] = set()
        while cursor is not None:
            url = self._page_url(year, authors, cursor)
            seen.add(cursor)
            got, count, works = self.answer(url)
            pages.append((got, count, works))
            if url not in self.summary.unfinished:
                self.summary.unfinished.append(url)
            cursor = openalex.next_cursor(got.content)
            # A page holds 100 works, so more pages than the count allows, or one again, never ends.
            if cursor is not None and (cursor in seen or len(pages) > count // 100 + 1):
                raise openalex.OpenAlexLayoutError("pages that don't come to an end")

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
    flush_every: int,
    wrap: Callable[[Getter], Getter] = lambda get: get,
    saved: Sequence[str] = (),
    now: datetime | None = None,
    telemetry: Telemetry | None = None,
    account: Getter | None = None,
) -> Summary:
    """Ask for every id that is due, until done or OpenAlex's allowance is used up. What was read is stored
    whatever stops the run."""
    cfg = config(ds)
    summary = Summary(source=ds.id)
    # Saved pages of walks are kept until their walk is stored, wherever this run stops.
    summary.unfinished = [url for url in saved if "cursor=" in url]
    ids, summary.said = seeds(registry, lake, ds)
    if not any(ids.values()):
        raise HarvestRefused(f"{ds.id}: the seed stores hold no id, so nothing was asked")
    _, lookups = stores(registry, ds)
    telemetry = telemetry or Telemetry()
    run = _Run(registry, lake, ds, send, account or send, wrap, telemetry, summary, flush_every)
    due: list[tuple[str, str]] | None = None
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
        if run.paid_requests:
            run.read_allowance()
    except _Stop as e:
        summary.stopped = str(e)
        telemetry.left_usd = None  # read before the allowance ran out, so it no longer says what is left
    finally:
        run.store()
        telemetry.ids |= run.done
        if due is not None:
            telemetry.waiting = len(due) - summary.asked
        telemetry.authors_done += summary.authors_asked
        telemetry.authors_waiting = summary.authors_due - summary.authors_asked
        telemetry.authors_not_settled += summary.not_settled
    summary.held = held_counts(registry, lake, ds)
    return summary


def _resume(run: _Run, saved: Sequence[str]) -> None:
    """Store what answers saved by a stopped run hold. No works are asked for: an id whose answer wasn't saved (half
    of a batch asked again in halves) is left to be asked with the others."""
    try:
        for url in saved:
            # A walk's pages (cursor=) are read by the walk itself, which needs all of them.
            if "filter=" in url and "cursor=" not in url and run.held(url):
                run.ask(*openalex.asked_of(url), saved_only=True)
        run.store()
    finally:
        run.telemetry.ids |= run.done
        run.summary.resumed = len(run.done)
        run.done.clear()
        run.found.clear()
        run.summary.asked = run.summary.found = 0
