"""The generated MMWR calendar model run on DuckDB for a span of years; shared by test_transform_gen.py and the
live ILINet check."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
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


def finished_year_weeks(rows: Sequence[Mapping[str, str]]) -> tuple[dict[int, int], dict[int, int]]:
    """For each finished year of a publisher's YEAR/WEEK rows: the last week the rows run to, and the number of
    weeks the calendar model gives that year. Finished means before the newest year the rows hold, which may still be
    running; today's date says nothing about what has been published."""
    last: dict[int, int] = {}
    for r in rows:
        last[int(r["YEAR"])] = max(last.get(int(r["YEAR"]), 0), int(r["WEEK"]))
    finished = sorted(last)[:-1]
    assert finished, "the rows hold no finished year"
    calendar = Counter(year for year, *_ in mmwr_weeks(finished[0], finished[-1]))
    return {y: last[y] for y in finished}, {y: calendar[y] for y in finished}
