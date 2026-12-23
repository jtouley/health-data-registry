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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from health_data_registry.access import atomic_write
from health_data_registry.browser_fetch import browser_fetch, is_blocked
from health_data_registry.crawl import MIN_INTERVAL_S, Robots
from health_data_registry.fetch import FetchRefused, FetchResult, fetch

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


def access_policy(
    hosts: frozenset[str],
    government: frozenset[str],
    *,
    budget_s: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Robots:
    """The repo's access policy with every host paced."""
    return Robots(
        hosts,
        government_hosts=government,
        paced_hosts=hosts,
        min_interval_s=MIN_INTERVAL_S,
        budget_s=budget_s,
        sleep=sleep,
        clock=clock,
    )


@dataclass(frozen=True)
class Net:
    """How a run reaches publishers and tells the time; tests pass their own."""

    reader: Callable[..., Read] | None = None  # None: read, below
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Read:
    """What one request came to. ``status``: ok (bytes came back), unchanged (the publisher said so), refused,
    gone or failed."""

    status: str
    result: FetchResult | None = None
    http: int | None = None
    reason: str = ""


def read(
    url: str,
    *,
    hosts: frozenset[str],
    robots: Robots,
    browser: bool = False,
    etag: str | None = None,
    last_modified: str | None = None,
    fetcher: Callable[..., FetchResult] = fetch,
    browser_fetcher: Callable[..., Any] = browser_fetch,
) -> Read:
    """One paced request for ``url``."""
    host = host_of(url)
    if under(host, NEVER_HOSTS):
        return Read("refused", reason="a host that is never fetched")
    headers = {k: v for k, v in (("If-None-Match", etag), ("If-Modified-Since", last_modified)) if v}
    try:
        robots.wait_turn(url)
        if browser:
            result = browser_fetcher(url, allowed_hosts=hosts, max_bytes=MAX_BYTES, allow=robots.allowed).page
        else:
            result = fetcher(url, allowed_hosts=hosts, max_bytes=MAX_BYTES, headers=headers)
    except FetchRefused as e:
        return _refusal(e, host, robots)
    except Exception as e:
        # Anything else a fetcher raises (a browser that won't start) is this address's failure, not the run's.
        log.debug("a page could not be read", exc_info=True)
        return Read("failed", reason=type(e).__name__)
    if is_blocked(result.status, result.content):
        robots.block(host, result.status)
        return Read("refused", http=result.status, reason="the publisher served a challenge page")
    return Read("ok", result, http=result.status)


def _refusal(e: FetchRefused, host: str, robots: Robots) -> Read:
    """What a refused request came to; a publisher's refusal also blocks its host for the rest of the run."""
    if e.status == 304:
        return Read("unchanged", http=304)
    if e.status in REFUSAL_STATUSES or e.code == "blocked":
        robots.block(host, e.status)
        return Read("refused", http=e.status, reason=f"the publisher refused ({e.status or e.code})")
    if e.code == "robots_disallowed":
        return Read("refused", reason="robots.txt asks automated tools not to read it")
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
