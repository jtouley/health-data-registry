"""The hosted, read-only MCP server over Streamable HTTP: the connector clinicians add in Claude, no sign-in.

`health-data-registry serve --http` runs it (a Hugging Face Docker Space in production; see docs/dev/hosting.md).
The same tools as the stdio server (server.build_server), with these rules on top:

- Reads only an immutable release of the open data hub (HDR_HUB, default HOSTED_HUB; resolved once to its
  newest release-<date> tag and kept for the life of the process) and restricted sources read live per their
  rules (live.py, memory only). Never a local lake: the engine's lake is an empty directory nothing writes to.
- Stateless Streamable HTTP (the SDK's stateless_http): no server-side session state, so a restart or a
  Space waking from sleep never breaks a client. The server still hands out an opaque MCP-Session-Id on
  initialize (the specification allows it, and clients send it back), signed with the server's key
  (HDR_SIGNING_KEY, else a per-process key); it is used only as the key for the per-session rate limit and is
  never stored with anything else or logged. A call without a session id the server signed shares one bucket
  with every other such call.
- Every limit below is declared once in limits.py (its environment variable, default and reason) and read into
  HostedConfig at start-up; docs/dev/hosting.md's table is checked against that list.
- A request body over HDR_MAX_REQUEST_BYTES (default 1 MiB; a tool call is a few KB) is refused with 413 before
  more is read.
- Bound to 127.0.0.1 unless told otherwise; the Host and Origin headers are checked (DNS-rebinding protection)
  whenever the bind address isn't the explicitly public 0.0.0.0 or ::.
- One deadline per tool call (HDR_TOOL_TIMEOUT_S, default 200 s, under claude.ai's 240 s) that caps every
  fetch, retry and download (deadline.py); one call reads the engine at a time.
- Every query runs in a child process with an OS memory limit and a hard kill at the deadline (isolation.py), so
  no query can outrun its deadline, exhaust the server's memory or touch the server's state. Anything that outlives
  its call anyway (a child that won't die, a tool body stuck in a library call, a hub download still running)
  poisons the engine until it ends: new questions get a plain BUSY refusal that says so, /healthz reports the
  cause and since when, and after HDR_POISONED_EXIT_S (900 s) the server exits so it can be started afresh.
- Long answers come in pages (paging.py, in the tools layer, so stdio and the CLI page the same way): each page
  stays under HDR_PAGE_CHARS (default 120,000, both copies counted), carries real rows, its provenance and the
  exact call for the next page. HDR_MAX_RESULT_CHARS (default 140,000, under claude.ai's ~150,000) stays as a
  backstop only: a result over it (one row alone too long for a page) is replaced by a plain message.
- Rate limits per MCP session, for calls without a session, and overall (HDR_RATE_PER_SESSION,
  HDR_RATE_SESSIONLESS, HDR_RATE_GLOBAL, tool calls per minute), never per IP address: every claude.ai user
  arrives from the same Anthropic address range, and an address would identify people. A client on the
  2025-11-25 protocol initializes and sends back the session id this server signed, so each conversation has its
  own bucket; the 2026-07-28 protocol has no initialize and no session id, so nothing tells those callers apart and
  they share one bucket sized for many people. Over a limit, HTTP 429 with a plain-words JSON-RPC error that says
  whose limit it was, and Retry-After.
- Sources the hub release can't serve (a contract version mismatch) are logged once by dataset id and reason on
  the operators' log (hub.ops_event) and listed by /healthz under datasets_not_served.
- Fails closed under an egress proxy: with HDR_HTTPS_PROXY set, fetch.py's check against private or loopback
  addresses is advisory (the proxy does its own DNS lookup), so the server refuses to start unless
  HDR_PROXY_ENFORCES_ALLOWLIST=1 declares that the proxy itself allows only the catalogued publisher hosts on
  public addresses (check_egress). Local CLI use is unchanged.
- Privacy: no request body, tool argument, query string, prompt, session id or IP address is ever logged.
  uvicorn's access log is off; every other library's log record is reduced to its logger name, level and
  exception type. The only log lines with content are aggregate counters (tool name, status, latency bucket),
  operator events (hub.ops_event) and the call log (calllog.py: each call's tool, outcome, time and the provenance
  of the datasets it read), all of them catalogue, release and snapshot identifiers checked to be plain tokens.
  No analytics, no telemetry.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hmac
import json
import logging
import os
import secrets
import sys
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from health_data_registry import __version__, calllog, limits, tools
from health_data_registry.deadline import DeadlineExceeded, call_deadline, stragglers
from health_data_registry.fetch import EXTRA_CA_ENV, PROXY_ENV, FetchRefused, _proxy_from_env
from health_data_registry.hub import OPS_LOGGER, OPS_TOKEN
from health_data_registry.isolation import POISONED
from health_data_registry.paging import page_budget, sign, wire_size
from health_data_registry.server import Fmt, Out

# The project's open data hub. The hosted server reads only its tagged releases.
HOSTED_HUB = "hf://datasets/jtouley/health-data-registry"
MCP_PATH = "/mcp"
SESSION_HEADER = "mcp-session-id"
METRICS_LOGGER = "health_data_registry.hosted.metrics"
ANONYMOUS = "anonymous"  # the one rate-limit bucket for calls without a session id this server signed
PUBLIC_BINDS = frozenset({"0.0.0.0", "::"})  # noqa: S104 - the explicitly public addresses (the Space)

log = logging.getLogger(METRICS_LOGGER)


def check_limits(cfg: HostedConfig) -> None:
    """Refuse to start when a page could never fit under the result cap (every long answer would be dropped)."""
    budget = page_budget()  # raises on a bad HDR_PAGE_CHARS
    if budget > cfg.max_result_chars:
        raise ValueError(
            f"HDR_PAGE_CHARS ({budget:,}) is above HDR_MAX_RESULT_CHARS ({cfg.max_result_chars:,}), so long "
            "answers would be refused instead of paged. Set HDR_PAGE_CHARS below the cap, or unset both."
        )


PROXY_OPT_IN_ENV = "HDR_PROXY_ENFORCES_ALLOWLIST"
PROXY_OPT_IN_VALUE = "1"


class StartRefused(ValueError):
    """The hosted server will not start as configured; the message says why and what to do, in plain words."""


def check_egress(environ: Mapping[str, str] | None = None) -> None:
    """Refuse to start when fetches would go through an egress proxy nobody has vouched for.

    Under HDR_HTTPS_PROXY the proxy resolves the publisher's host itself, so fetch.py's refusal of private and
    loopback addresses is advisory: the TCP target is no longer the address that was checked. A hosted server
    fetches live on behalf of anyone, so it fails closed unless the operator declares, with
    HDR_PROXY_ENFORCES_ALLOWLIST=1 and nothing else, that the proxy itself allows only the catalogued publisher
    hosts on public addresses. Any other value of the opt-in is refused too, so a "0", "false" or "no" never
    reads as yes. With the opt-in, the proxy address is checked here as fetch.py would check it, so a bad one
    stops the server now instead of failing every live fetch later. The local CLI never calls this; its
    behaviour is unchanged.

    The decision is taken once, at start-up (main and build_hosted both call it): code must never set
    HDR_HTTPS_PROXY at run time, because a proxy set after start-up is not covered by this check.
    """
    env = os.environ if environ is None else environ
    proxy = env.get(PROXY_ENV, "").strip()
    opt_in = env.get(PROXY_OPT_IN_ENV, "")
    if not proxy:
        if opt_in:
            log.warning(
                "%s is set but %s is not, so the opt-in has nothing to vouch for; unset it so a proxy added "
                "later is not taken as vouched for",
                PROXY_OPT_IN_ENV,
                PROXY_ENV,
            )
        return
    if opt_in == PROXY_OPT_IN_VALUE:
        try:
            parsed = _proxy_from_env(env)
        except FetchRefused as e:  # the address is never echoed: fetch.py's sentence doesn't contain it
            raise StartRefused(
                f"The hosted server did not start: {e} Next step: set {PROXY_ENV} to http://host:port, with no "
                f"credentials, or unset it (see docs/dev/hosting.md)."
            ) from e
        where = f"{parsed.host}:{parsed.port}" if parsed else "?"  # non-blank, so the parser returned one
        log.warning(
            "%s is set and %s=1 declares that the proxy at %s allows only the catalogued publisher hosts on "
            "public addresses; the server's own check against private or loopback addresses is advisory behind "
            "it, and %s (if set) is trusted for every publisher",
            PROXY_ENV,
            PROXY_OPT_IN_ENV,
            where,
            EXTRA_CA_ENV,
        )
        return
    if opt_in:
        raise StartRefused(
            f"The hosted server did not start: {PROXY_ENV} is set, and {PROXY_OPT_IN_ENV} is {opt_in!r}, which "
            f"isn't a yes (only '{PROXY_OPT_IN_VALUE}' is). Behind that proxy the server can't stop a fetch from "
            f"reaching a private or loopback address. Next step: unset {PROXY_ENV}, or set "
            f"{PROXY_OPT_IN_ENV}={PROXY_OPT_IN_VALUE} only if that proxy allows nothing but the catalogued "
            "publisher hosts on public addresses (see docs/dev/hosting.md)."
        )
    raise StartRefused(
        f"The hosted server did not start: {PROXY_ENV} is set. That proxy looks up addresses itself, so the "
        "server can't stop a fetch from reaching a private or loopback address. Next step: unset "
        f"{PROXY_ENV}. If the proxy allows only the catalogued publisher hosts on public addresses, set "
        f"{PROXY_OPT_IN_ENV}={PROXY_OPT_IN_VALUE} instead (see docs/dev/hosting.md)."
    )


def default_cache_dir() -> Path:
    """HDR_CACHE_DIR; else /data (a Space's attached storage) when writable; else /tmp."""
    env = os.environ.get("HDR_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    data = Path("/data")
    if data.is_dir() and os.access(data, os.W_OK):
        return data / "health-data-registry"
    return Path("/tmp/health-data-registry")  # noqa: S108 - the Space's own scratch disk, nothing shared


def _limit(lim: limits.Limit) -> Any:
    return field(default_factory=lim.read)


def _whole(lim: limits.Limit) -> Any:
    return field(default_factory=lambda: int(lim.read()))


@dataclass(frozen=True)
class HostedConfig:
    """The hosted server's settings: the hub and cache, and every limit as limits.py declares it."""

    hub_url: str = field(default_factory=lambda: os.environ.get("HDR_HUB") or HOSTED_HUB)
    cache: Path = field(default_factory=default_cache_dir)
    tool_timeout_s: float = _limit(limits.TOOL_TIMEOUT)
    max_result_chars: int = _whole(limits.MAX_RESULT_CHARS)
    rate_per_session: float = _limit(limits.RATE_PER_SESSION)
    rate_sessionless: float = _limit(limits.RATE_SESSIONLESS)
    rate_global: float = _limit(limits.RATE_GLOBAL)
    rate_keys: int = _whole(limits.RATE_KEYS)
    max_request_bytes: int = _whole(limits.MAX_REQUEST_BYTES)
    max_waiting: int = _whole(limits.MAX_WAITING)
    grace_s: float = _limit(limits.GRACE)
    live_read_s: float = _limit(limits.LIVE_READ)
    live_failure_s: float = _limit(limits.LIVE_FAILURE_KEPT)
    metrics_every_s: float = _limit(limits.METRICS_EVERY)
    # Poisoned this long without clearing, the server exits so the platform starts a fresh one (nothing else would).
    poisoned_exit_s: float = _limit(limits.POISONED_EXIT)


# ----------------------------------------------------------------------------------------------- counters


def latency_bucket(seconds: float) -> str:
    for limit, name in ((1, "<1s"), (5, "1-5s"), (30, "5-30s"), (120, "30-120s")):
        if seconds < limit:
            return name
    return ">120s"


class Metrics:
    """Aggregate counters only: (tool, status, latency bucket) -> count. Logged as a summary now and then."""

    def __init__(self, every_s: float = 3600, clock: Callable[[], float] = time.monotonic) -> None:
        self.counts: Counter[tuple[str, str, str]] = Counter()
        self._every = every_s
        self._clock = clock
        self._last = clock()
        self._lock = threading.Lock()

    def record(self, tool: str, status: str, seconds: float) -> None:
        with self._lock:
            self.counts[(tool, status, latency_bucket(seconds))] += 1
            due = self._clock() - self._last >= self._every
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            summary = {"|".join(k): v for k, v in sorted(self.counts.items())}
            self.counts.clear()
            self._last = self._clock()
        if summary:
            log.info("tool calls since last summary: %s", json.dumps(summary))


# ------------------------------------------------------------------------------------------- the guard


def too_large_message(size: int, limit: int) -> str:
    return (
        f"One row of this answer is too long to send in a reply (about {size:,} characters; the limit is "
        f"{limit:,}), so nothing was sent. Ask again for fewer columns or one measure, or use describe_dataset to "
        "see which columns hold long text."
    )


BUSY = (
    "The hosted server is busy answering other questions and couldn't start this one in time, so no numbers "
    "are shown. Try again in a minute."
)


class CallGuard:
    """Runs one tool body under the hosted rules (server.Guard): a deadline, one engine user, the size cap.

    The engine lock is never held past a call's deadline. A query runs in a child process that isolation.py kills
    at its own timer, at the deadline; that kill, not this guard, stops a query. When a body ignores its deadline
    anyway (stuck inside a library call outside a query), the guard interrupts the engine connections (which
    stops only work running in this process: the stdio engine's own queries, never a child's), takes the lock back
    from the stuck worker and answers. The worker never releases a lock it no longer owns. A thread can't be
    killed, so until the stuck worker ends the engine is poisoned: every new call is refused in plain words
    (POISONED) before it touches the engine, so nothing the stuck worker does can mix with the next question. The
    same holds while a query child won't die (isolation.Isolation.poisoned) or a bounded download outlived its
    call (deadline.stragglers). The onset is logged once with its cause, /healthz shows the cause and since when,
    and after cfg.poisoned_exit_s still poisoned the process exits so the platform restarts it. At most
    cfg.max_waiting calls queue for the engine; the rest get BUSY at once.
    """

    def __init__(
        self, cfg: HostedConfig, metrics: Metrics, engine: Any = None, *,
        clock: Callable[[], float] = time.monotonic, exit_fn: Callable[[], None] | None = None,
    ) -> None:  # fmt: skip
        self.cfg = cfg
        self.metrics = metrics
        self.engine = engine
        self._clock = clock
        self._exit = exit_fn or (lambda: os._exit(70))  # EX_SOFTWARE: a stuck thread would block a clean exit
        self._since: float | None = None  # clock() when the engine became poisoned
        self._since_wall: str | None = None  # the same moment, for /healthz
        self._reasons: list[str] = []
        self._lock = threading.Lock()  # query.Engine holds one DuckDB connection and is not thread safe
        self._state = threading.Lock()  # guards _owner and _waiting
        self._owner: object | None = None  # the call that holds _lock now
        self._waiting = 0
        self._stuck: list[threading.Thread] = []  # workers that outlived their deadline and are still running

    def poison_reasons(self) -> list[str]:
        """What is still running past its call, in plain words; empty when the engine is clean."""
        with self._state:
            self._stuck = [t for t in self._stuck if t.is_alive()]
            stuck = bool(self._stuck)
        isolation = getattr(self.engine, "isolation", None)
        reasons = []
        if stuck:
            reasons.append("a tool call is still running past its deadline")
        if stragglers() > 0:
            reasons.append("a hub download is still running after its call gave up")
        if isolation is not None and bool(isolation.poisoned()):
            reasons.append("a query process did not stop when it was killed")
        return reasons

    def poisoned(self) -> bool:
        """True while anything that outlived its call is still running; it clears itself when they end.

        Logs the onset once with its cause and the clearing once; exits the process once it has lasted
        cfg.poisoned_exit_s, since only a restart clears work that never ends.
        """
        reasons = self.poison_reasons()
        now = self._clock()
        with self._state:
            if reasons and self._since is None:
                self._since = now
                self._since_wall = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
                log.warning("engine poisoned: %s; questions are refused until it ends", "; ".join(reasons))
            elif not reasons and self._since is not None:
                log.warning("engine no longer poisoned after %.0f s", now - self._since)
                self._since = self._since_wall = None
            self._reasons = reasons
            overdue = self._since is not None and now - self._since >= self.cfg.poisoned_exit_s
        if overdue:
            log.warning("engine poisoned for over %.0f s; exiting so the platform restarts the server",
                        self.cfg.poisoned_exit_s)  # fmt: skip
            self._exit()
        return bool(reasons)

    def poison_status(self) -> dict[str, Any]:
        """For /healthz: why the engine is poisoned, since when, and when the server restarts itself."""
        poisoned = self.poisoned()
        with self._state:
            since, wall, reasons = self._since, self._since_wall, list(self._reasons)
        return {
            "poisoned": poisoned,
            "poisoned_since": wall if poisoned else None,
            "poisoned_for_s": round(self._clock() - since, 1) if poisoned and since is not None else None,
            "poisoned_reasons": reasons,
            "restarts_after_s": self.cfg.poisoned_exit_s,
        }

    def _interrupt(self) -> None:
        """Interrupt every connection a call may be using: the engine's and its pinned engines' (later pages)."""
        engines = getattr(self.engine, "engines", None)
        for eng in engines() if callable(engines) else [self.engine]:
            con = getattr(eng, "_con", None)
            if con is not None:
                with contextlib.suppress(Exception):  # best effort; the deadline answer goes out regardless
                    con.interrupt()

    def _acquire(self, owner: object, timeout: float) -> bool:
        with self._state:
            if self._waiting >= self.cfg.max_waiting:
                return False
            self._waiting += 1
        try:
            got = self._lock.acquire(timeout=max(0.0, timeout))
        finally:
            with self._state:
                self._waiting -= 1
        if got:
            with self._state:
                self._owner = owner
        return got

    def _release(self, owner: object) -> None:
        """Release the lock if `owner` still holds it (the guard may have taken it back already)."""
        with self._state:
            if self._owner is not owner:
                return
            self._owner = None
        self._lock.release()

    def __call__(self, tool: str, fn: Callable[[], Out], fmt: Fmt) -> Out:
        start = time.monotonic()
        budget = self.cfg.tool_timeout_s
        box: dict[str, Any] = {"status": "error"}
        owner = object()

        if self.poisoned():  # refused before any thread or lock: the earlier work may still be running
            self.metrics.record(tool, "poisoned", time.monotonic() - start)
            return tools.message(POISONED, fmt, refused="busy")

        def work() -> None:
            calllog.DECLINED.set(None)
            if not self._acquire(owner, budget - (time.monotonic() - start)):
                box["status"], box["out"] = "busy", tools.message(BUSY, fmt, refused="busy")
                return
            try:
                if self.poisoned():  # became poisoned while this call waited for the engine
                    box["status"], box["out"] = "poisoned", tools.message(POISONED, fmt, refused="busy")
                    return
                left = budget - (time.monotonic() - start)
                calllog.forget(self.engine)  # this call's datasets only, for the call log
                with call_deadline(left):
                    box["out"], box["status"] = fn(), "ok"
                box["declined"] = calllog.DECLINED.get()
            except DeadlineExceeded:
                box["status"] = "timeout"
                box["out"] = tools.refusal(DeadlineExceeded(budget), fmt)
            except Exception as e:  # noqa: BLE001 - every failure becomes plain words
                box["status"] = "refused" if getattr(e, "code", None) else "error"
                box["out"] = tools.refusal(e, fmt)
            finally:
                if box["status"] not in (
                    "busy",
                    "poisoned",
                ):  # it held the engine: what it read, even if refused
                    box["served"] = calllog.served(self.engine)
                self._release(owner)

        worker = threading.Thread(target=copy_context().run, args=(work,), daemon=True, name=f"tool-{tool}")
        worker.start()
        worker.join(budget + self.cfg.grace_s)
        if worker.is_alive():  # the body ignored its deadline (e.g. inside a library call): answer anyway
            self._interrupt()
            with self._state:
                self._stuck.append(worker)  # poisoned until it ends: no new call runs beside it
            self._release(owner)  # never let the stuck worker hold the engine for the calls behind it
            box["status"], box["out"] = "timeout", tools.refusal(DeadlineExceeded(budget), fmt)
        out: Out = box["out"]
        size = wire_size(out)
        if size > self.cfg.max_result_chars:
            box["status"] = "too_large"
            out = tools.message(too_large_message(size, self.cfg.max_result_chars), fmt, refused="too_large")
        self.metrics.record(tool, box["status"], time.monotonic() - start)
        # Full provenance of the answer, for the operators only: identifiers, never the question (calllog.py).
        outcome = calllog.outcome_of(box["status"], box.get("declined"))
        calllog.write(calllog.build(tool, outcome, box.get("served") or []))
        return out


# ---------------------------------------------------------------------------------------- rate limits


class RateLimiter:
    """Token buckets in tool calls per minute (bursts up to that many): one per MCP session, one shared by every
    call without a session id this server signed (ANONYMOUS), and one overall.

    A call is checked against its own bucket and the overall one before a token is taken from either, so a refused
    call costs nothing and writes nothing; the map is trimmed on every check, so it stays under `max_keys` however
    many session ids arrive. Nothing here identifies a person: a session id is a random nonce the server signed,
    and calls without one are not told apart at all.
    """

    def __init__(
        self,
        per_session: float,
        overall: float,
        clock: Callable[[], float] = time.monotonic,
        *,
        sessionless: float | None = None,
        max_keys: int = int(limits.RATE_KEYS.default),
    ) -> None:
        self.per_session = per_session
        self.sessionless = per_session if sessionless is None else sessionless
        self.overall = overall
        self.max_keys = max_keys
        self._clock = clock
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def _level(self, key: str, per_min: float, now: float) -> float:
        tokens, then = self._buckets.get(key, (per_min, now))
        return min(per_min, tokens + (now - then) * per_min / 60)

    def check(self, session: str | None) -> tuple[str, float] | None:
        """None if the call may go ahead; else (which limit: session, sessionless or overall; seconds to wait)."""
        with self._lock:
            try:
                now = self._clock()
                key, which, rate = (
                    ("s:" + session, "session", self.per_session)
                    if session is not None
                    else (ANONYMOUS, "sessionless", self.sessionless)
                )
                mine = self._level(key, rate, now)
                if mine < 1:
                    return which, (1 - mine) * 60 / rate
                everyone = self._level("*", self.overall, now)
                if everyone < 1:
                    return "overall", (1 - everyone) * 60 / self.overall
                self._buckets[key] = (mine - 1, now)
                self._buckets["*"] = (everyone - 1, now)
                self._buckets.move_to_end(key)
                return None
            finally:
                while len(self._buckets) > self.max_keys:
                    self._buckets.popitem(last=False)


def rate_limited_message(which: str, wait: float) -> str:
    """The 429 message, naming whose limit was reached: this conversation's, or the server's as a whole (calls
    without a session are not told apart, so for them it is everyone's, never "this conversation")."""
    seconds = max(1, round(wait))
    when = f"Wait about {seconds} second{'s' if seconds != 1 else ''} and ask again; nothing was lost."
    if which == "session":
        return f"Too many questions from this conversation in the last minute, so this one wasn't run. {when}"
    return (
        "The hosted server has had too many questions from everyone using it in the last minute, so this one "
        f"wasn't run. {when}"
    )


def new_session_id() -> str:
    """An opaque session id this server can recognise later: a random nonce, then its signature."""
    nonce = secrets.token_hex(16)
    return f"{nonce}.{sign('session', nonce)}"


def _session_id(scope: Scope) -> str | None:
    """The client's session id, only if this server issued it (signed); anything else counts as no session."""
    for k, v in scope.get("headers", []):
        if k == SESSION_HEADER.encode():
            nonce, _, sig = str(v.decode("latin-1")).partition(".")
            if len(nonce) == 32 and len(sig) == 32 and hmac.compare_digest(sig, sign("session", nonce)):
                return nonce
            return None
    return None


def _content_length(scope: Scope) -> int | None:
    for k, v in scope.get("headers", []):
        if k == b"content-length":
            raw = v.decode("latin-1").strip()
            return int(raw) if raw.isdigit() else None
    return None


def too_large_request(limit: int) -> str:
    return (
        f"This request is larger than the hosted server accepts (over {limits.size_words(limit)}), so it wasn't "
        "read. A question to this server is a few thousand characters at most: ask it again in fewer words."
    )


class HostedMiddleware:
    """Rate limits tool calls and hands out an opaque session id on initialize. Logs nothing about requests."""

    def __init__(
        self, app: ASGIApp, limiter: RateLimiter, metrics: Metrics, tool_names: set[str],
        max_request_bytes: int = int(limits.MAX_REQUEST_BYTES.default),
    ) -> None:  # fmt: skip
        self.max_request_bytes = max_request_bytes
        self.app = app
        self.limiter = limiter
        self.metrics = metrics
        self.tool_names = tool_names

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].rstrip("/") != MCP_PATH or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > self.max_request_bytes:
            await _request_too_large(self.max_request_bytes)(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_request_bytes:  # stop reading at the cap: nothing more is held in memory
                await _request_too_large(self.max_request_bytes)(scope, receive, send)
                return
            chunks.append(chunk)
            more = message.get("more_body", False)
        body = b"".join(chunks)
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        try:
            msg = json.loads(body)
        except ValueError:
            msg = None  # the SDK answers malformed bodies itself
        session = _session_id(scope)
        if isinstance(msg, dict) and msg.get("method") == "tools/call":
            params = msg.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            # A client sends any JSON here: only a known tool name is a label; anything else (a list, an
            # object) is "other" and still counts against the limit, never a crash before it.
            tool = name if isinstance(name, str) and name in self.tool_names else "other"
            limited = self.limiter.check(session)
            if limited is not None:
                which, wait = limited
                self.metrics.record(tool, "rate_limited", 0.0)
                await _too_many(msg.get("id"), which, wait)(scope, replay, send)
                return
        if isinstance(msg, dict) and msg.get("method") == "initialize" and session is None:
            new_id = new_session_id()

            async def send_with_session(message: Message) -> None:
                if message["type"] == "http.response.start" and message["status"] == 200:
                    headers = list(message.get("headers", []))
                    if not any(k.lower() == SESSION_HEADER.encode() for k, _ in headers):
                        headers.append((SESSION_HEADER.encode(), new_id.encode()))
                    message = {**message, "headers": headers}
                await send(message)

            await self.app(scope, replay, send_with_session)
            return
        await self.app(scope, replay, send)


def _request_too_large(limit: int) -> Response:
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": too_large_request(limit)}}
    return JSONResponse(body, status_code=413)


def _too_many(request_id: Any, which: str, wait: float) -> Response:
    body = {
        "jsonrpc": "2.0",
        "id": request_id if isinstance(request_id, str | int) else None,
        "error": {"code": -32000, "message": rate_limited_message(which, wait)},
    }
    return JSONResponse(body, status_code=429, headers={"Retry-After": str(max(1, round(wait)))})


# ---------------------------------------------------------------------------------------------- logging


class PrivacyFilter(logging.Filter):
    """Only the counters logger speaks freely; every other record keeps its logger, level and exception type.

    Libraries (the MCP SDK, uvicorn, httpx2, pydantic) can put request content in a message or an exception
    (a validation error quotes its input), so their text never reaches the log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == METRICS_LOGGER:
            return True
        if record.name == OPS_LOGGER and _plain_tokens(record):
            return True
        if record.name == calllog.CALL_LOGGER and calllog.plain_record(record):
            return True  # the call log: catalogue, release and snapshot identifiers only (calllog.py)  # an operator event: catalogue and release identifiers only (hub.ops_event)
        if record.levelno < logging.WARNING:
            return False
        kind = record.exc_info[1].__class__.__name__ if record.exc_info and record.exc_info[1] else None
        record.msg = f"{record.name}: {record.levelname.lower()}" + (f" ({kind})" if kind else "")
        record.msg += " - details withheld so no question or argument is ever logged"
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


def _plain_tokens(record: logging.LogRecord) -> bool:
    """An operator event whose every argument is a plain identifier token, with no exception attached; anything
    else is redacted like a library record, so a mistake upstream can't put a question in the log."""
    args = record.args if isinstance(record.args, tuple) else ()
    return (
        not record.exc_info
        and bool(args)
        and all(isinstance(a, str) and OPS_TOKEN.fullmatch(a) for a in args)
        and set(str(record.msg).replace("%s", "").replace("=", "").split()) == set()
    )


_LIBRARY_LOGGERS = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "mcp",
    "httpx2",
    "httpcore2",
    "httpx",
    "httpcore",
    "huggingface_hub",
)


def configure_logging(stream: Any = None) -> logging.Handler:
    """Replace every root handler with one privacy-filtered handler, and silence the libraries' own handlers."""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.addFilter(PrivacyFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    # The HTTP client the lock installs is httpx2 (logging as httpx2 and httpcore2); httpx and httpcore stay
    # listed so a dependency that brings the old client back is silenced too.
    for name in _LIBRARY_LOGGERS:
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    return handler


# ------------------------------------------------------------------------------------------------- app


@dataclass
class Hosted:
    """Everything one hosted process holds: the engine, the guard, the limiter, the counters, the warm state."""

    cfg: HostedConfig
    registry: Any
    engine: Any
    guard: CallGuard
    limiter: RateLimiter
    metrics: Metrics
    warm: dict[str, Any] = field(default_factory=lambda: {"done": False, "release": None})

    def not_served(self) -> dict[str, str]:
        """Sources in the registry the hub release can't serve on this server (dataset id -> reason code), read from
        the release manifest only; empty until the release has been read. For /healthz and the operators' log."""
        hub = getattr(self.engine, "hub", None)
        if hub is None or getattr(hub, "_release", None) is None:
            return {}
        out: dict[str, str] = {}
        for ds in self.registry:
            if not ds.entry.licence.redistribution or ds.entry.tier == "private":
                continue
            try:
                why = hub.readable(ds)
            except (ValueError, OSError) as e:  # a HubError (a ValueError) or the cache: never fails the page
                out[ds.id] = str(getattr(e, "code", "unreadable"))
                continue
            if why is not None and why.code != "not_on_hub":  # a source the release lists but can't be read
                out[ds.id] = why.code
        return out

    def warm_up(self) -> None:
        """Resolve the hub release and read its manifest, so the first question needn't wait for it."""
        try:
            hub = self.engine.hub
            if hub is not None:
                self.warm["release"] = hub.revision()
                hub.release()
                self.not_served()  # each source the release can't serve is logged once (hub.ops_event)
            self.engine.connect()
        except Exception as e:  # noqa: BLE001 - a failed warm-up is retried by the first question
            log.info("warm start incomplete: %s", getattr(e, "code", e.__class__.__name__))
        finally:
            isolation = getattr(self.engine, "isolation", None)
            if isolation is not None:  # one tiny query, so /healthz says whether the memory limit took effect
                with contextlib.suppress(Exception):
                    isolation.measure()
            self.warm["done"] = True


def build_hosted(
    cfg: HostedConfig | None = None,
    registry: Any = None,
    engine: Any = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    host: str = "127.0.0.1",
    egress_checked: bool = False,
) -> tuple[Any, Hosted]:
    """The ASGI app and its state. Pass `registry` and `engine` in tests; the defaults read the hub release.

    `host` is the address the server binds to: Host and Origin are checked unless it is explicitly public.
    Without an `engine`, the app fetches live, so it gets the egress check (check_egress) whatever its entry
    point; `egress_checked` only says the caller (main) has already run it, so its warning isn't logged twice.
    """
    if engine is None and not egress_checked:
        check_egress()
    from health_data_registry.hub import Hub
    from health_data_registry.isolation import Isolation
    from health_data_registry.query import Engine
    from health_data_registry.registry import load_registry
    from health_data_registry.server import build_server

    cfg = cfg or HostedConfig()
    reg = registry or load_registry()
    if engine is None:
        cfg.cache.mkdir(parents=True, exist_ok=True)
        hub = Hub(url=cfg.hub_url, cache=cfg.cache)
        # Never a local lake: an empty directory that nothing writes to, so only the hub and live tiers answer.
        # Every query runs in a killable child process (isolation.py).
        engine = Engine(registry=reg, lake=cfg.cache / "no-local-lake", hub=hub, cache=cfg.cache,
                        isolation=Isolation(), live_read_s=cfg.live_read_s,
                        live_failure_s=cfg.live_failure_s)  # fmt: skip
    metrics = Metrics(cfg.metrics_every_s, clock=clock)
    guard = CallGuard(cfg, metrics, engine)
    limiter = RateLimiter(cfg.rate_per_session, cfg.rate_global, clock=clock, sessionless=cfg.rate_sessionless,
                          max_keys=cfg.rate_keys)  # fmt: skip
    state = Hosted(cfg, reg, engine, guard, limiter, metrics)
    mcp = build_server(reg, engine, guard=guard)

    async def healthz(_: Request) -> Response:
        poison = guard.poison_status()
        poisoned = poison["poisoned"]
        isolation = getattr(engine, "isolation", None)
        not_served = state.not_served()
        return JSONResponse(
            {
                "status": "poisoned" if poisoned else ("degraded" if not_served else "ok"),
                # Sources this server can't read from its release right now (dataset id -> reason code). The server
                # still answers everything else, so this is not a failed health check.
                "datasets_not_served": not_served,
                **poison,
                "version": __version__,
                "warm": state.warm["done"],
                "release": state.warm["release"],
                "query_isolation": isolation.status() if isolation is not None else None,
            },
            status_code=503 if poisoned else 200,
        )

    async def index(request: Request) -> Response:
        return PlainTextResponse(
            "health-data-registry: a read-only MCP server for clinicians.\n\nTo use it in Claude, add a custom "
            f"connector with this address: {connector_url(request)}\nThere is no sign-in, and your questions are "
            "never logged.\n"
        )

    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        host=host,
        transport_security=transport_security(host),
    )
    app.add_route("/healthz", healthz, methods=["GET"])
    app.add_route("/", index, methods=["GET"])
    names = {t.name for t in mcp._tool_manager.list_tools()}
    return HostedMiddleware(app, limiter, metrics, names, cfg.max_request_bytes), state


def transport_security(host: str) -> TransportSecuritySettings | None:
    """DNS-rebinding protection (Host and Origin checks) unless the bind address is explicitly public.

    None lets the SDK decide: off for 0.0.0.0 or :: (the Space, behind its own proxy), and its localhost allowlist
    for 127.0.0.1, localhost and ::1. Any other address gets an allowlist of just that address.
    """
    if host in PUBLIC_BINDS or host in ("127.0.0.1", "localhost", "::1"):
        return None
    name = f"[{host}]" if ":" in host else host
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[name, f"{name}:*"],
        allowed_origins=[f"http://{name}", f"http://{name}:*", f"https://{name}", f"https://{name}:*"],
    )


