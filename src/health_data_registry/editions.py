"""Read one published file or page, keep each new edition by its sha256, and log what happened.

The shared core of the jobs that watch publisher documents: the saved-document watch (document_watch.py) and the
sources' own notes (source_notes.py). Nothing kept is ever replaced or removed: a file is written once, as
``raw/<sha256>``, and each run adds a log file of its own.

One request per call, through the repo's own fetchers and access policy (crawl.Robots): at least 10 s between
requests to a host, robots.txt as that policy reads it, conditional requests where the publisher sends validators.
A refusal (401, 403, 429 or a challenge page) is recorded with its reason, blocks the host for the rest of the run
and is never worked around.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from health_data_registry.access import atomic_write
from health_data_registry.browser_fetch import browser_fetch, is_blocked
from health_data_registry.crawl import MIN_INTERVAL_S, ROBOTS_TIMEOUT_S, Robots
from health_data_registry.fetch import MAX_REDIRECTS, FetchRefused, FetchResult, fetch
from health_data_registry.registry import is_government_host

if TYPE_CHECKING:
    from health_data_registry.registry import Dataset

log = logging.getLogger(__name__)

# Never fetched by these jobs, whatever a list or a catalog entry names.
NEVER_HOSTS: Final = ("who.int",)
REFUSAL_STATUSES: Final = frozenset({401, 403, 429})
GONE_STATUSES: Final = frozenset({404, 410})
MAX_BYTES: Final = 50_000_000

Row = dict[str, Any]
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


def not_the_file(kind: str, content: bytes) -> bool:
    """True when the bytes are a web page, or otherwise not a file of ``kind``. A kind with no known first bytes
    ("csv") is refused only as a web page; "" (no kind claimed) never."""
    if not kind:
        return False
    head = content[:1024]
    magic = _MAGIC.get(kind)
    return (magic is not None and magic not in head) or head.lstrip().lower().startswith(
        (b"<!doctype", b"<html")
    )


def definitions(node: Any, *, kinds: tuple[str, ...] = ()) -> list[str]:
    """Every address a contract names under authoritativeDefinitions, at any level; of the given types, if any."""
    out: list[str] = []
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key == "authoritativeDefinitions" and isinstance(value, list):
                out += [
                    str(d["url"])
                    for d in value
                    if isinstance(d, Mapping) and d.get("url") and (not kinds or d.get("type") in kinds)
                ]
            else:
                out += definitions(value, kinds=kinds)
    elif isinstance(node, list):
        for value in node:
            out += definitions(value, kinds=kinds)
    return out


def under(host: str, domains: Iterable[str]) -> bool:
    """True when ``host`` is one of ``domains`` or a host under one."""
    return any(host == d or host.endswith("." + d) for d in domains)


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


Gate = Callable[[str], str | None]  # why an address must not be requested, or None


class _Robots(Robots):
    """The access policy, with a redirected robots.txt followed one checked hop at a time: only to another
    robots.txt that the run may request."""

    gate: Gate | None = None

    def _may_follow(self, url: str) -> bool:
        return url.endswith("/robots.txt") and not (self.gate and self.gate(url))

    def _fetch_robots(self, host: str) -> tuple[int, bytes, float | None] | None:
        url = f"https://{host}/robots.txt"
        for _ in range(MAX_REDIRECTS + 1):
            try:
                r = fetch(url, allowed_hosts=self.hosts, timeout=ROBOTS_TIMEOUT_S, max_redirects=0)
            except FetchRefused as e:
                if e.code != "too_many_redirects" or not e.location:
                    return None if e.status is None else (e.status, b"", e.retry_after)
                if not self._may_follow(e.location):
                    return None
                url = e.location
                self.sleep(self.min_interval)
                continue
            return r.status, r.content, None
        return None


def access_policy(
    hosts: frozenset[str],
    datasets: Iterable[Dataset],
    *,
    budget_s: float,
    gate: Gate | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Robots:
    """The repo's access policy with every host paced. A catalogued source's host is a government host only when its
    entry says so, and keeps its ``min_interval_s``; any other host is judged by the reviewed government list."""
    declared: dict[str, bool] = {}
    intervals: dict[str, float] = {}
    for d in datasets:
        s = d.entry.source
        declared[s.host] = declared.get(s.host, False) or s.government_host
        if s.min_interval_s is not None:
            intervals[s.host] = max(intervals.get(s.host, 0.0), s.min_interval_s)
    policy = _Robots(
        hosts,
        government_hosts=frozenset(h for h in hosts if declared.get(h, is_government_host(h))),
        paced_hosts=hosts,
        min_interval_s=MIN_INTERVAL_S,
        source_intervals=intervals,
        budget_s=budget_s,
        sleep=sleep,
        clock=clock,
    )
    policy.gate = gate
    return policy


@dataclass(frozen=True)
class Net:
    """How a run reaches publishers and tells the time; tests pass their own."""

    reader: Callable[..., Read] | None = None  # None: read, below
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Read:
    """What one address came to. ``status``: ok (bytes came back), unchanged (the publisher said so), refused (by
    the publisher), robots (not asked, or not asked further, because of robots.txt), skipped (nothing was
    requested), gone or failed."""

    status: str
    result: FetchResult | None = None
    http: int | None = None
    reason: str = ""
    overridden: bool = False  # a government host's robots.txt disallow was overridden


@dataclass(frozen=True)
class _Ask:
    """How one address is asked for."""

    hosts: frozenset[str]
    robots: Robots
    browser: bool
    gate: Gate | None
    headers: Mapping[str, str]
    fetcher: Callable[..., FetchResult]
    browser_fetcher: Callable[..., Any]

    def why_not(self, url: str) -> str | None:
        host = host_of(url)
        if under(host, NEVER_HOSTS):
            return "a host that is never fetched"
        if why := self.gate(url) if self.gate else None:
            return why
        if host not in self.hosts:
            return "a host this run does not read"
        return "its host refused earlier in this run" if host in self.robots.blocked else None

    def send(self, url: str, *, first: bool) -> FetchResult:
        """One request. The plain fetcher follows no redirect itself; the browser reaches its page's host only."""
        if self.browser:

            def allow(u: str) -> bool:
                return not (self.gate and self.gate(u)) and self.robots.allowed(u)

            got: FetchResult = self.browser_fetcher(
                url, allowed_hosts=self.hosts, max_bytes=MAX_BYTES, allow=allow, only_host=True
            ).page
            return got
        headers = dict(self.headers) if first else {}
        return self.fetcher(
            url, allowed_hosts=self.hosts, max_bytes=MAX_BYTES, headers=headers, max_redirects=0
        )


