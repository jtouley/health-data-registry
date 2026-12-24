# SPDX-License-Identifier: Apache-2.0
"""Trying a whole step again in the same run, so a refresh gets past a passing failure with nobody re-running it.

The fetcher already asks one request again within seconds (crawl.py). This is the longer second try around a whole
step: one source's fetch, its contract check, and a hand-off upload. The waits are control_plane/ingestion.yaml's
``crawl.retry_waits_s``, the ones a long crawl uses. A failure that would be the same next time is raised at once.

A job says how long it can give to this: ``HDR_RETRY_UNTIL``, in seconds since 1970, set by its first step well
inside the job's time limit. No try starts that would, taking as long as the last one, end after it, so the
hand-off still runs. Without it nothing is tried again.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Iterator
from typing import Final

from health_data_registry.fetch import FetchRefused

# A request that got no answer, or a damaged one.
_NO_ANSWER: Final = frozenset({"timeout", "connect_failed", "dns_failed", "damaged", "no_data"})
# Answers that may differ next time: a server's own failure, or a request it gave up waiting for.
_SERVER: Final = frozenset({408, 500, 502, 503, 504})
_REFUSED: Final = frozenset({"blocked", "robots_disallowed"})
UNTIL_ENV: Final = "HDR_RETRY_UNTIL"
# The title of the workflow annotation a refusal leaves; scripts/crawl_slo.py doesn't re-run a run that has one.
REFUSED_TITLE: Final = "Publisher refused"

# None: the same next time. Otherwise the seconds the other side asked us to wait (0 when it asked nothing).
Passing = Callable[[BaseException], float | None]


def _chain(error: BaseException | None) -> Iterator[BaseException]:
    while error is not None:
        yield error
        error = error.__cause__


def fetch_passing(error: BaseException) -> float | None:
    """A fetch's failure. A block (401, 403, a 429 that persisted), a robots.txt rule, a changed table and every
    other refusal are final: asking again would only press a publisher that has answered."""
    for e in _chain(error):
        if isinstance(e, FetchRefused):
            busy = e.code == "rate_limited" or (e.code == "http_error" and e.status in _SERVER)
            if e.final or not (busy or e.code in _NO_ANSWER):
                return None
            return e.retry_after or 0.0
    return None


def say_refused(error: BaseException) -> None:
    """On a workflow run, mark a publisher's refusal of this client, so the run's second pass leaves it alone."""
    refused = [e for e in _chain(error) if isinstance(e, FetchRefused) and e.code in _REFUSED]
    if refused and os.environ.get("GITHUB_ACTIONS"):
        said = str(refused[0]).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::error title={REFUSED_TITLE}::{said}")


def hub_passing(error: BaseException) -> float | None:
    """A Hugging Face upload's failure: no connection, a busy or failing server, or files the bucket didn't take.
    Anything else, a refused token or a missing or public bucket included, is final."""
    for e in _chain(error):
        status = getattr(getattr(e, "response", None), "status_code", None)
        kinds = {c.__name__ for c in type(e).__mro__}
        if "BucketBatchError" in kinds:
            return 0.0
        if isinstance(status, int):
            return 0.0 if status in _SERVER | {429} else None
        # httpx's transport errors aren't OSErrors.
        if isinstance(e, ConnectionError | TimeoutError) or "TransportError" in kinds:
            return 0.0
    return None


def again[T](
    call: Callable[[], T],
    waits: list[float],
    passing: Passing,
    *,
    what: str,
    between: Callable[[], None] | None = None,
) -> T:
    """`call`, run again after each of `waits` while it fails for a passing reason and there is time for it. A
    publisher that asked for a longer wait than the longest of them is not asked again in this run."""
    left = list(waits)
    while True:
        began = time.monotonic()
        try:
            return call()
        except Exception as e:
            asked = passing(e)
            if asked is None or not left or asked > max(waits):
                raise
            wait = max(left.pop(0), asked)
            if time.time() + wait + (time.monotonic() - began) > float(os.environ.get(UNTIL_ENV) or 0):
                raise
            print(f"{what}: {e}; trying again in {wait:.0f} s", file=sys.stderr)
            time.sleep(wait)
            if between is not None:
                between()
