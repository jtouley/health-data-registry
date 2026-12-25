"""An analysis answer prints whole counts and populations whole (#37), and leaves rates and fractions as they are.
Made-up rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis
from health_data_registry.tools import Result
from tests.analysis_helpers import build


@analysis._whole_counts
def _answer(value: Any) -> Result:
    return Result(
        ["cases", "population", "current_4_week_total", "rate_per_100k", "historical_mean"],
        [[value, value, value, 5.0, 4.0]],
    )


@pytest.mark.parametrize(
    ("sent", "shown"), [(420.0, "420"), (10062124.0, "10062124"), (2.5, "2.5"), (None, None)]
)
def test_only_a_whole_count_is_made_whole(sent: float | None, shown: str | None) -> None:
    got = _answer(sent)
    assert isinstance(got, Result)
    cases, population, total, rate, mean = got.rows[0]
    assert [None if v is None else str(v) for v in (cases, population, total)] == [shown] * 3
    assert (str(rate), str(mean)) == ("5.0", "4.0")


def test_every_rate_tool_prints_its_counts_whole_in_csv_and_json(tmp_path: Path) -> None:
    reg, eng = build(tmp_path)
    mi = {"condition": "legionellosis", "location": "Michigan", "year": 2023}
    for out in (
        analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"),
        analysis.compare_rates(reg, eng, **mi, other_location="Ohio", fmt="json"),
    ):
        assert isinstance(out, dict)
        at = [out["columns"].index(c) for c in ("cases", "population")]
        counted = [row[i] for row in out["rows"] for i in at if row[i] not in (None, "")]
        assert counted and all(type(v) is int for v in counted), counted
    signal = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                   fmt="json")  # fmt: skip
    assert isinstance(signal, dict)
    total = signal["rows"][0][signal["columns"].index("current_4_week_total")]
    assert type(total) is int, total
    text = str(analysis.get_rate(reg, eng, condition="legionellosis", year=2023))
    table = [line for line in text.splitlines() if line.startswith(("Michigan,", "Ohio,"))]
    assert table and not any(cell.endswith(".0") for line in table for cell in line.split(",")[4:6]), table