def connector_url(request: Request) -> str:
    """The address to add in Claude, built from the request (only ever displayed, never followed)."""
    base = str(request.base_url).rstrip("/")
    if request.headers.get("x-forwarded-proto") == "https" and base.startswith("http://"):
        base = "https://" + base.removeprefix("http://")  # behind the Space's HTTPS proxy
    return base + MCP_PATH


def uvicorn_config(app: Any, host: str, port: int) -> Any:
    """uvicorn with no access log and no logging setup of its own (so the privacy filter sees everything).

    Nothing is left for uvicorn to guess: the interface is named (ASGI 3), and the app is handed over as a factory,
    so uvicorn never probes it by calling it with no arguments. A wrapper around the middleware (a profiler, a
    mutation-testing trampoline) can then never be mistaken for a factory or for an ASGI 2 app.
    """
    import uvicorn

    return uvicorn.Config(
        lambda: app, factory=True, interface="asgi3", host=host, port=port, access_log=False, log_config=None,
        server_header=False, proxy_headers=False,
    )  # fmt: skip


def main(host: str = "127.0.0.1", port: int = 7860) -> None:
    import uvicorn

    configure_logging()  # first, so check_egress's warning goes through the privacy-filtered handler
    check_egress()
    try:
        cfg = HostedConfig()
        check_limits(cfg)
    except ValueError as e:  # a bad limit: the same plain refusal, never a traceback
        raise StartRefused(f"The hosted server did not start: {e}") from e
    app, state = build_hosted(cfg, host=host, egress_checked=True)
    configure_logging()  # the SDK set up its own handler while the server was built; take it back
    threading.Thread(target=state.warm_up, daemon=True, name="warm-up").start()
    log.info("serving %s on port %d", MCP_PATH, port)
    uvicorn.Server(uvicorn_config(app, host, port)).run()
