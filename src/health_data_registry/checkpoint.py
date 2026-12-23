"""The one checkpoint every long crawl shares (ADR 0029).

The unit is one saved response. A getter wrapped by `Crawl` answers a unit it already saved from the saved bytes,
with no request, and saves each new one before the next is asked for: the raw bytes first, then the checkpoint.
So a crawl that was killed goes on where it stopped, whatever reads it (result pages, a harvest's batches, PDFs),
and asks for nothing twice. Before a request it also sends what is saved to durable storage when due (`flush`), and
stops at its time limit (`TimeUp`).

One file per source and scope: ``crawl_state/units/<source>/<scope>.json``. A finished crawl forgets its units, so
the next one reads the publisher afresh. A changed config starts a new crawl; the responses already saved for the
same addresses are still used.

A listing crawl keeps its own walk (listing.py: it must notice a changed total), so it is wrapped with
``replay=False``, for the flushes and the time limit only.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from health_data_registry.access import atomic_write, redact_url
from health_data_registry.store import RawFetch

Getter = Callable[..., RawFetch]


class TimeUp(Exception):
    """The run's time is spent. Not an error of any one request, so nothing that reads pages catches it."""


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _unit(url: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    return url if not args and not kwargs else f"{url} {fingerprint([args, kwargs])}"


@dataclass
class Crawl:
    """One source's crawl of one scope: its saved units, and when to flush and stop."""

    lake: Path
    source: str
    scope: str
    config: str  # a fingerprint of the source's declarations: a changed one is a new crawl
    raw: Path  # the folder the saved bytes are in, one file per sha256
    keep: Callable[[RawFetch], None]  # save one response's bytes there
    flush: Callable[[], None] = lambda: None
    every_units: int = 50
    every_s: float = 600.0
    time_limit_s: float | None = None
    clock: Callable[[], float] = time.monotonic
    units: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    asked: int = 0  # requests sent by this run
    blocked: bool = False  # a publisher refused this client: never asked again in this run

    def __post_init__(self) -> None:
        self.path = self.lake / "crawl_state" / "units" / self.source / f"{fingerprint(self.scope)}.json"
        held = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        if not held.get("complete", True):
            self.units, self.errors = (
                held["units"],
                held.get("errors", {}) if held["config"] == self.config else {},
            )
        self.started = self._flushed = self.clock()
        self._unflushed = 0

    def _write(self, complete: bool = False) -> None:
        doc = {
            "source": self.source,
            "scope": self.scope,
            "config": self.config,
            "complete": complete,
            "units": {} if complete else self.units,
            "errors": {} if complete else self.errors,
        }
        atomic_write(self.path, json.dumps(doc, sort_keys=True) + "\n")

    def complete(self) -> None:
        self._write(complete=True)

    def saved(self, url: str, *args: Any, **kwargs: Any) -> RawFetch | None:
        """A unit's response as saved, when its bytes are here and unchanged."""
        unit = self.units.get(_unit(url, args, kwargs))
        if unit is None or not (path := self.raw / unit["sha256"]).is_file():
            return None
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != unit["sha256"]:
            return None
        when = datetime.fromisoformat(unit["retrieved_at"])
        return RawFetch(url=unit["url"], content=content, sha256=unit["sha256"], retrieved_at=when)

    def before_request(self) -> None:
        """Flush when due, and stop when the time is spent: every earlier unit is whole on disk by now."""
        now = self.clock()
        if self._unflushed and (self._unflushed >= self.every_units or now - self._flushed >= self.every_s):
            self.flush()
            self._flushed, self._unflushed = now, 0
        if self.time_limit_s is not None and now - self.started >= self.time_limit_s:
            raise TimeUp(f"this run's time is spent after {self.asked} requests")

    def wrap(self, get: Getter, *, replay: bool = True) -> Saving:
        return Saving(self, get, replay)


class Saving:
    """A getter that saves its place. It keeps the wrapped getter's other attributes and source binding."""

    def __init__(self, crawl: Crawl, get: Getter, replay: bool) -> None:
        self.crawl, self.get, self.replay = crawl, get, replay

    def has(self, url: str) -> bool:
        return self.replay and self.crawl.saved(url) is not None

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        crawl = self.crawl
        if self.replay and (held := crawl.saved(url, *args, **kwargs)) is not None:
            return held
        crawl.before_request()
        unit = _unit(url, args, kwargs)
        crawl.asked += 1
        crawl._unflushed += 1
        try:
            got = self.get(url, *args, **kwargs)
        except Exception as e:
            crawl.errors[unit] = f"{redact_url(url)}: {getattr(e, 'message', e)}"
            crawl.blocked = crawl.blocked or getattr(e, "code", None) == "blocked"
            crawl._write()
            raise
        if self.replay:
            crawl.keep(got)  # the bytes first ...
            crawl.units[unit] = {
                "url": got.url,
                "sha256": got.sha256,
                "retrieved_at": got.retrieved_at.isoformat(),
            }
        crawl.errors.pop(unit, None)
        crawl._write()  # ... the checkpoint last
        return got

    def for_source(self, source: Any) -> Any:
        bind = getattr(self.get, "for_source", None)
        return Saving(self.crawl, bind(source), self.replay) if callable(bind) else self

    def __getattr__(self, name: str) -> Any:
        return getattr(self.get, name)
