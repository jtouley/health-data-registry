"""Made-up rows for cdc_nursing_home_vax_coverage's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any


def coverage_row(vaccine: str, period: str, place: str, estimate: str) -> dict[str, Any]:
    """One made-up nursing home coverage row for all residents."""
    return {
        "vaccine": vaccine,
        "geography_type": "HHS Regions/National" if place == "United States" else "States",
        "geography": place,
        "year_season": period,
        "dimension_type": "All Residents",
        "dimension": ">=18 Years",
        "coverage_estimate": estimate,
        "population_sample_size": "100",
    }


RECORDS = [
    coverage_row("Seasonal Influenza", "2014-15", "Michigan", "74.4"),
    coverage_row("Seasonal Influenza", "2014-15", "United States", "75.7"),
    coverage_row("Pneumococcal", "2014", "Michigan", "79.3"),
    coverage_row("Pneumococcal", "2014", "United States", "78.4"),
    coverage_row("Seasonal Influenza", "2013-14", "Michigan", "75.9"),
]
EXPECTED = [[["Michigan", 74.4], ["United States", 75.7]], [["Michigan", 79.3], ["United States", 78.4]]]
