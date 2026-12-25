"""Harvest one conference year's DOI-published abstracts into the conference's private store.

    health-data-registry harvest-doi <conference> [--year YYYY] [--max-records N] [--no-enrich]

A conference is one catalog entry (portal ``doi``, ``private_store: rows``): ``source.conference`` is its key and
``source.supplements`` say, per year, where its abstracts are in Crossref (ISSN, volume, issue, page and DOI
patterns), whether there is one DOI per abstract or one per congress, the text policy (by licence, or link only
for a subscriber-only supplement) and whether the route is verified (an unverified year harvests one record).
Adding a conference is adding a catalog entry, its contract and semantic model; no code. One run:

1. lists the supplement from Crossref (``/journals/<ISSN>/works``, paged by cursor, kept by the supplement's
   structural filters), stopping early at ``--max-records``;
2. looks the same DOIs up in OpenAlex and Europe PMC (unless ``--no-enrich``);
3. merges the three answers into one row per DOI (adapters/doi_abstracts.merge), tags it with our fixed word
   rules (research_tags.py), and writes the rows into ``lake/private/<source>/year=<year>.jsonl``: a run that
   read the whole supplement replaces the year's rows; a sample upserts. Crossref sometimes lists fewer works
   than it holds, so a stored abstract such a run doesn't list is kept, with when it was last listed
   (``last_listed_at``, empty on a row that was listed when last looked for). It goes when the catalog's current
   supplement no longer takes it (its filters, ISSN or date window: doi_abstracts.still_in_supplement), which is how
   a catalog correction removes a row, or when Crossref lists it and a filter turns it away (``left_out``).
   When OpenAlex or Europe PMC couldn't be read, a stored row keeps what that API gave it on an earlier run
   (a missing value never replaces a present one), so a degraded run never makes the store worse.

Every response is kept hash-addressed in the source's private area (``lake/private/<source>/raw/<sha256>``,
owner-only, never the shared ``lake/raw/``: a response can carry text whose licence keeps it private), and every
attempt is a row in the fetch log (``fetch_log/source=<source>/``). Each row records the provenance of every API
that answered for it: ``source_url``/``raw_sha256``/``retrieved_at`` for the Crossref page that listed it, and
``openalex_*`` and ``europepmc_*`` for the enriching answers, so each value leads back to the bytes it came from.
robots.txt, each API's published rate limit and Retry-After are honoured (crawl.fetcher), and the time spent
waiting out crawl delays is capped (CRAWL_DELAY_BUDGET_S). Abstract text is kept whenever an API returns it,
whatever its licence (the maintainer's decision of 23 Dec 2026); the licence and the tier read from it
(``abstract_tier``, ``text_policy``) are stored beside it as facts.

It runs from the command line, the Python API or a workflow script, never inside the MCP server.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any

from health_data_registry import private, research_tags
from health_data_registry.adapters import capabilities
from health_data_registry.adapters import doi_abstracts as doi
from health_data_registry.fetch import FetchRefused
from health_data_registry.registry import (
    AttributionMissing,
    Dataset,
    Registry,
    ResearchColumns,
    Supplement,
    require_attribution,
)
from health_data_registry.store import FetchLog, RawFetch

Getter = Callable[[str], RawFetch]
# The most a harvest waits for crawl delays and rate limits, for each year its conference catalogues: a run of every
# year shares one getter. The largest catalogued supplement (about 7,000 ATS abstracts) is about 280 Europe PMC
# batches at robots.txt's 10 s, plus Crossref's pages and OpenAlex batches; an hour leaves room for that and stops a
# run that a huge Crawl-delay would otherwise stall.
CRAWL_DELAY_BUDGET_S = 3600.0
# An enriching API refused to this program for good: asking again gets the same answer.
REFUSED_FOR_GOOD = frozenset({"blocked", "robots_disallowed"})
ENRICHERS: tuple[doi.ApiName, ...] = ("openalex", "europepmc")
LAST_LISTED = "last_listed_at"  # empty on a row the latest full listing held
# Which column holds each role (the text, its tier and licence, the PubMed ids, the attribution and each enriching
# API's provenance) is declared in the conference's catalog entry (research_columns, #1066), never written here.


class HarvestRefused(ValueError):
    """The harvest can't start (unknown conference or year); the message is plain words."""


