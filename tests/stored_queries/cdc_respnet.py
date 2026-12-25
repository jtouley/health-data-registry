"""Made-up rows for cdc_respnet's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any


def rate_row(week: str, rate: str, season: str = "2025-26", state: str = "Michigan") -> dict[str, Any]:
    """One made-up RESP-NET cumulative-rate row for all patients of one site."""
    return {"surveillance_network": "FluSurv-NET", "season": season, "date_type": "Week Ending Date",
            "date": f"{week}T00:00:00.000", "age_category": "Overall", "race": "All", "sex": "All", "state": state,
            "data_type": "Cumulative Rate", "estimate_type": "Rate per 100,000", "rate_type": "Observed",
            "estimate": rate}  # fmt: skip


RECORDS = [
    rate_row("2026-09-26", "40.0"),
    rate_row("2026-10-03", "41.0"),
    rate_row("2026-10-10", "1.0", "2026-27"),
    rate_row("2026-10-03", "90.0", state="Ohio"),
]
EXPECTED = [[["2026-10-03", 41.0]]]
