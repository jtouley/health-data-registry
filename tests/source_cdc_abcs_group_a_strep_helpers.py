"""Shared by tests/test_source_cdc_abcs_group_a_strep.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "cdc_abcs_group_a_strep"
BUG = "group A Streptococcus"
BUG_2019 = "Group A Streptococcus"  # CDC's other spelling, on some rows of 2019 to 2022
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
AREAS = "ABCs surveillance areas (a catchment of selected counties, not the United States)"


def either(measure: str) -> str:
    """The count series' place: the 2020 case count differs from CDC's report, so cases start a year later."""
    years = "2021 to 2024" if measure == "cases" else "2020 to 2024"
    return (
        "the ABCs surveillance areas or the United States "
        f"(CDC's reports call the {years} figures national estimates; for other years it does not say which)"
    )


RECORDS = [
    {"year": "2021", "value": "6.5", "units": RATE, "bacteria": BUG_2019, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2022", "value": "7.5", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2022", "value": "20.0", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "≥65 years old"},
    {"year": "2022", "value": "7.5", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2022", "value": "7.5", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Race",
     "viewby2": "Black"},
    {"year": "2022", "value": "7.0", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Sex",
     "viewby2": "Female"},
    {"year": "2022", "value": "1.5", "units": RATE, "bacteria": BUG, "topic": "Syndromes",
     "viewby": "Necrotizing fasciitis"},
    {"year": "2022", "value": "27400", "units": COUNT, "bacteria": BUG, "topic": "Number of cases and deaths",
     "viewby": "ALL", "viewby2": "Total cases"},
    {"year": "2022", "value": "2500", "units": COUNT, "bacteria": BUG, "topic": "Number of cases and deaths",
     "viewby": "ALL", "viewby2": "Number of deaths"},
    {"year": "2022", "value": "0.25", "units": PCT, "bacteria": BUG, "topic": "emm 1", "viewby": "375"},
    {"year": "2022", "value": "0.75", "units": PCT, "bacteria": BUG, "topic": "Other", "viewby": "1125"},
    {"year": "2022", "value": "0.2", "units": PCT, "bacteria": BUG, "topic": "Antibiotic resistance",
     "viewby": "Clindamycin**"},
    {"year": "2022", "units": PCT, "bacteria": BUG, "topic": "Antibiotic resistance", "viewby": "Linezolid"},
]  # fmt: skip
