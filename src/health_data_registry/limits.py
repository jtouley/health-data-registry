"""Every operating limit of the server, declared once: its environment variable, default, unit and reason.

Nothing else in the code writes a limit down. hosted.HostedConfig and query.Engine read their limits from here at
start-up, and docs/dev/hosting.md's limits table is checked against this list by a test, so the code and the docs
can't disagree. An operator changes a limit with its environment variable; a value that isn't a positive, finite
number (or a whole number at least the minimum) stops the server at start-up in plain words rather than running
without the limit.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass

# The smallest page a long answer may be cut into (paging.py); the result cap can't go below it.
MIN_PAGE_CHARS = 2_000


@dataclass(frozen=True)
class Limit:
    env: str
    default: float
    unit: str  # how the docs write it: "seconds", "calls a minute", "bytes", "characters", "calls", "keys"
    why: str
    minimum: float = 0.0  # values must be above 0 and at least this
    whole: bool = False  # a whole number (a count or a size)

    def read(self) -> float:
        """The operator's value from the environment, else the default; refuses a value that would turn it off."""
        raw = os.environ.get(self.env)
        if not raw:
            return self.default
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if (
            not math.isfinite(value)
            or value <= 0
            or value < self.minimum
            or (self.whole and not value.is_integer())
        ):
            if self.whole:
                need = f"a whole number of at least {max(self.minimum, 1):,.0f}"
            else:
                need = "a positive number" + (f" of at least {self.minimum:,g}" if self.minimum else "")
            raise ValueError(f"{self.env} must be {need}; got {raw!r}. Unset it to use {self.default:,g}.")
        return value


MAX_RESULT_CHARS = Limit(
    "HDR_MAX_RESULT_CHARS",
    140_000,
    "characters",
    "a backstop under claude.ai's ~150,000 characters per tool result; long answers come in pages below it",
    minimum=MIN_PAGE_CHARS,
    whole=True,
)
QUERY_MAX_ROWS = Limit(
    "HDR_QUERY_MAX_ROWS",
    5000,
    "rows",
    "the most rows one answer holds; a query that matches more says how many it matched and how to read the rest",
    whole=True,
)
TOOL_TIMEOUT = Limit("HDR_TOOL_TIMEOUT_S", 200, "seconds", "under claude.ai's 240 s per tool call")
LIVE_READ = Limit(
    "HDR_LIVE_READ_S",
    90,
    "seconds",
    "one live read from a publisher within a call's deadline, so a slow publisher can't hold the whole answer",
)
LIVE_FAILURE_KEPT = Limit(
    "HDR_LIVE_FAILURE_S",
    300,
    "seconds",
    "a failed live read is answered from memory for this long, so repeat questions don't wait for it again",
)
RATE_PER_SESSION = Limit(
    "HDR_RATE_PER_SESSION", 30, "calls a minute", "one conversation (MCP session) can't crowd out others"
)
RATE_SESSIONLESS = Limit(
    "HDR_RATE_SESSIONLESS",
    300,
    "calls a minute",
    "every call without a session id shares one bucket, since nothing tells those callers apart",
)
RATE_GLOBAL = Limit("HDR_RATE_GLOBAL", 300, "calls a minute", "the free hardware: 2 vCPU, 16 GB RAM")
RATE_KEYS = Limit(
    "HDR_RATE_KEYS",
    10_000,
    "keys",
    "rate-limit buckets kept in memory (least recently used dropped)",
    whole=True,
)
MAX_REQUEST_BYTES = Limit(
    "HDR_MAX_REQUEST_BYTES",
    1024 * 1024,
    "bytes",
    "a tool call is a few KB; a larger body is refused before it is read",
    minimum=64 * 1024,
    whole=True,
)
MAX_WAITING = Limit("HDR_MAX_WAITING", 8, "calls", "calls that may queue for the engine at once", whole=True)
GRACE = Limit(
    "HDR_GRACE_S", 10, "seconds", "after the deadline, the wait for a fetch to notice before answering"
)
METRICS_EVERY = Limit("HDR_METRICS_LOG_S", 3600, "seconds", "how often the aggregate counters are logged")
POISONED_EXIT = Limit(
    "HDR_POISONED_EXIT_S", 900, "seconds", "poisoned this long, the server exits so the platform restarts it"
)

ALL = (
    QUERY_MAX_ROWS,
    TOOL_TIMEOUT,
    MAX_RESULT_CHARS,
    LIVE_READ,
    LIVE_FAILURE_KEPT,
    RATE_PER_SESSION,
    RATE_SESSIONLESS,
    RATE_GLOBAL,
    RATE_KEYS,
    MAX_REQUEST_BYTES,
    MAX_WAITING,
    GRACE,
    METRICS_EVERY,
    POISONED_EXIT,
)


def size_words(n: float) -> str:
    """A byte count as a person reads it (1 MiB, 512 KiB)."""
    for unit, size in (("MiB", 1024**2), ("KiB", 1024)):
        if n >= size and n % size == 0:
            return f"{int(n // size):,} {unit}"
    return f"{int(n):,} bytes"
