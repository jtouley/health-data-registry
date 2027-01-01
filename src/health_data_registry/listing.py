"""The resumable listing crawl (html_table, shape listing): a search listing, then one page per item, for days.

A listing crawl can take a day or two at a site's pace (one request every 120 s is about 47 hours for 1,300 items),
so it is built to stop and resume without losing or repeating work, and to build a snapshot only when it is whole:

- **Partitions.** One per year, or per year and session when the listing filters by session. Each has its own
  checkpoint in the lake (``crawl_state/listing/<source>/<partition>/``), never in git (hard rule 5).
- **The crawl only gets the pages in.** A listing page's raw bytes go to the raw store before its total and links
  are read. An item's raw bytes go to the hash-addressed raw store as sent, then a
  note of where they came from to its own file (written whole: temporary file, fsync, rename), and only then is the
  item marked done in the checkpoint. A crash between the two leaves the item undone, so it is fetched again; never
  a checkpoint that points at data that isn't there. Nothing on the page is parsed for that: records are read from
  the saved bytes afterwards (adapters.html_table.item_records), so a page that prints something new never stops a
  crawl, and a parsing fix reads the saved pages again with no new request. A reply that isn't the publisher's item
  page (a challenge, an error page) does stop it.
- **Complete or nothing.** A partition is complete when every item its listing lists is saved, and they equal the
  listing's own total, whether or not every page parses. Where the catalog says the listing's order isn't stable
  (``stable_order: false``), one walk's pages overlap and miss items, so the items the listing has shown are added
  up across walks until they equal the total; they start over when the total moves, or when they pass it (gone
  pages the listing still shows counted with them). Two changes can't be told from the count, and such a year can be
  complete while it lacks a listed item and keeps one no longer listed: one item withdrawn and another added between
  walks, and one item listed again at a new address, each with the total unchanged. A
  crawl that ends short (interrupted, or the listing and its items disagree) builds no snapshot: it stops with
  ``CrawlIncomplete``, its checkpoints kept, and the next run resumes where it stopped. Only ``--max-rows`` builds
  a snapshot of part of a crawl, and that snapshot is marked partial. Every partition is crawled before the run
  says it is incomplete, and listed items the publisher says are gone (404, 410) are recorded, named in that
  message and asked for again on the next run. While only those are missing, that run checks the listing's total (one request)
  and walks the listing again only when it has changed.
- **Gone items, private stores (#161).** A private-store partition whose only shortfall is items answered 404 or
  410 is complete with what it has: the gone ones stay on the checkpoint, its runner records them beside the year,
  and each later run checks the listing's total, then asks for just those pages. A timeout, a 5xx or a refusal is not gone, and a partition with no
  item read at all is never complete.
- **Kept across catalog changes.** A saved page is the publisher's bytes, so no change to how it is read discards
  it. A finished partition checks its listing's total once a run, and opens again when it has changed; a total that
  moves during a crawl restarts the listing walk, keeping the items already read.
- **Slices.** A run may be given a request budget (``access.RequestBudget``, ``Read.requests``; every attempt counts,
  retries too): when it is spent
  the crawl stops between two requests, before the next is sent, with ``SliceSpent`` (a ``CrawlIncomplete``), its
  checkpoints already saved, so a scheduled job ends inside its time limit and the next run carries on.
- **The pace survives restarts.** One crawler per host for this user (``access.HostLock``); the time of each
  request is written before it is sent (``access.PaceStore``), at least the source's ``min_interval_s``, 10 s,
  and robots.txt's delay; redirects are not followed silently: one call is one request, and a redirect is
  followed only to an item page inside the source's scope, as a request of its own.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from health_data_registry.access import (
    HostLock,
    PaceState,
    PaceStore,
    RequestBudget,
    atomic_write,
    in_scope,
    normalise,
    pace_s,
    redact_url,
)
from health_data_registry.adapters import LayoutError, Page, Read, with_document
from health_data_registry.adapters.html_table import (
    ListingItem,
    NotAnItemPage,
    check_access,
    item_records,
    listing_page,
)
from health_data_registry.fetch import FetchRefused
from health_data_registry.source_config import ListingConfig
from health_data_registry.store import RawFetch, write_raw

# A listing page or item page the publisher says is gone: the listing is incomplete, not refused.
GONE = frozenset({404, 410})
LISTING_FLOOR_S = 10.0  # a listing crawl is long: every host it reads is paced, government host or not


class CrawlIncomplete(RuntimeError):
    """The crawl stopped before every partition matched its listing total; its checkpoints are kept."""

    code = "crawl_incomplete"


class SliceSpent(CrawlIncomplete):
    """This run's request budget is spent: the crawl stopped before its next request, every item read so far kept
    with its checkpoint, and the next run resumes there."""

    code = "slice_spent"


class ChallengePage(CrawlIncomplete):
    """A reply that isn't the publisher's item page: the crawl stops, with every page already saved kept."""

    code = "challenge_page"


_ITEM_FILE = re.compile(r"[0-9a-f]{32}\.json")
MAX_RESETS = (
    3  # walks of one partition's listing restarted in one run (its total changed) before it waits a run
)


@dataclass
class Checkpoint:
    source: str
    partition: str
    next_page: int
    total: int | None = None
    listed: int = 0  # item links seen on the listing so far
    listing_done: bool = False
    complete: bool = False
    done: dict[str, str] = field(default_factory=dict)  # item URL -> its item file name, in crawl order
    # Listed items the publisher answered 404 or 410 for: URL -> {"status", "text", "year"}; asked for again on
    # every run, and named in the refusal, until they come back or a maintainer acts.
    gone: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Item links the current walk of the listing has shown, in order (None: a walk begun before this was kept); with
    # ``stable_order: false``, every walk's since the links last started over.
    # An item saved by an earlier walk and no longer listed is kept but is no part of the partition.
    walked: list[str] | None = None

    def saw(self, url: str) -> None:
        """Note that the current walk of the listing shows this item."""
        if self.walked is not None and url not in self.walked:
            self.walked.append(url)

    def listed_done(self) -> dict[str, str]:
        """The saved items the listing still lists."""
        if self.walked is None:
            return self.done
        return {url: self.done[url] for url in self.walked if url in self.done}


def partitions(cfg: ListingConfig) -> list[tuple[int, str | None]]:
    years = range(cfg.years.first, cfg.years.last + 1)
    sessions: list[str | None] = list(cfg.sessions) or [None]
    return [(y, s) for y in years for s in sessions]


def _partition_name(year: int, session: str | None) -> str:
    return str(year) if session is None else f"{year}-{re.sub(r'[^A-Za-z0-9_-]+', '_', session)}"


def _item_name(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:32] + ".json"


class ListingState:
    """Checkpoints and item files of one source's listing crawl, in the lake.

    Restored state is checked before it is trusted, as access.PaceStore checks a saved pace: a checkpoint that
    can't be read, names another crawl, or points at an item file by any name but its URL's is refused in plain
    words.
    """

    def __init__(self, lake: Path, source: str) -> None:
        self.root = lake / "crawl_state" / "listing" / source
        self.lake = lake
        self.source = source

    def _dir(self, partition: str) -> Path:
        return self.root / partition

    def load(self, partition: str, first_page: int) -> Checkpoint:
        p = self._dir(partition) / "checkpoint.json"
        if not p.is_file():
            return Checkpoint(source=self.source, partition=partition, next_page=first_page, walked=[])
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.pop("method", None)  # written when a change to the parsing discarded saved pages
            ck = Checkpoint(**raw) if isinstance(raw, dict) else None
        except (ValueError, TypeError):
            ck = None
        if ck is None:
            raise LayoutError(
                f"the saved crawl checkpoint {p} can't be read, so it was not reused; delete that folder to crawl "
                "the partition again"
            )
        if ck.source != self.source or ck.partition != partition:
            raise LayoutError(f"the checkpoint {p} was written for another crawl, so it was not reused")
        bad = [
            u for u, name in ck.done.items() if not _ITEM_FILE.fullmatch(str(name)) or name != _item_name(u)
        ]
        if bad:
            raise LayoutError(
                f"the checkpoint {p} names item files that are not its items' own, so it was not reused; delete "
                "that folder to crawl the partition again"
            )
        return ck

    def save(self, ck: Checkpoint) -> None:
        atomic_write(
            self._dir(ck.partition) / "checkpoint.json", json.dumps(asdict(ck), sort_keys=True) + "\n"
        )

    def save_item(self, partition: str, url: str, fetch: RawFetch, listed: ListingItem) -> str:
        name = _item_name(url)
        doc = {
            "url": url,
            "sha256": fetch.sha256,
            "retrieved_at": fetch.retrieved_at.isoformat(),
            "listed_text": listed.text,
        }
        atomic_write(self._dir(partition) / "items" / name, json.dumps(doc, sort_keys=True) + "\n")
        return name

    def item(self, partition: str, name: str) -> tuple[RawFetch, str | None]:
        """A saved item's page, with its bytes as sent, and the listing's text for it (None when not kept)."""
        p = self._dir(partition) / "items" / name
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            url, sha = str(doc["url"]), str(doc["sha256"])
            when = datetime.fromisoformat(doc["retrieved_at"])
            text = doc.get("listed_text")
        except (OSError, ValueError, TypeError, KeyError) as e:
            raise LayoutError(
                f"the saved item {p} can't be read; delete its partition folder to crawl it again"
            ) from e
        raw = self.lake / "raw" / sha
        content = raw.read_bytes() if _item_name(url) == name and raw.is_file() else None
        if content is None or hashlib.sha256(content).hexdigest() != sha:
            raise LayoutError(
                f"the saved item {p} does not match its URL or its raw page is missing or changed, so it was "
                "not reused"
            )
        fetch = RawFetch(url=url, content=content, sha256=sha, retrieved_at=when)
        return fetch, None if text is None else str(text)

    def checkpoint(self, partition: str) -> Checkpoint | None:
        """The partition's saved checkpoint, or None when it has none."""
        if not (self._dir(partition) / "checkpoint.json").is_file():
            return None
        return self.load(partition, 0)


