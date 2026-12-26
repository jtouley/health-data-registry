"""Fetch one catalogued source from its publisher into a lake: every attempt logged, raw bytes kept, one snapshot.

Used by `health-data-registry refresh` / `fetch` (the maintainers' lake) and by the server for sources whose
nothing else: a source whose licence forbids redistribution (WHO GHO) is never written to the public lake; the
server answers from its privately saved tables (kept_live.py) or reads it live (live.py).
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import logging
import os
import random
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from health_data_registry import checkpoint
from health_data_registry.access import CONDITIONAL, NotModified
from health_data_registry.registry import Dataset, Registry, Source, is_government_host

if TYPE_CHECKING:
    from health_data_registry.adapters import AdapterType, Page
    from health_data_registry.browser_fetch import BrowserResult, PagePicture
    from health_data_registry.fetch import FetchRefused, FetchResult
    from health_data_registry.landing import Landing

from health_data_registry.quality import PersonLevelFlagged
from health_data_registry.store import (
    PAGES_SCRATCH,
    FetchLog,
    Manifest,
    RawFetch,
    build_snapshot,
    latest_snapshot,
    refuse_method_keys,
    sha256_file,
    verify_raw,
    write_ndjson,
    write_raw,
)

logger = logging.getLogger(__name__)

RETRIES = 4
# Answers that mean "ask again shortly", for a declared POST (False) and a plain read (True): a gateway's 502 or 504
# can follow the publisher's receipt of a POST, so only a plain read is sent again after one.
BUSY = {False: frozenset({503}), True: frozenset({502, 503, 504})}
# Server failures after which a declared POST may already have been received, so it is never sent again.
POST_UNSURE = frozenset({500, 502, 504})
# Failures without a status that are tried again, and the tries each gets in all. A dashboard that opened without its
# data is opened once more: the next load usually has them.
AGAIN = {"timeout": RETRIES, "connect_failed": RETRIES, "no_data": 2}
FETCH_TIMEOUT_S = 180.0
CHALLENGE_BYTES = 200_000  # how much of a web page is searched for an edge network's challenge
ROBOTS_TIMEOUT_S = 30.0
# The most a run will wait in total to honour publishers' robots.txt crawl delays; a robots.txt asking for
# more than that is refused in plain words rather than stalling a refresh or a clinician's question.
CRAWL_DELAY_BUDGET_S = 240.0
ROBOTS_AGENT = "health-data-registry"
# The least time between two page loads on a host the access policy targets (a government host, or a host read
# with the browser): the maintainer's access policy. Other hosts keep only their robots.txt crawl delay.
MIN_INTERVAL_S = 10.0
# A host's answer that means it refuses this client: a block, final for the rest of the run. The one exception
# (owner decision, 25 Nov 2026): such an answer to a government host's robots.txt is overridden (Robots).
BLOCK_STATUSES = frozenset({401, 403})
# "Too many requests" (owner decision, 25 Nov 2026): on every host, government or not, a 429 is backed off and
# asked again (its Retry-After when given, else exponential back-off with jitter, never sooner than the host's
# pace), at most RATE_LIMIT_TRIES times; only then does the host count as blocked for the run, with its status.
# A file refused to the browser is the exception: any refusal of it, a 429 included, is final (FetchRefused.final).
RATE_LIMITED = 429
RATE_LIMIT_TRIES = 5
# The longest single wait a fetch makes for a busy publisher (a 429's or 503's Retry-After, or a back-off); a longer
# one stops the fetch in plain words so it can be asked again later.
MAX_RETRY_AFTER_S = 300.0


def _keep_unsure_post(refusal: FetchRefused, request: int | None) -> None:
    """A declared POST the publisher may have received is final, so nothing sends its body again (retries.py)."""
    if request is not None and refusal.code == "http_error" and refusal.status in POST_UNSURE:
        refusal.final = True


def _log_code(refusal: Exception) -> str:
    """The code a fetch-log row carries: a refusal's own, and ``timeout`` for a call that ran out of time."""
    from health_data_registry import deadline

    if isinstance(refusal, deadline.DeadlineExceeded):
        return "timeout"
    return str(getattr(refusal, "code", ""))


def _after_failure(
    e: FetchRefused, *, limited: int, slow: int, floor: float, plain: bool, jitter: Callable[[float], float],
    longest: float, busy: Callable[[float], str], host: str,
) -> float | FetchRefused | TimeoutError:  # fmt: skip
    """What follows a failed attempt: the seconds to wait before asking again, or the refusal that ends the fetch.
    ``limited`` and ``slow`` count the attempts so far that got a 429, and that failed any other way.

    Owner decision, 25 Nov 2026: a 429 is backed off and asked again on every host; the host is blocked for the run
    only after RATE_LIMIT_TRIES of them. A slow, busy or briefly unreachable publisher is retried, never sooner
    than the pace allows; a refused URL or host, and a block, never are.
    """
    from health_data_registry import deadline
    from health_data_registry.fetch import FetchRefused

    if not _backed_off(e):
        wait = _retry_wait(e, slow, floor=floor, plain=plain)
    elif limited < _rate_limit_tries():
        wait = backoff(limited - 1, e.retry_after, floor=floor, jitter=jitter)
    else:
        return FetchRefused(
            "blocked",
            f"{host} kept answering that it had too many requests (status 429) after {_rate_limit_tries()} tries "
            "with back-off, so nothing more is fetched from it in this run. This is recorded and not worked "
            "around.",
            status=e.status,
        )
    left = deadline.remaining()
    if wait is None:
        return deadline.DeadlineExceeded() if e.code == "timeout" and left is not None and left <= 0 else e
    if wait > longest:
        return FetchRefused("rate_limited", busy(wait), status=e.status, retry_after=wait)
    if left is not None and left <= wait:
        return deadline.DeadlineExceeded()
    return float(wait)


def _retry_wait(e: FetchRefused, slow: int, *, floor: float, plain: bool) -> float | None:
    """The seconds to wait before asking again after a failure that isn't a 429; None when it isn't asked again."""
    again = e.code == "http_error" and e.status in BUSY[plain]
    if e.final or not (again or e.code in AGAIN) or slow >= AGAIN.get(e.code, RETRIES):
        return None
    wait = float(floor * 2 ** (slow - 1)) if floor else 2.0**slow
    return max(wait, e.retry_after) if again and e.retry_after is not None else wait


def _keep_timed_out_post(refusal: FetchRefused, request: int | None, source: Source | None) -> None:
    """A declared POST our own read timeout cut off is final when its type never sends one again (the publisher may
    still be working on it), so nothing sends its body again, retries.py included. One that timed out while
    connecting never reached the publisher, so it is retried like any other."""
    from health_data_registry.adapters import TYPES

    if request is None or source is None or refusal.code != "timeout" or not refusal.sent:
        return
    if not TYPES[source.kind].resends_timed_out_request:
        refusal.final = True


def _too_slow(refusal: FetchRefused, request: int | None) -> bool:
    """A declared request that was given up on: by the publisher's own gateway (504), or by our read timeout on a
    type that never sends it again."""
    if request is None:
        return False
    gateway = refusal.code == "http_error" and refusal.status == GATEWAY_TIMEOUT
    return gateway or (refusal.code == "timeout" and refusal.final)


def _refuse_challenge(got: FetchResult, host: str) -> None:
    """A web page an edge network sends in place of the publisher's ("Access Denied", "Just a moment") is a block,
    status 200 included (ADR 0013): the host isn't asked again in this run, and nothing is read from the page."""
    from health_data_registry.browser_fetch import is_blocked
    from health_data_registry.fetch import FetchRefused

    if got.status != 200:
        return  # any other status is judged by itself (_get)
    head = got.content[:CHALLENGE_BYTES]
    if got.path is not None:
        with got.path.open("rb") as fh:
            head = fh.read(CHALLENGE_BYTES)
    if head.lstrip().startswith(b"<") and is_blocked(got.status, head):
        raise FetchRefused(
            "blocked",
            f"{host} showed this program a challenge page, so nothing more is fetched from it in this run. This is "
            "recorded and not worked around.",
            status=got.status,
        )


def _backed_off(refusal: FetchRefused) -> bool:
    """Whether a refusal is asked again after a wait: a 429, unless the browser was refused a file."""
    return refusal.status == RATE_LIMITED and not refusal.final


def backoff(
    attempt: int,
    retry_after: float | None,
    *,
    floor: float = 0.0,
    jitter: Callable[[float], float] = lambda base: random.uniform(0.0, base / 2),  # noqa: S311 - not crypto
) -> float:
    """How long to wait before asking a busy host again: its Retry-After when given, else 2, 4, 8 ... seconds plus
    up to half as much jitter; never less than ``floor`` (the host's pace)."""
    if retry_after is not None:
        return max(retry_after, floor)
    base = float(2 ** (attempt + 1))
    return max(base + jitter(base), floor)


