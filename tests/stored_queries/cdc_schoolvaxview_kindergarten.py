"""Made-up rows for cdc_schoolvaxview_kindergarten's stored queries, and what each query says of them."""

from __future__ import annotations

from typing import Any


def vax_row(place: str, year: str, vaccine: str, estimate: str, dose: str = "") -> dict[str, Any]:
    """One made-up SchoolVaxView row."""
    kind = "National" if place in ("United States", "U.S. Median") else "States"
    return {
        "vaccine": vaccine, "dose": dose, "geography_type": kind, "geography": place, "year_season": year,
        "coverage_estimate": estimate, "survey_type": "Census", "foot_notes": "*",
    }  # fmt: skip


RECORDS = [
    vax_row("Michigan", "2023-24", "MMR", "81.0"),
    vax_row("Michigan", "2024-25", "MMR", "82.0"),
    vax_row("Michigan", "2023-24", "Polio", "83.0"),
    vax_row("Ohio", "2023-24", "MMR", "84.0"),
    vax_row("Michigan", "2023-24", "Exemption", "1.5", "Any Exemption"),
    vax_row("Michigan", "2023-24", "Exemption", "1.2", "Non-Medical Exemption"),
    vax_row("U.S. Median", "2023-24", "MMR", "85.0"),
    vax_row("United States", "2023-24", "MMR", "86.0"),
    vax_row("United States", "2024-25", "MMR", "87.0"),
]
EXPECTED = [
    [["Michigan", 81.0, "Census", "*"]],
    [["Michigan", 1.5, "Census", "*"]],
    [["United States", 86.0], ["U.S. Median", 85.0]],
]