def saved_pages(entry: Any, cfg: ListingConfig, state: ListingState, partition: str,
                names: list[str]) -> Iterator[Page]:  # fmt: skip
    """The saved items, read into records from their bytes as they are now: no request."""
    for name in names:
        fetch, text = state.item(partition, name)
        records = item_records(entry, cfg, fetch.content, fetch.url, text)
        yield Page(fetch=replace(fetch, content=b""), records=with_document(records, fetch))


class PacedGetter:
    """One request per call at the persisted pace, a redirect followed only into the source's own item pages."""

    def __init__(
        self,
        read: Read,
        lake: Path,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        budget: RequestBudget | None = None,
    ) -> None:
        self.read, self.clock, self.sleep, self.budget = read, clock, sleep, budget
        self.store = PaceStore(lake, clock=clock)

    def _pace(self, host: str) -> float:
        """The pace today's policy asks for: the saved state gives only when the last request went out, so a
        lowered ``min_interval_s`` or Crawl-delay takes effect on the next run."""
        robots = self.read.pace_for(host) if self.read.pace_for is not None else None
        return pace_s(floor=LISTING_FLOOR_S, crawl_delay=robots, request_rate=None,
                      api_interval=None, source_min=self.read.entry.source.min_interval_s)  # fmt: skip

    def __call__(self, url: str, *, redirects: int = 1) -> RawFetch:

        host = (normalise(url).split("/")[2]).lower()
        if self.budget is not None and not self.budget.take():  # before the wait: a spent slice never sleeps
            raise SliceSpent(
                f"this run's {self.budget.sent} requests are spent; the crawl stopped between two requests with "
                "everything read so far kept, so run it again to carry on"
            )
        state = self.store.load(host)
        pace = self._pace(host)
        if state.last_request_at is not None:
            while (left := state.last_request_at + pace - self.clock()) > 0:
                self.sleep(left)
        self.store.save(PaceState(host=host, last_request_at=self.clock(), pace_s=pace))  # before sending
        try:
            with nullcontext() if self.budget is None else self.budget.charging():  # retries are charged too
                return self.read.get(url)
        except FetchRefused as e:
            location = getattr(e, "location", None)
            if e.code != "too_many_redirects" or location is None or redirects <= 0:
                raise
            if not in_scope(self.read.entry.source, location):
                raise LayoutError(
                    f"{redact_url(url)} redirects to {redact_url(location)}, outside this source's pages"
                ) from e
            return self(normalise(location), redirects=redirects - 1)


