"""Made-up rows for cdc_abcs_haemophilus_influenzae's stored queries, and what each query says of them."""

from __future__ import annotations

from tests.abcs_rows_helpers import abcs_overall, abcs_row

NAME = "Haemophilus influenzae"
RECORDS = [
    *abcs_overall(NAME),
    abcs_row(NAME, "Serotypes", "Overall", "Non-b", "0.5"),
    abcs_row(NAME, "Serotypes", "Overall", "Hib", "0.1"),
    abcs_row(NAME, "Serotypes", "a through f", "Hib", "0.1"),
]
EXPECTED = [[[2024, 7.0]], [["Hib", 0.1], ["Non-b", 0.5]]]
