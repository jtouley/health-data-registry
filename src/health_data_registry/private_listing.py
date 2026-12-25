"""A listing crawl into private stores: the runner for private-store sources read as a listing of item pages.

    health-data-registry crawl-listing <source> [--years 2025 | 2022-2026] [--max-requests N]

A source whose terms forbid public copies (``private_store: rows``) and that is read as a paginated listing of item
pages (ADR 0016: ``type: html_table``, ``shape: listing``) is crawled by the core's resumable listing runner
(listing.py) and stored only in its own private store (private.py), never in the public lake or a release:

- **One crawl, several stores.** Private-store sources whose ``source`` blocks are identical are one crawl: each
  item page is read once, and each source stores its own contract's columns of it (a metadata index, and the text
  kept apart from it). The crawl's checkpoints, its pace and the raw pages it read live in the private area
  (``lake/private/_crawl/``), never in the public lake.
- **One partition per year, readable as it comes in.** Each year is crawled on its own, in order. A year is
  complete only when the core says every listed page is saved, as many as the listing's own total, and the total
  is not zero. Until then, a run that ends normally (budget or time spent, a publisher error, a block) stores the
  abstracts saved so far, built from the saved pages with no request, marked not complete and with the listing's
  total in the manifest; its checkpoint is kept and the crawl goes on where it stopped. Such a copy never replaces
  a complete year or a fuller copy, is never read by dbt, and answers say how much of the year it is. Nothing is
  written when the saved pages can't be trusted (a changed layout or checkpoint) or one reads as one row per
  person. The one way a year is complete with pages lacking (#161): listed pages the
  publisher says are gone (404, 410) don't hold the rest back. The year's manifest records the listing's total
  (``listing_total``) and their addresses (``missing_pages``), answers from that year say how many are missing,
  and each later run checks the listing's total and asks for just those pages. When the total has changed the
  listing is walked again, and the stored copy stands until that walk is done. A complete year's
  manifest says it was read in full (private.write_rows), so an answer never reads a year that isn't as "nothing
  presented": it says how much of it was searched, or that it wasn't.
- **Downstream of the crawl.** Rows are read from the saved pages (listing.saved_pages), and built again from
  them on every later run, so a parsing fix reaches stored years with no request, unless it would
  empty or drop what a stored row holds: then the stored rows stand and the year is reported as not complete. A page that didn't parse in full
  is stored with what it printed, its unread fields empty; the run's report names those pages and counts them, and
  the contract's quality rules count them too. They qualify the rows and never hold a year back.
- **Slices.** ``max_requests`` (access.RequestBudget) caps the requests one run sends, across every year; when it
  is spent the crawl stops between two requests, everything read kept, and the next run carries on. A year already
  stored whole is skipped without a request, unless pages of it are missing.
- **Rows by contract.** Each source's row takes each contract column from the item record field its ``sourceField``
  names, as printed (the item page's own fields, its parse extensions' fields, and the page's provenance:
  ``document_url``, ``document_sha256``, ``document_retrieved_at``), plus two values the runner adds as metadata:
  ``year`` (the listing year asked for) and, for a conference, ``conference`` (the catalog's conference name). A
  source in the research index (research_tags.PRIOR_WORK_AREA) also gets the same word-rule tags as every other
  conference (research_tags.tag_record over the title and the text), never a model's reading. Only contract
  columns are written (private.write_rows refuses any other), so the text stays out of the metadata index.

Crash-safe: item pages are written before their checkpoint (listing.py), and a year's rows are written whole
(temporary file, then rename) with their manifest last. A crash at any point leaves at worst a year that is
rebuilt from the kept items on the next run, with identical rows. This never runs inside the MCP server.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from health_data_registry import private
from health_data_registry.registry import CatalogEntry, Dataset, Registry
from health_data_registry.source_config import HtmlTableConfig, ListingConfig

if TYPE_CHECKING:
    from health_data_registry.access import RequestBudget
    from health_data_registry.adapters import Page, PiiTags
    from health_data_registry.listing import Checkpoint

CRAWL_DIR: Final = "_crawl"
# Metadata the runner adds to every record (beside the page's own fields and its provenance).
YEAR_FIELD: Final = "year"
CONFERENCE_FIELD: Final = "conference"
# Stops the next run carries on from by itself; any other stop needs a maintainer (a changed page, a collision).
RESUMABLE: Final = frozenset({"slice_spent", "crawl_incomplete", "host_locked"})
# Stops that hold for every year of the run (the budget is spent, the host is locked or has blocked this client):
# the run ends there. Any other stop belongs to its year alone, which is recorded, and the next year is crawled, so
# one year that can't finish never holds the others back (listing.py's rule).
RUN_STOPS: Final = frozenset({"slice_spent", "host_locked", "blocked", "challenge_page"})
# The stops that leave the saved pages as trustworthy as before them, so what they hold is stored as the year so far.
SO_FAR_STOPS: Final = frozenset({"slice_spent", "crawl_incomplete", "blocked", "challenge_page"})
CARRY_ON: Final = "run the same command again to carry on"
NAMED_PAGES: Final = 5  # unread pages the report names; the rows' parse_problems holds them all


class NotAListing(ValueError):
    """The source is not a private-store listing (html_table, shape listing), so this runner does not build it."""


@dataclass
class YearRun:
    source: str
    year: int
    total: int | None = None
    crawled: int = 0
    stored: int = 0
    complete: bool = False
    skipped: bool = False  # already stored whole: no request sent
    stopped: str | None = None  # why the year isn't complete, in plain words
    code: str | None = None  # slice_spent, crawl_incomplete, host_locked, challenge_page, empty_listing, ...
    saved: int = 0  # item pages saved and read into records, this run
    unread: list[str] = field(default_factory=list)  # "<page>: <what didn't parse>", one per such page
    shared: list[str] = field(default_factory=list)  # item numbers printed by more than one page of the year
    missing: int = 0  # listed pages the publisher says are gone, in a stored year

    def checks(self) -> list[str]:
        """What the pages saved so far didn't yield: said the day they are read, complete year or not."""
        out = []
        if self.missing:
            out.append(
                f"{self.source} {self.year}: {self.missing} listed page(s) are gone from the publisher's site, so "
                "the year is stored without them; the next run asks for them again"
            )
        if self.unread:
            more = f"; and {len(self.unread) - NAMED_PAGES} more" if len(self.unread) > NAMED_PAGES else ""
            out.append(
                f"{self.source} {self.year}: {len(self.unread)} of {self.saved} saved pages didn't parse in full "
                f"(kept as sent, unread fields empty): {'; '.join(self.unread[:NAMED_PAGES])}{more}"
            )
        if self.shared:
            out.append(
                f"{self.source} {self.year}: {len(self.shared)} item number(s) are printed by more than one page: "
                + ", ".join(self.shared[:NAMED_PAGES])
            )
        return out

    def lines(self) -> list[str]:
        if self.skipped:
            return [
                f"{self.source} {self.year}: already stored whole ({self.stored} rows); nothing read",
                *([f"a missing page was not read: {self.stopped}"] if self.stopped else []),
                *self.checks(),
            ]
        out = [
            f"{self.source} {self.year}: {self.stored} stored, {self.crawled} of "
            f"{self.total if self.total is not None else '?'} item pages read"
        ]
        if self.complete:
            out.append(f"{self.source} {self.year}: the year is complete")
        elif self.code in RESUMABLE:
            out.append(f"{self.source} {self.year}: not complete yet; {CARRY_ON}")
        else:
            out.append(f"{self.source} {self.year}: a maintainer needs to look before this year can go on")
        if self.stopped:
            out.append(f"stopped: {self.stopped}")
        return out + self.checks()