def crawl_pages(
    read: Read, *, clock: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None
) -> Iterator[Page]:
    """Crawl (or resume) every partition, then hand on one page per item, in crawl order.

    Raises CrawlIncomplete, with its checkpoints kept, unless every partition matched its listing total, or the
    read is a ``--max-rows`` sample (a partial snapshot). Every partition is crawled before it is raised, so one
    partition that can't finish never holds the others back; a spent request budget (``Read.requests``) stops the
    crawl at once with SliceSpent, since no partition can go on without a request. ``--max-rows`` counts item pages; each item page is
    one record unless a ``parse`` extension says otherwise.
    """
    entry = read.entry
    if read.live or read.lake is None:
        raise ValueError(
            f"{entry.id} is crawled page by page over hours by the maintainers' refresh, never read live for a question"
        )
    cfg = read.config.listing
    if cfg is None:  # shape listing requires it
        raise ValueError(f"{entry.id}: a listing crawl needs a listing block")
    state = ListingState(read.lake, entry.id)
    get = PacedGetter(
        read, read.lake, clock=clock or time.time, sleep=sleep or time.sleep, budget=read.requests
    )
    budget = read.max_rows
    order: list[tuple[str, str]] = []
    short: list[str] = []
    with HostLock(entry.source.host):
        for year, session in partitions(cfg):
            part = _partition_name(year, session)
            ck = state.load(part, cfg.first_page)
            budget, why = _crawl_partition(read, cfg, state, get, ck, year, session, budget)
            if why is not None:
                short.append(why)
            order += [(part, name) for name in ck.listed_done().values()]
            if budget is not None and budget <= 0:
                break
    if short and read.max_rows is None:
        raise CrawlIncomplete(
            "; ".join(short)
            + ". No snapshot was built; the crawl resumes from its checkpoints on the next run"
        )
    if read.max_rows is not None:
        order = order[: read.max_rows]
    for part, name in order:
        yield from saved_pages(entry, cfg, state, part, [name])


