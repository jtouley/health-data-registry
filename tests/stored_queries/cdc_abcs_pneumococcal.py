"""Made-up rows for cdc_abcs_pneumococcal's stored queries, and what each query says of them."""

from __future__ import annotations

from tests.abcs_rows_helpers import abcs_overall

NAME = "Streptococcus pneumoniae"
RECORDS = [
    *abcs_overall(NAME, "Case Rates"),
    *abcs_overall(NAME, "Death Rates", "1.5"),
]
EXPECTED = [[[2024, 7.0]], [[2024, 1.5]]]