def read(
    url: str,
    *,
    hosts: frozenset[str],
    robots: Robots,
    browser: bool = False,
    gate: Gate | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    fetcher: Callable[..., FetchResult] = fetch,
    browser_fetcher: Callable[..., Any] = browser_fetch,
) -> Read:
    """Read one address. Every request made for it, each redirect hop included, first passes the never-read hosts,
    ``gate``, the run's hosts, its host blocks, robots.txt and the pace."""
    headers = {k: v for k, v in (("If-None-Match", etag), ("If-Modified-Since", last_modified)) if v}
    ask = _Ask(hosts, robots, browser, gate, headers, fetcher, browser_fetcher)
    target, overridden = url, False
    for hop in range(MAX_REDIRECTS + 1):
        if why := ask.why_not(target):
            if hop == 0:
                return Read("skipped", reason=why)
            return Read("failed", reason=f"redirected to an address that is not read: {why}")
        got, location = _hop(ask, target, first=hop == 0)
        overridden = overridden or got.overridden
        if location is None:
            if got.result is not None and ask.why_not(got.result.final_url):
                return Read(
                    "failed", reason="redirected to an address that is not read", overridden=overridden
                )
            return replace(got, overridden=overridden)
        target = location
    return Read("failed", reason="too many redirects", overridden=overridden)