def _read_item(read: Read, cfg: ListingConfig, state: ListingState, get: PacedGetter, ck: Checkpoint,
               listed: ListingItem, year: int) -> bool:  # fmt: skip
    """Fetch and keep one item page; False when the publisher says it is gone (recorded on the checkpoint)."""
    entry, link = read.entry, listed.url
    if listed.year is not None and listed.year != year:
        raise LayoutError(
            f"{entry.id}: the {year} listing links {link}, an item of {listed.year}; the listing ignored its year"
        )
    try:
        item = get(link)
    except FetchRefused as e:
        if e.status not in GONE:
            raise
        ck.gone[link] = {"status": e.status, "text": listed.text, "year": listed.year}
        state.save(ck)
        return False
    write_raw(state.lake, [item])  # the bytes as sent, before anything is read from them ...
    try:
        check_access(entry, cfg, item.content, link)
    except NotAnItemPage as e:
        raise ChallengePage(str(e)) from e
    ck.done[link] = state.save_item(ck.partition, link, item, listed)
    ck.gone.pop(link, None)
    state.save(ck)  # ... checkpoint last
    return True


def _ask_gone(read: Read, cfg: ListingConfig, state: ListingState, get: PacedGetter, ck: Checkpoint,
              year: int, budget: int | None = None) -> bool:  # fmt: skip
    """Ask once for each item recorded as gone; False when a ``--max-rows`` sample is full."""
    for url, seen in list(ck.gone.items()):
        if budget is not None and len(ck.done) >= budget:
            return False
        item = ListingItem(url, str(seen.get("text") or ""), seen.get("year"))
        _read_item(read, cfg, state, get, ck, item, year)
    return True


