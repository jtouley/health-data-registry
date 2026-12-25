"""Shared by tests/test_source_cdc_abcs_meningococcal.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "cdc_abcs_meningococcal"
BUG = "Neisseria meningitidis"
EITHER = (
    "the ABCs surveillance areas or the United States "
    "(CDC's reports call the 2020, 2022 and 2024 figures national estimates; for other years it does not say which)"
)
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
RECORDS = [
    {"year": "2018", "value": "0.12", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2019", "value": "0.11", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2019", "value": "0.40", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "18-22 years old"},
    {"year": "2019", "value": "0.11", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2019", "value": "0.11", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Race",
     "viewby2": "Black"},
    {"year": "2019", "value": "0.12", "units": RATE, "bacteria": BUG, "topic": "Case rates", "viewby": "Sex",
     "viewby2": "Female"},
    {"year": "2019", "value": "0.04", "units": RATE, "bacteria": BUG, "topic": "Serogroups", "viewby": "Y"},
    # CDC writes the count view All in every year, but writes ALL on other rows (syndromes, NNDSS Total cases from
    # 2019): a Total cases row under either spelling is read.
    {"year": "2018", "value": "330", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "All", "viewby2": "Total cases"},
    {"year": "2019", "value": "370", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "ALL", "viewby2": "Total cases"},
    {"year": "2018", "value": "38", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "All", "viewby2": "Number of deaths"},
    {"year": "2019", "value": "40", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "All", "viewby2": "Number of deaths"},
    {"year": "2019", "value": "300", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "ALL", "viewby2": "NNDSS Total cases"},
    {"year": "2019", "value": "0.38", "units": PCT, "bacteria": BUG, "topic": "Syndromes", "viewby": "ALL",
     "viewby2": "Meningitis"},
]  # fmt: skip
