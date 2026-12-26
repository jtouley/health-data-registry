"""Read one publication year of a PubMed selection into its private store (ADR 0031).

Run by ``health-data-registry ingest <source> [--years YYYY|all]`` (ingest.py), never inside the MCP server: a
clinician's question is answered from the stored copy, so it is never sent to PubMed.

For each year: ESearch the catalog's term within that year (split when it selects more than ESearch gives), EFetch the
records, and write ``lake/private/<source>/year=<year>.jsonl``. PubMed's year search matches a record's online date as
well as its journal issue's, so a record is kept only in the year of its journal issue: one record, one year. A
record whose date names no year is kept in the year that found it. A year read whole replaces the stored year, so a
record PubMed no longer selects goes. Raw answers are kept in the source's private area (``raw/<sha256>``).
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from health_data_registry import private, research_tags
from health_data_registry.adapters import eutils
from health_data_registry.registry import Dataset, Registry
from health_data_registry.source_config import EutilsConfig
from health_data_registry.store import FetchLog, RawFetch

Getter = Callable[[str], RawFetch]
# NCBI allows three requests a second without a key. A catalogued government host is paced more slowly still (10 s,
# crawl.Robots), which this never shortens.
MIN_INTERVAL_S = 0.5


class HarvestRefused(ValueError):
    """The harvest can't start; the message is plain words."""


def config(ds: Dataset) -> EutilsConfig:
    cfg = ds.entry.source.config()
    if not isinstance(cfg, EutilsConfig):
        raise HarvestRefused(f"{ds.id} is not read through PubMed's E-utilities")
    return cfg


def years(ds: Dataset, asked: str | None, *, today: date | None = None) -> list[int]:
    """The years one run reads: the one asked, ``all`` from the catalog's first year, else last year, this year and
    next (new records, late ones for the year before, and issues dated next year that are already online)."""
    this = (today or date.today()).year
    first = config(ds).first_year
    if asked is None:
        return [y for y in (this - 1, this, this + 1) if y >= first]
    if asked == "all":
        return list(range(first, this + 2))
    if not asked.isdigit():
        raise HarvestRefused(f"--years is a year or `all` for {ds.id}, not {asked!r}")
    return [int(asked)] if first <= int(asked) <= this + 1 else []


def outdated_years(lake: Path, ds: Dataset) -> list[int]:
    """The stored years read under an earlier search term or record shape: a run reads them again by itself."""
    folder = private.area(lake, ds.id)
    return sorted(
        int(p.removeprefix("year="))
        for p in private.partitions(lake, ds)
        if private.read_under_older(ds, private.read_manifest(folder, p) or {})
    )


@dataclass
class HarvestSummary:
    source: str
    year: int
    selected: int = 0  # records the year's search selects
    rows: int = 0  # records stored in this year
    other_year: int = 0  # records the search selected whose journal issue is another year's
    missing: int = 0  # ids the search gave that no article record came back for
    complete: bool = False
    kept: bool = False  # stored whole by the run this one carries on, so no record was asked for

    def lines(self) -> list[str]:
        if self.kept:
            return [
                f"{self.source} {self.year}: {self.rows} stored by the run this one carries on, not read again"
            ]
        out = [
            f"{self.source} {self.year}: {self.selected} selected, {self.rows} stored, {self.other_year} of "
            "another year"
        ]
        if self.missing:
            out.append(
                f"note: {self.missing} selected ids gave no article record (a book chapter, or a record just "
                "removed), so the year is not marked as read in full"
            )
        return out


def _row(
    record: dict[str, str | None], *, year: int, name: str, url: str, sha: str, when: str
) -> dict[str, Any]:
    """PubMed's elements as sent, with the metadata this registry adds: the collection, the year searched, where and
    when it was read, and our word-rule tags over the record's plain text."""
    words = ("abstract_parts", "vernacular_title", "other_abstracts")
    text = " ".join(record[k] or "" for k in words)
    plain = re.sub(r"<[^>]*>", " ", f"{record['article_title'] or ''} {text}")
    return {
        **record,
        "collection": name,
        "search_year": str(year),
        "source_url": url,
        "raw_sha256": sha,
        "retrieved_at": when,
        **research_tags.tag_record(record["article_title"] or "", html.unescape(plain)),
    }


