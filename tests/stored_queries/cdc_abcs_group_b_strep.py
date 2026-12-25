"""Made-up rows for cdc_abcs_group_b_strep's stored queries, and what each query says of them."""

from __future__ import annotations

from tests.abcs_rows_helpers import abcs_overall, abcs_row

NAME = "group B Streptococcus"
RECORDS = [
    *abcs_overall(NAME),
    abcs_row(NAME, "Case rates", "Infants, early and late-onset", "Late-onset", "0.3"),
    abcs_row(NAME, "Case rates", "Infants, early and late-onset", "Early-onset", "0.2"),
    abcs_row(NAME, "Case rates", "Early-onset, by race", "Black", "0.9"),
]
EXPECTED = [[[2024, 7.0]], [["Early-onset", 0.2], ["Late-onset", 0.3]]]