def conferences(registry: Registry) -> dict[str, Dataset]:
    """Every DOI-harvested conference in the catalog, by its key: a conference is one catalog entry."""
    return {
        ds.entry.source.conference: ds
        for ds in registry
        if capabilities(ds.entry).runner == "harvest" and ds.entry.source.conference
    }


def conference_dataset(registry: Registry, conference: str) -> Dataset:
    known = conferences(registry)
    if conference not in known:
        raise HarvestRefused(
            f"{conference!r} is not a DOI-harvested conference; choose one of {', '.join(sorted(known))}"
        )
    return known[conference]


def columns(ds: Dataset) -> ResearchColumns:
    """The conference's declared column roles (its catalog entry's research_columns), refused unless they name every
    role a harvest writes and reads: the text with its tier and licence, the attribution, and the provenance of each
    enriching API."""
    cols = ds.entry.research_columns
    missing = (
        ["research_columns"]
        if cols is None
        else [
            *(r for r in ("text_tier", "text_licence", "attribution") if getattr(cols, r) is None),
            *(f"provenance.{api}" for api in ENRICHERS if api not in cols.provenance),
        ]
    )
    if missing or cols is None:
        raise HarvestRefused(f"{ds.id}'s catalog entry doesn't declare {', '.join(missing)}")
    return cols


def supplement(ds: Dataset, year: int | None) -> Supplement:
    """The catalog's supplement for ``year``, or the latest year when ``year`` is None."""
    sups = sorted(ds.entry.source.supplements, key=lambda s: s.year)
    if not sups:
        raise HarvestRefused(f"{ds.id} lists no supplements in its catalog entry")
    if year is None:
        return sups[-1]
    for s in sups:
        if s.year == year:
            return s
    years = ", ".join(str(s.year) for s in sups)
    raise HarvestRefused(f"{ds.id} has no supplement catalogued for {year}; catalogued years: {years}")


@dataclass
class Provenance:
    url: str
    sha256: str
    retrieved_at: str


@dataclass
class HarvestSummary:
    source: str
    year: int
    listed: int = 0  # DOIs Crossref listed for the supplement this run
    rows: int = 0  # rows written (one per DOI with a title)
    stored_rows: int = 0  # rows now in the year's partition (earlier runs included)
    kept: int = 0  # stored rows this full listing left out, kept and marked with when they were last listed
    requests: dict[str, int] = field(default_factory=dict)
    tiers: dict[str, int] = field(default_factory=dict)
    licences: dict[str, int] = field(default_factory=dict)
    crossref_total: int | None = None  # works in the publication-date window, before the supplement filters
    complete: bool = False  # every page of the window was read (no --max-records stop)
    skipped: list[str] = field(default_factory=list)  # an enriching API that couldn't be read, in plain words
    retry: bool = False  # one of them may be read by asking again, so the crawl isn't finished

    def lines(self) -> list[str]:
        reqs = ", ".join(f"{k} {v}" for k, v in sorted(self.requests.items())) or "none"
        out = [
            f"{self.source} {self.year}: {self.listed} DOIs listed, {self.rows} rows written "
            f"({self.stored_rows} in the year's store); requests: {reqs}",
            "abstract text: " + (", ".join(f"{k} {v}" for k, v in sorted(self.tiers.items())) or "none"),
            "licences: " + (", ".join(f"{k} {v}" for k, v in sorted(self.licences.items())) or "none"),
            "the supplement was read in full"
            if self.complete
            else "a sample: the supplement was not read in full",
        ]
        if self.kept:
            out.append(f"kept: {self.kept} stored abstracts that this listing left out")
        out += [f"note: {s}" for s in self.skipped]
        return out


class _Client:
    """Wraps the getter: keeps every response's bytes in the source's private area and counts requests per API."""

    def __init__(self, get: Getter, lake: Path, ds: Dataset, summary: HarvestSummary) -> None:
        self.get, self.lake, self.ds, self.summary = get, lake, ds, summary

    def __call__(self, api: str, url: str) -> tuple[bytes, Provenance]:
        self.summary.requests[api] = self.summary.requests.get(api, 0) + 1
        r = self.get(url)
        private.write_raw_private(self.lake, self.ds, [r])
        when = r.retrieved_at.astimezone(UTC).isoformat(timespec="seconds")
        return r.content, Provenance(url=r.url, sha256=r.sha256, retrieved_at=when)


