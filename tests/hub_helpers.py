"""Shared by tests/test_hub.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry.hub import Hub
from health_data_registry.query import Engine
from health_data_registry.registry import Registry


def engine(reg: Registry, tmp_path: Path, hub_dir: Path | None, **kw: Any) -> Engine:
    h = Hub(url=str(hub_dir), cache=tmp_path / "cache") if hub_dir else None
    return Engine(registry=reg, lake=tmp_path / "no-lake", hub=h, cache=tmp_path / "cache", **kw)