Getter = Callable[[str], RawFetch]
# Set while a private-store job reads (ingest.py): called with a host that refuses this program, so later jobs leave
# it alone too. In such a run a 429 is backed off once; if it comes again, or asks for a longer wait than a run
# makes, the host is left for the rest of the run and until the next day (access.record_stop).
REFUSALS: ContextVar[Callable[[str, int | None], None] | None] = ContextVar("refusals", default=None)
# The path of the answer that carries a Tableau view's data (the tableau type declares it as browser_capture).
TABLEAU_DATA = "/bootstrapSession/"


def _rate_limit_tries() -> int:
    """How often a 429 is asked in all: twice in a private-store job, else RATE_LIMIT_TRIES times."""
    return 2 if REFUSALS.get() is not None else RATE_LIMIT_TRIES


def _stops_at(status: int | None) -> bool:
    """Whether this status is a refusal here even where the government-host policy reads past a refused robots.txt."""
    return status == RATE_LIMITED and REFUSALS.get() is not None


def _tell_refusal(host: str, status: int | None) -> None:
    if (told := REFUSALS.get()) is not None:
        told(host, status)


def _as_block(e: FetchRefused, host: str) -> FetchRefused:
    """A failed attempt as the access policy reads it: a 401 or 403 is a block (fetch.py calls it an http_error)."""
    from health_data_registry.fetch import FetchRefused

    if e.status in BLOCK_STATUSES and e.code != "blocked":
        return FetchRefused(
            "blocked",
            f"{host} refused this program's request (status {e.status}), so nothing more is fetched from it in this "
            "run. This is recorded and not worked around.",
            status=e.status,
        )
    return e


