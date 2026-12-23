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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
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
    forget: Callable[[list[str]], None] = lambda _shas: None  # remove saved bytes from durable storage
    every_units: int = 50
    every_s: float = 600.0
    time_limit_s: float | None = None
    clock: Callable[[], float] = time.monotonic
    units: dict[str, dict[str, Any]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    asked: int = 0  # requests sent by this run
    blocked: bool = False  # a publisher refused this client: never asked again in this run
    touched: set[str] = field(default_factory=set)  # the units used since the last `begin`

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
        return self.held(_unit(url, args, kwargs))

    def held(self, key: str) -> RawFetch | None:
        unit = self.units.get(key)
        if unit is None or not (path := self.raw / unit["sha256"]).is_file():
            return None
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != unit["sha256"]:
            return None
        return RawFetch(
            url=unit["url"],
            content=content,
            sha256=unit["sha256"],
            retrieved_at=datetime.fromisoformat(unit["retrieved_at"]),
            capture_url=unit.get("capture_url"),
            method=unit.get("method", "GET"),
            request_sha256=unit.get("request_sha256"),
            request_index=unit.get("request_index"),
        )

    def discard(self) -> None:
        """Remove every response used since `begin`: they were refused as person-level data (hard rule 4)."""
        shas = []
        for key in self.touched:
            if (unit := self.units.pop(key, None)) is not None:
                shas.append(unit["sha256"])
                (self.raw / unit["sha256"]).unlink(missing_ok=True)
        self.touched.clear()
        self._write()
        if shas:
            self.forget(sorted(shas))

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

    def has(self, url: str, *args: Any, **kwargs: Any) -> bool:
        return self.replay and self.crawl.saved(url, *args, **kwargs) is not None

    def begin(self) -> None:
        self.crawl.touched.clear()

    def discard(self) -> None:
        self.crawl.discard()

    def __call__(self, url: str, *args: Any, **kwargs: Any) -> RawFetch:
        return self._unit(_unit(url, args, kwargs), url, lambda: self.get(url, *args, **kwargs))

    def _unit(self, key: str, url: str, send: Callable[[], RawFetch]) -> RawFetch:
        crawl = self.crawl
        crawl.touched.add(key)
        if self.replay and (held := crawl.held(key)) is not None:
            return held
        crawl.before_request()
        crawl.asked += 1
        crawl._unflushed += 1
        try:
            got = send()
        except Exception as e:
            crawl.errors[key] = f"{redact_url(url)}: {getattr(e, 'message', e)}"
            crawl.blocked = crawl.blocked or getattr(e, "code", None) == "blocked"
            crawl._write()
            raise
        if self.replay:
            crawl.keep(got)  # the bytes first ...
            crawl.units[key] = {
                "url": got.url,
                "sha256": got.sha256,
                "retrieved_at": got.retrieved_at.isoformat(),
                "method": got.method,
                "capture_url": got.capture_url,
                "request_index": got.request_index,
                "request_sha256": got.request_sha256,
            }
        crawl.errors.pop(key, None)
        crawl._write()  # ... the checkpoint last
        return got

    def declared_for(self, source: Any) -> Callable[[str], Iterator[RawFetch]] | None:
        """A declared request's responses, one unit per body, so they are saved, replayed and timed like any
        other."""
        declare = getattr(self.get, "declared_for", None)
        whole = declare(source) if callable(declare) else None
        send = getattr(self.get, "get", None)
        request = getattr(source.config(), "request", None) if whole is not None else None
        if request is None or not callable(send):
            return whole

        def send_all(url: str) -> Iterator[RawFetch]:
            for i, (body, _type) in enumerate(request.payloads()):
                key = f"{url} request {i} {hashlib.sha256(body).hexdigest()}"
                yield self._unit(key, url, partial(send, url, source, i))

        return send_all

    def for_source(self, source: Any) -> Any:
        bind = getattr(self.get, "for_source", None)
        return Saving(self.crawl, bind(source), self.replay) if callable(bind) else self

    def __getattr__(self, name: str) -> Any:
        return getattr(self.get, name)
