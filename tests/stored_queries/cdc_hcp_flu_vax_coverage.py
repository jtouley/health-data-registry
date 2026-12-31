"""Made-up rows for cdc_hcp_flu_vax_coverage's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any


def personnel_row(season: str, place: str, group: str, estimate: str) -> dict[str, Any]:
    """One made-up health care personnel coverage row."""
    return {
        "vaccine": "Seasonal Influenza",
        "geography_type": "National" if place == "United States" else "States",
        "geography": place,
        "year_season": season,
        "dimension": group,
        "coverage_estimate": estimate,
        "population_sample_size": "100",
    }


RECORDS = [
    personnel_row("2018-19", "Michigan", "All Health Care Personnel", "92.2"),
    personnel_row("2018-19", "United States", "All Health Care Personnel", "90.0"),
    personnel_row("2018-19", "Michigan", "Employees", "93.5"),
    personnel_row("2017-18", "Michigan", "All Health Care Personnel", "90.6"),
]
EXPECTED = [[["Michigan", 92.2], ["United States", 90.0]]]
