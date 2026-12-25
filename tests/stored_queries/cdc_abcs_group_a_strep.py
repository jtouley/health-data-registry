"""Made-up rows for cdc_abcs_group_a_strep's stored queries, and what each query says of them."""

from __future__ import annotations

from tests.abcs_rows_helpers import abcs_overall, abcs_row

NAME = "group A Streptococcus"
RECORDS = [
    *abcs_overall(NAME),
    abcs_row(NAME, "Case rates", "Race", "White", "3.0"),
    abcs_row(NAME, "Case rates", "Race", "Black", "2.0"),
]
EXPECTED = [[[2024, 7.0]], [["Black", 2.0], ["White", 3.0]]]
