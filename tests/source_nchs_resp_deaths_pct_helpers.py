"""Shared by tests/test_source_nchs_resp_deaths_pct.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "nchs_resp_deaths_pct"
URL = "https://data.cdc.gov/resource/53g5-jf7x.json"
NOTE = (
    "One or more data cells have counts between 1-9 and have been suppressed in accordance with NCHS "
    "confidentiality standards."
)


def rec(cause: str, kind: str, group: str, end: str, total: str, **cells: str) -> dict[str, str]:
    """One Socrata row; deaths, percent_deaths, provisional and suppressed only when NCHS published them."""
    start = {"2025-12-27": "2025-12-21", "2026-01-03": "2025-12-28"}[end]
    return {
        "data_as_of": "2026-01-07T00:00:00.000",
        "start_date": f"{start}T00:00:00.000",
        "end_date": f"{end}T00:00:00.000",
        "year": "2025",
        "month": "12",
        "mmwr_week": {"2025-12-27": "52", "2026-01-03": "53"}[end],
        "weekending_date": f"{end}T00:00:00.000",
        "state": "United States",
        "demographic_type": kind,
        "demographic_values": group,
        "pathogen": cause,
        "total_deaths": total,
        **cells,
    }


RECORDS = [
    rec("COVID-19", "Age Group", "65+ years", "2025-12-27", "40000.0", deaths="800.0", percent_deaths="2.0"),
    rec(
        "COVID-19",
        "Age Group",
        "65+ years",
        "2026-01-03",
        "41000.0",
        deaths="820.0",
        percent_deaths="2.0",
        provisional="(provisional)",
    ),  # fmt: skip
    rec(
        "COVID-19",
        "Age Group",
        "0-17 years",
        "2026-01-03",
        "500.0",
        suppressed=NOTE,
        provisional="(provisional)",
    ),
    rec(
        "Influenza", "Age Group", "65+ years", "2026-01-03", "41000.0", deaths="1230.0", percent_deaths="3.0"
    ),
    rec("RSV", "Sex", "Female", "2026-01-03", "20000.0", deaths="200.0", percent_deaths="1.0"),
    rec("Combined", "Race/Ethnicity", "AI/AN, NH", "2026-01-03", "0.0", deaths="0.0"),
]
AGES = {"0-17 years": "1000.0", "18-64 years": "20000.0", "65+ years": "40000.0"}
# Each cause in each age group the series read, with a percent, in the week before (every_age_series_has_a_percent).
SERIES_WEEK = [
    rec(
        cause,
        "Age Group",
        group,
        "2025-12-27",
        total,
        deaths=f"{float(total) / 50:.1f}",
        percent_deaths="2.0",
    )
    for cause in ("COVID-19", "Influenza", "RSV", "Combined")
    for group, total in AGES.items()
    if not (cause == "COVID-19" and group == "65+ years")  # already in RECORDS
]
RECORDS += SERIES_WEEK
