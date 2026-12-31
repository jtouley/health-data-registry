"""Made-up rows for cdc_preliminary_rsv_burden_estimates's stored queries, and what each query says of them."""

from __future__ import annotations

from tests.burden_row_helpers import burden_row

RECORDS = [
    burden_row(kind, week, low, high)
    for week, kind, low, high in [
        ("2025-05-03", "Deaths", "10", "15"),
        ("2025-05-03", "Hospitalizations", "20", "25"),
        ("2025-05-03", "Outpatient visits", "30", "35"),
        ("2025-05-10", "Deaths", "1", "2"),
    ]
]
EXPECTED = [[["Deaths", 10.0, 15.0], ["Hospitalizations", 20.0, 25.0], ["Outpatient visits", 30.0, 35.0]]]
