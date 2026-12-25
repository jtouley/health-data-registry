"""Shared by tests/test_source_nchs_covid_deaths_age_state.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "nchs_covid_deaths_age_state"


URL = "https://data.cdc.gov/resource/9bhg-hcku.json"


NOTE = (
    "One or more data cells have counts between 1-9 and have been suppressed in accordance with NCHS "
    "confidentiality standards."
)


STD = ["Under 1 year", "1-4 years", "5-14 years", "15-24 years", "25-34 years", "35-44 years", "45-54 years",
       "55-64 years", "65-74 years", "75-84 years", "85 years and over"]  # fmt: skip


def rec(
    group: str, state: str, sex: str, age: str, start: str, end: str, year: str | None, **cells: str
) -> dict:
    """One Socrata row; a field NCHS suppressed is not in it at all, as Socrata sends it."""
    row = {"data_as_of": "2023-09-27T00:00:00.000", "start_date": f"{start}T00:00:00.000",
           "end_date": f"{end}T00:00:00.000", "group": group, "state": state, "sex": sex, "age_group": age, **cells}  # fmt: skip
    if year is not None:
        row["year"] = year
    return row


def full(deaths: int) -> dict[str, str]:
    return {"covid_19_deaths": str(deaths), "total_deaths": str(deaths * 30), "pneumonia_deaths": str(deaths),
            "pneumonia_and_covid_19_deaths": str(deaths // 2), "influenza_deaths": str(deaths // 10),
            "pneumonia_influenza_or_covid": str(deaths * 2)}  # fmt: skip


YEAR = ("2022-01-01", "2022-12-31", "2022")


RECORDS = [
    rec("By Year", "Michigan", "All Sexes", "All Ages", *YEAR, **full(1100)),
    *(rec("By Year", "Michigan", "All Sexes", g, *YEAR, **full(100)) for g in STD),
    rec(
        "By Year",
        "Michigan",
        "All Sexes",
        "0-17 years",
        *YEAR,
        covid_19_deaths="12",
        total_deaths="800",
        pneumonia_deaths="15",
        pneumonia_and_covid_19_deaths="0",
        pneumonia_influenza_or_covid="30",
        footnote=NOTE,
    ),  # fmt: skip
    rec("By Year", "Michigan", "Female", "All Ages", *YEAR, **full(500)),
    rec("By Year", "Michigan", "Male", "All Ages", *YEAR, **full(600)),
    rec("By Year", "Michigan", "All Sexes", "All Ages", "2023-01-01", "2023-09-23", "2023", **full(400)),
    rec(
        "By Month",
        "Michigan",
        "All Sexes",
        "All Ages",
        "2022-01-01",
        "2022-01-31",
        "2022",
        month="1",
        **full(90),
    ),
    rec("By Total", "Michigan", "All Sexes", "All Ages", "2020-01-01", "2023-09-23", None, **full(9000)),
]
