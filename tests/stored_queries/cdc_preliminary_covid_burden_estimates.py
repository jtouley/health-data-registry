"""Made-up rows for cdc_preliminary_covid_burden_estimates's stored queries, and what each query says of them."""

from __future__ import annotations

from tests.burden_row_helpers import burden_row

RECORDS = [
    burden_row(kind, week, low, high)
    for week, kind, low, high in [
        ("2025-07-05", "Deaths", "10", "15"),
        ("2025-07-05", "Hospitalizations", "20", "25"),
        ("2025-07-05", "Illnesses", "30", "35"),
        ("2025-07-05", "Outpatient visits", "40", "45"),
        ("2025-07-12", "Deaths", "1", "2"),
    ]
]
EXPECTED = [
    [
        ["Deaths", 10.0, 15.0],
        ["Hospitalizations", 20.0, 25.0],
        ["Illnesses", 30.0, 35.0],
        ["Outpatient visits", 40.0, 45.0],
    ]
]
