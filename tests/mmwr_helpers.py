"""The generated MMWR calendar model run on DuckDB for a span of years; shared by test_transform_gen.py and the
live ILINet check."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb

MODELS = Path(__file__).resolve().parents[1] / "transform" / "models"


def mmwr_weeks(first: int, last: int) -> list[tuple[int, int, date, date]]:
    text = (MODELS / "reference" / "mmwr_calendar.sql").read_text()
    text = text.replace("{{ var('mmwr_first_year') }}", str(first)).replace(
        "{{ var('mmwr_last_year') }}", str(last)
    )
    return duckdb.connect().execute(text + " ORDER BY 1, 2").fetchall()
