"""Made-up rows for cdc_nssp_lab_positivity's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any


def lab_row(pathogen: str, week: str, place: str, **counts: str) -> dict[str, Any]:
    """One made-up NSSP laboratory row; a suppressed count or percent is left out, as Socrata leaves it."""
    return {"pathogen": pathogen, "mmwr_week_start": week, "mmwr_week_end": week, "geography_type": "state",
            "geography_value": place, **counts}  # fmt: skip


RECORDS = [
    lab_row("RSV", "2024-11-02", "MI", test_count="40.0", positive_count="10.0", percent_pos="25.0"),
    lab_row("RSV", "2024-11-09", "MI", test_count="0.0", positive_count="0.0"),
    lab_row("RSV", "2024-11-09", "OH", test_count="50.0", positive_count="10.0", percent_pos="20.0"),
    lab_row("Influenza", "2024-11-02", "MI", test_count="50.0"),
]
EXPECTED = [
    [["2024-11-09", 0, 0, None], ["2024-11-02", 40, 10, 25.0]],
    [["Influenza", "MI"]],
]
