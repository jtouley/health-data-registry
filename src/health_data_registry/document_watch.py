"""Weekly check of saved documents for new editions, and of the pages that link to them for new documents.

    python -m health_data_registry.document_watch --index DIR --out DIR

``--index`` is a copy of the private source-index dataset's saved link lists and logs (``sources/**``) and of this
job's own earlier logs (``documents/log/``); ``--out`` receives what this run adds, under ``documents/``. Every
address comes from those files and the settings from the private ``document_watch.yaml`` (private_settings.py).
What the run prints is public, so it gives counts only, never a name or an address.

- Documents only. ArcGIS, FeatureServer and MapServer addresses, data-service addresses, workbooks (.twb, .twbx),
  who.int and anything a saved list marks person-level are never read. Only catalogued publisher hosts,
  government hosts and the publisher hosts the settings name (robots.txt honoured there) are read.
- A refusal is final for that address. A host that refused several times in a row is left alone.
- A file is stored only when its sha256 is new; earlier editions and earlier logs are never touched.
- Progress is the log itself: each run takes what has waited longest, and among equals what a catalogued source
  or a dated series depends on first. Finding a file never loads it into an answer.

The limits that protect publishers are fixed here; the settings can only tighten them.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import yaml

from health_data_registry import editions, private_settings
from health_data_registry.access import ScopeRefused, in_declared_scope, normalise
from health_data_registry.adapters.html import PageTooLarge, parse_html
from health_data_registry.crawl import MIN_INTERVAL_S
from health_data_registry.editions import NEVER_HOSTS, Row, host_of, under
from health_data_registry.fetch import FetchResult
from health_data_registry.registry import Registry, is_government_host, load_registry, load_yaml

# What a document may be, by file type. The settings choose among these, never beyond them.
DOCUMENT_TYPES: Final = frozenset({"pdf", "xls", "xlsx", "doc", "docx", "ppt", "pptx", "csv", "rtf"})
CONTENT_TYPES: Final = {
    "application/pdf": "pdf",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "text/csv": "csv",
}
# The first bytes of each kind of file, so a web page served in place of a file is never stored as an edition.
_MAGIC: Final = {
    "pdf": b"%PDF",
    "xlsx": b"PK",
    "docx": b"PK",
    "pptx": b"PK",
    "xls": b"\xd0\xcf\x11\xe0",
    "doc": b"\xd0\xcf\x11\xe0",
    "ppt": b"\xd0\xcf\x11\xe0",
    "rtf": b"{\\rtf",
}
# Limits no setting can loosen.
MAX_REQUESTS: Final = 2000
MAX_RUN_MINUTES: Final = 300  # the workflow's step allows longer, so a run ends itself first
MAX_REFUSALS_IN_A_ROW: Final = 3
# Data services and query endpoints: never read, whatever they serve. Documents only.
_SERVICE: Final = re.compile(r"(?i)arcgis|featureserver|mapserver|/rest/services|/resource/|/api/")
_WORKBOOK: Final = re.compile(r"(?i)\.twbx?($|[?#/])")
_DATED: Final = re.compile(r"(?<!\d)(?:20\d\d|\d{1,2}[._-]\d{1,2}[._-]\d{2,4})(?!\d)")
_GAVE_UP: Final = "site refused"  # how the first saving run marked a host it gave up on
_WHOLE: Final = ("max_requests_per_run", "max_run_minutes", "recheck_days", "refusals_to_skip_host")
_LISTS: Final = ("document_types", "skip_hosts", "publisher_hosts")
_KEYS: Final = frozenset({"version", *_WHOLE, *_LISTS})


class WatchError(ValueError):
    """The run can't do its work: the settings or the saved lists can't be used. Never quotes a value."""


@dataclass(frozen=True)
class Settings:
    max_requests_per_run: int
    max_run_minutes: int
    recheck_days: int
    refusals_to_skip_host: int
    document_types: frozenset[str]
    skip_hosts: tuple[str, ...]
    publisher_hosts: tuple[str, ...]  # health publishers not on a government domain, named by a maintainer


def parse_settings(text: str) -> Settings:
    try:
        doc = load_yaml(text)
    except (ValueError, yaml.YAMLError) as e:
        raise WatchError(f"the watch settings can't be read ({type(e).__name__})") from None
    if not isinstance(doc, Mapping) or set(doc) != _KEYS or doc.get("version") != 1:
        raise WatchError(
            f"the watch settings must be a version 1 file with exactly {', '.join(sorted(_KEYS))}"
        )
    caps = {"max_requests_per_run": MAX_REQUESTS, "max_run_minutes": MAX_RUN_MINUTES,
            "recheck_days": 366, "refusals_to_skip_host": MAX_REFUSALS_IN_A_ROW}  # fmt: skip
    for key, cap in caps.items():
        if type(doc[key]) is not int or not 1 <= doc[key] <= cap:
            raise WatchError(f"{key} must be a whole number from 1 to {cap}")
    if any(not isinstance(doc[k], list) or not all(isinstance(x, str) for x in doc[k]) for k in _LISTS):
        raise WatchError(f"{', '.join(_LISTS)} must be lists of words")
    types = frozenset(doc["document_types"])
    if not types or not types <= DOCUMENT_TYPES:
        raise WatchError(f"document_types must be among {', '.join(sorted(DOCUMENT_TYPES))}")
    return Settings(
        **{k: doc[k] for k in _WHOLE},
        document_types=types,
        skip_hosts=tuple(h.lower() for h in doc["skip_hosts"]),
        publisher_hosts=tuple(h.lower() for h in doc["publisher_hosts"]),
    )


# ------------------------------------------------------------------------------------------- the saved lists


@dataclass
class Index:
    """What the saved lists and logs say: each address's history, the pages documents were found on, and the
    addresses marked person-level."""

    history: dict[str, list[Row]] = field(default_factory=dict)
    pages: set[str] = field(default_factory=set)
    person_level: set[str] = field(default_factory=set)
    listed: dict[str, str] = field(default_factory=dict)  # address -> the content type first recorded for it

    def add(self, entry: Row) -> None:
        self.history.setdefault(entry["url"], []).append(entry)
        for seen in str(entry.get("seen_in") or "").split("; "):
            if seen.startswith("https://"):
                self.pages.add(seen.strip())


def _csv(path: Path) -> list[dict[str, str]]:
    csv.field_size_limit(10_000_000)
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
        return [{k: (v or "") for k, v in r.items() if k} for r in csv.DictReader(fh)]


def _add_links(index: Index, path: Path) -> None:
    for r in _csv(path):
        if url := r.get("url", ""):
            index.add({k: v for k, v in r.items() if v})
            index.listed.setdefault(url, r.get("content_type", ""))


def _add_found(index: Index, path: Path) -> None:
    for r in _csv(path):
        url, page = r.get("address", "").strip(), r.get("page that links to it", "").strip()
        if r.get("person-level (yes / no)", "").strip().lower().startswith("y"):
            index.person_level.add(url)
            continue
        if url:
            index.history.setdefault(url, [])
        if page.startswith("https://"):
            index.pages.add(page)


def load_index(folder: Path) -> Index:
    index = Index()
    for path in sorted(folder.glob("sources/**/links.csv")):
        _add_links(index, path)
    for path in sorted(folder.glob("sources/**/found.csv")):
        _add_found(index, path)
    for entry in editions.rows(sorted(folder.glob("sources/**/fetch_log.ndjson"))):
        index.add(entry)
    for entry in editions.rows(sorted(folder.glob("documents/log/*.ndjson"))):
        index.add(entry | {"ours": True})
    if not index.history:
        raise WatchError("the saved link lists hold no address, so nothing can be checked")
    return index


def _refused(entry: Row) -> bool:
    return str(entry.get("status")) == "refused" or str(entry.get("http")) in ("401", "403", "429")


def _answered(entry: Row) -> bool:
    return bool(entry.get("sha256")) or str(entry.get("status")) == "unchanged"


def blocked_hosts(index: Index, in_a_row: int) -> set[str]:
    """Hosts that have given up since they last answered: several refusals in a row, or marked so when first
    saved. A later answer from the host clears it; the refused addresses themselves are never asked again."""
    by_host: dict[str, list[Row]] = {}
    for url, entries in index.history.items():
        by_host.setdefault(host_of(url), []).extend(entries)
    out = set()
    for host, entries in by_host.items():
        streak = 0
        for entry in sorted(entries, key=lambda r: str(r.get("retrieved_at") or "")):
            if _GAVE_UP in str(entry.get("status")):
                streak = max(streak, in_a_row)
            elif _refused(entry):
                streak += 1
            elif _answered(entry):
                streak = 0
        if streak >= in_a_row:
            out.add(host)
    return out


def file_type(url: str, content_type: str | None = None) -> str:
    """The document type an address or its saved content type names, or ""."""
    suffix = Path(urlsplit(url).path).suffix.lower().removeprefix(".")
    if suffix in DOCUMENT_TYPES:
        return suffix
    said = (content_type or "").split(";")[0].removesuffix("(browser)").strip().lower()
    return CONTENT_TYPES.get(said, "")


def readable(url: str) -> bool:
    """A plain https address that is not a data service, a workbook or a never-fetched host."""
    if _SERVICE.search(url) or _WORKBOOK.search(url):
        return False
    try:
        normalise(url)
    except ScopeRefused:
        return False
    return not under(host_of(url), NEVER_HOSTS)


# ------------------------------------------------------------------------------------------------ the queue


@dataclass(frozen=True)
class Item:
    url: str
    kind: str  # "document" or "page"
    tier: int  # 0: a catalogued source depends on it; 1: a dated series; 2: the rest
    browser: bool = False
    sha256: str | None = None  # the edition held
    etag: str | None = None
    last_modified: str | None = None
    checked: str | None = None  # when this job last asked
    gone: bool = False


@dataclass(frozen=True)
class Plan:
    items: tuple[Item, ...]
    hosts: frozenset[str]
    left_out: Mapping[str, int]  # why addresses are not read -> how many
    sources: Mapping[str, tuple[str, ...]]  # address -> the catalogued sources that depend on it


def definitions(node: Any) -> list[str]:
    """Every address a contract names under authoritativeDefinitions, at any level."""
    out: list[str] = []
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key == "authoritativeDefinitions" and isinstance(value, list):
                out += [str(d["url"]) for d in value if isinstance(d, Mapping) and d.get("url")]
            else:
                out += definitions(value)
    elif isinstance(node, list):
        for value in node:
            out += definitions(value)
    return out


def dependencies(registry: Registry, urls: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """The catalogued sources each address belongs to: one of the source's own declared addresses, or a path one of
    its scope patterns allows."""
    declared: dict[str, set[str]] = {}
    for ds in registry:
        e = ds.entry
        for url in (e.source.api_url, e.source.landing_url, e.codebook_url, *definitions(ds.contract.raw)):
            declared.setdefault(url.rstrip("/"), set()).add(ds.id)
    scoped = [d for d in registry if d.entry.source.scope_paths]
    out = {}
    for url in urls:
        found = set(declared.get(url.rstrip("/"), ()))
        found |= {d.id for d in scoped if in_declared_scope(d.entry.source, url)}
        if found:
            out[url] = tuple(sorted(found))
    return out


def catalogued_hosts(registry: Registry) -> frozenset[str]:
    urls = []
    for ds in registry:
        e = ds.entry
        urls += [e.source.api_url, e.source.landing_url, e.codebook_url, e.licence.terms_url]
    return frozenset({host_of(u) for u in urls} - {""})


@dataclass(frozen=True)
class _Rules:
    """What decides whether an address is read."""

    settings: Settings
    person_level: set[str]
    blocked: set[str]
    catalogued: frozenset[str]

    def why_not(self, url: str, kind: str, is_page: bool, entries: Sequence[Row]) -> str | None:
        host = host_of(url)
        if url in self.person_level:
            return "marked person-level"
        if not is_page and kind not in self.settings.document_types:
            return "not a document or a linking page"
        if not readable(url):
            return "a data service, a workbook or a never-fetched host"
        if under(host, self.settings.skip_hosts) or host in self.blocked:
            return "a blocked host"
        named = host in self.catalogued or host in self.settings.publisher_hosts
        if not (named or is_government_host(host)):
            return "not a catalogued, government or named publisher host"
        return "refused before" if any(_refused(r) for r in entries) else None


def _item(url: str, is_page: bool, entries: Sequence[Row], depended: bool, browser_host: bool) -> Item:
    """One address with what its history says of it."""
    saved = [r for r in entries if r.get("sha256")]
    ours = [r for r in entries if r.get("ours") and r.get("status") != "found"]
    browser = browser_host or any(
        str(r.get("content_type", "")).endswith("(browser)") or r.get("kind") == "browser" for r in entries
    )
    last = saved[-1] if saved else {}
    return Item(
        url=url,
        kind="page" if is_page else "document",
        tier=0 if depended else 1 if _DATED.search(urlsplit(url).path) else 2,
        browser=browser and is_government_host(host_of(url)),
        sha256=last.get("sha256"),
        etag=last.get("etag"),
        last_modified=last.get("last_modified"),
        checked=str(ours[-1]["retrieved_at"]) if ours else None,
        gone=bool(ours) and ours[-1].get("status") == "gone",
    )


def plan(index: Index, settings: Settings, registry: Registry) -> Plan:
    """Every address this job may read, with what is known of it."""
    rules = _Rules(
        settings,
        index.person_level,
        blocked_hosts(index, settings.refusals_to_skip_host),
        catalogued_hosts(registry),
    )
    browser_hosts = {d.entry.source.host for d in registry if d.entry.source.browser}
    left: dict[str, int] = {}
    items: list[Item] = []
    wanted = {u for u in set(index.history) | index.pages if u}
    sources = dependencies(registry, wanted)
    for url in sorted(wanted):
        entries = index.history.get(url, [])
        saved = [r for r in entries if r.get("sha256")]
        kind = file_type(url, str(saved[-1].get("content_type") or "") if saved else index.listed.get(url))
        is_page = url in index.pages and not kind
        if why := rules.why_not(url, kind, is_page, entries):
            left[why] = left.get(why, 0) + 1
            continue
        items.append(_item(url, is_page, entries, url in sources, host_of(url) in browser_hosts))
    return Plan(tuple(items), frozenset(host_of(i.url) for i in items), left, sources)


def due(items: Iterable[Item], now: datetime, recheck_days: int) -> list[Item]:
    """What is due, in the order to take it: what has waited the most periods first (never checked before all), then
    the tier, then the oldest check. Nothing waits for ever behind a higher tier."""
    waiting: list[tuple[float, int, str, str, Item]] = []
    for item in items:
        periods = math.inf
        if item.checked is not None:
            periods = (now - datetime.fromisoformat(item.checked)) // timedelta(days=recheck_days)
            if periods < 1:
                continue
        waiting.append((-periods, item.tier, item.checked or "", item.url, item))
    return [w[-1] for w in sorted(waiting, key=lambda w: w[:-1])]


def pass_estimate(items: Sequence[Item], settings: Settings) -> dict[str, float]:
    """How long one full pass takes at the pace: the busiest host sets the least hours, and the per-run limits the
    least runs."""
    per_host: dict[str, int] = {}
    for item in items:
        per_host[host_of(item.url)] = per_host.get(host_of(item.url), 0) + 1
    busiest = max(per_host.values(), default=0)
    per_run = int(settings.max_run_minutes * 60 // MIN_INTERVAL_S)
    runs = max(math.ceil(len(items) / settings.max_requests_per_run), math.ceil(busiest / max(per_run, 1)))
    return {
        "addresses": len(items),
        "busiest_host": busiest,
        "least_hours": round(busiest * MIN_INTERVAL_S / 3600, 1),
        "least_runs": runs,
    }


# -------------------------------------------------------------------------------------------------- the run


def links(content: bytes, base: str, types: frozenset[str]) -> list[str]:
    """The document links of a page on its own host. A page too large to parse gives none."""
    try:
        root = parse_html(content)
    except PageTooLarge:
        return []
    out: dict[str, None] = {}
    for a in root.iter():
        if a.tag != "a" or not (href := a.attrs.get("href")):
            continue
        try:
            url = normalise(href, base)
        except ScopeRefused:
            continue
        if host_of(url) == host_of(base) and file_type(url) in types and readable(url):
            out[url] = None
    return list(out)


@dataclass
class Outcome:
    attempted: int = 0
    answered: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    changes: list[dict[str, Any]] = field(default_factory=list)
    repull: set[str] = field(default_factory=set)
    left_waiting: int = 0

    def count(self, what: str) -> None:
        self.counts[what] = self.counts.get(what, 0) + 1


def watch(
    planned: Plan,
    settings: Settings,
    store: editions.Editions,
    *,
    now: datetime,
    known_urls: Iterable[str] = (),
    reader: Callable[..., editions.Read] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Outcome:
    """Work through what is due until the run's request or time limit."""
    reader = reader or editions.read
    government = frozenset(h for h in planned.hosts if is_government_host(h))
    robots = editions.access_policy(
        planned.hosts, government, budget_s=settings.max_run_minutes * 60.0, sleep=sleep, clock=clock
    )
    queue = due(planned.items, now, settings.recheck_days)
    known = set(known_urls) | {i.url for i in planned.items}
    end = clock() + settings.max_run_minutes * 60.0
    last: dict[str, float] = {}
    out = Outcome()
    while queue and out.attempted < settings.max_requests_per_run and clock() < end:
        # The first address whose host may be asked now, else the one whose host is ready soonest.
        ready = [last.get(host_of(i.url), -math.inf) + MIN_INTERVAL_S for i in queue]
        at = next(
            (n for n, t in enumerate(ready) if t <= clock()), min(range(len(ready)), key=ready.__getitem__)
        )
        item = queue.pop(at)
        host = host_of(item.url)
        if host in robots.blocked:
            out.count("left after a refusal")
            continue
        out.attempted += 1
        got = reader(
            item.url, hosts=planned.hosts, robots=robots, browser=item.browser,
            etag=item.etag if item.sha256 else None,
            last_modified=item.last_modified if item.sha256 else None,
        )  # fmt: skip
        last[host] = clock()
        queue[:0] = _record(item, got, planned, store, out, known, settings, now)
        store.changes({"changes": out.changes, "repull": sorted(out.repull)})
    out.left_waiting = len(queue)
    return out


