"""Ingestion's record of what it got in: every publisher response saved, and one manifest per load.

``lake/landing/<id>/<load>.json`` lists each response (URL, time, sha256, size, status, method), how many were
expected where that is known and how many arrived. It is written as each one arrives, so nothing that happens
afterwards (a page that doesn't parse, an unexpected column, a failed check, a person-level flag) can stop or undo it; reading the saved
bytes (crawl.parse_landed) needs no network.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Final

from pydantic import Field

from health_data_registry.access import atomic_write
from health_data_registry.registry import CatalogEntry, load_yaml
from health_data_registry.source_config import Strict
from health_data_registry.store import RawFetch, write_raw

CONFIG: Final = Path("control_plane/ingestion.yaml")


class Crawling(Strict):
    """How a long crawl saves its place and goes on (checkpoint.py, ingest.py)."""

    flush_every_units: int = Field(gt=0)
    flush_every_s: float = Field(gt=0)
    time_limit_s: float = Field(gt=0)
    # Bounded in code: these say how often a publisher is asked again, and how soon.
    retry_waits_s: list[Annotated[float, Field(ge=60, le=3600)]] = Field(max_length=3)
    listing_max_requests: int = Field(gt=0)
    # The most days a live source's saved copy goes unread, whatever its catalog's `refresh` says (kept_live.py).
    # Absent: the catalog's cadence.
    live_copy_max_age_days: int | None = Field(default=None, gt=0)
    # Sources whose crawl state is kept in a named ops dataset instead of their own (health-data-registry-ops-<name>).
    state_datasets: dict[str, str] = Field(default_factory=dict)


class Ingestion(Strict):
    """control_plane/ingestion.yaml."""

    max_response_bytes: int = Field(gt=0)
    disk_reserve_bytes: int = Field(ge=0)
    parse_in_chunks_over_bytes: int = Field(gt=0)
    max_in_memory_bytes: int = Field(gt=0)
    rejected_kept: int = Field(gt=0)
    row_drop_warn_fraction: float = Field(ge=0, le=1)
    crawl: Crawling

    def room(self, where: Path) -> int:
        """What the disk at `where` can still take beyond the reserve; 0 or less when it is full."""
        while not where.exists():
            where = where.parent
        return shutil.disk_usage(where).free - self.disk_reserve_bytes


def ingestion(root: Path) -> Ingestion | None:
    """The config beside the registry at `root`; None where there is none (a registry without a control plane), and
    the fetcher's own limits apply."""
    path = root / CONFIG
    if not path.is_file():
        return None
    return Ingestion.model_validate(load_yaml(path.read_text(encoding="utf-8")))


def expected_fetches(entry: CatalogEntry) -> int | None:
    """How many responses a load of this source asks for, where its config says so before the first one."""
    config = entry.source.config()
    request = getattr(config, "request", None)
    if request is not None:
        return len(request.payloads())
    if entry.source.kind == "https_csv":
        return 1
    return None


class Landing:
    """One load's landing manifest, rewritten whole as each response arrives."""

    def __init__(self, lake: Path, entry: CatalogEntry) -> None:
        self.lake = lake
        self.path = self._new_path(entry.id)
        self.doc: dict[str, Any] = {
            "dataset": entry.id,
            "method": entry.source.kind,
            "expected": expected_fetches(entry),
            "got": 0,
            "fetched_all": False,
            "problem": None,
            "fetches": [],
        }

    def _new_path(self, dataset_id: str) -> Path:
        stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{os.getpid()}"
        return self.lake / "landing" / dataset_id / f"{stamp}.json"

    def start_over(self) -> None:
        """The source is about to be read again: what arrived stays listed, and the next read gets its own list."""
        self.save(fetched_all=True)
        self.path = self._new_path(self.doc["dataset"])
        self.doc.update(got=0, fetched_all=False, fetches=[])

    def go_back(self, fetches: list[dict[str, Any]], problem: str) -> None:
        """The read after start_over failed with ``problem``: what it got stays listed, and the complete read before
        it (its ``fetches``) becomes the newest list, the one a parse reads."""
        self.save(problem=problem)
        self.path = self._new_path(self.doc["dataset"])
        self.doc.update(got=len(fetches), fetches=fetches)
        self.save(fetched_all=True)

    def keep(self, f: RawFetch) -> RawFetch:
        write_raw(self.lake, [f])
        self.doc["fetches"].append(
            {
                "url": f.url,
                "retrieved_at": f.retrieved_at.astimezone(UTC).isoformat(),
                "sha256": f.sha256,
                "size": (self.lake / "raw" / f.sha256).stat().st_size,
                "status": 200,  # a response with any other status is refused before it gets here
                "method": f.method,
                "capture_url": f.capture_url,
                "request_index": f.request_index,
                "request_sha256": f.request_sha256,
            }
        )
        self.doc["got"] = len(self.doc["fetches"])
        self.save()
        return f

    def save(self, *, fetched_all: bool = False, problem: str | None = None) -> None:
        self.doc.update(fetched_all=fetched_all, problem=problem)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(json.dumps(self.doc, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def wrap(self, get: Any) -> Any:
        """`get` (a PoliteGetter or a plain getter), saving every response it returns before anyone reads it."""

        def kept(one: Any) -> Any:
            return lambda *args: self.keep(one(*args))

        def declarer(one: Any) -> Any:
            def send_all(url: str) -> Iterator[RawFetch]:
                for f in one(url):
                    yield self.keep(f)

            return send_all

        from health_data_registry.crawl import PoliteGetter

        if not isinstance(get, PoliteGetter):
            return kept(get)
        bound, declaring = get.bound, get.declarer
        return dataclasses.replace(
            get,
            get=kept(get.get),
            bound=None if bound is None else lambda source: kept(bound(source)),
            declarer=None if declaring is None else lambda source: declarer(declaring(source)),
        )


def latest_landed(lake: Path, dataset_id: str) -> dict[str, Any] | None:
    """The newest load's landing manifest."""
    found = sorted((lake / "landing" / dataset_id).glob("*.json"))
    return json.loads(found[-1].read_text(encoding="utf-8")) if found else None


def flag_person_level(lake: Path, source_id: str, key: str, reason: str, sha256s: Sequence[str]) -> None:
    """Record, for a private fill or listing (which keep no snapshot manifest), that the row guard read one of its
    places or years as one row per person: the reason (field names, never a value) and the saved responses it is
    about. Under crawl_state/, so it goes to private storage with the crawl's state. What tagging and masking on
    read will use."""
    path = lake / "crawl_state" / "person_level" / f"{source_id}.json"
    held = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    held[key] = {"reason": reason, "sha256": sorted(set(sha256s))}
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(held, sort_keys=True) + "\n")
