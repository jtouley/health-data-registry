"""A year with no row for a place, between or beside years that have one, is said in the answer (#223)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests.source_cdc_lyme_county_helpers import MID, _lake, _rec

GAP = "CDC's file (cdc_lyme_county_2008_2021) has no figure for Michigan for 2017."
# Michigan has no 2017 row and no 2021 row; Ohio's rows show the file holds both years.
ROWS = [
    *(
        _rec(y, "MI", "26163", "Confirmed", "Male", "20+", 30 + y - 2015)
        for y in (2015, 2016, 2018, 2019, 2020)
    ),
    *(_rec(y, "OH", "39001", "Confirmed", "Male", "20+", 5) for y in range(2015, 2022)),
]


@pytest.fixture
def lyme_lake(tmp_path: Path) -> tuple[Registry, Engine]:
    reg, engine, _ = _lake(tmp_path, {MID: ROWS})
    return reg, engine


def _notes(out: Any) -> list[str]:
    assert isinstance(out, dict), out
    return [n for n in out["notes"] if "has no figure for" in n or "uses the years" in n]


@pytest.mark.parametrize(
    ("start", "end", "years"), [(2015, 2020, "2017"), (2018, 2021, "2021"), (None, None, "2017")]
)
def test_get_series_says_the_years_the_file_lacks_for_the_place(
    lyme_lake: tuple[Registry, Engine], start: int | None, end: int | None, years: str
) -> None:
    out = tools.get_series(
        *lyme_lake,
        condition="Lyme disease",
        locations=["Michigan"],
        year_start=start,
        year_end=end,
        fmt="json",
    )
    assert _notes(out) == [GAP.replace("2017", years)]


def test_nothing_is_said_of_a_place_with_every_year_or_of_years_the_file_does_not_hold(
    lyme_lake: tuple[Registry, Engine],
) -> None:
    out = tools.get_series(
        *lyme_lake, condition="Lyme disease", locations=["Ohio"], year_start=2012, year_end=2025, fmt="json"
    )
    assert _notes(out) == []


def test_a_rate_over_a_range_says_the_missing_year(lyme_lake: tuple[Registry, Engine]) -> None:
    out = analysis.get_rate(
        *lyme_lake, condition="Lyme disease", year=2015, year_end=2020, locations=["Michigan"], fmt="json"
    )
    assert _notes(out) == [GAP]


def test_a_trend_over_a_missing_year_says_the_years_it_used(lyme_lake: tuple[Registry, Engine]) -> None:
    out = analysis.get_trend(
        *lyme_lake, condition="Lyme disease", location="Michigan", year_start=2015, year_end=2020,
        fit_on="counts", fmt="json",
    )  # fmt: skip
    said = _notes(out)
    assert GAP in said
    assert any(n.endswith("uses the years 2015, 2016, 2018, 2019, 2020.") for n in said), said