def missing_items(ck: Checkpoint) -> list[str]:
    """The addresses the listing lists and the publisher answered 404 or 410 for."""
    return sorted(url for url in ck.gone if ck.walked is None or url in ck.walked)


def _walk_again(cfg: ListingConfig, ck: Checkpoint) -> None:
    """Walk the listing again from its first page, keeping the links it has shown."""
    ck.listing_done, ck.complete, ck.listed, ck.next_page = False, False, 0, cfg.first_page


def _restart_walk(cfg: ListingConfig, ck: Checkpoint) -> None:
    """Walk again and forget the links shown: what the listing lists has changed."""
    _walk_again(cfg, ck)
    ck.walked = []


def _walk_ended(cfg: ListingConfig, ck: Checkpoint, items: list[ListingItem], total: int) -> bool:
    """Whether the walk of the listing has nothing left to show, after the page that listed ``items``."""
    if not items or len(items) < cfg.page_size or ck.listed >= total:
        return True
    # Where the order isn't stable: every item the total counts has been shown, so other pages only repeat them.
    return not cfg.stable_order and len(ck.listed_done()) + len(missing_items(ck)) >= total


def _passed_total(cfg: ListingConfig, ck: Checkpoint) -> bool:
    """Whether walks added together show more links than the listing's total: it dropped one, which isn't known."""
    return not cfg.stable_order and len(ck.listed_done()) + len(missing_items(ck)) > (ck.total or 0)


def _short_of_total(entry: Any, cfg: ListingConfig, ck: Checkpoint) -> bool:
    """Whether a partition whose walk has ended can't be counted complete."""
    if _passed_total(cfg, ck):
        return True
    found, total = len(ck.listed_done()), ck.total or 0
    # A private store records what is missing beside the year, so it takes the year with what it has (#161).
    short_by_gone = entry.tier == "private" and 0 < found < total <= found + len(missing_items(ck))
    return found != ck.total and not short_by_gone


def _only_gone_left(ck: Checkpoint) -> bool:
    """Whether the walk showed every item and only gone ones are missing."""
    gone = missing_items(ck)
    return ck.listing_done and bool(gone) and len(ck.listed_done()) + len(gone) >= (ck.total or 0)


def _end_short(entry: Any, cfg: ListingConfig, state: ListingState, ck: Checkpoint) -> str:
    """Leave a partition that ended short of its listing's total for the next run, and say why."""
    found, expected = len(ck.listed_done()), ck.total
    passed = _passed_total(cfg, ck)
    gone = missing_items(ck)
    if passed or not _only_gone_left(ck):
        # Walk the listing again next run. Where its order isn't stable, what it has shown still counts, unless
        # that is more than it lists now.
        again = _restart_walk if passed or cfg.stable_order else _walk_again
        again(cfg, ck)
    state.save(ck)
    named = (
        f"; the publisher says {len(gone)} listed item page{'s are' if len(gone) > 1 else ' is'} gone: "
        + ", ".join(redact_url(u) for u in gone[:5])
        + (" and more" if len(gone) > 5 else "")
        if gone
        else ""
    )
    order = ""
    if passed:
        order = " (together with any gone, more than it lists now, so the count starts again)"
    elif not cfg.stable_order:
        order = (
            " (the site lists them in a different order each time, so each walk of the listing adds to these)"
        )
    return (
        f"{entry.id}: the {ck.partition} listing shows {expected} results but {found} item pages were read"
        f"{order}{named}"
    )