@dataclass
class CrawlRun:
    """What one run did: each year it looked at, in order, and the requests it sent."""

    source: str
    years: list[YearRun] = field(default_factory=list)
    requests: int | None = None  # sent this run, when a budget was given

    @property
    def ok(self) -> bool:
        """Every year asked for is stored whole, or the run stopped only because its request budget was spent."""
        return all(y.complete or y.code == "slice_spent" for y in self.years)

    @property
    def finished(self) -> bool:
        return bool(self.years) and all(y.complete for y in self.years)

    def lines(self) -> list[str]:
        out = [line for y in self.years for line in y.lines()]
        sent = f"{self.requests} requests sent; " if self.requests is not None else ""
        if self.finished:
            out.append(f"{self.source}: {sent}every year asked for is stored whole")
        elif self.ok:
            out.append(f"{self.source}: {sent}this slice is done; {CARRY_ON}")
        else:
            out.append(f"{self.source}: {sent}stopped before every year was stored")
        return out


def crawl_root(lake: Path) -> Path:
    """Where the crawl keeps its checkpoints, pace and raw pages: inside the private area, owner-only."""
    root = private.private_root(lake)
    for folder in (root, root / CRAWL_DIR):
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
    return root / CRAWL_DIR


def listing_config(entry: CatalogEntry) -> ListingConfig:
    cfg = entry.source.config()
    if entry.tier != "private" or not isinstance(cfg, HtmlTableConfig) or cfg.listing is None:
        raise NotAListing(
            f"{entry.id} is not a private-store listing (type html_table, shape listing, private_store: rows), "
            "so crawl-listing does not build it"
        )
    return cfg.listing


