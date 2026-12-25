"""Shared by tests/test_robots.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

import pytest

from health_data_registry import fetch as fetch_mod


def answer(url: str, status: int = 200, body: bytes = b"[]") -> fetch_mod.FetchResult:
    return fetch_mod.FetchResult(
        url=url, final_url=url, status=status, content=body, content_type="text/plain",
        sha256=hashlib.sha256(body).hexdigest(), retrieved_at=datetime(2026, 11, 24, tzinfo=UTC),
    )  # fmt: skip


def fake(monkeypatch: pytest.MonkeyPatch, robots: dict[str, Any]) -> list[str]:
    seen: list[str] = []

    def f(url: str, **kw: Any) -> fetch_mod.FetchResult:
        seen.append(url)
        if url.endswith("/robots.txt"):
            host = url.split("/")[2]
            r = robots.get(host, 404)
            if isinstance(r, Exception):
                raise r
            return answer(url, r, b"") if isinstance(r, int) else answer(url, 200, r.encode())
        return answer(url)

    monkeypatch.setattr(fetch_mod, "fetch", f)
    return seen


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s

    def __call__(self) -> float:
        return self.now