def _crawl_partition(read: Read, cfg: ListingConfig, state: ListingState, get: PacedGetter, ck: Checkpoint,
                     year: int, session: str | None,
                     budget: int | None) -> tuple[int | None, str | None]:  # fmt: skip
    """Crawl one partition from its checkpoint; returns the item budget left (None: no limit) and, when the
    partition ended short of its listing's total, why."""
    entry = read.entry

    def url_of(page: int) -> str:
        return cfg.url_template.format(host=entry.source.host, year=year, page=page,
                                       session=quote(session or "", safe=""))  # fmt: skip

    def left() -> int | None:
        return None if budget is None else budget - len(ck.done)

    if (ck.complete or _only_gone_left(ck)) and read.max_rows is None:
        # A finished partition, or one waiting only for gone pages, is checked against its listing once a run (one
        # request): items added since, or a changed total, open it again; its items already read are kept.
        first = get(url_of(cfg.first_page))
        write_raw(state.lake, [first])
        total, _items = listing_page(entry, cfg, first.content, url_of(cfg.first_page))
        if total != ck.total:
            ck.total = total
            _restart_walk(cfg, ck)
            state.save(ck)
        elif ck.complete and ck.gone:
            _ask_gone(read, cfg, state, get, ck, year)  # stored without them: ask for just those pages
    if ck.complete:
        return left(), None
    # The walk found every item; only items that were gone are missing: ask for those again, not the listing.
    if _only_gone_left(ck) and not _ask_gone(read, cfg, state, get, ck, year, budget):
        return 0, None
    pages_read = resets = 0
    while not ck.listing_done:
        if budget is not None and budget - len(ck.done) <= 0:
            return 0, None
        url = url_of(ck.next_page)
        try:
            raw = get(url)
        except FetchRefused as e:
            if e.status not in GONE or ck.total is None:
                raise
            # The listing ran out before its own total: the crawl is incomplete, not refused (checked below).
            ck.listing_done = True
            state.save(ck)
            break
        write_raw(state.lake, [raw])  # the listing page as sent, before its total and links are read
        total, items = listing_page(entry, cfg, raw.content, url)
        if ck.total is not None and total != ck.total:
            # The publisher's count moved while the crawl ran (items added or withdrawn): walk the listing again
            # from its first page under the new total, keeping the items already read.
            resets += 1
            ck.total = total
            _restart_walk(cfg, ck)
            state.save(ck)
            if resets > MAX_RESETS:
                return left(), (
                    f"the {ck.partition} listing changed its number of results {resets} times during this run"
                )
            continue
        ck.total = total
        stopped = False
        for listed in items:
            ck.saw(listed.url)
            if listed.url in ck.done:
                continue
            if budget is not None and len(ck.done) >= budget:
                stopped = True  # a sample stops part way through a page: the page is walked again next run
                break
            _read_item(read, cfg, state, get, ck, listed, year)
        if stopped:
            state.save(ck)
            return 0, None
        ck.listed += len(items)
        ck.next_page += 1
        pages_read += 1
        ck.listing_done = _walk_ended(cfg, ck, items, total)
        state.save(ck)
        if pages_read > cfg.max_pages:
            raise LayoutError(f"{entry.id}: the {ck.partition} listing ran past {cfg.max_pages} pages")
    if budget is not None and len(ck.done) >= budget:
        return 0, None
    if _short_of_total(entry, cfg, ck):
        return left(), _end_short(entry, cfg, state, ck)
    ck.gone = {url: ck.gone[url] for url in missing_items(ck)}  # one the listing dropped is missing no more
    ck.complete = True
    state.save(ck)
    return left(), None
