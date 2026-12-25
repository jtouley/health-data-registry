"""What the fake engines of the get_series tests share."""

from __future__ import annotations

from types import SimpleNamespace


def undated_manifest(_engine: object, _dataset_id: str) -> SimpleNamespace:
    """A copy with no fetch date, so no year is marked as still running."""
    return SimpleNamespace(retrieved_at="")