def group(registry: Registry, ds: Dataset) -> list[Dataset]:
    """The private-store sources that share this source's crawl (identical source blocks), by id; the first one
    owns the crawl's state."""
    return sorted(
        (d for d in registry if d.entry.tier == "private" and d.entry.source == ds.entry.source),
        key=lambda d: d.id,
    )


def years_of(entry: CatalogEntry) -> list[int]:
    years = listing_config(entry).years
    return list(range(years.first, years.last + 1))


def one_year(entry: CatalogEntry, year: int) -> CatalogEntry:
    """The entry with its listing narrowed to one year: one partition, crawled and judged on its own."""
    cfg = entry.source.config()
    if not isinstance(cfg, HtmlTableConfig) or cfg.listing is None:
        raise NotAListing(f"{entry.id} is not a listing")
    years = cfg.listing.years.model_copy(update={"first": year, "last": year})
    listing = cfg.listing.model_copy(update={"years": years})
    source = entry.source.model_copy(update={"html_table": cfg.model_copy(update={"listing": listing})})
    return entry.model_copy(update={"source": source})


def partition(year: int) -> str:
    return f"year={year}"


def _stored_whole(lake: Path, members: list[Dataset], year: int) -> int | None:
    """The rows every member holds for the year when each holds it whole (manifest complete, bytes unchanged)."""
    rows: set[int] = set()
    for d in members:
        try:
            parts = private.complete_partitions(lake, d.id, kind=str(d.entry.private_store))
        except private.PrivateStoreChanged:
            return None
        found = [p for p in parts.read if p["file"] == f"{partition(year)}.jsonl"]
        if not found:
            return None
        rows.add(int(found[0].get("rows") or 0))
    return rows.pop() if len(rows) == 1 else None


def _research_index(ds: Dataset) -> bool:
    from health_data_registry import research_tags

    return bool(research_tags.tables()["PRIOR_WORK_AREA"] in ds.entry.research_areas)


def records_of(pages: Iterable[Any], year: int, conference: str | None) -> list[dict[str, Any]]:
    """Each item page's record as read (its fields as printed and its provenance), with the listing year and the
    conference name added as metadata."""
    added: dict[str, Any] = {YEAR_FIELD: year}
    if conference:
        added[CONFERENCE_FIELD] = conference
    out = []
    for page in pages:
        for rec in page.records:
            clash = sorted(set(rec) & set(added))
            if clash:
                raise NotAListing(f"an item record already has {', '.join(clash)}, which the runner adds")
            out.append({**rec, **added})
    return out


