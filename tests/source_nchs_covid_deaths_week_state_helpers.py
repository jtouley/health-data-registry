"""Shared by tests/test_source_nchs_covid_deaths_week_state.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

NOTE = (
    "One or more data cells have counts between 1-9 and have been suppressed in accordance with NCHS "
    "confidentiality standards."
)


FULL = {
    "covid_19_deaths": "300",
    "total_deaths": "90000",
    "pneumonia_deaths": "5000",
    "pneumonia_and_covid_19_deaths": "120",
    "influenza_deaths": "250",
    "pneumonia_influenza_or_covid_19_deaths": "5400",
}


def rec(group: str, state: str, start: str, end: str, year: str | None, **cells: str) -> dict[str, str]:
    """One Socrata row; a field NCHS suppressed or left empty is not in it at all, as Socrata sends it."""
    row = {
        "data_as_of": "2026-01-07T00:00:00.000",
        "start_date": f"{start}T00:00:00.000",
        "end_date": f"{end}T00:00:00.000",
        "group": group,
        "state": state,
        "percent_of_expected_deaths": "100.0",
        **cells,
    }
    if year is not None:
        row["year"] = year
    return row


RECORDS = [
    rec(
        "By Year",
        "United States",
        "2025-01-01",
        "2025-12-31",
        "2025",
        **{k: str(int(v) * 3) for k, v in FULL.items()},
    ),
    rec("By Year", "Michigan", "2025-01-01", "2025-12-31", "2025", **FULL),
    # The year in progress: NCHS's yearly row stops at the last day it has counted, and COVID-19 is suppressed.
    rec(
        "By Year",
        "Michigan",
        "2026-01-01",
        "2026-01-03",
        "2026",
        total_deaths="2000",
        pneumonia_deaths="110",
        pneumonia_influenza_or_covid_19_deaths="130",
        influenza_deaths="12",
        footnote=NOTE,
    ),  # fmt: skip
    rec("By Year", "New York", "2025-01-01", "2025-12-31", "2025", **FULL),
    rec("By Year", "New York City", "2025-01-01", "2025-12-31", "2025", **FULL),
    rec(
        "By Week",
        "Michigan",
        "2025-12-28",
        "2026-01-03",
        "2025/2026",
        mmwr_week="53",
        week_ending_date="2026-01-03T00:00:00.000",
        total_deaths="1900",
        pneumonia_deaths="105",
        pneumonia_influenza_or_covid_19_deaths="120",
        footnote=NOTE,
    ),  # fmt: skip
    rec("By Month", "Michigan", "2025-12-01", "2025-12-31", "2025", month="12", **FULL),
    {
        **rec("By Total", "Michigan", "2020-01-01", "2026-01-03", None, **FULL),
        "percent_of_expected_deaths": "",
    },
]
