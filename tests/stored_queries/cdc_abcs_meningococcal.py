"""Made-up rows for cdc_abcs_meningococcal's stored queries, and what each query says of them."""

from __future__ import annotations

from tests.abcs_rows_helpers import abcs_overall, abcs_row

NAME = "Neisseria meningitidis"
RECORDS = [
    *abcs_overall(NAME),
    abcs_row(NAME, "Serogroups", "Y", None, "0.2"),
    abcs_row(NAME, "Serogroups", "B", None, "0.1"),
]
EXPECTED = [[[2024, 7.0]], [["B", 0.1], ["Y", 0.2]]]