def rows_for(ds: Dataset, records: list[dict[str, Any]], text_field: str | None) -> list[dict[str, Any]]:
    """One source's rows: each contract column from the record field its sourceField names; the research index's
    tag columns from the word rules over the title and ``text_field`` (the crawl's text, whichever store keeps it)."""
    from health_data_registry import research_tags

    names = ds.contract.column_names
    tagged = _research_index(ds) and "title" in names and any(c in names for c in research_tags.TAG_COLUMNS)
    title_field = ds.contract.column("title").source_field if tagged else None
    out = []
    for rec in records:
        tags: Mapping[str, str] = {}
        if title_field is not None:
            text = rec.get(text_field) if text_field else None
            tags = research_tags.tag_record(
                str(rec.get(title_field) or ""), None if text is None else str(text)
            )
        row: dict[str, Any] = {}
        for c in ds.contract.columns:
            value = tags[c.name] if c.name in tags else rec.get(c.source_field)
            if value is not None and c.physical_type.upper() in ("INTEGER", "BIGINT"):
                value = int(value)
            row[c.name] = value
        out.append(row)
    return out


def _text_field(members: list[Dataset]) -> str | None:
    """The record field the crawl group keeps as abstract text (the field its text store's abstract_text reads)."""
    for d in members:
        if "abstract_text" in d.contract.column_names:
            return d.contract.column("abstract_text").source_field
    return None


def _refuse_text_outside_text_store(members: list[Dataset], text_field: str | None) -> None:
    """Abstract text goes to the text store alone (hard rule 10): a member without an abstract_text column whose
    contract reads the text field under any other name is refused before anything is fetched, so a contract change
    can never put the text in a store the hosted server reads."""
    if text_field is None:
        return
    for d in members:
        if "abstract_text" in d.contract.column_names:
            continue
        leaks = sorted(c.name for c in d.contract.columns if c.source_field == text_field)
        if leaks:
            raise NotAListing(
                f"{d.id}'s contract reads the abstract text ({text_field}) as {', '.join(leaks)}; the text is kept "
                "only in the crawl's text store, so nothing was crawled"
            )


def _check(yr: YearRun, records: list[dict[str, Any]], number_field: str | None) -> None:
    """Note on the year's report the pages that didn't parse in full and the numbers two pages share."""
    from health_data_registry.adapters.html_table import PARSE_PROBLEMS

    yr.saved = len(records)
    yr.unread = [f"{r['document_url']}: {r[PARSE_PROBLEMS]}" for r in records if r.get(PARSE_PROBLEMS)]
    if number_field is not None:
        counts = Counter(str(r[number_field]) for r in records if r.get(number_field))
        yr.shared = sorted(n for n, times in counts.items() if times > 1)


def _tags(members: list[Dataset]) -> PiiTags:
    """The column tags the row guard reads over pages these sources share: the first is the one crawled."""
    from health_data_registry.adapters import PiiTags

    return PiiTags.of(members[0].contract, *(m.contract for m in members[1:]))


def _saved(
    entry: CatalogEntry, root: Path, year: int, tags: PiiTags, *, so_far: bool = False
) -> tuple[list[dict[str, Any]], bool]:
    """The year's records read again from its saved pages, with no request, each page through the row guard (hard
    rule 4), and whether its crawl is complete."""
    from health_data_registry.adapters import guard_page
    from health_data_registry.adapters.row_guard import RowLevelRefused
    from health_data_registry.listing import ListingState, saved_pages

    state = ListingState(root, entry.id)
    ck = state.checkpoint(str(year))
    if ck is None:
        return [], False
    # A walk under way (or started again, when the total moved) has not yet shown every saved item again.
    items = ck.done if so_far and not ck.listing_done else ck.listed_done()
    pages = saved_pages(entry, listing_config(entry), state, ck.partition, list(items.values()))
    name = f"{entry.id} ({entry.source.host})"
    guarded = [guard_page(name, page, tags=tags) for page in pages]
    if flagged := [p for p in guarded if p.person_level]:
        raise RowLevelRefused(flagged[0].person_level)
    return records_of(guarded, year, entry.source.conference_name), ck.complete


