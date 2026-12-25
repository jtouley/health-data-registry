"""Synthetic rows of nchs_resp_deaths_week_age, shared by its tests (made-up values; the publisher's field names,
labels, suppression note and the way Socrata leaves a suppressed field out of a row)."""

from __future__ import annotations

NOTE = (
    "One or more data cells have counts between 1-9 and have been suppressed in accordance with NCHS "
    "confidentiality standards."
)

FULL = {
    "covid_19_deaths": "40",
    "total_deaths": "2000",
    "pneumonia_deaths": "160",
    "influenza_deaths": "20",
    "pneumonia_or_influenza": "175",
    "pneumonia_influenza_or_covid": "200",
}

WEEKS = {52: ("12/25/2022", "12/31/2022", "2022"), 1: ("01/01/2023", "01/07/2023", "2023")}


def rec(jurisdiction: str, age: str, week: int, **cells: str) -> dict[str, str]:
    """One Socrata row; a count NCHS suppressed is not in it at all, as Socrata sends it."""
    start, end, year = WEEKS[week]
    return {
        "data_as_of": "11/02/2023",
        "start_week": start,
        "end_week": end,
        "mmwryear": year,
        "mmwrweek": str(week),
        "week_ending_date": f"{end[6:]}-{end[:2]}-{end[3:5]}T00:00:00.000",
        "group": "By Week",
        "indicator": "Week-ending",
        "jurisdiction": jurisdiction,
        "age_group": age,
        **cells,
    }


RECORDS = [
    rec("United States", "All Ages", 52, **{k: str(int(v) * 30) for k, v in FULL.items()}),
    rec("Michigan", "All Ages", 52, **FULL),
    rec("Michigan", "All Ages", 1, **{**FULL, "covid_19_deaths": "30"}),
    # A suppressed influenza count and a published 0 COVID-19 count.
    rec(
        "Michigan",
        "0-17 years",
        52,
        covid_19_deaths="0",
        total_deaths="30",
        pneumonia_deaths="0",
        pneumonia_or_influenza="0",
        pneumonia_influenza_or_covid="0",
        footnote=NOTE,
    ),  # fmt: skip
    rec("Michigan", "65 years and over", 52, **{**FULL, "covid_19_deaths": "35"}),
    rec("New York", "All Ages", 52, **FULL),
    rec("New York City", "All Ages", 52, **FULL),
    rec("HHS Region 5", "All Ages", 52, **{k: str(int(v) * 5) for k, v in FULL.items()}),
]
