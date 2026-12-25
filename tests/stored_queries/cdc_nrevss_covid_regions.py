"""Made-up rows for cdc_nrevss_covid_regions's stored queries, and what each query says of them."""

from __future__ import annotations

from datetime import date


def positivity_row(level: str, week: str, posted: str, percent: str) -> dict[str, str]:
    """One made-up release row of CDC's COVID-19 positivity by HHS region."""
    return {
        "level": level,
        "mmwrweek_end": f"{week}T00:00:00.000",
        "posted": f"{posted}T10:00:00.000",
        "percent_pos": percent,
        "number_tested": "100",
    }


RECORDS = [
    positivity_row("National", "2024-08-03", "2024-08-09", "9.0"),
    positivity_row("National", "2024-08-10", "2024-08-16", "20.0"),
    positivity_row("National", "2024-08-10", "2024-08-23", "11.0"),
    positivity_row("Region 5", "2024-08-10", "2024-08-23", "30.0"),
    positivity_row("National", "2025-08-23", "2025-08-29", "7.0"),
    positivity_row("National", "2025-08-30", "2025-09-05", "6.0"),
]
# The later release's 11.0 is read, not the earlier 20.0, and no region's row.
EXPECTED = [[[date(2024, 8, 10), 11.0]], [[date(2025, 8, 23), 7.0]]]
