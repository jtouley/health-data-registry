"""Shared by tests/test_declared_request.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from typing import Any

# A body shaped like a public download endpoint's: fixed values, and one declared empty list a parameter fills.
BODY: dict[str, Any] = {
    "AppVersion": "Public",
    "Source": [{"ID": 1, "Name": "Toy"}],
    "RegionTypeId": 3,
    "Regions": [{"ID": 0, "Name": ""}],
    "Seasons": [],
}


SEASONS: dict[str, Any] = {
    "at": "/Seasons",
    "first": 64,
    "last": 66,
    "each": {"ID": "number", "Name": "text"},
}


def request(**overrides: Any) -> dict[str, Any]:
    return {"method": "POST", "encoding": "json", "params": [SEASONS], "bodies": [BODY], **overrides}