def _rows_of(members: list[Dataset], records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Every member's rows, each checked before any is written, so the stores never disagree about a year."""
    text_field = _text_field(members)
    out = {}
    for d in members:
        out[d.id] = [private._clean(d, r) for r in rows_for(d, records, text_field)]
    return out


def _changed(lake: Path, members: list[Dataset], year: int, staged: dict[str, list[dict[str, Any]]]) -> bool:
    def texts(rows: Iterable[Mapping[str, Any]]) -> list[str]:
        return sorted(json.dumps(r, sort_keys=True) for r in rows)

    return any(
        texts(private.stored_rows(lake, d, partition(year)).values()) != texts(staged[d.id]) for d in members
    )


def _whole(lake: Path, ds: Dataset, year: int) -> bool:
    """Whether the source's manifest says it holds the year complete."""
    manifest = private.read_manifest(private.area(lake, ds.id), partition(year))
    return manifest is not None and manifest.get("complete") is True


def _blanked(
    lake: Path,
    members: list[Dataset],
    year: int,
    staged: dict[str, list[dict[str, Any]]],
    withdrawn: set[str],
) -> list[str]:
    """The pages whose stored row holds something read from the page that the new rows would leave empty or drop,
    except pages the publisher's listing no longer lists (``withdrawn``)."""
    from health_data_registry import research_tags
    from health_data_registry.adapters.html_table import PARSE_PROBLEMS

    ours = {PARSE_PROBLEMS, *research_tags.tag_record("", None)}  # worked out by us, so it may rightly empty
    lost: set[str] = set()
    for d in members:
        try:
            old = private.stored_rows(lake, d, partition(year))
        except private.PrivateStoreChanged:
            continue  # a damaged partition holds nothing to protect, and writing it again repairs it
        keys = private.primary_key(d)
        new = {tuple(str(r[k]) for k in keys): r for r in staged[d.id]}
        whole = _whole(lake, d, year)
        for key, row in old.items():
            if key not in new and (not whole or withdrawn.intersection(key)):
                continue  # the listing has since dropped the page
            now = new.get(key, {})
            if any(v not in (None, "") and now.get(c) in (None, "") for c, v in row.items() if c not in ours):
                lost.add("/".join(key))
    return sorted(lost)


def _store(lake: Path, members: list[Dataset], records: list[dict[str, Any]], year: int, yr: YearRun,
           *, complete: bool = True, withdrawn: Iterable[str] = ()) -> None:  # fmt: skip
    """Write the year's rows to every member, unless that would empty what a stored row holds: the stored rows then
    stand and the year isn't complete. The pages are saved, so a fixed parser reads them again. A year so far
    (``complete`` False) is written whole the same way, marked as not complete."""
    try:
        staged = _rows_of(members, records)
        lost = _blanked(lake, members, year, staged, set(withdrawn))
        if lost:
            more = f"; and {len(lost) - NAMED_PAGES} more" if len(lost) > NAMED_PAGES else ""
            yr.complete, yr.skipped, yr.code = False, False, "layout_changed"
            yr.stopped = (
                f"{year}: {len(lost)} saved page(s) now read blank where the stored row holds a value "
                f"({', '.join(lost[:NAMED_PAGES])}{more}); the stored rows were kept (the maintainer fixes the parser)"
            )
            return
        for d in members:
            yr.stored = private.write_rows(
                lake, d, partition(year), staged[d.id], complete=complete, replace=True
            )
        yr.complete = complete
    except private.PrivateRefused as e:
        yr.complete, yr.skipped = False, False
        yr.code = "duplicate_key" if e.code == "duplicate_key" else "row_refused"
        yr.stopped = f"{year}: {e}; nothing of the year was written (the maintainer looks at the page)"


def _rebuild(lake: Path, members: list[Dataset], entry: CatalogEntry, root: Path, year: int,
             number_field: str | None, yr: YearRun) -> None:  # fmt: skip
    """A stored year built again from its saved pages, with no request, so a parsing fix reaches it; written only
    when its rows changed. When the pages can't be read, the rows already stored stand and the run says why."""
    from health_data_registry.adapters import LayoutError
    from health_data_registry.adapters.row_guard import RowLevelRefused

    try:
        records, whole = _saved(entry, root, year, _tags(members))
        _check(yr, records, number_field)
        if whole and records and _changed(lake, members, year, _rows_of(members, records)):
            _store(lake, members, records, year, yr, withdrawn=_withdrawn(root, entry.id, year))
    except (LayoutError, RowLevelRefused, private.PrivateRefused) as e:
        yr.skipped, yr.complete = False, False
        yr.stopped, yr.code = str(e), "row_refused"


def _store_so_far(job: _Crawl, year: int, yr: YearRun) -> None:
    """The abstracts saved so far of an unfinished year, from the saved pages with no request, stored as part of the
    year. Never over a complete year or a fuller copy."""
    from health_data_registry.adapters import LayoutError
    from health_data_registry.adapters.row_guard import RowLevelRefused

    try:
        records, _ = _saved(one_year(job.owner.entry, year), job.root, year, _tags(job.members), so_far=True)
        fuller = any(
            _whole(job.lake, d, year) or len(private.stored_rows(job.lake, d, partition(year))) > len(records)
            for d in job.members
        )
    except (LayoutError, RowLevelRefused):
        return  # the saved pages can't be trusted: the run's report already says why
    if not records or fuller:
        return
    _store(job.lake, job.members, records, year, yr, complete=False)
    total = _progress(job.root, job.owner.id, year)[0]
    _note(job.lake, job.members, year, {"listing_total": total})


def _report(yr: YearRun, records: list[dict[str, Any]], entry: CatalogEntry, root: Path, year: int,
            number_field: str | None, tags: PiiTags) -> None:  # fmt: skip
    """Name what didn't parse among the year's saved pages: the records just built, or, for a year that stopped,
    what is saved so far."""
    from health_data_registry.adapters import LayoutError
    from health_data_registry.adapters.row_guard import RowLevelRefused

    try:
        _check(yr, records or _saved(entry, root, year, tags)[0], number_field)
    except LayoutError as e:
        yr.stopped, yr.code = str(e), "layout_changed"
    except RowLevelRefused as e:
        yr.stopped, yr.code = str(e), "row_level_refused"


def _read_year(
    entry: CatalogEntry,
    year: int,
    get: Any,
    root: Path,
    budget: RequestBudget | None,
    yr: YearRun,
    tags: PiiTags,
) -> list[Page]:
    """Crawl (or resume) one year's pages; a stop is recorded on the year's report, never raised."""
    from health_data_registry.access import CrawlStopped, ScopeRefused
    from health_data_registry.adapters import LayoutError, pages
    from health_data_registry.adapters.extensions import ExtensionRefused
    from health_data_registry.fetch import FetchRefused
    from health_data_registry.listing import CrawlIncomplete

    try:
        return list(pages(one_year(entry, year), get, lake=root, requests=budget, tags=tags))
    except (CrawlIncomplete, CrawlStopped) as e:
        yr.stopped, yr.code = str(e), e.code
    except (LayoutError, ExtensionRefused, ScopeRefused) as e:
        yr.stopped, yr.code = str(e), "layout_changed"
    except FetchRefused as e:
        # A page that couldn't be read leaves the year incomplete (its checkpoint kept, resumed next run); a host
        # that blocked this client is named as such, and is never worked around.
        yr.stopped = f"a page could not be read ({e.message})"
        yr.code = "blocked" if e.code == "blocked" else "crawl_incomplete"
    return []


def _record_listing(lake: Path, members: list[Dataset], root: Path, year: int, yr: YearRun) -> None:
    """The listing's total and the addresses of the pages it lists that are gone, in each member's manifest of the
    stored year (#161). Run after every write and on every later run, so a crash between the two is repaired."""
    if _reopened(root, members[0].id, year):
        return  # the stored copy, and what its manifest says, stand until the listing is walked again
    total, _done, gone = _progress(root, members[0].id, year)
    if total is None:
        return
    yr.missing = len(gone)
    _note(lake, members, year, {"listing_total": total, "missing_pages": gone})


def _note(lake: Path, members: list[Dataset], year: int, note: Mapping[str, Any]) -> None:
    """Add what the crawl knows about the listing to each member's manifest of the year."""
    for d in members:
        folder = private.area(lake, d.id)
        manifest = private.read_manifest(folder, partition(year))
        if manifest is not None and any(manifest.get(k) != v for k, v in note.items()):
            private._write_manifest(folder, partition(year), {**manifest, **note})


def crawl_into_private(
    registry: Registry,
    lake: Path,
    source_id: str,
    years: Iterable[int] | None = None,
    *,
    get: Any = None,
    max_requests: int | None = None,
) -> CrawlRun:
    """Crawl (or resume) a private listing source year by year. A year that can't be stored whole records why and
    the run goes on to the next; only a stop that holds for every year (RUN_STOPS) ends the run."""
    from health_data_registry.access import RequestBudget

    ds = registry.get(source_id)
    private.require_private(ds)
    listing_config(ds.entry)
    members = group(registry, ds)
    owner = members[0]
    allowed = years_of(owner.entry)
    wanted = sorted(set(allowed if years is None else years))
    outside = [y for y in wanted if y not in allowed]
    if outside:
        raise ValueError(
            f"{source_id} lists the years {allowed[0]}-{allowed[-1]}; {', '.join(map(str, outside))} is outside them"
        )
    budget = RequestBudget(max_requests) if max_requests is not None else None
    root = crawl_root(lake)
    if get is None:
        from health_data_registry.crawl import fetcher, shared_robots
        from health_data_registry.store import FetchLog

        get = fetcher(registry, FetchLog(lake, owner.id), robots=shared_robots(registry))
    conference = owner.entry.source.conference_name
    rule = listing_config(owner.entry).item_number
    number_field = None if rule is None else rule.field
    _refuse_text_outside_text_store(members, _text_field(members))
    run = CrawlRun(source_id, requests=None if budget is None else 0)
    job = _Crawl(lake, members, owner, root, get, budget, conference, number_field)
    for year in wanted:
        held = _stored_whole(lake, members, year)
        yr = YearRun(source_id, year, stored=held or 0, complete=held is not None, skipped=held is not None)
        run.years.append(yr)
        step = _crawl_year if held is None else _stored_year
        stop = step(job, year, yr)
        if budget is not None:
            run.requests = budget.sent
        if stop:
            break
    return run


@dataclass(frozen=True)
class _Crawl:
    """What every year of one run shares."""

    lake: Path
    members: list[Dataset]
    owner: Dataset
    root: Path
    get: Any
    budget: RequestBudget | None
    conference: str | None
    number_field: str | None


def _stored_year(job: _Crawl, year: int, yr: YearRun) -> bool:
    """A year stored whole: check its listing and ask for just its missing pages, once a run (or carry on the walk
    a changed listing started), and build its rows again from the saved pages. True when the run stops here."""
    if _progress(job.root, job.owner.id, year)[2] or _reopened(job.root, job.owner.id, year):
        _read_year(job.owner.entry, year, job.get, job.root, job.budget, yr, _tags(job.members))
    asked = yr.code
    entry = one_year(job.owner.entry, year)
    _rebuild(job.lake, job.members, entry, job.root, year, job.number_field, yr)
    if yr.complete:
        _record_listing(job.lake, job.members, job.root, year, yr)
    if asked not in RUN_STOPS - {"slice_spent"}:
        return False
    yr.skipped = yr.complete = False  # the host refuses or is taken: nothing more is asked
    return True


def _crawl_year(job: _Crawl, year: int, yr: YearRun) -> bool:
    """A year not yet stored: crawl it, and store it when it is read, or what is read so far. True when the run
    stops here."""
    from health_data_registry.checkpoint import TimeUp

    try:
        got = _read_year(job.owner.entry, year, job.get, job.root, job.budget, yr, _tags(job.members))
    except TimeUp:  # ingest's time limit ends the run; what is saved is stored first
        _store_so_far(job, year, yr)
        raise
    yr.total, yr.crawled, _ = _progress(job.root, job.owner.id, year)
    _flag_year(job.lake, job.owner.id, got, yr)
    records = records_of(got, year, job.conference) if yr.code is None else []
    _report(
        yr, records, one_year(job.owner.entry, year), job.root, year, job.number_field, _tags(job.members)
    )
    if yr.code is not None:
        stop = yr.code in RUN_STOPS
        if yr.code in SO_FAR_STOPS:
            _store_so_far(job, year, yr)
        return stop
    if not yr.total or not records:
        yr.stopped, yr.code = (
            "the listing says 0 results for this year, so nothing was stored",
            "empty_listing",
        )
        return False
    _store(job.lake, job.members, records, year, yr)
    if yr.complete:
        _record_listing(job.lake, job.members, job.root, year, yr)
    return False


def _flag_year(lake: Path, source_id: str, got: list[Page], yr: YearRun) -> None:
    """A year read whole in which the row guard read a page as one row per person: every page is saved, the year
    is flagged and its rows aren't stored (hard rule 4)."""
    from health_data_registry.landing import flag_person_level

    flagged = [p for p in got if p.person_level]
    if yr.code is None and flagged:
        yr.stopped, yr.code = flagged[0].person_level, "row_level_refused"
        flag_person_level(lake, source_id, str(yr.year), yr.stopped, [p.fetch.sha256 for p in flagged])


def _reopened(root: Path, source_id: str, year: int) -> bool:
    """Whether the year's checkpoint is of a crawl still under way."""
    ck = _checkpoint(root, source_id, year)
    return ck is not None and not ck.complete


def _withdrawn(root: Path, source_id: str, year: int) -> set[str]:
    """The saved pages the year's listing, walked to its end, no longer lists."""
    ck = _checkpoint(root, source_id, year)
    return set() if ck is None or not ck.complete else set(ck.done) - set(ck.listed_done())


def _checkpoint(root: Path, source_id: str, year: int) -> Checkpoint | None:
    """The year's checkpoint, read only; None when there is none or it can't be read."""
    from health_data_registry.listing import ListingState

    try:
        return ListingState(root, source_id).checkpoint(str(year))
    except ValueError:  # LayoutError: a checkpoint that can't be trusted
        return None


def _progress(root: Path, source_id: str, year: int) -> tuple[int | None, int, list[str]]:
    """The year's listing total, the item pages read so far and the listed pages recorded as gone, from its
    checkpoint, read only (the crawl itself decides whether a checkpoint can be trusted); (None, 0, []) when there
    is none or it can't be read."""
    from health_data_registry.listing import missing_items

    ck = _checkpoint(root, source_id, year)
    if ck is None:
        return None, 0, []
    total = ck.total if isinstance(ck.total, int) else None
    return total, len(ck.done), missing_items(ck)
