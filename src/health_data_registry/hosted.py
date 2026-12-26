"""The hosted, read-only MCP server over Streamable HTTP: the connector clinicians add in Claude, no sign-in.

`health-data-registry serve --http` runs it (a Hugging Face Docker Space in production; see docs/dev/hosting.md).
The same tools as the stdio server (server.build_server), with these rules on top:

- Serves every dataset the hub release holds. One that hasn't passed the go-live checks (golive.py, hard rule
  17) is answered all the same (ADR 0024), and so is a restricted source, read live or
  from its private store (ADR 0027). HDR_SOURCES_OFF switches sources off by id (Registry.switched).
- Reads only an immutable release of the open data hub (HDR_HUB, default HOSTED_HUB; resolved once to its
  newest release-<date> tag it can read and kept for the life of the process) and restricted sources read live per their
  rules (live.py, memory only). Never a local lake: the engine's lake is an empty directory nothing writes to.
- Stateless Streamable HTTP (the SDK's stateless_http): no server-side session state, so a restart or a
  Space waking from sleep never breaks a client. No session id is handed out or kept.
- A request body over MAX_BODY_BYTES (1 MiB; a tool call is a few KB) is refused with 413 before more is read.
- Bound to 127.0.0.1 unless told otherwise; bound anywhere else without HDR_SIGNING_KEY or the platform's
  SPACE_SIGNING_SECRET, it warns at start that page pins won't survive a restart (warn_unsigned). The Host and Origin headers are checked (DNS-rebinding protection)
  whenever the bind address isn't the explicitly public 0.0.0.0 or ::.
- One deadline per tool call (HDR_TOOL_TIMEOUT_S, default 200 s, under claude.ai's 240 s) that caps every
  fetch, retry and download (deadline.py); one call reads the engine at a time, and a call that can't get the
  engine before its deadline gets a plain BUSY answer, as does a call made while deadline.MAX_STRAGGLERS
  downloads are still running past earlier deadlines. Tools that need no engine (ENGINE_FREE_TOOLS) run beside
  it, at most HDR_ENGINE_FREE_CALLS at once (default 2), and one more gets BUSY at once.
- Every query runs in a child process with an OS memory limit and a hard kill at the deadline (isolation.py), so
  no query can outrun its deadline, crash the server or touch the server's state. Anything that outlives
  its call anyway (a child that won't die, a tool body stuck in a library call, a hub download still running)
  poisons the engine until it ends: new questions get a plain BUSY refusal that says so, /healthz reports the
  cause and since when, and after HDR_POISONED_EXIT_S (900 s) the server exits so it can be started afresh.
- Long answers come in pages (paging.py, in the tools layer, so stdio and the CLI page the same way): each page
  stays under HDR_PAGE_CHARS (default 120,000, both copies counted), carries real rows, its provenance and the
  exact call for the next page; a row too long for any page comes whole on a page of its own. No answer is cut or
  refused for its length (the maintainer's decision on #780); only a query whose reply is more than the server can
  hold (HDR_QUERY_REPLY_MB, isolation.py) is declined, with how to narrow it. There is no rate
  limit (the maintainer's decision of 12 Dec 2026: "I'd prefer the tool, through our validation always give an
  answer versus all these hard limits"). HDR_MAX_RESULT_CHARS (default 140,000) is about what claude.ai takes per
  result: HDR_PAGE_CHARS may not be above it, so a page always fits. It refuses none.
- Fails closed under an egress proxy: with HDR_HTTPS_PROXY set, fetch.py's check against private or loopback
  addresses is advisory (the proxy does its own DNS lookup), so the server refuses to start unless
  HDR_PROXY_ENFORCES_ALLOWLIST=<host:port>, naming that same proxy, declares that the proxy itself allows only
  the catalogued publisher hosts on public addresses (check_egress). Local CLI use is unchanged.
- Privacy: no request body, tool argument, query string, prompt, session id or IP address is ever logged.
  uvicorn's access log is off; every other library's log record is reduced to its logger name, level and
  exception type. Log times are to the hour. The only log lines with content are content-free counters, one
  summary per clock hour: tool name, outcome (answered, refused with its kind, failed) and latency bucket; and,
  for each catalog source a call read, its rows bucket (or `failed`, when a read of it didn't finish) and the
  answer's size bucket (the maintainer's decision of 12 Dec 2026). Each label comes from an enumeration in code (Metrics). They stay on the server; nothing is sent
  anywhere (no telemetry). `caps-report` reads them back from the log.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ipaddress
import json
import logging
import math
import os
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, cast
from urllib.parse import urlsplit

from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from health_data_registry import __version__, built_files, private, tools
from health_data_registry.adapters.pdf_table import reports
from health_data_registry.analysis import SOURCE_UNAVAILABLE
from health_data_registry.deadline import (
    BUSY,
    DeadlineExceeded,
    HelpersBusy,
    arrived_at,
    call_deadline,
    stragglers,
)
from health_data_registry.fetch import EXTRA_CA_ENV, PROXY_ENV, FetchRefused, _proxy_from_env
from health_data_registry.isolation import POISONED
from health_data_registry.paging import MIN_PAGE_CHARS, configured_key, page_budget, wire_size
from health_data_registry.query import NEXT_STEPS, SQL_NEXT_STEPS, Read, reads_in_call
from health_data_registry.registry import SOURCES_OFF_ENV, Registry, RegistryError
from health_data_registry.server import Fmt, Out

# The project's open data hub. The hosted server reads only its tagged releases.
HOSTED_HUB = "hf://datasets/jtouley/health-data-registry"
MCP_PATH = "/mcp"
METRICS_LOGGER = "health_data_registry.hosted.metrics"
GRACE_S = 10.0  # after the deadline, how long the guard waits for a fetch to notice before answering anyway
MAX_BODY_BYTES = (
    1024 * 1024
)  # a tools/call body is a few KB; anything far larger is refused before it is read
PUBLIC_BINDS = frozenset({"0.0.0.0", "::"})  # noqa: S104 - the explicitly public addresses (the Space)

log = logging.getLogger(METRICS_LOGGER)


def _env_float(name: str, default: float) -> float:
    """A positive, finite number from the environment, or the default when unset.

    Every one of these is a deadline or a counter's boundary; 0, a negative number, inf or nan would break it, so
    the server refuses to start rather than run with it.
    """
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive number; got {raw!r}. Unset it to use {default:g}.")
    return value


def _env_int(name: str, default: int, minimum: int) -> int:
    """A whole number of at least `minimum` from the environment, or the default when unset; else refuse to start."""
    from health_data_registry.isolation import _env_min_int

    return _env_min_int(name, default, minimum)


def check_limits(cfg: HostedConfig) -> None:
    """Refuse to start when a page would be over HDR_MAX_RESULT_CHARS, about what claude.ai takes per result (every
    long answer would then come in pages too large for it). This refuses a setting, never an answer."""
    budget = page_budget()  # raises on a bad HDR_PAGE_CHARS
    if budget > cfg.max_result_chars:
        raise ValueError(
            f"HDR_PAGE_CHARS ({budget:,}) is above HDR_MAX_RESULT_CHARS ({cfg.max_result_chars:,}), so every page "
            "of a long answer would be larger than claude.ai takes per result. Set HDR_PAGE_CHARS below "
            "HDR_MAX_RESULT_CHARS, or unset both."
        )


# Settings the maintainer's decision of 12 Dec 2026 retired with the limits they set; no longer read.
RETIRED_SETTINGS = ("HDR_RATE_PER_SESSION", "HDR_RATE_SESSIONLESS", "HDR_RATE_GLOBAL", "HDR_RATE_KEYS",
                    "HDR_QUERY_RESULT_MB")  # fmt: skip


def warn_retired(environ: Mapping[str, str] | None = None) -> list[str]:
    """Log one plain warning per retired setting still set, so no operator thinks a limit is in force."""
    env = os.environ if environ is None else environ
    found = [name for name in RETIRED_SETTINGS if env.get(name)]
    for name in found:
        log.warning(
            "%s is set but no longer read: there is no such limit any more (docs/dev/hosting.md); unset it",
            name,
        )
    return found


SIGNING_KEY_ENV = "HDR_SIGNING_KEY"


def _loopback(host: str) -> bool:
    """True for an address only this machine can reach (127.0.0.0/8, ::1, localhost)."""
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False  # a host name other than localhost: reachable from elsewhere, as far as we can tell


def warn_unsigned(host: str, environ: Mapping[str, str] | None = None) -> bool:
    """Log one warning when the server binds an address other machines can reach and no signing secret is set
    (paging.SIGNING_KEY_ENVS).

    Without one, page pins are signed with a random per-process key, so every restart or Space wake-up turns
    the pins clinicians hold into refusals (start again from page 1). The line names the setting only: no address,
    no value. Returns whether it warned."""
    env = os.environ if environ is None else environ
    if _loopback(host) or configured_key(env):
        return False
    log.warning(
        "%s is unset on a server other machines can reach, and the platform gives no SPACE_SIGNING_SECRET: page pins "
        "are signed with a per-process key and stop working after every restart; set it as a secret "
        "(docs/dev/hosting.md, step 4)",
        SIGNING_KEY_ENV,
    )
    return True


PROXY_OPT_IN_ENV = "HDR_PROXY_ENFORCES_ALLOWLIST"
PROXY_OPT_IN_FORM = "host:port"  # the proxy the declaration vouches for, as HDR_HTTPS_PROXY names it


class StartRefused(ValueError):
    """The hosted server will not start as configured; the message says why and what to do, in plain words."""


def _declared_proxy(value: str) -> tuple[str, int] | None:
    """The (host, port) an opt-in value names, or None when it isn't exactly `host:port` (a bare `1`, a URL,
    credentials, a path or a missing port are all None). The host is compared without case, as a URL's is."""
    try:
        parts = urlsplit(f"//{value}")
        port = parts.port
    except ValueError:
        return None
    if (
        any(c.isspace() for c in value)
        or not parts.hostname
        or port is None
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    if parts.netloc != value or parts.path or parts.query or parts.fragment:
        return None
    return parts.hostname.lower(), port


def check_egress(environ: Mapping[str, str] | None = None) -> None:
    """Refuse to start when fetches would go through an egress proxy nobody has vouched for.

    Under HDR_HTTPS_PROXY the proxy resolves the publisher's host itself, so fetch.py's refusal of private and
    loopback addresses is advisory: the TCP target is no longer the address that was checked. A hosted server
    fetches live on behalf of anyone, so it fails closed unless the operator declares, with
    HDR_PROXY_ENFORCES_ALLOWLIST=<host:port of that proxy>, that the proxy itself allows only the catalogued
    publisher hosts on public addresses. The declaration vouches for that one proxy only (#273): when it names a
    different host or port than HDR_HTTPS_PROXY, it is void, so pointing HDR_HTTPS_PROXY at a new proxy never
    inherits the old declaration. A value that isn't host:port (the old `1`, "true", a URL) is read as not set,
    with a warning that names the expected form and never the value, so a stale `=1` vouches for no proxy. With a
    matching declaration, the proxy address is checked here as fetch.py would check it, so a bad one stops the
    server now instead of failing every live fetch later. The local CLI never calls this; its behaviour is
    unchanged.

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
    declared = _declared_proxy(opt_in) if opt_in else None
    if opt_in and declared is None:
        log.warning(
            "%s is set but is not a %s, so it is read as not set and vouches for no proxy; its value must be "
            "the %s of the proxy %s names",
            PROXY_OPT_IN_ENV,
            PROXY_OPT_IN_FORM,
            PROXY_OPT_IN_FORM,
            PROXY_ENV,
        )
    if declared is not None:
        try:
            parsed = _proxy_from_env(env)
        except FetchRefused as e:  # the address is never echoed: fetch.py's sentence doesn't contain it
            raise StartRefused(
                f"The hosted server did not start: {e} Next step: set {PROXY_ENV} to http://host:port, with no "
                f"credentials, or unset it (see docs/dev/hosting.md)."
            ) from e
        where = f"{parsed.host}:{parsed.port}" if parsed else "?"  # non-blank, so the parser returned one
        if parsed is not None and (parsed.host.lower(), parsed.port) == declared:
            log.warning(
                "%s is set and %s declares that the proxy at %s allows only the catalogued publisher hosts on "
                "public addresses; the server's own check against private or loopback addresses is advisory "
                "behind it, and %s (if set) is trusted for every publisher",
                PROXY_ENV,
                PROXY_OPT_IN_ENV,
                where,
                EXTRA_CA_ENV,
            )
            return
        log.warning(
            "%s names a different proxy than %s (now %s), so the declaration is void: it vouched for another "
            "proxy, not this one",
            PROXY_OPT_IN_ENV,
            PROXY_ENV,
            where,
        )
        raise StartRefused(
            f"The hosted server did not start: {PROXY_ENV} is set, and {PROXY_OPT_IN_ENV} vouches for a "
            f"different proxy, so it doesn't cover this one. Behind an unvouched proxy the server can't stop a "
            f"fetch from reaching a private or loopback address. Next step: unset {PROXY_ENV}, or set "
            f"{PROXY_OPT_IN_ENV} to the {PROXY_OPT_IN_FORM} that {PROXY_ENV} names, only if that proxy allows "
            "nothing but the catalogued publisher hosts on public addresses (see docs/dev/hosting.md)."
        )
    raise StartRefused(
        f"The hosted server did not start: {PROXY_ENV} is set. That proxy looks up addresses itself, so the "
        "server can't stop a fetch from reaching a private or loopback address. Next step: unset "
        f"{PROXY_ENV}. If the proxy allows only the catalogued publisher hosts on public addresses, set "
        f"{PROXY_OPT_IN_ENV} to its {PROXY_OPT_IN_FORM} (the host and port {PROXY_ENV} names) instead (see "
        "docs/dev/hosting.md)."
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


@dataclass(frozen=True)
class HostedConfig:
    hub_url: str = field(default_factory=lambda: os.environ.get("HDR_HUB") or HOSTED_HUB)
    cache: Path = field(default_factory=default_cache_dir)
    tool_timeout_s: float = field(default_factory=lambda: _env_float("HDR_TOOL_TIMEOUT_S", 200.0))
    # Only the boundary of the very_large size bucket (Metrics): an answer over it is counted, never cut.
    max_result_chars: int = field(
        default_factory=lambda: _env_int("HDR_MAX_RESULT_CHARS", 140_000, minimum=MIN_PAGE_CHARS)
    )
    # At most this many engine-free calls (ENGINE_FREE_TOOLS) run at once; one more is answered BUSY at once.
    engine_free_calls: int = field(default_factory=lambda: _env_int("HDR_ENGINE_FREE_CALLS", 2, minimum=1))
    # Poisoned this long without clearing, the server exits so the platform starts a fresh one (nothing else would).
    poisoned_exit_s: float = field(default_factory=lambda: _env_float("HDR_POISONED_EXIT_S", 900))


# ----------------------------------------------------------------------------------------------- counters


# Content-free usage counters (the maintainer's decision of 9 Dec 2026): tool, outcome and latency bucket, kept in
# memory and written to the server's own log once an hour, on the hour. Nothing is sent anywhere. Every label comes
# from an enumeration in code, never from a request: a tool name only from the server's own tool list, a decline
# code only from REFUSAL_KINDS, so no argument value can become a label and the number of labels stays bounded.

SUMMARY_EVERY_S = 3600  # one summary per clock hour: no line says when within the hour a call came
MIN_WINDOW_S = 60  # a window this close to its end joins the next hour's, so no summary covers only a moment
OTHER = "other"  # any tool name or decline code not in the enumerations below
Outcome = Literal["answered", "refused", "failed"]
FAILURE_KINDS = frozenset({"error", "timeout"})  # the server couldn't answer: a fault, or out of time
# Decline codes the tools build from the engine's own faults: out of time (a query stopped at its deadline) or the
# engine failing (a query process that didn't start, crashed or gave an unreadable reply). They count as failures.
FAULT_CODES = {"too_slow": "timeout", "engine_failed": "error"}
# What the guard and the middleware decline themselves.
GUARD_KINDS = frozenset({"busy", "poisoned"})
# The tools' own decline codes. tests/test_hosted_units.py checks that every literal decline code in the source is
# here; a code missing from it is counted as "other", never as itself.
TOOL_KINDS = frozenset({
    "age_groups_mismatch", "bad_argument", "unknown_tool", "bad_contract_rule", "banded_running_total", "bad_count", "bad_encoding", "bad_fit_on", "bad_header",
    "bad_limit", "bad_partition", "bad_source_id", "blocked", "blocked_address", "browser_unavailable", "challenge_page", "disk_full",
    "host_stopped",
    "connect_failed", "crawl_delay_budget", "crawl_incomplete", "slice_spent", "damaged", "dns_failed", "dormant", "duplicate_key",
    "empty", "empty_filter", "empty_read", "forbidden_construct", "forbidden_function", "group_not_available", "host_not_allowed", "http_error",
    "hub_not_private", "hub_token_refused", "incomplete_history", "insecure_scheme", "invalid_url", "layout_changed", "missing_required",
    "multiple_statements", "needs_grouping", "needs_period", "no_age_groups", "no_data", "no_dataset_matched", "no_history", "no_pages", "partial_read",
    "no_population_by_age", "no_population_by_group", "no_primary_key", "no_reads", "no_rows", "no_signal", "no_time_dimension", "no_trend", "no_weekly_series", "not_allowed",
    "not_hardened",
    "not_a_year_count", "not_as_sent", "not_modelled", "not_private_tier", "not_select", "only_host_unavailable", "out_of_scope", "page_not_declared", "parameter", "parse_error",
    "place_not_covered", "private_store_token_refused",
    "proxy_config", "proxy_error", "query_failed", "rate_limited", "raw_mismatch", "read_exists", "redirect_refused",
    "robots_disallowed",
    "records_only", "rubric_unavailable", "source_has_no_series", "suppressed_age_group", "table_function", "tag_rules_unavailable", "tls_error",
    "slow_function", "too_complex", "too_long", "too_many_pages", "too_many_redirects", "totals_disagree",
    "undeclared_field",
    "undeclared_join", "undeclared_request",
    "unknown_band", "unknown_column", "unknown_dataset", "unknown_dimension", "unknown_input", "unknown_metric", "unknown_table",
    "week_out_of_range",
})  # fmt: skip
REFUSAL_KINDS = (
    (frozenset(NEXT_STEPS) | frozenset(SQL_NEXT_STEPS) | SOURCE_UNAVAILABLE | TOOL_KINDS | GUARD_KINDS)
    - FAILURE_KINDS
    - FAULT_CODES.keys()
)


# What one call's answer looked like (the maintainer's decision of 12 Dec 2026): "If we're hitting 5000 rows, that
# means our marts need aggregating more and deeper cuts", and "if we need to give 5000 rows to give an answer then
# we need to optimize". No limit stops an answer: every row is returned. A read of MANY_ROWS rows or more, or an
# answer over HDR_MAX_RESULT_CHARS, is counted instead, per tool and catalog source_id, as the signal for a mart
# that needs more aggregation. A source_id is the catalog's id, only from the registry's own list; never the
# clinician's words, an argument, a value or SQL.
# The two source labels that aren't catalog ids, in brackets so no catalog id can ever be spelled the same.
NO_SOURCE = (
    "(none)"  # no source's rows read for the answer (list_sources, search_datasets, a decline before a read)
)
OTHER_SOURCE = "(other)"  # a source id outside the registry's own list
MANY_ROWS = 5000  # the maintainer's figure: a read this large means its mart needs more aggregation
MANY = f"{MANY_ROWS}+"  # the rows bucket at or over MANY_ROWS
FAILED_READ = "failed"  # the rows bucket of a read that didn't finish
VERY_LARGE = "very_large"  # the size bucket of an answer over HDR_MAX_RESULT_CHARS (served whole)
SHAPE_LOG = "answer shapes in the hour from"
CALLS_LOG = "tool calls in the hour from"


def rows_bucket(rows: int) -> str:
    """0, 1-50, 51-500, 501-4999 or 5000+: the rows a call read from one source."""
    if rows >= MANY_ROWS:
        return MANY
    for limit, name in ((1, "0"), (51, "1-50"), (501, "51-500")):
        if rows < limit:
            return name
    return f"501-{MANY_ROWS - 1}"


def size_bucket(chars: int, limit: int) -> str:
    """The answer's size on the wire (paging.wire_size), or very_large when it is over `limit`
    (HDR_MAX_RESULT_CHARS)."""
    if chars > limit:
        return VERY_LARGE
    for top, name in ((1_000, "<1k"), (10_000, "1k-10k"), (50_000, "10k-50k")):
        if chars < top:
            return name
    return "50k+"


def latency_bucket(seconds: float) -> str:
    for limit, name in ((1, "<1s"), (5, "1-5s"), (30, "5-30s"), (120, "30-120s")):
        if seconds < limit:
            return name
    return ">120s"


NEAREST: Final = (
    "nearest"  # an answer with the nearest figures held, not the ones asked for (tools._or_nearest)
)


def outcome_label(outcome: Outcome, kind: str | None = None) -> str:
    """answered, answered:nearest, refused:<kind> or failed:<kind>, with the kind only from the enumerations above."""
    if outcome == "answered":
        return f"answered:{NEAREST}" if kind == NEAREST else "answered"
    if outcome == "failed":
        return f"failed:{kind if kind in FAILURE_KINDS else 'error'}"
    return f"refused:{kind if kind in REFUSAL_KINDS else OTHER}"


def outcome_of_code(code: str) -> tuple[Outcome, str]:
    """How a decline code counts: a fault or a timeout is a failure; any other code is a refusal."""
    if code in FAULT_CODES:
        return "failed", FAULT_CODES[code]
    return ("failed", code) if code in FAILURE_KINDS else ("refused", code)


def outcome_of(out: Out, *, nearest: bool = False) -> tuple[Outcome, str | None]:
    """How a tool's answer counts: answered (nearest, when it stood in for the figures asked for, so a gap in what is
    held still shows in the counts), or by its decline's code (outcome_of_code)."""
    code = tools.declined(out)
    if code is None:
        return "answered", NEAREST if nearest else None
    return outcome_of_code(code)