def getter(registry: Registry, lake: Path, ds: Dataset) -> Getter:
    """The polite getter every read uses, held to this source's host."""
    from health_data_registry.crawl import Robots, fetcher

    hosts = ds.entry.source.hosts
    source = ds.entry.source
    robots = Robots(
        hosts,
        government_hosts=frozenset({source.host} if source.government_host else ()),
        api_intervals={source.host: MIN_INTERVAL_S},
    )
    return fetcher(registry, FetchLog(lake, ds.id), robots=robots, hosts=hosts)


class _Pubmed:
    """One source's E-utilities calls: every answer kept in the source's private raw area as it arrives."""

    def __init__(self, registry: Registry, lake: Path, ds: Dataset, get: Getter | None) -> None:
        private.require_private(ds)
        self.lake, self.ds, self.cfg = lake, ds, config(ds)
        self.ask = get if get is not None else getter(registry, lake, ds)
        self.base = ds.entry.source.api_url.rstrip("/")
        self.searched_at = ""  # when the oldest search answer used was read

    def call(self, url: str) -> RawFetch:
        got = self.ask(url)
        private.write_raw_private(self.lake, self.ds, [got])
        return got

    def read[T](self, url: str, parse: Callable[[bytes], T]) -> tuple[T, RawFetch]:
        """One request's answer, parsed. An answer that says PubMed is busy is not kept as the request's answer,
        so the crawl's retries (ingest.py) ask it again."""
        got = self.call(url)
        try:
            return parse(got.content), got
        except eutils.EutilsLayoutError as e:
            # Only this answer is dropped and asked again; every other saved one stays.
            self.drop(url, str(e))
            raise

    def drop(self, url: str, why: str) -> None:
        """Ask ``url`` again. A bare getter (no checkpoint) saved nothing, so there is nothing to drop."""
        if unanswered := getattr(self.ask, "unanswered", None):
            unanswered(url, why)

    def ids(self, term: str) -> list[str]:
        def search(part: str, limit: int) -> tuple[int, list[str]]:
            url = eutils.search_url(self.base, self.cfg.database, part, limit)
            found, got = self.read(url, partial(eutils.parse_search, busy=self.cfg.busy_phrases))
            when = _when(got)
            self.searched_at = min(self.searched_at or when, when)
            asked.append(url)
            return found

        asked: list[str] = []
        try:
            return eutils.all_ids(search, term, self.cfg.ids_per_search)
        except eutils.EutilsLayoutError as e:
            # Answers that each read but don't add up (a count and its ids): this term's searches are asked again.
            for url in asked:
                self.drop(url, str(e))
            raise

    def records(self, ids: list[str]) -> Iterator[_Fetch]:
        """The records of ``ids``, a fetch at a time."""
        for i in range(0, len(ids), self.cfg.records_per_fetch):
            batch = ids[i : i + self.cfg.records_per_fetch]
            url = eutils.fetch_url(self.base, self.cfg.database, batch)
            parse = partial(eutils.parse_records, busy=self.cfg.busy_phrases)
            yield _Fetch(batch, *self.read(url, parse))


class _Fetch(NamedTuple):
    asked: list[str]
    records: list[dict[str, str | None]]
    got: RawFetch

    def row(self, record: dict[str, str | None], *, year: int, name: str) -> dict[str, Any]:
        when = _when(self.got)
        return _row(record, year=year, name=name, url=self.got.url, sha=self.got.sha256, when=when)


def _when(got: RawFetch) -> str:
    return got.retrieved_at.astimezone(UTC).isoformat(timespec="seconds")


def _keep_newer(
    rows: dict[str, dict[str, Any]], held: dict[tuple[str, ...], dict[str, Any]], since: str
) -> None:
    """A resumed run replays saved answers, which can be older than what another run has stored since: a stored
    row read later than the answer that would replace it, or than the search that no longer lists it, stays."""
    for key, row in held.items():
        new = rows.get(key[0])
        if row["retrieved_at"] > (new["retrieved_at"] if new else since):
            rows[key[0]] = row


def _held_elsewhere(lake: Path, ds: Dataset, partition: str) -> dict[str, str]:
    """When each record stored under another year was read."""
    return {
        key[0]: row["retrieved_at"]
        for other in private.partitions(lake, ds)
        if other != partition
        for key, row in private.stored_rows(lake, ds, other).items()
    }


