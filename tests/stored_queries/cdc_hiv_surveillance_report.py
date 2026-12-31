"""Made-up rows for cdc_hiv_surveillance_report's stored query, and what it says of them."""

from __future__ import annotations

from tests.fixture_lake_helpers import fixture_records

FIRST = fixture_records("cdc_hiv_surveillance_report")[0]
RECORDS = [
    FIRST | {"Area of residence": "Michigan", "sheet_row": "27"},
    FIRST | {"Area of residence": "Total", "sheet_row": "66"},
]
EXPECTED = [[[2024, 10, 100]]]