def outcome_of_exception(e: Exception) -> tuple[Outcome, str]:
    """How an exception that escaped a tool counts: by its code only when that is a known decline code, else as a
    fault. The answer built from it is never read, so an exception with an odd `.code` (an int, an HTTP status)
    is never counted as answered."""
    code = getattr(e, "code", None)
    if isinstance(code, str) and code in REFUSAL_KINDS | FAILURE_KINDS | FAULT_CODES.keys():
        return outcome_of_code(code)
    return "failed", "error"


class Metrics:
    """Content-free counters only, in memory, summarised hourly to the log: (tool, outcome, latency bucket) ->
    count, and (tool, source_id, rows bucket, size bucket) -> count, one per source a call read.

    A tool name outside `tool_names` (the server's own list, set once the server is built) is counted as "other",
    and a source_id outside `source_ids` (the registry's own ids) as "(other)".
    """

    def __init__(
        self, tool_names: frozenset[str] = frozenset(), clock: Callable[[], float] = time.time,
        source_ids: frozenset[str] = frozenset(),
    ) -> None:  # fmt: skip
        self.counts: Counter[tuple[str, str, str]] = Counter()
        self.shapes: Counter[tuple[str, str, str, str]] = Counter()
        self.tool_names = tool_names
        self.source_ids = source_ids
        self._clock = clock
        self._lock = threading.Lock()

    def record_shape(self, tool: str, reads: list[Read], size: int, limit: int) -> None:
        """One count per source the call read (NO_SOURCE when it read none): the rows it read from that source, or
        FAILED_READ when any read of it didn't finish, and the whole answer's size. Reads only counts and catalog
        ids."""
        name = tool if tool in self.tool_names else OTHER
        per: dict[str, int] = {}
        failed: set[str] = set()
        for r in reads:
            for src in r.sources:
                known = src if src in self.source_ids else OTHER_SOURCE
                per[known] = per.get(known, 0) + (r.rows or 0)
                if r.rows is None:
                    failed.add(known)
        sized = size_bucket(size, limit)
        keys = [
            (name, src, FAILED_READ if src in failed else rows_bucket(rows), sized)
            for src, rows in per.items()
        ]
        with self._lock:
            for shape in keys or [(name, NO_SOURCE, rows_bucket(0), sized)]:
                self.shapes[shape] += 1

    def record(self, tool: str, outcome: Outcome, kind: str | None, seconds: float) -> None:
        key = (
            tool if tool in self.tool_names else OTHER,
            outcome_label(outcome, kind),
            latency_bucket(seconds),
        )
        with self._lock:
            self.counts[key] += 1

    def _summary(self) -> dict[str, int]:
        """The live counts so far, as `tool|outcome|latency bucket: count`, without clearing them. For tests only:
        never serve it (on /healthz or any route), since anyone polling live counts could time each call."""
        with self._lock:
            return {"|".join(k): v for k, v in sorted(self.counts.items())}

    def _shapes(self) -> dict[str, int]:
        """The live answer shapes so far, as `tool|source_id|rows|size: count`. For tests only, like _summary."""
        with self._lock:
            return {"|".join(k): v for k, v in sorted(self.shapes.items())}

    def flush(self, hour: float | None = None) -> None:
        """Write the summary for the hour starting at `hour` (epoch seconds; by default the current hour, for a
        flush at shutdown) and start counting afresh. Nothing is written when nothing was counted."""
        start = self._clock() // SUMMARY_EVERY_S * SUMMARY_EVERY_S if hour is None else hour
        with self._lock:
            summary = {"|".join(k): v for k, v in sorted(self.counts.items())}
            shapes = {"|".join(k): v for k, v in sorted(self.shapes.items())}
            self.counts.clear()
            self.shapes.clear()
        label = time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(start))
        if summary:
            log.info("%s %s: %s", CALLS_LOG, label, json.dumps(summary))
        if shapes:
            log.info("%s %s: %s", SHAPE_LOG, label, json.dumps(shapes))

    def next_summary_at(self) -> float:
        """The next whole clock hour (UTC), or the one after when the next is under MIN_WINDOW_S away, so a
        summary's time says nothing about any call within it and no window covers only a moment."""
        now = self._clock()
        at = (now // SUMMARY_EVERY_S + 1) * SUMMARY_EVERY_S
        return at + SUMMARY_EVERY_S if at - now < MIN_WINDOW_S else at

    def run(self, stop: threading.Event) -> None:
        """Flush on every whole hour until `stop` is set; on a timer of its own, never from a call.

        The wait runs on the monotonic clock and the hour on the wall clock, so the wait is repeated until the
        wall clock has passed the hour: a summary is never written early, under the hour before.
        """
        at = self.next_summary_at()
        while True:
            left = at - self._clock()
            if left > 0:
                if stop.wait(left):
                    return
                continue
            self.flush(at - SUMMARY_EVERY_S)
            at = self.next_summary_at()


@dataclass
class CapHits:
    """One tool and source_id across the hourly summaries caps_report read."""

    tool: str
    source: str
    calls: int = 0
    many_rows: int = 0  # calls that read MANY_ROWS rows or more from this source
    very_large: int = 0  # calls whose answer was over HDR_MAX_RESULT_CHARS
    failed: int = (
        0  # calls where a read of this source didn't finish (timeout, memory or the engine refused it)
    )

    @property
    def hits(self) -> int:
        return self.many_rows + self.very_large + self.failed

    def add(self, rows: str, size: str, n: int) -> None:
        """`n` calls with this rows bucket and size bucket."""
        self.calls += n
        self.many_rows += n if rows == MANY else 0
        self.very_large += n if size == VERY_LARGE else 0
        self.failed += n if rows == FAILED_READ else 0


def caps_report(lines: Iterable[str]) -> list[CapHits]:
    """Per tool and source_id, how often a call read MANY_ROWS rows or more, how often its answer was very large and
    how often a read didn't finish, from the server's log lines (the hourly `answer shapes` summaries; every other line is skipped). Most
    hits first, then most calls.

    A source near the top needs its marts aggregated further, so no answer needs that many rows.
    """
    found: dict[tuple[str, str], CapHits] = {}
    for line in lines:
        at = line.find(SHAPE_LOG)
        if at < 0:
            continue
        try:
            counts = json.loads(line[at:].split(": ", 1)[1])
        except (IndexError, ValueError):
            continue
        if not isinstance(counts, dict):
            continue
        for key, n in counts.items():
            parts = str(key).split("|")
            if len(parts) != 4 or not isinstance(n, int):
                continue
            tool, source, rows, size = parts
            found.setdefault((tool, source), CapHits(tool, source)).add(rows, size, n)
    return sorted(found.values(), key=lambda h: (-h.hits, -h.calls, h.tool, h.source))


# ------------------------------------------------------------------------------------------- the guard


def notes_first(out: Out) -> Out:
    """The same answer with its notes before its rows: every key but columns and rows first in JSON, and in CSV the
    closing block of '# ' note lines moved to the top (as a page's '# Page' line leads). Nothing is added or
    dropped. An answer with no notes is returned as it is."""
    if isinstance(out, dict):
        grid: dict[str, Any] = {k: out[k] for k in ("columns", "rows") if k in out}
        return {**{k: v for k, v in out.items() if k not in grid}, **grid}
    rows, sep, notes = out.rpartition("\n\n# ")
    if not sep:
        return out
    return f"# {notes}\n{rows}\n"


# Tools whose bodies never touch the engine (query.Engine, its DuckDB connection or the hub): they read only the
# package's own YAML and compute in pure Python. CallGuard runs them under the same deadline, counters and size mark
# as every tool, but outside the engine lock, so a slow one (choose_output_format's draws) never holds up a data
# question (#303). At most cfg.engine_free_calls run at once. A tool goes here only if its body takes no engine.
ENGINE_FREE_TOOLS = frozenset({"choose_output_format", "get_publication_outlook"})


class CallGuard:
    """Runs one tool body under the hosted rules (server.Guard): a deadline and one engine user at a time.

    A tool in ENGINE_FREE_TOOLS takes no engine, so it runs outside the engine lock, under the same deadline,
    counters and size mark, in one of cfg.engine_free_calls slots of its own; with every slot taken it is answered
    BUSY at once. It is refused while the engine is poisoned, like every call. One that outlives its deadline is
    answered as out of time and keeps its slot until it ends; it poisons nothing, since it holds no engine.

    A call declined before any tool body (decline: an unknown tool or bad arguments) takes no engine, lock, slot or
    thread, so it is answered at once however long the engine is busy.

    The engine lock is never held past a call's deadline. A query runs in a child process that isolation.py kills
    at its own timer, at the deadline; that kill, not this guard, stops a query. When a body ignores its deadline
    anyway (stuck inside a library call outside a query), the guard interrupts the engine connections (which
    stops only work running in this process: the stdio engine's own queries, never a child's), takes the lock back
    from the stuck worker and answers. The worker never releases a lock it no longer owns. A thread can't be
    killed, so until the stuck worker ends the engine is poisoned: every new call is refused in plain words
    (POISONED) before it touches the engine, so nothing the stuck worker does can mix with the next question. The
    same holds while a query child won't die (isolation.Isolation.poisoned) or a bounded download outlived its
    call (deadline.stragglers). The onset is logged once with its cause, /healthz shows the cause and since when,
    and after cfg.poisoned_exit_s still poisoned the process exits so the platform restarts it. A call that can't
    get the engine before its deadline gets BUSY; every other call waits its turn.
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
        self._state = threading.Lock()  # guards _owner and _stuck
        self._owner: object | None = None  # the call that holds _lock now
        self._free_owners: set[object] = set()  # the engine-free calls that hold a slot now
        self._free_stuck: list[threading.Thread] = []  # overrun engine-free workers still running
        self._free_exhausted_since: float | None = None  # clock() when every engine-free slot became stuck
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
        if reports().poisoned():
            reasons.append("a process reading a publisher's PDF did not stop when it was killed")
        return reasons

    def _check_free_stuck(self, now: float) -> tuple[int, bool]:
        """Prune finished engine-free stragglers; return (alive count, overdue for restart when all slots are stuck)."""
        with self._state:
            self._free_stuck = [t for t in self._free_stuck if t.is_alive()]
            count = len(self._free_stuck)
            exhausted = count >= self.cfg.engine_free_calls
            if exhausted and self._free_exhausted_since is None:
                self._free_exhausted_since = now
                log.warning("every engine-free tool slot (%d) is stuck past its deadline", count)
            elif not exhausted and self._free_exhausted_since is not None:
                self._free_exhausted_since = None
            overdue = (
                self._free_exhausted_since is not None
                and now - self._free_exhausted_since >= self.cfg.poisoned_exit_s
            )
        return count, overdue

    def poisoned(self) -> bool:
        """True while anything that outlived its call is still running; it clears itself when they end.

        Logs the onset once with its cause and the clearing once; exits the process once it has lasted
        cfg.poisoned_exit_s, since only a restart clears work that never ends.
        """
        reasons = self.poison_reasons()
        now = self._clock()
        _, free_overdue = self._check_free_stuck(now)
        with self._state:
            if reasons and self._since is None:
                self._since = now
                self._since_wall = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
                log.warning("engine poisoned: %s; questions are refused until it ends", "; ".join(reasons))
            elif not reasons and self._since is not None:
                log.warning("engine no longer poisoned after %.0f s", now - self._since)
                self._since = self._since_wall = None
            self._reasons = reasons
            overdue = (
                self._since is not None and now - self._since >= self.cfg.poisoned_exit_s
            ) or free_overdue
        if overdue:
            log.warning("engine poisoned for over %.0f s; exiting so the platform restarts the server",
                        self.cfg.poisoned_exit_s)  # fmt: skip
            self.metrics.flush()  # the counts leading up to the exit are the ones that show the outage
            self._exit()
        return bool(reasons)

    def poison_status(self) -> dict[str, Any]:
        """For /healthz: why the engine is poisoned, since when, and when the server restarts itself."""
        poisoned = self.poisoned()
        with self._state:
            since, wall, reasons = self._since, self._since_wall, list(self._reasons)
            free_stuck = len(self._free_stuck)
        return {
            "poisoned": poisoned,
            "poisoned_since": wall if poisoned else None,
            "poisoned_for_s": round(self._clock() - since, 1) if poisoned and since is not None else None,
            "poisoned_reasons": reasons,
            "engine_free_stuck": free_stuck,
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
        got = self._lock.acquire(timeout=max(0.0, timeout))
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

    def in_background(self, work: Callable[[], object]) -> None:
        """Run the server's own engine work under the engine lock and one call's deadline, with a tool call's
        watch on it: work that ignores the deadline is interrupted and poisons the engine until it ends. Not run at
        all when the lock isn't free within that time or the engine is poisoned. Raises what the work raised."""
        owner = object()
        if self.poisoned() or not self._acquire(owner, self.cfg.tool_timeout_s):
            return
        failed: list[BaseException] = []

        def run() -> None:
            try:
                with call_deadline(self.cfg.tool_timeout_s):
                    work()
            except built_files.LOAD_FAILURES as e:  # handed back to the caller
                failed.append(e)

        try:
            worker = threading.Thread(target=copy_context().run, args=(run,), daemon=True, name="store-load")
            worker.start()
            worker.join(self.cfg.tool_timeout_s + GRACE_S)
            if worker.is_alive():
                self._interrupt()
                with self._state:
                    self._stuck.append(worker)
        finally:
            self._release(owner)
        if failed:
            raise failed[0]

    def _acquire_free(self, owner: object) -> bool:
        """One of cfg.engine_free_calls slots for an engine-free call, without waiting; False when all are taken."""
        with self._state:
            if len(self._free_owners) >= self.cfg.engine_free_calls:
                return False
            self._free_owners.add(owner)
            return True

    def _release_free(self, owner: object) -> None:
        """Give back `owner`'s slot; a no-op when it holds none."""
        with self._state:
            self._free_owners.discard(owner)

    def _acquire_slot(self, engine_free: bool, owner: object, remaining: float) -> bool:
        return self._acquire_free(owner) if engine_free else self._acquire(owner, remaining)

    def _release_slot(self, engine_free: bool, owner: object) -> None:
        if engine_free:
            self._release_free(owner)
        else:
            self._release(owner)

    def _run_work(
        self,
        fn: Callable[[], Out],
        fmt: Fmt,
        engine_free: bool,
        owner: object,
        start: float,
        budget: float,
        box: dict[str, Any],
    ) -> None:
        if not self._acquire_slot(engine_free, owner, budget - (time.monotonic() - start)):
            box["status"], box["out"] = ("refused", "busy"), tools.message(BUSY, fmt, refused="busy")
            return
        try:
            if budget - (time.monotonic() - start) <= 0:  # it got its turn only after its time was up
                box["status"], box["out"] = ("refused", "busy"), tools.message(BUSY, fmt, refused="busy")
                return
            if self.poisoned():  # became poisoned while this call waited for the engine
                box["status"] = ("refused", "poisoned")
                box["out"] = tools.message(POISONED, fmt, refused="busy")
                return
            left = budget - (time.monotonic() - start)
            with call_deadline(left), reads_in_call() as reads, tools.nearest_in_call() as nearest:
                box["reads"] = reads  # the same list, so reads made before a failure still count
                box["out"] = fn()
            # Read here, in the tool's own context, where its decline (if any) was built.
            box["status"] = outcome_of(box["out"], nearest=bool(nearest))
        except HelpersBusy:  # too many downloads outlived their calls: no more is started
            box["status"], box["out"] = ("refused", "busy"), tools.message(BUSY, fmt, refused="busy")
        except DeadlineExceeded:
            box["status"] = ("failed", "timeout")
            box["out"] = tools.refusal(DeadlineExceeded(budget), fmt)
        except Exception as e:  # noqa: BLE001 - every failure becomes plain words
            box["out"] = tools.refusal(e, fmt)
            box["status"] = outcome_of_exception(e)
        finally:
            self._release_slot(engine_free, owner)

    def _handle_stuck(
        self, worker: threading.Thread, engine_free: bool, owner: object, budget: float, fmt: Fmt
    ) -> tuple[tuple[Literal["failed"], str], Out]:
        if engine_free:
            # An engine-free call holds no engine, so nothing is poisoned or interrupted; it keeps its slot until
            # it ends, is shown on /healthz, and triggers the restart timer if every slot stays stuck.
            with self._state:
                self._free_stuck.append(worker)
        else:
            # The body ignored its deadline (e.g. inside a library call): answer anyway and poison until it ends.
            self._interrupt()
            with self._state:
                self._stuck.append(worker)
            self._release(owner)  # never let the stuck worker hold the engine for the calls behind it
        return ("failed", "timeout"), tools.refusal(DeadlineExceeded(budget), fmt)

    def _refuse_unstarted(self, tool: str, message: str, kind: str, start: float, fmt: Fmt) -> Out:
        """Answer without starting a worker, and count the refusal."""
        refused = tools.message(message, fmt, refused="busy")
        self.metrics.record_shape(tool, [], wire_size(refused), self.cfg.max_result_chars)
        self.metrics.record(tool, "refused", kind, time.monotonic() - start)
        return refused

    def decline(self, tool: str, fn: Callable[[], Out], fmt: Fmt) -> Out:
        """Count and return a refusal built before any tool body ran (server._Server): `fn` only words it."""
        start = time.monotonic()
        if self.poisoned():
            return self._refuse_unstarted(tool, POISONED, "poisoned", start, fmt)
        out = fn()
        outcome, kind = outcome_of(out)
        self.metrics.record_shape(tool, [], wire_size(out), self.cfg.max_result_chars)
        self.metrics.record(tool, outcome, kind, time.monotonic() - start)
        return out

    def __call__(self, tool: str, fn: Callable[[], Out], fmt: Fmt) -> Out:
        arrived = arrived_at()  # the budget runs from the request's arrival, not from this thread's turn
        start = time.monotonic() if arrived is None else arrived
        engine_free = tool in ENGINE_FREE_TOOLS
        budget = self.cfg.tool_timeout_s
        # How the call counts: (outcome, kind). Every kind is a constant here or a decline code from the tools,
        # which the counters keep only when it is in REFUSAL_KINDS.
        box: dict[str, Any] = {"status": ("failed", "error"), "reads": []}
        owner = object()

        if self.poisoned():  # refused before any thread or lock: the earlier work may still be running
            return self._refuse_unstarted(tool, POISONED, "poisoned", start, fmt)
        if time.monotonic() - start >= budget:  # no worker thread was free until its time was up
            return self._refuse_unstarted(tool, BUSY, "busy", start, fmt)

        worker = threading.Thread(
            target=copy_context().run,
            args=(self._run_work, fn, fmt, engine_free, owner, start, budget, box),
            daemon=True,
            name=f"tool-{tool}",
        )
        worker.start()
        worker.join(max(0.0, budget - (time.monotonic() - start)) + GRACE_S)
        if worker.is_alive():
            (outcome, kind), out = self._handle_stuck(worker, engine_free, owner, budget, fmt)
        elif "out" in box:
            out = box["out"]
            outcome, kind = box["status"]
        else:
            out = tools.refusal(RuntimeError("worker exited without an answer"), fmt)
            outcome, kind = "failed", "error"
        # Served whole, whatever its length (#780): no answer is refused for its size. One over the mark puts its
        # notes first, so a client that cuts a long result keeps the licence, provenance and caveats.
        size = wire_size(out)
        self.metrics.record_shape(tool, list(box["reads"]), size, self.cfg.max_result_chars)
        if size > self.cfg.max_result_chars:
            out = notes_first(out)
        self.metrics.record(tool, outcome, kind, time.monotonic() - start)
        return out


# ------------------------------------------------------------------------------------------ the middleware


def _content_length(scope: Scope) -> int | None:
    for k, v in scope.get("headers", []):
        if k == b"content-length":
            raw = v.decode("latin-1").strip()
            return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 20 else None
    return None


TOO_LARGE_REQUEST = (
    "This request is larger than the hosted server accepts (over 1 MiB), so it wasn't read. A question to this "
    "server is a few thousand characters at most: ask it again in fewer words."
)


# The message the MCP SDK's POST handler puts in its own 500 (mcp.server.streamable_http); a test checks it still does.
SDK_POST_FAILURE = "Error handling POST request"


class HostedMiddleware:
    """Refuses a request body over MAX_BODY_BYTES before it is read, and a GET of the MCP path: a stateless server
    never sends anything on that listen stream (the spec allows 405), and an open one would hold up a stop
    (uvicorn_config). Words a POST's failure in place of a generic 500: one raised before any answer started, here or
    below, and the MCP SDK's own "Error handling POST request". Logs nothing about requests but a failure's exception
    type."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].rstrip("/") != MCP_PATH or scope["method"] != "POST":
            if scope["type"] == "http" and scope["path"].rstrip("/") == MCP_PATH and scope["method"] == "GET":
                await Response(status_code=405, headers={"allow": "POST"})(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return
        answer = _WordedAnswer(send)
        try:
            await self._post(scope, receive, answer)
        except Exception as e:
            # Not cancellation (no Exception). A client that left is owed no answer, and a response already on its
            # way can't be replaced: both are raised on, as before.
            if answer.started or _client_left(e):
                raise
            # In place of uvicorn's record of it, which no longer happens: the type only, never the exception's text.
            logging.getLogger(OPS_LOGGER).error("a request failed before any answer (%s)", type(e).__name__)
            await _failure_response()(scope, receive, send)

    async def _post(self, scope: Scope, receive: Receive, send: Send) -> None:
        declared = _content_length(scope)
        if declared is not None and declared > MAX_BODY_BYTES:
            await _request_too_large()(scope, receive, send)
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
            if size > MAX_BODY_BYTES:  # stop reading at the cap: nothing more is held in memory
                await _request_too_large()(scope, receive, send)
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

        await self.app(scope, replay, send)


UNEXPECTED_FAILURE = (
    "The hosted server couldn't answer this question, and nothing about it was kept. Ask it again in a minute. If it "
    "fails again, the server may be restarting: wait a few minutes and start a new chat."
)


class _WordedAnswer:
    """A `send` that passes every message on as it comes, except a status 500: that one is held until its body is
    whole, so the MCP SDK's generic message can be replaced. `started` says whether anything has been sent."""

    def __init__(self, send: Send) -> None:
        self.send = send
        self.started = False
        self._held: Message | None = None
        self._body = b""

    async def __call__(self, message: Message) -> None:
        if message["type"] == "http.response.start" and message["status"] == 500:
            self._held = message
            return
        if self._held is None:
            self.started = True
            await self.send(message)
            return
        self._body += message.get("body", b"")
        if message.get("more_body", False):
            return
        start, body = _reworded(self._held, self._body)
        self._held, self.started = None, True
        await self.send(start)
        await self.send({"type": "http.response.body", "body": body})


def _reworded(start: Message, body: bytes) -> tuple[Message, bytes]:
    """A 500 carrying the SDK's generic message, with UNEXPECTED_FAILURE in its place (the same JSON-RPC envelope,
    id and code); any other 500 exactly as it was."""
    try:
        envelope = json.loads(body)
        if envelope["error"]["message"] != SDK_POST_FAILURE:
            return start, body
    except (ValueError, KeyError, TypeError):
        return start, body
    envelope["error"]["message"] = UNEXPECTED_FAILURE
    worded = json.dumps(envelope, separators=(",", ":")).encode()
    headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
    headers.append((b"content-length", str(len(worded)).encode()))
    return {**start, "headers": headers}, worded


def _client_left(e: BaseException) -> bool:
    """Is this failure only the client going away (alone, or every part of a task group's exception group)?"""
    if isinstance(e, BaseExceptionGroup):
        return all(_client_left(x) for x in e.exceptions)
    return isinstance(e, ClientDisconnect)


def _failure_response() -> Response:
    """UNEXPECTED_FAILURE as a JSON-RPC error. The request's id isn't echoed: JSON-RPC 2.0 sends a null id when the
    request's can't be determined."""
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": UNEXPECTED_FAILURE}}
    return JSONResponse(body, status_code=500)


async def _unexpected_failure(request: Request, exc: Exception) -> Response:
    """A plain-words answer in place of Starlette's bare "Internal Server Error", for a failure inside the MCP app.

    Tool bodies never raise (server._safe and CallGuard word every failure), so this is the net for the app
    itself; HostedMiddleware, which wraps the app, words its own failures and the SDK's own POST 500. Neither
    replaces a response that has already started. Nothing is logged here: uvicorn logs the exception, and
    PrivacyFilter cuts that record down to the exception's type.
    """
    if request.url.path.rstrip("/") != MCP_PATH:
        return PlainTextResponse(UNEXPECTED_FAILURE, status_code=500)
    return _failure_response()


def _request_too_large() -> Response:
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": TOO_LARGE_REQUEST}}
    return JSONResponse(body, status_code=413)


# ---------------------------------------------------------------------------------------------- logging


OPS_LOGGER = "health_data_registry.ops"


class PrivacyFilter(logging.Filter):
    """Only the counters and ops loggers speak freely; every other record keeps its logger, level and exception type.

    Libraries (the MCP SDK, uvicorn, httpx2, pydantic) can put request content in a message or an exception
    (a validation error quotes its input), so their text never reaches the log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name in (METRICS_LOGGER, OPS_LOGGER):
            return True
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


class HourFormatter(logging.Formatter):
    """Times to the hour, in UTC: no log line says when within an hour anything happened."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return time.strftime("%Y-%m-%dT%H:00Z", time.gmtime(record.created))


def configure_logging(stream: Any = None) -> logging.Handler:
    """Replace every root handler with one privacy-filtered handler, and silence the libraries' own handlers."""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.addFilter(PrivacyFilter())
    handler.setFormatter(HourFormatter("%(asctime)s %(levelname)s %(message)s"))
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
    """Everything one hosted process holds: the engine, the guard, the counters, the warm state."""

    cfg: HostedConfig
    registry: Any
    engine: Any
    guard: CallGuard
    metrics: Metrics
    warm: dict[str, Any] = field(
        default_factory=lambda: {"done": False, "release": None, "private_stores": {}}
    )

    def warm_up(self) -> None:
        """Resolve the hub release and read its manifest, so the first question needn't wait for it."""
        try:
            hub = self.engine.hub
            if hub is not None:
                with call_deadline(
                    self.cfg.tool_timeout_s
                ):  # a stalled hub never holds the release lock for good
                    self.warm["release"] = hub.revision()
                    hub.release()
            self.engine.connect()
        except Exception as e:  # noqa: BLE001 - a failed warm-up is retried by the first question
            log.info("warm start incomplete: %s", getattr(e, "code", e.__class__.__name__))
        finally:
            isolation = getattr(self.engine, "isolation", None)
            if isolation is not None:  # one tiny query, so /healthz says whether the memory limit took effect
                with contextlib.suppress(Exception):
                    isolation.measure()
            self.warm["done"] = True
        self.check_private_stores()  # after "done": a slow hub delays only this line, never the warm start
        self.load_search_stores()

    def load_search_stores(self) -> None:
        """Build each private store find_prior_work searches before anyone asks, one at a time under the engine
        lock like any call (built_files.load_search_stores)."""
        built_files.load_search_stores(self.engine, lambda work: self.guard.in_background(work))

    def check_private_stores(self) -> None:
        """Say once, at start-up, whether the read token sees each served private store's hub dataset (#812).

        It reports and never blocks; the server serves either way. The line names sources and states only, never a
        token, a repo name or a question (it goes through the counters' logger, which the privacy filter passes).
        """
        try:
            states = self._private_store_states()
            self.warm["private_stores"] = states
            if states:
                log.log(*private_stores_line(states))
        except Exception as e:  # the check itself must never stop a start
            log.warning(
                "private store check at start-up did not run (%s): each private store's state is unknown, and the "
                "server serves anyway; restart it to check again",
                e.__class__.__name__,
            )

    def _private_store_states(self) -> dict[str, private.HubState]:
        if self.registry is None:
            return {}
        served = [d.id for d in self.registry if d.entry.private_store]
        if any(getattr(d.entry, "tier", None) == "live" for d in self.registry):
            served.append("saved_live_tables")  # the live sources' saved tables (kept_live)
        return private.hub_visibility(served, timeout_s=self.cfg.tool_timeout_s)


PRIVATE_STORES_LINE = "private stores at start-up: "


def private_stores_line(states: Mapping[str, private.HubState]) -> tuple[int, str]:
    """The start-up line and its level: info when every store is visible, else a warning that says what questions
    get. Built from catalog source ids and HubState values only."""
    line = PRIVATE_STORES_LINE + json.dumps(dict(states), sort_keys=True)
    if all(v == "visible" for v in states.values()):
        return logging.INFO, line
    return logging.WARNING, (
        line
        + "; a store that is token_refused or not_private refuses every question. Any other store not visible is "
        "read live from the publisher: a dashboard's dated store for any question (unless the catalog marks it "
        "blocked), a store of pages only for a question that names places, and the rest are refused. "
        "docs/dev/hosting.md gives the fix for each state"
    )


def _served(everything: Registry) -> Registry:
    """The sources this deployment serves. An id in HDR_SOURCES_OFF that names no source stops the start; what is off
    is logged by the one logger PrivacyFilter lets through (source ids are catalogue names, never a question)."""
    try:
        reg = everything.switched()
    except RegistryError as e:
        raise StartRefused(f"The hosted server did not start: {e}") from e
    if off := sorted(set(everything.served().datasets) - set(reg.datasets)):
        log.warning("sources switched off by %s: %s", SOURCES_OFF_ENV, ", ".join(off))
    return reg


def build_hosted(
    cfg: HostedConfig | None = None,
    registry: Any = None,
    engine: Any = None,
    *,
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
    reg = registry or _served(load_registry())
    if engine is None:
        cfg.cache.mkdir(parents=True, exist_ok=True)
        # Only the sources read from the hub take part in choosing its release (Engine._obtain).
        served = tuple(d for d in reg if d.entry.licence.redistribution and d.entry.tier != "private")
        hub = Hub(url=cfg.hub_url, cache=cfg.cache, serves=served)
        # Never a local lake: an empty directory that nothing writes to, so only the hub and live tiers answer.
        # Every query runs in a killable child process (isolation.py).
        engine = Engine(registry=reg, lake=cfg.cache / "no-local-lake", hub=hub, cache=cfg.cache,
                        isolation=Isolation(), hosted=True)  # fmt: skip
    engine.hosted = True  # an engine passed in (tests, another entry point) is held to the same rule
    metrics = Metrics()  # its tool names are set below, from the server's own tool list
    guard = CallGuard(cfg, metrics, engine)
    state = Hosted(cfg, reg, engine, guard, metrics)
    mcp = build_server(reg, engine, guard=guard)

    async def healthz(_: Request) -> Response:
        poison = guard.poison_status()
        poisoned = poison["poisoned"]
        isolation = getattr(engine, "isolation", None)
        return JSONResponse(
            {
                "status": "poisoned" if poisoned else "ok",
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
    app.add_exception_handler(Exception, _unexpected_failure)  # a failure in the app: worded, not a bare 500
    app.add_route("/healthz", healthz, methods=["GET"])
    app.add_route("/", index, methods=["GET"])
    names = {t.name for t in mcp._tool_manager.list_tools()}
    metrics.tool_names = frozenset(names)
    metrics.source_ids = frozenset(reg.datasets)
    return HostedMiddleware(app), state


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


def uvicorn_config(app: Any, host: str, port: int, *, drain_s: float) -> Any:
    """uvicorn with no access log and no logging setup of its own (so the privacy filter sees everything).

    Nothing is left for uvicorn to guess: the interface is named (ASGI 3), and the app is handed over as a factory,
    so uvicorn never probes it by calling it with no arguments. A wrapper around the middleware (a profiler, a
    mutation-testing trampoline) can then never be mistaken for a factory or for an ASGI 2 app.

    A stop (a redeploy or a restart) lets the calls in flight finish. sse_starlette would otherwise end every reply
    stream the moment the server is told to stop, and the client gets 200 with an empty body. uvicorn then waits for
    them, at most `drain_s`. A platform that kills the process sooner still cuts a call off.
    """
    import uvicorn
    from sse_starlette.sse import AppStatus

    # Process-wide, and paired with timeout_graceful_shutdown below. The library types neither side of it.
    cast(Callable[[], None], AppStatus.disable_automatic_graceful_drain)()
    return uvicorn.Config(
        lambda: app, factory=True, interface="asgi3", host=host, port=port, access_log=False, log_config=None,
        server_header=False, proxy_headers=False, timeout_graceful_shutdown=math.ceil(drain_s),
    )  # fmt: skip


def main(host: str = "127.0.0.1", port: int = 7860) -> None:
    import uvicorn

    configure_logging()  # first, so check_egress's warning goes through the privacy-filtered handler
    check_egress()
    try:
        cfg = HostedConfig()
        check_limits(cfg)
        warn_retired()
        warn_unsigned(host)
    except ValueError as e:  # a bad setting: the same plain refusal, never a traceback
        raise StartRefused(f"The hosted server did not start: {e}") from e
    app, state = build_hosted(cfg, host=host, egress_checked=True)
    configure_logging()  # the SDK set up its own handler while the server was built; take it back
    threading.Thread(target=state.warm_up, daemon=True, name="warm-up").start()
    stop = threading.Event()  # never set: the summaries run for the life of the process
    threading.Thread(target=state.metrics.run, args=(stop,), daemon=True, name="counters").start()
    log.info("serving %s on port %d", MCP_PATH, port)
    try:
        drain_s = cfg.tool_timeout_s + GRACE_S  # the longest a call in flight can take
        uvicorn.Server(uvicorn_config(app, host, port, drain_s=drain_s)).run()
    finally:
        state.metrics.flush()  # the hour so far, so a restart or redeploy doesn't lose it
