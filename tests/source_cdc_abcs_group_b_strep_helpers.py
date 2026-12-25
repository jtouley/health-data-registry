"""Shared by tests/test_source_cdc_abcs_group_b_strep.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

DS = "cdc_abcs_group_b_strep"
LABEL = "group B Streptococcus"
OLD, NEW = "group B Streptococcus", "Group B Streptococcus"  # CDC's two spellings in the bacteria column
RATE, COUNT, PCT = "Per 100,000 population", "Counts", "Percent"
CASES = "Number of cases and deaths"
RECORDS = [
    {"year": "2018", "value": "8.0", "units": RATE, "bacteria": OLD, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2020", "value": "8.1", "units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Overall"},
    {"year": "2020", "value": "22.0", "units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Age",
     "viewby2": "≥65 years old"},
    {"year": "2020", "value": "8.1", "units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Age",
     "viewby2": "Overall"},
    {"year": "2020", "value": "8.1", "units": RATE, "bacteria": NEW, "topic": "Case rates", "viewby": "Race",
     "viewby2": "Black"},
    {"year": "2020", "value": "0.2", "units": RATE, "bacteria": NEW, "topic": "Case rates",
     "viewby": "Infants, early and late-onset", "viewby2": "Early-onset"},
    {"year": "2018", "value": "0.6", "units": RATE, "bacteria": OLD, "topic": "Death Rates", "viewby": "Overall"},
    {"year": "2020", "value": "0.5", "units": RATE, "bacteria": NEW, "topic": "Death rates", "viewby": "Overall"},
    {"year": "2018", "value": "32000", "units": COUNT, "bacteria": OLD, "topic": CASES, "viewby": "Overall",
     "viewby2": "Total cases"},
    {"year": "2018", "value": "1800", "units": COUNT, "bacteria": OLD, "topic": CASES, "viewby": "Overall",
     "viewby2": "Number of deaths"},
    {"year": "2020", "value": "29000", "units": COUNT, "bacteria": NEW, "topic": CASES, "viewby": "ALL",
     "viewby2": "Total cases"},
    {"year": "2020", "value": "0.25", "units": PCT, "bacteria": NEW, "topic": "Syndromes", "viewby": "Overall",
     "viewby2": "Bacteremia without focus"},
    {"year": "2020", "value": "0.3", "units": PCT, "bacteria": NEW, "topic": "ALPH", "viewby": "Overall",
     "viewby2": "RIB"},
    {"year": "2020", "value": "2000", "units": COUNT, "bacteria": NEW, "topic": "ALPH", "viewby": "Overall",
     "viewby2": "Number of isolates"},
    {"year": "2020", "units": PCT, "bacteria": NEW, "topic": "Antibiotic resistance", "viewby": "Overall",
     "viewby2": "Penicillin"},
    {"year": "2020", "value": "2000", "units": COUNT, "bacteria": NEW, "topic": "Antibiotic resistance",
     "viewby": "Number of isolates"},
]  # fmt: skip
