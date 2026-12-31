"""Made-up rows for cdc_hiv_diagnoses_characteristics's stored query, and what it says of them."""

from __future__ import annotations

from tests.fixture_lake_helpers import fixture_records

FIRST = fixture_records("cdc_hiv_diagnoses_characteristics")[0]
SUBTOTAL, FEMALE = "     Subtotal", "Female (≥\u200913 yrs at diagnosis)"
RECORDS = [
    FIRST | {"characteristic": SUBTOTAL, "transmission_group": FEMALE, "sheet_row": "40"},
    FIRST | {"characteristic": SUBTOTAL, "transmission_group": FEMALE.replace("Fem", "M"), "sheet_row": "33"},
    FIRST | {"characteristic": "Female ", "transmission_group": None, "sheet_row": "6"},
]
EXPECTED = [[[2024, 14]]]
