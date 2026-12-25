"""One made-up row of CDC's preliminary burden tables, for the COVID-19 and RSV tables alike."""

from __future__ import annotations

from typing import Any


def burden_row(kind: str, week: str, low: str, high: str) -> dict[str, Any]:
    """One made-up row of CDC's burden tables, in the publisher's field names."""
    return {"burden": kind, "season": "2024-2025", "date": f"{week}T00:00:00.000", "low": low, "high": high}