def _hop(ask: _Ask, url: str, *, first: bool) -> tuple[Read, str | None]:
    """One paced request: what it came to, or where it redirects to."""
    host = host_of(url)
    try:
        overridden = ask.robots.wait_turn(url)
    except FetchRefused as e:
        kind = "robots" if e.code in ("robots_disallowed", "blocked") else "skipped"
        return Read(kind, reason="robots.txt asks automated tools not to read it, or couldn't be had"), None
    try:
        result = ask.send(url, first=first)
    except FetchRefused as e:
        if e.code == "too_many_redirects" and e.location:
            return Read("failed", overridden=overridden), e.location
        return replace(_refusal(e, host, ask.robots), overridden=overridden), None
    except Exception as e:
        # Anything else a fetcher raises (a browser that won't start) is this address's failure, not the run's.
        log.debug("a page could not be read", exc_info=True)
        return Read("failed", reason=type(e).__name__, overridden=overridden), None
    if is_blocked(result.status, result.content):
        ask.robots.block(host, result.status)
        return Read("refused", http=result.status, reason="the publisher served a challenge page"), None
    return Read("ok", result, http=result.status, overridden=overridden), None


def _refusal(e: FetchRefused, host: str, robots: Robots) -> Read:
    """What a refused request came to; a publisher's refusal also blocks its host for the rest of the run."""
    if e.status == 304:
        return Read("unchanged", http=304)
    if e.status in REFUSAL_STATUSES or e.code == "blocked":
        robots.block(host, e.status)
        return Read("refused", http=e.status, reason=f"the publisher refused ({e.status or e.code})")
    if e.status in GONE_STATUSES:
        return Read("gone", http=e.status)
    return Read("failed", http=e.status, reason=e.code)


def row(url: str, got: Read, *, now: datetime, **extra: Any) -> Row:
    """The log row of one request."""
    r = got.result
    out: Row = {
        "url": url,
        "retrieved_at": (r.retrieved_at if r else now).astimezone(UTC).isoformat(timespec="seconds"),
        "status": got.status,
    }
    if got.http is not None:
        out["http"] = got.http
    if got.reason:
        out["reason"] = got.reason
    if got.overridden:
        out["robots_overridden"] = True
    if r is not None:
        out |= {"sha256": r.sha256, "bytes": len(r.content), "content_type": r.content_type}
        named = (("etag", r.etag), ("last_modified", r.last_modified), ("final_url", r.final_url))
        out |= {k: v for k, v in named if v}
    return out | extra


def rows(paths: Iterable[Path]) -> list[Row]:
    """Every row of the given ndjson logs, oldest first. A line cut short (a run that was stopped) is left out."""
    out: list[Row] = []
    for path in paths:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                got = json.loads(line)
            except ValueError:
                continue
            if isinstance(got, dict) and isinstance(got.get("url"), str):
                out.append(got)
    return sorted(out, key=lambda r: str(r.get("retrieved_at") or ""))


class Editions:
    """What one run adds, under ``out``: ``raw/<sha256>`` for each edition not held before, ``log/<run>.ndjson``
    (appended as the run goes, so a stopped run keeps what it did) and ``changes/<run>.json``."""

    def __init__(self, out: Path, run: str, known: Iterable[str]) -> None:
        self.out, self.run = out, run
        self.known = set(known)
        self.saved = 0

    def keep(self, result: FetchResult) -> bool:
        """Store the bytes when their sha256 is new; True when stored."""
        digest = hashlib.sha256(result.content).hexdigest()
        if digest in self.known:
            return False
        path = self.out / "raw" / digest
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(result.content)
        tmp.replace(path)
        self.known.add(digest)
        self.saved += 1
        return True

    def log(self, entry: Mapping[str, Any]) -> None:
        path = self.out / "log" / f"{self.run}.ndjson"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(entry), sort_keys=True) + "\n")

    def changes(self, doc: Mapping[str, Any]) -> None:
        atomic_write(
            self.out / "changes" / f"{self.run}.json", json.dumps(dict(doc), indent=1, sort_keys=True)
        )


def run_stamp(now: datetime, run_id: str = "") -> str:
    """A name no earlier run used: the time to the second, and the workflow's run id when there is one."""
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H%M%SZ")
    return f"{stamp}-{run_id}" if run_id else stamp
