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
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date
from pathlib import Path
from typing import Any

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


@dataclass
class HarvestSummary:
    source: str
    year: int
    selected: int = 0  # records the year's search selects
    rows: int = 0  # records stored in this year
    other_year: int = 0  # records the search selected whose journal issue is another year's
    missing: int = 0  # ids the search gave that no article record came back for
    complete: bool = False

    def lines(self) -> list[str]:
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
    plain = re.sub(r"<[^>]*>", " ", f"{record['article_title'] or ''} {record['abstract_parts'] or ''}")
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


def harvest(
    registry: Registry, lake: Path, ds: Dataset, year: int, *, get: Getter | None = None
) -> HarvestSummary:
    """Read one publication year into the source's private store. See the module doc."""
    private.require_private(ds)
    cfg = config(ds)
    ask = get if get is not None else getter(registry, lake, ds)
    base = ds.entry.source.api_url.rstrip("/")

    def call(url: str) -> RawFetch:
        got = ask(url)
        private.write_raw_private(lake, ds, [got])
        return got

    def search(term: str, limit: int) -> tuple[int, list[str]]:
        return eutils.parse_search(call(eutils.search_url(base, cfg.database, term, limit)).content)

    ids = eutils.all_ids(search, eutils.year_term(cfg.term, year), cfg.ids_per_search)
    summary = HarvestSummary(source=ds.id, year=year, selected=len(ids))
    name = ds.entry.source.conference_name or ds.entry.title
    rows: dict[str, dict[str, Any]] = {}
    for i in range(0, len(ids), cfg.records_per_fetch):
        batch = ids[i : i + cfg.records_per_fetch]
        got = call(eutils.fetch_url(base, cfg.database, batch))
        when = got.retrieved_at.astimezone(UTC).isoformat(timespec="seconds")
        records = eutils.parse_records(got.content)
        summary.missing += len(set(batch) - {r["pmid"] for r in records})
        for r in records:
            if eutils.publication_year(r) not in (None, year):
                summary.other_year += 1
                continue
            rows[str(r["pmid"])] = _row(r, year=year, name=name, url=got.url, sha=got.sha256, when=when)
    summary.rows = len(rows)
    summary.complete = summary.missing == 0
    partition = f"year={year}"
    _drop_moved(lake, ds, partition, set(rows))
    private.write_rows(lake, ds, partition, list(rows.values()), complete=summary.complete,
                       replace=summary.complete)  # fmt: skip
    return summary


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
