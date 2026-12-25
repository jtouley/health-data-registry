"""Shared by tests/test_source_cdc_abcs_pneumococcal.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "cdc_abcs_pneumococcal"
BUG = "Streptococcus pneumoniae"
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
RECORDS = [
    {"year": "2022", "value": "8.5", "units": RATE, "bacteria": BUG, "topic": "Case Rates", "viewby": "Overall"},
    {"year": "2023", "value": "9.5", "units": RATE, "bacteria": BUG, "topic": "Case Rates", "viewby": "Overall"},
    {"year": "2023", "value": "30.0", "units": RATE, "bacteria": BUG, "topic": "Case Rates", "viewby": "Age",
     "viewby2": "≥65 years old"},
    {"year": "2023", "value": "9.5", "units": RATE, "bacteria": BUG, "topic": "Case Rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2023", "value": "9.5", "units": RATE, "bacteria": BUG, "topic": "Case Rates", "viewby": "Race",
     "viewby2": "Black"},
    {"year": "2023", "value": "33220", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "ALL", "viewby2": "Total cases"},
    {"year": "2023", "value": "3680", "units": COUNT, "bacteria": BUG, "topic": "Number of Cases and Deaths",
     "viewby": "ALL", "viewby2": "Number of deaths"},
    {"year": "2023", "value": "0.06", "units": PCT, "bacteria": BUG, "topic": "Syndromes", "viewby": "Meningitis"},
    {"year": "2023", "units": PCT, "bacteria": BUG, "topic": "Antibiotic resistance", "viewby": "Tetracycline3"},
]  # fmt: skip