def _checked_answer(item: Item, got: editions.Read) -> editions.Read:
    """The answer, or a failure when what came back must not be taken as this address's content."""
    result = got.result
    if result is None:
        return got
    if result.final_url != item.url and not readable(result.final_url):
        return editions.Read("failed", reason="redirected to an address that is never read")
    if item.kind == "document":
        magic = _MAGIC.get(file_type(item.url, result.content_type))
        head = result.content[:1024]
        if (magic and magic not in head) or head.lstrip().lower().startswith((b"<!doctype", b"<html")):
            return editions.Read("failed", reason="a web page came back in place of the file")
    return got


def _change(item: Item, got: editions.Read) -> str | None:
    """What this answer changes about a known address, if anything."""
    if got.result is not None:
        if item.kind != "document" or got.result.sha256 == item.sha256:
            return None
        return "new edition" if item.sha256 else "new document"
    return "gone" if got.status == "gone" and item.sha256 and not item.gone else None


def _record(
    item: Item,
    got: editions.Read,
    planned: Plan,
    store: editions.Editions,
    out: Outcome,
    known: set[str],
    settings: Settings,
    now: datetime,
) -> list[Item]:
    """Log one answer and keep what is new; returns the documents a page newly links to."""
    got = _checked_answer(item, got)
    changed = _change(item, got)
    result = got.result
    if result is not None:
        stored = item.kind == "document" and store.keep(result)
        got = replace(got, status="saved" if stored else "unchanged")
    out.answered += got.status in ("saved", "unchanged")
    store.log(editions.row(item.url, got, now=now, kind=item.kind))
    out.count(got.status)
    if changed:
        sources = planned.sources.get(item.url, ())
        out.changes.append({"url": item.url, "change": changed, "sources": list(sources)})
        out.count(changed)
        out.repull |= set(sources) if changed != "gone" else set()
    if result is None or item.kind != "page":
        return []
    return _new_links(item, result, planned, store, out, known, settings, now)


