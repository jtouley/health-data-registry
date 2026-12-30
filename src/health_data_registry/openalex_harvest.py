"""Look up in OpenAlex the works behind records other private stores hold (ADR 0032).

Run by ``health-data-registry ingest <source>`` (ingest.py), never inside the MCP server. The catalog entry names the
stores whose records are looked up (``openalex.seeds``). Each id not asked before, or not asked for
``recheck_days``, is asked once, many to a filter request. Two private stores are written:

- the works, one row per OpenAlex work as sent (``lake/private/<source>/part=NN.jsonl``);
- the lookups, one row per id asked: when, and which works came back, none included. So a run goes on from where
  the last one stopped, and "none found" always has the date it was looked.

**Stopping and going on.** Each answer is saved with the shared checkpoint (checkpoint.py) as it arrives. A run that
finds saved answers stores what they hold first, asking nothing, then asks only what is left.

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
    unstored: bool = False  # stopped with a saved answer not wholly stored: the next run reads it again
    said: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [
            *self.said,
            f"{self.source}: {self.asked} of {self.due} ids due were asked, {self.found} with a work, "
            f"{self.works} works stored",
        ]
        if self.resumed:
            out.insert(-1, f"{self.resumed} ids stored from answers already saved, with nothing asked")
        if self.unread:
            out.append(
                f"::warning::{self.source}: {self.unread} works couldn't be read; their answers are kept"
            )
        if self.stopped:
            left = self.due - self.asked
            out.append(f"{left if left > 0 else 'some'} ids are left for the next run: {self.stopped}")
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

    def ask(self, kind: str, values: Sequence[str], *, saved_only: bool = False) -> None:
        """One request for these ids, stored with what each found. An answer that can't be shared out among them
        (a work found by another of its DOIs, or more works than a page holds) is asked for again in halves."""
        url = self.url(kind, values)
        paid = not self.held(url)
        if paid and saved_only:
            return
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
        per_id, unplaced = _shared_out(kind, values, count, works)
        if unplaced and len(values) > 1:
            middle = len(values) // 2
            self.ask(kind, values[:middle], saved_only=saved_only)
            self.ask(kind, values[middle:], saved_only=saved_only)
            return
        self._keep(kind, per_id, got)

    def _keep(self, kind: str, per_id: Mapping[str, list[Any]], got: RawFetch) -> None:
        provenance = {
            "source_url": got.url,
            "raw_sha256": got.sha256,
            "retrieved_at": got.retrieved_at.astimezone(UTC).isoformat(timespec="seconds"),
        }
        for value, works in per_id.items():
            asked = f"{kind}:{value}"
            stored: list[str] = []
            unread: list[dict[str, str]] = []
            for work in works:
                try:
                    key, row = self._row(work)
                except (openalex.OpenAlexLayoutError, KeyError, TypeError, AttributeError) as e:
                    # Set aside with why, kept in the raw answer and never guessed; asked again when the id is due.
                    why = getattr(e, "what", "a field in a shape that isn't read")
                    unread.append(set_aside(json.dumps(work, sort_keys=True), why))
                    continue
                stored.append(key)
                self.new_works[key] = {**row, **provenance}
            self.new_lookups[asked] = {
                "asked_id": asked,
                "works_found": str(len(works)),
                "works_unread": str(len(unread)),
                "unread": json.dumps(unread, sort_keys=True),
                "work_ids": json.dumps(sorted(stored)),
                **provenance,
            }
            if asked not in self.done:
                self.summary.unread += len(unread)
            self.done.add(asked)
            if works:
                self.found.add(asked)
            self.summary.asked, self.summary.found = len(self.done), len(self.found)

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
    return summary


def _resume(run: _Run, saved: Sequence[str]) -> None:
    """Store what answers saved by a stopped run hold. No works are asked for: an id whose answer wasn't saved (half
    of a batch asked again in halves) is left to be asked with the others."""
    try:
        for url in saved:
            if "filter=" in url and run.held(url):
                run.ask(*openalex.asked_of(url), saved_only=True)
        run.store()
    finally:
        run.telemetry.ids |= run.done
        run.summary.resumed = len(run.done)
        run.done.clear()
        run.found.clear()
        run.summary.asked = run.summary.found = 0