def _stored_whole(lake: Path, ds: Dataset, partition: str, ids: list[str]) -> int | None:
    """How many records a year holds, when it was read in full under the term in use and every record its search
    selects is stored (in it, or in its journal issue's year); else None."""
    manifest = private.read_manifest(private.area(lake, ds.id), partition)
    if not manifest or manifest.get("complete") is not True:
        return None
    if private.read_under_older(ds, manifest):
        return None
    held = {key[0] for key in private.stored_rows(lake, ds, partition)}
    return len(held) if set(ids) <= held | set(_held_elsewhere(lake, ds, partition)) else None


def harvest(
    registry: Registry,
    lake: Path,
    ds: Dataset,
    year: int,
    *,
    get: Getter | None = None,
    resumed: bool = False,
) -> HarvestSummary:
    """Read one publication year into the source's private store. See the module doc. ``resumed``: this run carries
    on a stopped read of every year, so a year already stored whole is not fetched again."""
    pubmed = _Pubmed(registry, lake, ds, get)
    ids = pubmed.ids(eutils.year_term(pubmed.cfg.term, year))
    summary = HarvestSummary(source=ds.id, year=year, selected=len(ids))
    if resumed and (held := _stored_whole(lake, ds, f"year={year}", ids)) is not None:
        summary.rows, summary.kept, summary.complete = held, True, True
        return summary
    name = _collection(ds)
    rows: dict[str, dict[str, Any]] = {}
    for fetch in pubmed.records(ids):
        summary.missing += len(set(fetch.asked) - {r["pmid"] for r in fetch.records})
        for r in fetch.records:
            if eutils.publication_year(r) not in (None, year):
                summary.other_year += 1
                continue
            rows[str(r["pmid"])] = fetch.row(r, year=year, name=name)
    partition = f"year={year}"
    _keep_newer(rows, private.stored_rows(lake, ds, partition), pubmed.searched_at)
    # A record a later run has since moved to another year stays there, as that newer copy.
    moved = _held_elsewhere(lake, ds, partition)
    rows = {pmid: row for pmid, row in rows.items() if moved.get(pmid, "") <= row["retrieved_at"]}
    summary.rows = len(rows)
    summary.complete = summary.missing == 0
    # Written before the older year lets go of a moved record, so a failed write never loses one.
    private.write_rows(lake, ds, partition, list(rows.values()), complete=summary.complete,
                       replace=summary.complete, moving=True,
                       search=private.search_digest(ds), shape=private.RECORD_SHAPE)  # fmt: skip
    _drop_moved(lake, ds, partition, set(rows))
    return summary


def sweep_retractions(registry: Registry, lake: Path, ds: Dataset, *, get: Getter | None = None) -> list[str]:
    """Re-read every record PubMed now marks with a notice (retraction, expression of concern, erratum), whatever its
    year, into the stored year that holds it: the weekly run reads only recent years, and a notice can come long
    after. Returns the run's lines."""
    pubmed = _Pubmed(registry, lake, ds, get)
    ids = pubmed.ids(f"({pubmed.cfg.term}) AND {eutils.NOTICE_TERM}")
    stored = {
        key[0]: (p, held["retrieved_at"])
        for p in private.partitions(lake, ds)
        for key, held in private.stored_rows(lake, ds, p).items()
    }
    changed = 0
    for fetch in pubmed.records([i for i in ids if i in stored]):
        for r in fetch.records:
            partition, read_at = stored[str(r["pmid"])]
            row = fetch.row(r, year=int(partition.removeprefix("year=")), name=_collection(ds))
            if read_at > row["retrieved_at"]:  # a resumed run's saved answer, older than what is stored
                continue
            private.write_rows(lake, ds, partition, [row], complete=private.is_complete(lake, ds, partition))
            changed += 1
    said = f"{len(ids)} records on PubMed with a retraction, concern or erratum, {changed} of them held and read again"
    return [f"{ds.id}: {said}"]


def _collection(ds: Dataset) -> str:
    return ds.entry.source.conference_name or ds.entry.title


def _drop_moved(lake: Path, ds: Dataset, partition: str, pmids: set[str]) -> None:
    """A record whose journal date PubMed has since changed is taken out of the year it was stored in before, so it
    stays one row (private.write_rows refuses the same id in two years)."""
    for other in private.partitions(lake, ds):
        if other == partition:
            continue
        held = private.stored_rows(lake, ds, other)
        if moved := {key for key in held if key[0] in pmids}:
            keep = [row for key, row in held.items() if key not in moved]
            private.write_rows(
                lake, ds, other, keep, complete=private.is_complete(lake, ds, other), replace=True
            )