def _new_links(
    page: Item,
    result: FetchResult,
    planned: Plan,
    store: editions.Editions,
    out: Outcome,
    known: set[str],
    settings: Settings,
    now: datetime,
) -> list[Item]:
    found: list[Item] = []
    for url in links(result.content, result.final_url, settings.document_types):
        if url in known:
            continue
        known.add(url)
        store.log({"url": url, "status": "found", "seen_in": page.url, "retrieved_at": now.isoformat()})
        out.repull |= set(planned.sources.get(page.url, ()))
        out.count("new link")
        found.append(Item(url, "document", page.tier, browser=page.browser))
    return found


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check saved documents for new editions")
    ap.add_argument("--index", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    now = datetime.now(UTC)
    with private_settings.quiet_logs():
        try:
            settings = parse_settings(private_settings.read(private_settings.DOCUMENT_WATCH).text)
            index = load_index(args.index)
        except private_settings.SettingsUnavailable as e:
            print(f"::error::{e}", file=sys.stderr)
            return private_settings.SETTINGS_FAILED
        except WatchError as e:
            print(f"::error::{e}", file=sys.stderr)
            return 1
        planned = plan(index, settings, load_registry())
        held = (str(r["sha256"]) for rs in index.history.values() for r in rs if r.get("sha256"))
        stamp = editions.run_stamp(now, os.environ.get("GITHUB_RUN_ID", ""))
        store = editions.Editions(args.out / "documents", stamp, held)
        estimate = pass_estimate(planned.items, settings)
        out = watch(planned, settings, store, now=now, known_urls=index.history)
    print(f"Full pass: {', '.join(f'{k} {v}' for k, v in estimate.items())}")
    print(f"Not read: {dict(sorted(planned.left_out.items()))}")
    print(f"Asked {out.attempted}, answered {out.answered}, waiting for a later run {out.left_waiting}")
    print(f"Outcomes: {dict(sorted(out.counts.items()))}; new files stored: {store.saved}")
    if out.repull:
        print(f"Catalogued sources to pull again: {', '.join(sorted(out.repull))}")
    if out.attempted and not out.answered:
        print("::error::nothing could be read: every request was refused or failed", file=sys.stderr)
        return 1
    return 0


def _quiet_crash(kind: type[BaseException], error: BaseException, _: Any) -> None:
    """An unexpected error's type and line only: its message could quote an address, and the log is public."""
    print(f"::error::the watch stopped on {private_settings.where(error)}", file=sys.stderr)


if __name__ == "__main__":
    sys.excepthook = _quiet_crash
    raise SystemExit(main())
