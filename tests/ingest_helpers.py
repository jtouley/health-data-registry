"""Shared by tests/test_ingest.py and tests/test_checkpoint.py: a made-up response and a checkpoint over it."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from health_data_registry import checkpoint
from health_data_registry.store import RawFetch


def response(url: str) -> RawFetch:
    body = url.encode()
    return RawFetch(url, body, hashlib.sha256(body).hexdigest(), datetime(2026, 1, 1, tzinfo=UTC))


def crawl(tmp_path: Path, config: str = "a", scope: str = "latest", **over: Any) -> checkpoint.Crawl:
    raw = tmp_path / "raw"
    raw.mkdir(exist_ok=True)

    def keep(fetched: RawFetch) -> None:
        (raw / fetched.sha256).write_bytes(fetched.content)

    return checkpoint.Crawl(tmp_path, "one", scope, config, raw, keep, **over)