def _batches(items: Sequence[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield list(items[i : i + size])


def taggable(sup: Supplement | None, text: str | None) -> str | None:
    """The text the word rules may read: none when the supplement declares it a placeholder (not an abstract)."""
    if sup is None or sup.placeholder_pattern is None or text is None:
        return text
    return None if re.fullmatch(sup.placeholder_pattern, text) else text


def _tags(title: str, plain_text: str | None) -> dict[str, str]:
    """The word rules' tags, from the title as staging reads it and the text already read that way."""
    return research_tags.tag_record(doi.plain(title) or "", plain_text)


def _tier(sup: Supplement, text: str | None, licence: str | None, held: str | None) -> doi.Tier:
    """The licence's tier, but link_only for a link-only supplement and for a placeholder that isn't an abstract."""
    placeholder = text is not None and held is None
    if sup.text_policy == "link_only" or placeholder:
        return "link_only"
    return doi.abstract_tier(licence, has_text=text is not None)


def row(
    a: doi.Abstract,
    *,
    sup: Supplement,
    prov: Provenance,
    conference_name: str,
    cols: ResearchColumns,
    enriched: dict[str, Provenance] | None = None,
) -> dict[str, Any]:
    """The research-index row for one merged abstract (the contract's columns, nothing else).

    ``prov`` is the Crossref page that listed the DOI; ``enriched`` the OpenAlex and Europe PMC answers that gave
    a record for it, each recorded in its own provenance columns.

    A CC BY or CC0 abstract is public only with full attribution (registry.require_attribution); one that lacks
    any attribution field is refused the public tier and its text stays private.
    """
    link = f"https://doi.org/{a.doi}"
    out = {
        "doi": a.doi,
        "title": a.title,
        "authors": a.authors,
        "session_type": None,
        "session_title": None,
        "category": None,
        "page_url": link,
        "poster_url": None,
        "journal": a.journal,
        "volume": a.volume,
        "issue": a.issue,
        "pages": a.pages,
        "published": a.published,
        "doi_url": link,
        cols.text: a.abstract,
        str(cols.text_licence): a.licence,
        "metadata_sources": "; ".join(a.apis),
        "metadata_terms": "; ".join(doi.METADATA_TERMS[api] for api in a.apis),
        **dict(zip(cols.ids, (a.pmid, a.pmcid), strict=True)),
        "source_url": prov.url,
        "raw_sha256": prov.sha256,
        "retrieved_at": prov.retrieved_at,
        LAST_LISTED: None,  # listed now
    }
    for api in ENRICHERS:
        got = (enriched or {}).get(api) if api in a.apis else None
        c = cols.provenance[api]
        out[c.source_url] = got.url if got else None
        out[c.raw_sha256] = got.sha256 if got else None
        out[c.retrieved_at] = got.retrieved_at if got else None
    _apply_catalog(out, sup=sup, conference_name=conference_name, cols=cols)
    return out


def _apply_catalog(
    out: dict[str, Any], *, sup: Supplement, conference_name: str, cols: ResearchColumns
) -> None:
    """Set what follows from the catalog and the row's own title, text and licence: the conference, year and
    granularity, the abstract number, the word rules' tags and the text's tier."""
    text, licence = out.get(cols.text), out.get(str(cols.text_licence))
    # The text as staging reads it, for the word rules; None for a declared placeholder, which is no abstract.
    held = taggable(sup, doi.plain(text))
    out["conference"], out["year"], out["granularity"] = conference_name, sup.year, sup.granularity
    # A congress-level record is the whole abstract book: it has no abstract number.
    out["abstract_number"] = (
        doi.abstract_number(doi.plain(out["title"])) if sup.granularity == "abstract" else None
    )
    out.update(_tags(out["title"], held))
    tier = _tier(sup, text, licence, held)
    out[str(cols.text_tier)] = tier
    if tier == "public" and cols.attribution is not None:
        try:
            require_attribution(out, cols.attribution)
        except AttributionMissing:
            out[str(cols.text_tier)] = "private"


def keep_stored(
    new: dict[str, Any],
    old: dict[str, Any] | None,
    *,
    missed: set[str],
    cols: ResearchColumns,
    sup: Supplement | None = None,
) -> dict[str, Any]:
    """A new row, with what an API that couldn't be read this run (``missed``) gave the stored row kept: its
    provenance, the PubMed ids and the text with its tier and licence (taken together, never mixed). A value the new
    row has always wins."""
    if old is None or not missed:
        return new
    out = dict(new)
    kept = [api for api in ENRICHERS if api in missed and old.get(cols.provenance[api].source_url)]
    for api in kept:
        p = cols.provenance[api]
        for c in (p.source_url, p.raw_sha256, p.retrieved_at):
            out[c] = out.get(c) or old.get(c)
    for c in cols.ids:
        out[c] = out.get(c) or old.get(c)
    if out.get(cols.text) is None and old.get(cols.text):
        for col in (cols.text, str(cols.text_tier), str(cols.text_licence)):
            out[col] = old.get(col)
        out.update(_tags(out["title"], taggable(sup, doi.plain(out[cols.text]))))
    apis = [a for a in doi.API_ORDER if a in str(out.get("metadata_sources") or "").split("; ") or a in kept]
    out["metadata_sources"] = "; ".join(apis)
    out["metadata_terms"] = "; ".join(doi.METADATA_TERMS[a] for a in apis)
    return out


def left_out(
    stored: dict[tuple[str, ...], dict[str, Any]],
    written: set[str],
    *,
    listed: set[str],
    rejected: set[str],
    sup: Supplement,
    conference_name: str,
    cols: ResearchColumns,
    columns: frozenset[str],
) -> list[dict[str, Any]]:
    """The stored rows a full run writes no new row for, as they are kept: each one the supplement still takes
    (doi_abstracts.still_in_supplement) and whose DOI no filter turned away in this listing (``rejected``: the
    publisher moved it), with the catalog's current facts applied to what is stored, as ``row`` applies them. A row
    the listing didn't hold says when it was last listed: the time of the listing its stored values were read from
    (its ``retrieved_at``)."""
    out = []
    for (key,), old in stored.items():
        if key in written or key in rejected or not doi.still_in_supplement(old, sup):
            continue
        kept = {c: v for c, v in old.items() if c in columns}
        _apply_catalog(kept, sup=sup, conference_name=conference_name, cols=cols)
        kept[LAST_LISTED] = None if key in listed else old.get(LAST_LISTED) or old.get("retrieved_at")
        out.append(kept)
    return out


def getter(registry: Registry, lake: Path, ds: Dataset) -> Getter:
    """The polite getter of one conference: only this source's hosts, so OpenAlex and Europe PMC are reachable from
    it alone."""
    from health_data_registry.crawl import Robots, fetcher

    hosts = ds.entry.source.hosts
    budget = CRAWL_DELAY_BUDGET_S * max(1, len(ds.entry.source.supplements))
    robots = Robots(hosts, budget_s=budget, api_intervals=doi.MIN_INTERVAL_S)
    return fetcher(registry, FetchLog(lake, ds.id), robots=robots, hosts=hosts)


def _note_unread(summary: HarvestSummary, label: str, e: Exception) -> None:
    """Say that an enriching API couldn't be read, and whether asking again may read it."""
    why = e.message if isinstance(e, FetchRefused) else str(e)
    summary.skipped.append(f"{label} could not be read ({why}); stored rows keep what it gave them before")
    if not isinstance(e, doi.ApiLayoutError):  # its saved answer would only be replayed
        summary.retry |= not (isinstance(e, FetchRefused) and e.code in REFUSED_FOR_GOOD)


def _store(
    lake: Path,
    ds: Dataset,
    sup: Supplement,
    cols: ResearchColumns,
    out: list[dict[str, Any]],
    stored: dict[tuple[str, ...], dict[str, Any]],
    *,
    merged: set[str],
    listed: set[str],
    rejected: set[str],
    summary: HarvestSummary,
) -> None:
    """Write a run's rows into the year's partition. A sample only upserts. A run that read the whole supplement
    replaces the year's rows, with the stored ones it writes no new row for added first (``left_out``). When every
    stored row goes and nothing replaces it, the partition is written empty, never deleted: the private dataset's
    upload removes no file, so a deleted one would come back. A listing that holds nothing of the supplement says
    nothing about whether the year is read in full, so the partition stays as complete as it was."""
    partition = f"year={sup.year}"
    complete = summary.complete
    if complete:
        kept = left_out(
            stored,
            merged,
            listed=listed,
            rejected=rejected,
            sup=sup,
            conference_name=ds.entry.source.conference_name or ds.entry.title,
            cols=cols,
            columns=ds.contract.column_names,
        )
        summary.kept = sum(1 for r in kept if r[LAST_LISTED])
        out = out + kept
        complete = bool(listed) or private.is_complete(lake, ds, partition)
    if out or (summary.complete and stored):
        summary.stored_rows = private.write_rows(
            lake, ds, partition, out, complete=complete, replace=summary.complete
        )


def harvest(
    registry: Registry,
    lake: Path,
    conference: str,
    *,
    year: int | None = None,
    max_records: int | None = None,
    enrich: bool = True,
    get: Getter | None = None,
) -> HarvestSummary:
    """Harvest one conference year into its private store. See the module doc."""
    ds = conference_dataset(registry, conference)
    private.require_private(ds)
    sup = supplement(ds, year)
    cols = columns(ds)
    if max_records is not None and max_records < 1:
        raise HarvestRefused("--max-records must be at least 1")
    if not sup.verified:
        max_records = 1  # an unverified route is checked with one record, never harvested in full
    summary = HarvestSummary(source=ds.id, year=sup.year)
    if get is None:
        get = getter(registry, lake, ds)
    client = _Client(get, lake, ds, summary)

    # 1. Crossref lists the supplement.
    listed: list[doi.ApiRecord] = []
    origin: dict[str, Provenance] = {}
    rejected: set[str] = set()
    cursor: str | None = "*"
    rows = doi.CROSSREF_ROWS if max_records is None else min(doi.CROSSREF_ROWS, max(max_records * 20, 100))
    while cursor is not None:
        content, prov = client("crossref", doi.crossref_url(sup, cursor, rows))
        page = doi.parse_crossref(content, sup)
        summary.crossref_total = page.total
        rejected |= page.rejected
        for rec in page.records:
            if rec.doi not in origin:
                origin[rec.doi] = prov
                listed.append(rec)
        if max_records is not None and len(origin) >= max_records:
            listed = [r for r in listed if r.doi in set(list(origin)[:max_records])]
            origin = {k: origin[k] for k in list(origin)[:max_records]}
            break
        cursor = page.next_cursor
    else:
        summary.complete = True
    dois = list(origin)
    summary.listed = len(dois)

    # 2. OpenAlex and Europe PMC for the same DOIs.
    found: list[doi.ApiRecord] = list(listed)
    enriched: dict[str, dict[str, Provenance]] = {}  # DOI -> API -> the answer that gave its record
    missed: set[str] = set() if enrich else set(ENRICHERS)
    if enrich and dois:
        # Crossref alone makes a row; an API that adds to it and can't be read now is noted, not fatal.
        enrichers = (
            ("openalex", "OpenAlex", doi.OPENALEX_BATCH, doi.openalex_url, doi.parse_openalex),
            ("europepmc", "Europe PMC", doi.EUROPEPMC_BATCH, doi.europepmc_url, doi.parse_europepmc),
        )
        for api, label, size, url_of, parse in enrichers:
            try:
                for batch in _batches(dois, size):
                    content, prov = client(api, url_of(batch))
                    for r in parse(content):
                        if r.doi in origin:
                            found.append(r)
                            enriched.setdefault(r.doi, {})[api] = prov
            except (FetchRefused, RuntimeError, doi.ApiLayoutError) as e:
                missed.add(api)
                _note_unread(summary, label, e)

    # 3. One row per DOI, into the private store.
    merged = doi.merge(found)
    name = ds.entry.source.conference_name or ds.entry.title
    partition = f"year={sup.year}"
    stored = private.stored_rows(lake, ds, partition)
    out = [
        keep_stored(
            row(a, sup=sup, prov=origin[d], conference_name=name, cols=cols, enriched=enriched.get(d)),
            stored.get((d,)),
            missed=missed,
            cols=cols,
            sup=sup,
        )
        for d, a in merged.items()
    ]
    for written in out:
        summary.tiers[written[str(cols.text_tier)]] = summary.tiers.get(written[str(cols.text_tier)], 0) + 1
        lic = written[str(cols.text_licence)] or "none given"
        summary.licences[lic] = summary.licences.get(lic, 0) + 1
    summary.rows = len(out)
    _store(
        lake,
        ds,
        sup,
        cols,
        out,
        stored,
        merged=set(merged),
        listed=set(origin),
        rejected=rejected,
        summary=summary,
    )
    return summary