def _bearer(kind: AdapterType | None, host: str) -> dict[str, str]:
    """The key header of a type that declares one, for its own host alone; nothing when the variable is unset, so a
    job that needs the key says so itself. The fetcher sends headers only to the host asked and follows no
    redirect for such a type."""
    if kind is None or kind.bearer is None or host != kind.bearer[0]:
        return {}
    key = os.environ.get(kind.bearer[1], "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def _with_validators(headers: dict[str, str]) -> dict[str, str]:
    return headers | (CONDITIONAL.get() or {})


def _or_unchanged(send: Callable[[], FetchResult]) -> FetchResult:
    """What ``send`` got; a 304 to a conditional request means the saved copy stands, which is no failure."""
    from health_data_registry.fetch import FetchRefused

    try:
        return send()
    except FetchRefused as e:
        if e.status == 304 and CONDITIONAL.get():
            raise NotModified from e
        raise


def _asked_again(status: int, tries: int) -> str:
    return f", after {tries} tries with back-off" if status == RATE_LIMITED and tries > 1 else ""


class LiveOnly(ValueError):
    """The source's terms forbid publishing a copy, so it is never refreshed into the public lake."""


class PrivateTier(LiveOnly):
    """The source is kept in its own private store, built by its own command (e.g. harvest-doi)."""


class Robots:
    """Each publisher host's robots.txt, read once per run, the pace of page loads, and the hosts that blocked us.

    Access policy (the maintainer's decision, recorded in the catalog as ``source.government_host`` and accepted
    only for hosts on registry's reviewed list of government suffixes and domains):

    - A host the policy targets (a government host, or one read with the browser, ``paced_hosts``): at least
      ``min_interval_s`` (10 s) between two page loads, or the host's robots.txt crawl delay when that is longer.
      The pace is per page load: a browser load's own scripts and data request follow the page within the load.
      Fetching robots.txt counts as a request, so the first page waits its turn after it. Our own floor is not
      charged to ``budget_s``; only the extra a crawl delay asks for is.
    - Every other host: its robots.txt crawl delay, if any, charged to ``budget_s``.
    - A host that is not a government host: a path its robots.txt disallows is never fetched, by fetch.py or by
      the browser (``allowed`` is checked on each of the page's own requests).
    - A government host: a robots.txt disallow does not stop the fetch; it is logged, kept in ``overridden``,
      and the caller records it in the fetch log and the manifest. Everything else still applies.
    - A block is final: a 401 or 403 on a page, on every host, or on robots.txt, on a host that is not a
      government host, puts the host in ``blocked``, and nothing more is asked of it for the rest of the run.
    - A 429 (owner decision, 25 Nov 2026), on every host: backed off and asked again (Retry-After, else
      exponential back-off with jitter, never sooner than the host's pace), up to RATE_LIMIT_TRIES times; only a
      429 that persists counts as a refusal, handled as a 401 or 403 is.
    - A government host's robots.txt answered with 401, 403 or 429 (owner decision, 25 Nov 2026) is handled like
      a disallow under the government-host policy: the crawl goes on with the honest user agent at the host's
      pace (at least ``min_interval_s``), and ``robots_overrides`` records "robots_overridden (robots.txt
      <status>)" for the fetch log and the manifest. A block on one of its pages is never overridden.
    - ``api_intervals``: a per-host floor from an API's own published rate limit (e.g. Crossref's public pool,
      one list query a second), charged to ``budget_s`` like a crawl delay.

    A robots.txt that can't be found (404 and other 4xx) allows everything, as the standard says (RFC 9309); one
    that can't be read (a timeout, a 5xx) is retried on the next fetch and nothing is assumed until then except
    that the fetch itself goes ahead.
    """

    def __init__(
        self,
        hosts: frozenset[str],
        *,
        government_hosts: frozenset[str] = frozenset(),
        paced_hosts: frozenset[str] = frozenset(),
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        budget_s: float = CRAWL_DELAY_BUDGET_S,
        min_interval_s: float = MIN_INTERVAL_S,
        api_intervals: Mapping[str, float] | None = None,
        jitter: Callable[[float], float] | None = None,
        source_intervals: Mapping[str, float] | None = None,
        stop_on_refused_robots: bool = False,
    ) -> None:
        self.jitter = jitter
        # A source's own min_interval_s, per host (the slowest source on a host wins): it only ever adds to the wait.
        self.source_intervals = dict(source_intervals or {})
        # ADR 0013's stop rule, still in force for the sitemap job until that record is amended: a refused robots.txt
        # stops the host even on a government host. Every other crawl overrides it there (owner decision).
        self.stop_on_refused_robots = stop_on_refused_robots
        self.read_at: dict[str, float] = {}
        self.hosts, self.sleep, self.clock, self.budget = hosts, sleep, clock, budget_s
        self.api_intervals = dict(api_intervals or {})
        # Checked here too, not only in the catalog model: robots.txt is switched off only for a listed host.
        self.government = frozenset(h.lower() for h in government_hosts if is_government_host(h))
        self.paced = self.government | frozenset(h.lower() for h in paced_hosts)
        self.min_interval = min_interval_s
        self.rules: dict[str, RobotFileParser] = {}
        self.last: dict[str, float] = {}
        self.waited = 0.0
        # The crawl-delay budget is checked and charged under one lock: live reads of several hosts run on several
        # threads (query.Engine.prefetched_live), and the budget is the process's, not one host's.
        self._waited_lock = threading.Lock()
        self.overridden: list[str] = []
        self.robots_overrides: list[str] = []  # government hosts whose refused robots.txt was overridden
        # Government hosts whose robots.txt was refused (401, 403 or 429) and read as allowing everything: a declared
        # POST never takes that override either (ADR 0021 section 3).
        self.robots_refused: dict[str, int] = {}
        self.blocked: set[str] = set()

    def block(self, host: str, status: int | None) -> None:
        """Remember that ``host`` refused this client: nothing more is asked of it in this run."""
        if host not in self.blocked:
            logger.warning(
                "%s blocked this client (status %s); nothing more is fetched from it", host, status
            )
        self.blocked.add(host)
        _tell_refusal(host, status)

    def _refuse_if_blocked(self, host: str) -> None:
        from health_data_registry.fetch import FetchRefused

        if host in self.blocked:
            raise FetchRefused(
                "blocked",
                f"{host} refused this program's requests earlier in this run, so it is not asked again. This is "
                "recorded and not worked around.",
            )

    def _fetch_robots(self, host: str) -> tuple[int, bytes, float | None] | None:
        """One request for ``host``'s robots.txt: (status, body, Retry-After), or None when it can't be read now."""
        from health_data_registry import deadline
        from health_data_registry.fetch import FetchRefused, fetch

        try:
            r = fetch(
                f"https://{host}/robots.txt", allowed_hosts=self.hosts, timeout=deadline.cap(ROBOTS_TIMEOUT_S)
            )
        except FetchRefused as e:
            if e.status is None:
                return None  # can't be read now: asked again on the next fetch
            return e.status, b"", e.retry_after
        return r.status, r.content, None

    def _reads_past(self, host: str, status: int) -> bool:
        """Whether a refused robots.txt is read as allowing everything: the government-host policy, where it holds."""
        return host in self.government and not (self.stop_on_refused_robots or _stops_at(status))

    def _rules(self, host: str) -> RobotFileParser | None:
        from health_data_registry import deadline
        from health_data_registry.access import ROBOTS_MAX_AGE_S
        from health_data_registry.fetch import FetchRefused

        if host in self.rules and self.clock() - self.read_at.get(host, self.clock()) < ROBOTS_MAX_AGE_S:
            return self.rules[host]  # a robots.txt is used for at most 24 hours (RFC 9309, 2.4)
        rp = RobotFileParser()
        tries = 1 if self.stop_on_refused_robots else _rate_limit_tries()
        for attempt in range(tries):
            try:
                got = self._fetch_robots(host)
            finally:
                # robots.txt was a request too: the page waits its turn after it
                self.last[host] = self.clock()
            if got is None:
                return None
            status, body, retry_after = got
            if status != RATE_LIMITED or attempt == tries - 1:
                break
            floor = self.min_interval if host in self.paced else 0.0
            wait = (
                backoff(attempt, retry_after, floor=floor)
                if self.jitter is None
                else backoff(attempt, retry_after, floor=floor, jitter=self.jitter)
            )
            if wait > MAX_RETRY_AFTER_S:
                break  # longer than any wait we make: handled below like an exhausted 429
            left = deadline.remaining()
            if left is not None and left <= wait:
                raise deadline.DeadlineExceeded()  # a hosted call never waits past its deadline
            logger.info("robots.txt at %s answered 429; asking again in %.0f s", host, wait)
            self.sleep(wait)
        blocking = status in BLOCK_STATUSES or status == RATE_LIMITED
        if blocking and self._reads_past(host, status):
            # Owner decision, 25 Nov 2026: on a government host this is handled like a disallow under the
            # government-host policy, not a block. The host is paced (it is in ``paced``); the override is recorded.
            logger.info("robots.txt at %s answered %s; read under the government-host policy", host, status)
            self.robots_overrides.append(
                f"robots_overridden (robots.txt {status}): {host} refused its robots.txt; read under the "
                f"government-host policy, at least {self.min_interval:g} s between requests"
            )
            self.robots_refused[host] = status
            rp.parse([])
        elif blocking:
            self.block(host, status)
            raise FetchRefused(
                "blocked",
                f"{host} refused this program's request for its robots.txt (status {status}"
                + _asked_again(status, tries)
                + "), so nothing is fetched from it in this run. This is recorded and not worked around.",
                status=status,
            )
        elif status == 200:
            self.robots_refused.pop(host, None)
            rp.parse(body.decode("utf-8", "replace").splitlines())
        elif 400 <= status < 500:
            self.robots_refused.pop(host, None)  # no robots.txt (e.g. 404): no rules, nothing refused
            rp.parse([])
        else:
            return None
        self.rules[host] = rp
        self.read_at[host] = self.clock()
        return rp

    def _delays(self, host: str, rp: RobotFileParser | None) -> tuple[float, float]:
        """(our own floor for the host, the whole wait between two of its requests)."""
        from health_data_registry.access import pace_s, pace_scale

        ours = max(self.min_interval if host in self.paced else 0.0, self.source_intervals.get(host, 0.0))
        rate = rp.request_rate(ROBOTS_AGENT) if rp is not None else None
        delay = pace_s(
            floor=ours,
            crawl_delay=float((rp.crawl_delay(ROBOTS_AGENT) if rp is not None else None) or 0),
            request_rate=(rate.requests, rate.seconds) if rate is not None else None,
            api_interval=self.api_intervals.get(host),
            source_min=None,
        )
        return ours * pace_scale(), delay

    def pace_for(self, host: str) -> float:
        """The wait between two requests to ``host`` this policy enforces, from what it has read so far."""
        return self._delays(host, self.rules.get(host))[1]

    def read_robots(self, host: str) -> bool:
        """Read ``host``'s robots.txt now, as the next request to it would (one request, after which the next page
        waits its turn), unless a copy under a day old is held, so ``pace_for`` counts its Crawl-delay before a
        live read is budgeted. True when its rules are known; False when it can't be read now (it is asked for again
        before the next page). A blocked host, or one whose robots.txt refuses this client, is refused here."""
        self._refuse_if_blocked(host)
        return self._rules(host) is not None

    def allowed(self, url: str) -> bool:
        """May the browser make this request? A blocked host never; a government host yes; else its robots.txt."""
        from health_data_registry.fetch import FetchRefused

        host = (urlsplit(url).hostname or "").lower()
        if host in self.blocked:
            return False
        if host in self.government:
            return True
        try:
            rp = self._rules(host)
        except FetchRefused:
            return False
        return rp is None or rp.can_fetch(ROBOTS_AGENT, url)

    def wait_turn(self, url: str, *, override: bool = True) -> bool:
        """Refuse a blocked host, or a path robots.txt disallows (not on a government host, unless ``override`` is
        False: a declared POST never takes it); then wait out the host's pace, within the budget. Returns True when
        robots.txt disallowed the path and the government-host policy overrode it.
        """
        from health_data_registry import deadline
        from health_data_registry.access import pace_scale
        from health_data_registry.fetch import FetchRefused

        host = (urlsplit(url).hostname or "").lower()
        self._refuse_if_blocked(host)
        rp = self._rules(host)
        overridden = False
        if not override and host in self.robots_refused:
            raise FetchRefused(
                "robots_disallowed",
                f"The publisher at {host} refused this program's request for its robots.txt (status "
                f"{self.robots_refused[host]}), so whether it allows automated tools here is unknown and this "
                "address was not read.",
            )
        if rp is not None and not rp.can_fetch(ROBOTS_AGENT, url):
            if host not in self.government or not override:
                raise FetchRefused(
                    "robots_disallowed",
                    f"The publisher's robots.txt at {host} asks automated tools not to read this address, so it "
                    "was not fetched.",
                )
            logger.info("robots.txt at %s disallows %s; fetched under the government-host policy", host, url)
            self.overridden.append(url)
            overridden = True
        floor, delay = self._delays(host, rp)
        if host in self.last and delay > 0:
            now = self.clock()
            due = self.last[host] + delay - now
            if due > 0:
                left = deadline.remaining()
                if left is not None and left <= due:  # inside a hosted call: never sleep past its deadline
                    raise deadline.DeadlineExceeded()
                ours = max(0.0, self.last[host] + floor - now)
                charged = (
                    due - ours
                ) / pace_scale()  # the budget counts one crawler's waits (HDR_PACE_SCALE)
                with self._waited_lock:
                    if self.waited + charged > self.budget:
                        raise FetchRefused(
                            "crawl_delay_budget",
                            f"The publisher's robots.txt at {host} asks for {delay:g} seconds between requests, "
                            "more than this run may wait in total, so the rest was not fetched. Try again later.",
                        )
                    self.waited += charged
                self.sleep(due)
        self.last[host] = self.clock()
        return overridden


def policy_for(registry: Registry, *, sleep: Callable[[float], None] = time.sleep) -> Robots:
    """A new access policy for the registry's hosts: its government hosts and its browser hosts are paced."""
    intervals: dict[str, float] = {}
    for d in registry:
        s = d.entry.source
        if s.min_interval_s is not None:
            intervals[s.host] = max(intervals.get(s.host, 0.0), s.min_interval_s)
    return Robots(
        registry.hosts,
        government_hosts=frozenset(d.entry.source.host for d in registry if d.entry.source.government_host),
        paced_hosts=frozenset(d.entry.source.host for d in registry if d.entry.source.browser),
        sleep=sleep,
        source_intervals=intervals,
    )


_SHARED: dict[tuple[frozenset[str], frozenset[str], frozenset[str]], Robots] = {}


def shared_robots(registry: Registry) -> Robots:
    """One access policy per process for this registry's hosts, so the pace and blocks hold across datasets, runs
    and clinicians' questions (refresh of several datasets, and the server's live reads, share it)."""
    p = policy_for(registry)
    key = (p.hosts, p.government, p.paced)
    return _SHARED.setdefault(key, p)


def _source_for(registry: Registry, url: str) -> Source | None:
    """The catalog entry a URL belongs to (the longest catalogued URL it starts with), so the browser and the
    portal are decided per dataset, never for a whole host. A source that only looks records up (OpenAlex) is never
    found this way: its own job binds it (for_source), so no other fetch takes its type, or its key."""
    from health_data_registry.adapters import TYPES

    best: tuple[int, Source] | None = None
    for d in registry:
        s = d.entry.source
        if TYPES[s.kind].looks_up_stores:
            continue
        for base in (s.api_url.rstrip("/"), s.landing_url.rstrip("/")):
            # a whole path segment: ".../views/Toy" is not the base of ".../views/Toy2"
            within = url == base or url[len(base) : len(base) + 1] in ("/", "?", "#")
            if url.startswith(base) and within and (best is None or len(base) > best[0]):
                best = (len(base), s)
    if best is not None:
        return best[1]
    # A link the source found (an index page's report, a listing's item): the source whose declared scope holds it.
    from health_data_registry.access import in_scope

    return next(
        (d.entry.source for d in registry if d.entry.source.scope_paths and in_scope(d.entry.source, url)),
        None,
    )


@dataclass
class PoliteGetter:
    """A getter for catalogued publisher URLs under the access policy (see ``fetcher``)."""

    get: Getter
    # URLs fetched in this getter's life although robots.txt disallowed them (the government-host policy); the
    # caller writes them into the manifest's notes.
    overridden: list[str]
    # One line per government host whose robots.txt answered 401, 403 or 429 and was overridden (owner decision).
    robots_overrides: list[str] = field(default_factory=list)
    policy: Robots | None = None

    # The getter bound to one source (``for_source``): its redirects stay on that source's hosts and follow its
    # type's capabilities, whatever other entry's URL the address also starts with.
    bound: Callable[[Source], Getter] | None = None
    # The declared request bound to one source (``declared_for``): sends every body it declares (ADR 0021).
    declarer: Callable[[Source], Callable[[str], Iterator[RawFetch]]] | None = None
    # Logs every redirect handed back to a type and never asked for (``close_redirects``).
    closer: Callable[[str], None] | None = None

    def __call__(self, url: str) -> RawFetch:
        return self.get(url)

    def for_source(self, source: Source) -> Getter:
        """This getter for one source's reads (adapters.scoped binds every adapter read with it)."""
        return self.bound(source) if self.bound is not None else self.get

    def declared_for(self, source: Source) -> Callable[[str], Iterator[RawFetch]] | None:
        """``source``'s declared request (ADR 0021): called with its checked api_url, it sends each body in declared
        order as its answer is read, one fetch per body; None when this getter can't send one."""
        return self.declarer(source) if self.declarer is not None else None

    def pace_for(self, host: str) -> float:
        """The wait this getter's access policy keeps between two requests to ``host``."""
        return self.policy.pace_for(host) if self.policy is not None else MIN_INTERVAL_S

    def read_robots(self, host: str) -> bool:
        """Read ``host``'s robots.txt through this getter's access policy (Robots.read_robots); True with no
        policy, which reads none."""
        return self.policy.read_robots(host) if self.policy is not None else True

    def new_try(self) -> None:
        """Before the same load is tried again: its crawl-delay waits start from nothing; pace and blocks hold."""
        if self.policy is not None:
            self.policy.waited = 0.0

    def close_redirects(self, reason: str) -> None:
        """Log each redirect handed back to a source's type (#642) that the type never asked for as an error naming
        ``reason``: a hop is `redirected` in the fetch log only once its address is requested. Called when a refresh
        ends, whether it passed or failed."""
        if self.closer is not None:
            self.closer(reason)


def _refuse_unlisted_tab(src: Source, url: str) -> None:
    """A Tableau source's browser opens only the tabs its catalog entry lists (its views and its notes tab), so no
    other tab of a dashboard, an exposure-site list among them, is ever opened (#1274)."""
    spec = src.tableau
    if spec is None:
        return
    from health_data_registry.fetch import FetchRefused

    tab = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    listed = {v.view for v in spec.views} | {spec.notes_view}
    if tab not in listed:
        raise FetchRefused(
            "undeclared_request", "This dashboard tab isn't listed by the source, so it was not opened."
        )


def _asks_picture(pictures: object, src: Source) -> dict[str, Any]:
    """The browser fetcher's extra argument for a Tableau tab whose picture a job keeps; else none."""
    return {"picture": True} if pictures is not None and src.kind == "tableau" else {}


def _hand_picture(
    pictures: Callable[[str, PagePicture, bytes | None], None] | None,
    url: str,
    got: BrowserResult,
    data: list[FetchResult],
    block: Callable[[str, int | None], None],
) -> None:
    """A tab's picture to the job that keeps it; a block answered while it was drawn still stops the host."""
    if got.late_block is not None:
        block((urlsplit(url).hostname or "").lower(), got.late_block)
    if pictures is not None and got.picture is not None:
        pictures(url, got.picture, data[-1].content if data else None)


def fetcher(
    registry: Registry,
    log: FetchLog | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    robots: Robots | None | bool = True,
    browser: Callable[..., BrowserResult] | None = None,
    max_retry_after_s: float = MAX_RETRY_AFTER_S,
    hosts: frozenset[str] | None = None,
    jitter: Callable[[float], float] = lambda base: random.uniform(0.0, base / 2),  # noqa: S311 - not crypto
    pictures: Callable[[str, PagePicture, bytes | None], None] | None = None,
) -> PoliteGetter:
    """A getter for catalogued publisher URLs that paces the hosts the policy targets, honours robots.txt (by the
    access policy), stops at a block, retries slow publishers and logs every attempt. `robots=True` (the default)
    builds a new policy; the CLI and the server pass `shared_robots(registry)`; tests pass False or their own.

    A URL whose catalog entry says `browser: true` is read with the browser fetcher; for a Tableau source the
    getter returns the view's captured bootstrapSession answer (the data), not the page around it, under the
    view's own URL (the session URL it was captured from is kept in the fetch log beside it).

    A 429, on every host, is asked again after its Retry-After (else exponential back-off with ``jitter``), never
    sooner than the host's pace; after RATE_LIMIT_TRIES of them the host is blocked for the run. A 503, or a
    gateway's 502 or 504 on a plain read, is retried after its Retry-After (or the usual back-off). A wait longer than ``max_retry_after_s`` stops the fetch in plain
    words. ``hosts`` narrows the allowlist to one dataset's hosts (a DOI harvest's enrich hosts are reachable only
    from its own fetcher).

    ``pictures`` is the scheduled job's only (page_pictures.PageKeeper): each Tableau tab loaded is then also
    pictured in the same visit and handed to it with the data answer. No server passes it.

    Inside a call deadline (deadline.call_deadline, the hosted server), every attempt is capped by what is left of
    the budget and no retry starts once the budget can't cover its back-off: the call stops with
    deadline.DeadlineExceeded instead of retrying past it.
    """
    from health_data_registry import deadline
    from health_data_registry.access import charge_retry, redact_url
    from health_data_registry.fetch import FetchRefused, fetch

    limits = _ingesting(registry, log)
    hosts = registry.hosts if hosts is None else hosts
    policy = policy_for(registry, sleep=sleep) if robots is True else robots or None
    blocked = policy.blocked if policy is not None else set()
    paced = (policy or policy_for(registry)).paced  # retries back off at the pace even without robots.txt
    overridden: list[str] = []
    robots_notes = policy.robots_overrides if policy is not None else []
    # Redirects handed back to a source's type (#642) and not yet asked for, by the address they point to; only
    # with a log, so a long-lived getter without one (the server's live reads) keeps nothing.
    handed_back: dict[str, list[dict[str, Any]]] = {}

    def one(url: str, timeout: float, bound: Source | None = None, request: int | None = None) -> FetchResult:
        from health_data_registry.adapters import TYPES

        host = (urlsplit(url).hostname or "").lower()
        src = bound if bound is not None else _source_for(registry, url)
        kind = TYPES[src.kind] if src is not None else None
        # A source's own read timeout (ADR 0023 section 4), for its every fetch, capped by the attempt's budget; a
        # source without one is fetched exactly as before (fetch.READ_TIMEOUT_S).
        send = (
            functools.partial(fetch, read_timeout=src.read_timeout_s)
            if src is not None and src.read_timeout_s is not None
            else fetch
        )
        spooled, ceiling = limits(src)
        # Every hop of a source's fetch stays on that source's own hosts, never another source's (access.py).
        reach = hosts & src.hosts if src is not None else hosts
        if request is None and src is not None and _is_endpoint(src, url):
            # Its download answers only the declared POST: a plain GET would ask for something else (ADR 0021).
            raise FetchRefused("undeclared_request", "This address is read only with the request its catalog entry "
                               "declares, so a plain download was not sent.")  # fmt: skip
        if request is not None:
            body, content_type = _declared(bound, url, request)
            # A declared POST (ADR 0021) is one request to the source's own api_url, never redirected.
            return send(
                url,
                allowed_hosts=reach,
                headers={"Accept": kind.accept if kind is not None else "application/json"},
                timeout=timeout,
                max_redirects=0,
                **spooled,
                method="POST",
                body=body,
                content_type=content_type,
            )
        if src is None or not src.browser:
            accept = {"Accept": kind.accept if kind is not None else "application/json"}
            accept |= _bearer(kind, host)
            if not _hands_back_redirects(src):
                return _or_unchanged(functools.partial(
                    send, url, allowed_hosts=reach, headers=_with_validators(accept), timeout=timeout, **spooled
                ))  # fmt: skip
            # A type that doesn't follow redirects makes one request per call; a redirect is reported to it.
            return send(url, allowed_hosts=reach, headers=accept, timeout=timeout, max_redirects=0, **spooled)
        from health_data_registry.browser_fetch import browser_fetch

        _refuse_unlisted_tab(src, url)
        capture = list(kind.browser_capture) if kind is not None else []
        run = browser or browser_fetch
        got = run(
            url,
            allowed_hosts=reach,
            capture=capture,
            timeout=timeout,
            allow=policy.allowed if policy is not None else None,
            **ceiling,
            **_asks_picture(pictures, src),
        )
        if not capture:
            return got.page
        data = [c for c in got.captured if c.status == 200 and c.content]
        _hand_picture(pictures, url, got, data, block)
        if not data:
            raise FetchRefused("no_data", f"The dashboard at {host} opened but sent no data for this view.")
        return data[-1]

    def block(host: str, status: int | None) -> None:
        if policy is not None:
            policy.block(host, status)
        else:
            blocked.add(host)
            _tell_refusal(host, status)

    def get(url: str, bound: Source | None = None, request: int | None = None) -> RawFetch:
        try:
            r = _get(url, bound, request)
        except FetchRefused as e:
            _keep_unsure_post(e, request)
            if _too_slow(e, request):
                # The publisher's own gateway, or our own read timeout on a type that never re-sends one, gave up on a declared request (ADR 0023 section 6): not retried, since
                # the same body would take as long again; the source keeps its last snapshot, if it has one.
                raise FetchRefused(e.code, POST_TOO_SLOW, status=e.status, location=e.location,
                                   retry_after=e.retry_after, final=e.final) from None  # fmt: skip
            if request is None or not _endpoint_changed(e):
                raise
            # A declared request refused by the publisher or the access policy (ADR 0021 section 3): say what it
            # means and what happens next, never a status alone (hard rule 12).
            raise FetchRefused(e.code, f"{e.message} {POST_NEXT_STEP}", status=e.status, location=e.location,
                               retry_after=e.retry_after) from None  # fmt: skip
        # Provenance never carries a key or token the URL held (hard rule 8, sharp edges): the manifest, the fetch
        # log and every answer cite the address without it.
        return replace(r, url=redact_url(r.url),
                       capture_url=redact_url(r.capture_url) if r.capture_url else None,
                       request_index=request)  # fmt: skip

    def _get(url: str, bound: Source | None = None, request: int | None = None) -> RawFetch:
        """One URL through the access policy. For a declared request, every attempt is sent with identical bytes,
        retries included: a timeout can follow the publisher's receipt of the body, so a resend is safe only
        because ADR 0021 admits read-only endpoints alone (a POST with side effects is never declared)."""
        shown = redact_url(url)
        host = (urlsplit(url).hostname or "").lower()
        note = None
        asked = _request_fields(bound, url, request)  # on every row of this fetch, failures included
        for hop in handed_back.pop(_hop_key(url), []):
            # The type asked for the address a redirect handed back to it: that hop was followed (#642).
            if log is not None:
                log.record(hop.pop("at"), **hop)

        def record(at: str, **kw: Any) -> None:
            if log is not None:
                log.record(at, **{**kw, **asked})

        try:
            if host in blocked:
                raise FetchRefused(
                    "blocked",
                    f"{host} refused this program's requests earlier in this run, so it is not asked again. This "
                    "is recorded and not worked around.",
                )
            seen = len(robots_notes)
            # A POST never takes the government-host override: robots.txt binds it (ADR 0021 section 3).
            if policy is not None and policy.wait_turn(url, override=request is None):
                overridden.append(url)
                note = "robots_overridden: robots.txt disallows this address; fetched under the government-host policy"
            for new in robots_notes[seen:]:
                note = new.split(":", 1)[0]  # "robots_overridden (robots.txt <status>)"
                if log is not None:
                    log.record(
                        f"https://{host}/robots.txt", ok=False, when=datetime.now(UTC), error=new, note=note
                    )
        except (FetchRefused, deadline.DeadlineExceeded) as e:
            status = getattr(e, "status", None)
            record(
                shown, ok=False, when=datetime.now(UTC), http_status=status, error=str(e), code=_log_code(e)
            )
            raise
        slow = limited = 0  # failed attempts so far: slow or unreachable (RETRIES), too many requests (429s)
        while True:
            when = datetime.now(UTC)
            sent = False
            try:
                budget = deadline.cap(FETCH_TIMEOUT_S)  # raises DeadlineExceeded when nothing is left
                sent = True
                if slow or limited:
                    charge_retry()  # a slice's request budget counts every attempt (access.RequestBudget)
                r = one(url, budget, bound, request)
                _refuse_challenge(r, host)
            except deadline.DeadlineExceeded as e:
                if sent or not (
                    slow or limited
                ):  # otherwise the last attempt's row already says what happened
                    record(shown, ok=False, when=when, error=str(e), note=note, code=_log_code(e))
                raise
            except NotModified:
                record(shown, ok=True, when=when, http_status=304, size=0, note="not_modified")
                raise
            except FetchRefused as e:
                if (
                    e.code == "too_many_redirects"
                    and e.location is not None
                    and request is None
                    and _hands_back_redirects(bound if bound is not None else _source_for(registry, url))
                ):
                    # One request per call by design: the type checks where the redirect points and follows it
                    # itself (#642). Only the type knows whether it will, so the hop waits here: logged as
                    # `redirected` when its address is asked for, else as an error by close_redirects.
                    if log is not None:
                        handed_back.setdefault(_hop_key(e.location), []).append({
                            "at": shown, "ok": False, "when": when, "http_status": e.status, "note": note,
                            "redirected_to": redact_url(e.location), **asked,
                        })  # fmt: skip
                    raise e from None
                e = _as_block(e, host)
                # A 429, even one called a block (browser_fetch), is backed off below.
                if e.code == "blocked" and not _backed_off(e):
                    block(host, e.status)
                if _backed_off(e):
                    limited += 1
                else:
                    slow += 1
                _keep_timed_out_post(e, request, bound)
                floor = MIN_INTERVAL_S if host in paced else 0.0
                after = _after_failure(
                    e, limited=limited, slow=slow, floor=floor, plain=request is None, jitter=jitter,
                    longest=max_retry_after_s, busy=functools.partial(_busy, registry, url), host=host,
                )  # fmt: skip
                # One row per attempt (the access audit counts rows): an attempt that ends the fetch carries the
                # code and words of the refusal that ends it.
                ended = e if isinstance(after, float) else after
                record(shown, ok=False, when=when, http_status=e.status, error=str(ended), note=note,
                       code=_log_code(ended))  # fmt: skip
                if isinstance(after, float):
                    sleep(after)
                    continue
                if _backed_off(e) and (_log_code(after) == "blocked" or _stops_at(e.status)):
                    block(host, e.status)
                raise after from (e if isinstance(after, deadline.DeadlineExceeded) else None)
            if r.status != 200:
                msg = f"the publisher answered with status {r.status} instead of the data"
                record(shown, ok=False, when=when, http_status=r.status, size=len(r.content), error=msg,
                       note=note)  # fmt: skip
                raise RuntimeError(f"{shown}: {msg}")
            capture = r.final_url if r.final_url != url else None
            content, path, size = _received(r, registry, bound, url)
            record(shown, ok=True, when=when, http_status=r.status, size=size, sha256=r.sha256,
                   note=note, capture_url=capture)  # fmt: skip
            # The catalogued address is the source URL (hard rule 8): for a dashboard that is the view, never the
            # one-time session URL the data were captured from, which is kept beside it.
            return RawFetch(url=url, content=content, sha256=r.sha256, retrieved_at=r.retrieved_at,
                            capture_url=capture, method=r.method, request_sha256=r.request_sha256,
                            request_index=request, path=path, etag=r.etag,
                            last_modified=r.last_modified)  # fmt: skip

    def bind(source: Source) -> Getter:
        return lambda url: get(url, source)

    def declarer(source: Source) -> Callable[[str], Iterator[RawFetch]]:
        # Only the source's own api_url is ever posted to (``url``: that address as the scope check normalised it;
        # _declared refuses any other), and only with the bodies its catalog entry declares, each in declared order
        # (the adapter never holds or picks one). Each body is sent only when the reader asks for its answer, so a
        # reader that stops early (``--max-rows``) sends no more than it reads.
        def send_all(url: str) -> Iterator[RawFetch]:
            request = getattr(source.config(), "request", None)
            if request is None:
                raise FetchRefused("undeclared_request", "No catalog entry declares a request for this address, so "
                                   "nothing was sent.")  # fmt: skip
            for i in range(len(request.payloads())):
                yield get(url, source, i)

        return send_all

    def close_redirects(reason: str) -> None:
        # Every hop still waiting was never asked for: the type refused it (out of scope, out of hops) or the fetch
        # stopped first. Each is an error row naming where it pointed and why, never a benign `redirected` row.
        for hop in [h for hops in handed_back.values() for h in hops]:
            at = hop.pop("at")
            if log is not None:
                log.record(
                    at,
                    **hop,
                    error=f"The publisher redirected this address, and it was not followed: {reason}",
                )
        handed_back.clear()

    return PoliteGetter(
        get=get,
        overridden=overridden,
        robots_overrides=robots_notes,
        policy=policy,
        bound=bind,
        declarer=declarer,
        closer=close_redirects,
    )


def _ingesting(
    registry: Registry, log: FetchLog | None
) -> Callable[[Source | None], tuple[dict[str, Any], dict[str, Any]]]:
    """Ingestion into a lake (there is a fetch log to keep) has no small caps. Returns, for one source's fetch, the
    arguments of a plain fetch and of the browser fetcher:

    - a type that parses from disk (adapters.AdapterType.reads_files) streams to lake/raw/ under the one ceiling;
    - every other type holds its body in memory, so it has the in-memory ceiling;
    - a private-tier source never streams to lake/raw/: its bytes go only to its own private folder.

    Each ceiling is lowered to what the disk can hold, and a full disk says so. A live read keeps the fetcher's own
    limits (server memory)."""
    from health_data_registry.adapters import TYPES
    from health_data_registry.fetch import FetchRefused
    from health_data_registry.landing import ingestion

    root = getattr(registry, "root", None)
    config = ingestion(root) if log is not None and root is not None else None
    held = None if log is None else getattr(registry, "datasets", {}).get(log.source)
    private = held is not None and held.entry.tier == "private"

    def limits(src: Source | None) -> tuple[dict[str, Any], dict[str, Any]]:
        if config is None or log is None:
            return {}, {}
        room = config.room(log.lake)
        if room < 1:
            raise FetchRefused(
                "disk_full",
                "The disk this runs on is full, so nothing was fetched. Free space and run it again.",
            )
        spool = not private and src is not None and TYPES[src.kind].reads_files
        most = config.max_response_bytes if spool else config.max_in_memory_bytes
        ceiling = {"max_bytes": min(most, config.max_response_bytes, room)}
        streamed = {} if private else {"spool": log.lake / "raw"}
        return {**ceiling, **streamed}, ceiling

    return limits


def _received(
    r: FetchResult, registry: Registry, bound: Source | None, url: str
) -> tuple[bytes, Path | None, int]:
    """A response's bytes, where they were left on disk and their size. A file streamed to disk is read back into
    memory unless it is large and its type parses from disk (adapters.AdapterType.reads_files)."""
    from health_data_registry.adapters import TYPES

    path = getattr(r, "path", None)
    if path is None:
        return r.content, None, len(r.content)
    size = path.stat().st_size
    src = bound if bound is not None else _source_for(registry, url)
    from health_data_registry.landing import ingestion

    config = ingestion(registry.root)
    large = config is not None and size > config.parse_in_chunks_over_bytes
    if large and src is not None and TYPES[src.kind].reads_files:
        return b"", path, size
    return path.read_bytes(), None, size


# What a refused declared request means for the clinician's answer and who acts on it (ADR 0021 section 3), for a
# refusal that says the endpoint no longer takes the request as declared (_endpoint_changed). A transient failure
# (a timeout, a 429 or 503, a block) keeps its own wording and next step.
POST_NEXT_STEP = (
    "The publisher no longer answers the request its catalog entry declares, so this source keeps serving its last "
    "snapshot until a maintainer reviews that entry."
)


# A gateway timeout (504) on a declared request: what it means and what to do (ADR 0023 section 6, hard rule 12).
GATEWAY_TIMEOUT = 504
POST_TOO_SLOW = (
    "The publisher's server took too long to answer one of the requests this source declares and gave up, so no new "
    "copy was made; this source keeps its last copy, if it has one. If it happens again, the catalog entry may need "
    "to ask for less in each request."
)


def _endpoint_changed(e: FetchRefused) -> bool:
    """Whether a refused declared request means the endpoint no longer takes it as declared: a redirect, robots.txt
    asking tools not to read it, or a client error other than 429 (e.g. 400, 404, 405)."""
    if e.code in ("redirect_refused", "robots_disallowed"):
        return True
    return (
        e.code == "http_error" and e.status is not None and 400 <= e.status < 500 and e.status != RATE_LIMITED
    )


def _request_fields(source: Source | None, url: str, request: int | None) -> dict[str, Any]:
    """What a fetch-log row names about a declared request (ADR 0021): its method, body index and body sha256 (None
    when the body can't be built, which _declared refuses); nothing for a GET, so its rows are as they were."""
    from health_data_registry.fetch import FetchRefused

    if request is None:
        return {}
    try:
        body, _type = _declared(source, url, request)
    except FetchRefused:
        return {"method": "POST", "request_index": request, "request_sha256": None}
    return {"method": "POST", "request_index": request, "request_sha256": hashlib.sha256(body).hexdigest()}


def without_bytes(f: RawFetch) -> RawFetch:
    """``f`` with its bytes dropped (they are on disk already), every other field kept: the URL, hashes, capture URL
    and, for a declared request, its method, index and body sha256, which the manifest records (ADR 0021)."""
    return replace(f, content=b"")


def _posts_to(source: Source, url: str) -> bool:
    """Whether ``url`` is exactly the api_url of a source that declares a request (ADR 0021): the only address a
    body is ever sent to."""
    from health_data_registry.access import ScopeRefused, normalise

    if getattr(source.config(), "request", None) is None:
        return False
    try:
        return normalise(url) == normalise(source.api_url)
    except ScopeRefused:
        return False


def _hop_key(url: str) -> str:
    """The address a handed-back redirect is matched by when the type asks for it: normalised, as the scoped getter
    sends it (access.normalise), else as given."""
    from health_data_registry.access import ScopeRefused, normalise

    try:
        return normalise(url)
    except ScopeRefused:
        return url


def _hands_back_redirects(src: Source | None) -> bool:
    """Whether a plain GET for this source is sent as one request, a redirect reported back to its type to check and
    follow: a type that doesn't follow redirects (a listing), or a source whose link comes from publisher metadata
    (a resolve extension, whose type checks each hop against the entry's scope_paths before asking for it). Never
    for a browser source, which is fetched another way."""
    from health_data_registry.adapters import TYPES

    if src is None or src.browser:
        return False
    return not TYPES[src.kind].follows_redirects or src.resolves_link


def _is_endpoint(source: Source, url: str) -> bool:
    """Whether ``url`` asks the endpoint of a source that declares a request (ADR 0021): the api_url's scheme, host
    and path, whatever the query. A plain GET there, with or without a query, asks for something else."""
    from health_data_registry.access import ScopeRefused, normalise

    if getattr(source.config(), "request", None) is None:
        return False
    try:
        a, b = urlsplit(normalise(url)), urlsplit(normalise(source.api_url))
    except ScopeRefused:
        return False
    return (a.scheme, a.netloc, a.path) == (b.scheme, b.netloc, b.path)


def _declared(source: Source | None, url: str, index: int) -> tuple[bytes, str]:
    """The exact bytes and content type of ``source``'s declared request number ``index`` (ADR 0021), sent only to
    its own ``api_url`` and never through the browser; anything else is refused before a byte is sent."""
    from health_data_registry.fetch import FetchRefused

    request = getattr(source.config(), "request", None) if source is not None else None
    if source is None or request is None:
        raise FetchRefused("undeclared_request", "No catalog entry declares a request for this address, so nothing "
                           "was sent.")  # fmt: skip
    if source.browser:
        raise FetchRefused("undeclared_request", "A declared request is never sent through the browser, so nothing "
                           "was sent; the catalog entry needs a maintainer's review.")  # fmt: skip
    payloads = request.payloads()
    if not _posts_to(source, url) or isinstance(index, bool) or not 0 <= index < len(payloads):
        raise FetchRefused("undeclared_request", "This request is not one the catalog entry declares for its own "
                           "address, so nothing was sent.")  # fmt: skip
    return payloads[index], request.content_type


def _busy(registry: Registry, url: str, wait: float) -> str:
    """The plain-words refusal for a publisher that asked for a longer wait than we keep a question waiting."""
    host = (urlsplit(url).hostname or "").lower()
    from health_data_registry.adapters import capabilities

    # A type whose hosts are shared APIs (a DOI harvest's bibliographic APIs) is not the publisher: name the host.
    ds = next(
        (d for d in registry if d.entry.source.host == host and capabilities(d.entry).host_is_publisher), None
    )
    who = ds.entry.publisher if ds is not None else host
    when = f"about {round(wait / 60)} minutes" if wait > 90 else f"{wait:.0f} seconds"
    page = f": {ds.entry.source.landing_url}" if ds is not None else ""
    return (
        f"{who} is busy and asked us to wait {when} before asking again, so nothing was fetched. Ask again "
        f"after that, or use the source's own page in the meantime{page}."
    )


def override_notes(get: Getter) -> list[str]:
    """Plain-words manifest notes for what a getter read under the government-host policy: addresses robots.txt
    disallowed, and government hosts whose robots.txt answered 401, 403 or 429 (owner decision, 25 Nov 2026)."""
    notes = list(dict.fromkeys(getattr(get, "robots_overrides", []) or []))
    urls = list(dict.fromkeys(getattr(get, "overridden", []) or []))
    if urls:
        notes.append(
            "Access policy: the publisher's robots.txt disallows "
            + ", ".join(urls)
            + "; it is a government host, so it was read under the maintainer's government-host policy (paced, with "
            "an honest user agent, and recorded in the fetch log)."
        )
    return notes


def refresh_dataset(
    ds: Dataset, lake: Path, get: Getter, *, max_rows: int | None = None, waits: Sequence[float] = ()
) -> Manifest:
    """Page through one source, keep its raw bytes, and build its snapshot (partial when max_rows is set).

    The 8-week stop rule (owner decision, 25 Nov 2026): a run's failure is recorded in the source's failure streak
    and a success resets it; only 8 weeks of continuous failure makes the source dormant, and a dormant source is
    not crawled until the owner reactivates it (access.FailureStreaks). A passing failure is tried again after each
    of ``waits`` (retries.again), and counts once, after the last try.
    """
    from health_data_registry.access import FailureStreaks
    from health_data_registry.adapters import capabilities
    from health_data_registry.retries import again, fetch_passing

    if ds.entry.tier == "private":
        command = capabilities(ds.entry).build_command
        if command is None and getattr(ds.entry.source.config(), "listing", None) is not None:
            command = f"health-data-registry crawl-listing {ds.id}"  # a private listing (private_listing.py)
        raise PrivateTier(
            f"{ds.id} is kept only in its private store (lake/private/{ds.id}/), never in the public lake; "
            + (
                f"build it with `{command.format(**ds.entry.source.model_dump())}`"
                if command
                else "it has no crawl command yet"
            )
        )
    if not ds.entry.licence.redistribution:
        raise LiveOnly(
            f"{ds.id} is read live from {ds.entry.publisher}, not refreshed into the public lake: its terms "
            f"({ds.entry.licence.id}) don't allow us to publish a copy (keep-live.yml saves its processed tables "
            "privately)"
        )
    lake.mkdir(parents=True, exist_ok=True)
    streaks = FailureStreaks(lake)
    streaks.check(ds.id, datetime.now(UTC))
    close = getattr(get, "close_redirects", None)
    try:
        with tempfile.TemporaryDirectory(prefix=f"{PAGES_SCRATCH}{ds.id}-tries-", dir=lake) as tmp:
            saves = _saves_for(ds, Path(tmp), waits=waits, max_rows=max_rows)
            load = partial(_refresh, ds, lake, get, max_rows=max_rows)
            if saves is not None:
                load = partial(load, saves=saves)
            manifest = again(
                load,
                list(waits), fetch_passing, what=ds.id, between=getattr(get, "new_try", None),
            )  # fmt: skip
    except PersonLevelFlagged:  # the publisher answered and the load is stored: no failed pull to count
        if callable(close):
            close("the load was stored and flagged")
        streaks.succeeded(ds.id)
        raise
    except Exception as e:
        if callable(close):
            close(str(e)[:300])
        streaks.failed(ds.id, datetime.now(UTC), f"{type(e).__name__}: {str(e)[:200]}")
        raise
    if callable(close):
        close("the load finished without asking for it")
    streaks.succeeded(ds.id)
    return manifest


def parse_landed(ds: Dataset, lake: Path) -> Manifest:
    """A snapshot of the newest load's saved responses, read with no network: what to run after a fix to how a
    source is read, when the load itself got the files in but couldn't be parsed."""
    from health_data_registry.landing import latest_landed

    landed = latest_landed(lake, ds.id)
    if landed is None or not landed["fetches"]:
        raise CantRebuild(f"{ds.id}: nothing has been saved to read")
    saved = [f["sha256"] for f in landed["fetches"]]
    verify_raw(lake, saved)
    replay = _replay(ds, lake, landed, ())
    return _refresh(ds, lake, replay, max_rows=None, land=False, count_note=landed.get("count_note", ""))


# How the note on a load that didn't match the publisher's row count begins, so a rebuild of that load keeps it.
COUNT_NOTE = "The publisher counted"


def _publisher_state(ds: Dataset, get: Getter) -> tuple[int, int] | None:
    """The publisher's (rows last changed, row count) for a source whose type can ask, or None. A failed read is
    logged and never stops the load (ADR 0029). Its answers are not data the rows are read from, so they are
    neither saved with the load nor listed in its raw_sha256; the fetch log records the requests."""
    from health_data_registry.adapters import adapter_type, scoped

    read = adapter_type(ds.entry).load_state
    if read is None:
        return None
    try:
        return read(ds.entry, scoped(ds.entry, get))
    except Exception as e:
        logger.warning("%s: the publisher's row count and last change couldn't be read: %s", ds.id, e)
        return None


def _differs(state: tuple[int, int], started: int, rows: int) -> bool:
    """Whether the table changed after the read ``started``, or the rows read differ from the publisher's count."""
    return state[0] >= started or rows != state[1]


def _count_note(state: tuple[int, int], started: int, rows: int) -> str:
    changed = " The table changed while it was being read." if state[0] >= started else ""
    return (
        f"{COUNT_NOTE} {state[1]:,} rows for this source, and {rows:,} were read.{changed} Some rows may be missing "
        "or counted twice."
    )


def _read_checked(
    ds: Dataset,
    get: Getter,
    landing: Landing,
    take: Callable[[], _Read],
    saves: _PageSaves | None = None,
) -> tuple[_Read, str]:
    """``take``'s read, taken once more when it doesn't match the publisher's row count and last change, and the
    note for a load that still doesn't ("" when it does, or when the two couldn't be read). The publisher is asked
    only once the pages are in, so a refusal, which blocks its host for the run, can't stop the load. When it can't
    be asked again after the second read, the count it gave before is compared. A second read that fails never
    costs the first one: that is kept, with its note."""
    # Pages an earlier try read count from when it began.
    started = int(time.time()) if saves is None else saves.began
    read = take()
    state = _publisher_state(ds, get)
    landing.doc["count_checked"] = state is not None  # so a check that has stopped working can be seen
    if state is None or not _differs(state, started, read.rows):
        return read, ""
    logger.warning("%s: the publisher's table and the rows read don't match; reading it once more", ds.id)
    first, note = landing.doc["fetches"], _count_note(state, started, read.rows)
    landing.start_over()  # the second read is listed on its own, so a parse reads only its pages
    if saves is not None:
        saves.forget()  # read the publisher again, not the saved pages
    started = int(time.time())
    try:
        read = take()
    except Exception as e:
        logger.warning("%s: the second read failed, so the first is kept: %s", ds.id, e)
        landing.go_back(first, f"{type(e).__name__}: {str(e)[:300]}")
        return read, _noted(ds, landing, note)
    state = _publisher_state(ds, get) or state
    if not _differs(state, started, read.rows):
        return read, ""
    return read, _noted(ds, landing, _count_note(state, started, read.rows))


def _noted(ds: Dataset, landing: Landing, note: str) -> str:
    logger.warning("%s: %s", ds.id, note)
    landing.doc["count_note"] = note  # so reading the saved responses again says it too
    return note


class _PageSaves:
    """The pages one job has read of one source, so a new try after a passing error carries on from them
    (checkpoint.Crawl) rather than asking for them again. Only while the publisher's own version mark stays the same:
    the mark is asked once the first page is in, and must be older than that read, so two versions of a table are
    never mixed. Without it the load runs as if nothing were saved. The pages are in a temporary folder that goes
    when the job does. A load that never stops asks for its data exactly as before."""

    def __init__(self, ds: Dataset, folder: Path) -> None:
        self.ds, self.folder = ds, folder
        self.mark: int | None = None
        self.began = int(time.time())
        self.off = False
        self.crawl = checkpoint.Crawl(
            lake=folder,
            source=ds.id,
            scope="refresh",
            config="one job",
            raw=folder / "raw",
            keep=lambda fetched: write_raw(folder, [fetched]),
        )

    def resume(self, get: Getter) -> None:
        """Before a try: keep the saved pages only when the publisher says the table hasn't changed."""
        if self.mark is not None and _version_mark(self.ds, get) == self.mark:
            return
        self.forget()
        self.off, self.began = False, int(time.time())

    def forget(self) -> None:
        self.crawl.forget()
        self.mark = None

    def around(self, get: Getter) -> Getter:
        """``get`` answering the pages an earlier try read. A PoliteGetter stays one, each of its getters wrapped, so
        a page is still asked through the getter bound to its source (adapters.scoped)."""
        if not isinstance(get, PoliteGetter):
            return self._page(get, get)
        bound = get.bound
        return dataclasses.replace(
            get,
            get=self._page(get.get, get),
            bound=None if bound is None else lambda source: self._page(bound(source), get),
        )

    def _page(self, one: Getter, whole: Getter) -> Getter:
        saving = self.crawl.wrap(one)

        def read(url: str) -> RawFetch:
            if self.off:
                return one(url)
            new = saving.crawl.saved(url) is None
            got = saving(url)
            if new and self.mark is None:
                self._note(whole)
            return got

        return read

    def _note(self, get: Getter) -> None:
        """The mark, once a page is in; none that is older than the read keeps nothing."""
        mark = _version_mark(self.ds, get)
        if mark is None or mark >= self.began:
            self.off = True
            self.forget()
        else:
            self.mark = mark


def _version_mark(ds: Dataset, get: Getter) -> int | None:
    """The publisher's version mark, or None when it can't be had. It only decides whether pages are kept, so a
    refusal of it never blocks the host for the load's own requests; being asked to slow down still does."""
    from health_data_registry.adapters import scoped, socrata

    policy = get.policy if isinstance(get, PoliteGetter) else None
    before = set() if policy is None else set(policy.blocked)
    try:
        return socrata.version_mark(ds.entry, scoped(ds.entry, get))
    except Exception as e:
        logger.warning("%s: the publisher's version mark couldn't be read: %s", ds.id, e)
        if policy is not None and getattr(e, "code", None) != "rate_limited":
            policy.blocked.difference_update(policy.blocked - before)
        return None


def _resumed(saves: _PageSaves | None, get: Getter) -> Getter:
    """``get``, or for a job that keeps its pages, ``get`` answering those an earlier try read (_PageSaves)."""
    if saves is None:
        return get
    saves.resume(get)
    return saves.around(get)


def _saves_for(
    ds: Dataset, folder: Path, *, waits: Sequence[float], max_rows: int | None
) -> _PageSaves | None:
    """Saved pages for a job that may try a full load again, of a Socrata source (the one kind whose publisher gives
    a version mark); any other load starts over on a new try."""
    from health_data_registry.adapters import adapter_type

    if not waits or max_rows is not None or adapter_type(ds.entry).load_state is None:
        return None
    return _PageSaves(ds, folder)


class CantRebuild(ValueError):
    """A kept load can't be read again from its own saved bytes."""


def rebuild_dataset(ds: Dataset, kept: Path, out: Path) -> Manifest:
    """A new snapshot in ``out`` of the load ``kept``'s LATEST names, read again under the current contract from
    that load's own raw bytes: nothing is fetched. Each fetch keeps its URL, sha256 and retrieved_at, so the copy
    is dated as it was pulled, and its manifest names the snapshot it was rebuilt from. The load's checks on the data
    run on it; check-contracts, which asks the publisher, does not. ``kept`` is only read.

    Raises when the load can't answer a request the current catalog entry makes, a check fails, a saved fetch is
    left unread, or the raw-layer records come out differently (hard rule 15: that needs a new pull)."""
    if ds.entry.tier == "private" or not ds.entry.licence.redistribution:
        raise CantRebuild(f"{ds.id}: it has no load in the public lake to read again")
    if getattr(ds.entry.source.config(), "listing", None) is not None:
        # A listing paces itself item by item whatever answers it (listing.py), so it would sleep through a replay.
        raise CantRebuild(f"{ds.id}: a listing is read page by page by its own crawl, so it isn't read again")
    found = latest_snapshot(kept, ds.id)
    if found is None:
        raise CantRebuild(f"{ds.id}: there is no kept load to read again")
    old = found[1]
    meta_file = kept / "raw_records" / ds.id / f"{old.snapshot_id}.meta.json"
    records = kept / "raw_records" / ds.id / f"{old.snapshot_id}.ndjson"
    if old.partial or not meta_file.is_file() or not records.is_file():
        raise CantRebuild(
            f"{ds.id}: the kept load is partial or doesn't record when each of its files was fetched"
        )
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    if [f["sha256"] for f in meta["fetches"]] != old.raw_sha256:
        raise CantRebuild(f"{ds.id}: the kept load's records of its fetches don't match its snapshot")
    verify_raw(kept, old.raw_sha256)
    said = next((n for n in old.notes if n.startswith(COUNT_NOTE)), "")
    replay = _replay(ds, kept, meta, old.notes)
    new = _refresh(ds, out, replay, max_rows=None, rebuilt_from=old.snapshot_id, count_note=said)
    if new.raw_sha256 != old.raw_sha256:
        raise CantRebuild(f"{ds.id}: reading it again does not use the same saved files as the kept load did")
    if absent := new.silver.get("absent"):  # a field the contract now reads: only a new pull can have it
        raise CantRebuild(f"{ds.id}: its kept load has no {', '.join(absent)}, which the contract now reads")
    if sha256_file(out / "raw_records" / ds.id / f"{new.snapshot_id}.ndjson") != sha256_file(records):
        raise CantRebuild(f"{ds.id}: its raw records come out differently from the kept load's")
    return new


def _replay(ds: Dataset, kept: Path, meta: Mapping[str, Any], notes: Sequence[str]) -> PoliteGetter:
    """A getter that answers only from one kept load's saved fetches, each once, and refuses anything else."""
    from health_data_registry.access import redact_url

    saved: dict[tuple[str, int | None], list[Mapping[str, Any]]] = {}
    for f in meta["fetches"]:
        saved.setdefault((f["url"], f.get("request_index")), []).append(f)

    def get(url: str, request: int | None = None) -> RawFetch:
        shown = redact_url(url)
        left = saved.get((shown, request))
        sent = (
            None
            if request is None
            else hashlib.sha256(_declared(ds.entry.source, url, request)[0]).hexdigest()
        )
        if not left or left[0].get("request_sha256") != sent:
            raise CantRebuild(f"{shown} is not among the kept load's saved fetches")
        f = left.pop(0)
        return RawFetch(url=shown, content=(kept / "raw" / f["sha256"]).read_bytes(), sha256=f["sha256"],
                        retrieved_at=datetime.fromisoformat(f["retrieved_at"]), capture_url=f.get("capture_url"),
                        method=f.get("method", "GET"), request_sha256=sent, request_index=request)  # fmt: skip

    def declarer(source: Source) -> Callable[[str], Iterator[RawFetch]]:
        request = getattr(source.config(), "request", None)
        count = 0 if request is None else len(request.payloads())
        return lambda url: (get(url, i) for i in range(count))

    # The access notes of the original pull are part of its provenance, so the new snapshot carries them too.
    return PoliteGetter(
        get=get,
        overridden=list(meta.get("robots_overrides") or []),
        robots_overrides=[n for n in notes if n.startswith("robots_overridden")],
        bound=lambda _source: get,
        declarer=declarer,
    )


def _refresh(
    ds: Dataset,
    lake: Path,
    get: Getter,
    *,
    max_rows: int | None,
    rebuilt_from: str | None = None,
    land: bool = True,
    count_note: str = "",
    saves: _PageSaves | None = None,
) -> Manifest:
    from health_data_registry.adapters import adapter_type, pages
    from health_data_registry.landing import Landing

    # A rebuild (rebuilt_from) or a parse (land=False) reads bytes already saved, so it lands nothing.
    landing = Landing(lake, ds.entry) if land and rebuilt_from is None else None
    lake.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{PAGES_SCRATCH}{ds.id}-", dir=lake) as tmp:
        fields = sorted({c.source_field for c in ds.contract.columns})

        reading = _resumed(saves, get)  # the getter the pages are read with

        def take() -> _Read:
            got = _Read()
            saving = reading if landing is None else landing.wrap(reading)
            found = pages(ds.entry, saving, max_rows=max_rows, fields=fields, lake=lake)
            got.take(ds, lake, found, Path(tempfile.mkdtemp(dir=tmp)))
            return got

        try:
            # Only a full load that asks the publisher is compared with its count: never a sample or saved bytes.
            if landing is None or max_rows is not None or adapter_type(ds.entry).load_state is None:
                read = take()
            else:
                read, count_note = _read_checked(ds, get, landing, take, saves)
            if landing is not None:
                landing.save(fetched_all=True)
            return build_snapshot(
                lake,
                ds,
                read.fetches,
                read.files,
                partial=max_rows is not None,
                layouts=read.layouts,
                notes=[*override_notes(get), *([count_note] if count_note else [])],
                provenance=read.provenance,
                robots_overrides=list(getattr(get, "overridden", []) or []),
                rejected=read.rejected,
                unread=read.unread,
                rebuilt_from=rebuilt_from,
                person_level=read.person_level,
            )
        except Exception as e:
            if landing is not None and not landing.doc["fetched_all"]:
                # What arrived stays saved and listed; only a refused fetch means not everything was asked for.
                landing.save(fetched_all=False, problem=f"{type(e).__name__}: {str(e)[:300]}")
            raise


@dataclass
class _Read:
    """What a load's pages hold, gathered as they arrive."""

    fetches: list[RawFetch] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    rejected: list[dict[str, str]] = field(default_factory=list)
    unread: int = 0  # every rejected record, the ones past the kept list too
    rows: int = 0  # every row the publisher sent, the rejected ones too
    layouts: dict[str, str] = field(default_factory=dict)
    provenance: dict[str, str] = field(default_factory=dict)
    person_level: str = ""  # the first page's reason the row guard read it as one row per person

    def take(self, ds: Dataset, lake: Path, got: Iterable[Page], tmp: Path) -> None:
        from health_data_registry.adapters import merge_provenance
        from health_data_registry.landing import ingestion

        config = ingestion(ds.root) if ds.root is not None else None
        last: RawFetch | None = None
        for i, page in enumerate(got):
            refuse_method_keys(
                ds.entry, page.provenance
            )  # at the first page that clashes, before its bytes land
            self.person_level = self.person_level or page.person_level
            self.layouts.update(page.layout)
            self.unread += len(page.rejected)
            self.rows += len(page.records) + len(page.rejected)
            room = None if config is None else max(0, config.rejected_kept - len(self.rejected))
            self.rejected.extend(page.rejected[:room])
            merge_provenance(self.provenance, page.provenance)
            if page.fetch is not last:  # a file parsed in chunks is one fetch behind several pages
                write_raw(lake, [page.fetch])  # keep the bytes on disk now, not in memory
                self.fetches.append(without_bytes(page.fetch))
            last = page.fetch
            nd = tmp / f"page-{i:05d}.ndjson"
            write_ndjson(nd, page.records)
            self.files.append(nd)
