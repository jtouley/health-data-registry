"""Shared by tests/test_published_measures.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from health_data_registry import stats
from health_data_registry.registry import Registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]


RESP = "cdc_respnet"


FIRST = date(2019, 1, 5)  # a Saturday: the end of MMWR week 1 of 2019


LAST = date(2026, 11, 21)  # MMWR week 46 of 2026


def _saturdays() -> list[date]:
    out, d = [], FIRST
    while d <= LAST:
        out.append(d)
        d += timedelta(days=7)
    return out


def _season(d: date) -> str:
    y = d.year if d.month >= 10 else d.year - 1
    return f"{y}-{str(y + 1)[2:]}"


def _resp(
    d: date, state: str, value: float | None, *, rate_type: str = "Observed", race: str = "All"
) -> dict:
    row = {
        "surveillance_network": "FluSurv-NET", "season": _season(d), "date_type": "Week Ending Date",
        "date": d.isoformat(), "age_category": "Overall", "race": race, "sex": "All", "state": state,
        "data_type": "Weekly Rate", "estimate_type": "Rate", "rate_type": rate_type,
    }  # fmt: skip
    return row if value is None else {**row, "estimate": str(value)}


def _flu(d: date) -> float:
    """1.0 every week, except 2026's latest four weeks (5.0), the last 8 weeks rising 10% a week, and 2025's week 52."""
    y, w = stats.mmwr_week(d)
    if (y, w) == (2025, 52):
        return 4.0
    if y == 2026 and w >= 39:
        return round(1.0 * 1.1 ** (w - 39), 6) if w < 43 else round(5.0 * 1.1 ** (w - 43), 6)
    return 1.0 + 0.1 * (w % 3)  # a little week-to-week variation, so the historical SD is not zero


RESP_RECORDS = [
    *(_resp(d, "Overall", _flu(d)) for d in _saturdays()),
    *(_resp(d, "Georgia", 2.0) for d in _saturdays() if d.year == 2025),
    # CDC's age-adjusted rate is published only by race and ethnicity group (all ages), beside the observed one.
    *(
        _resp(d, "Overall", 3.0, rate_type="Age-Adjusted", race="Black, NH")
        for d in _saturdays()
        if d.year == 2025
    ),
    *(_resp(d, "Overall", 2.5, race="Black, NH") for d in _saturdays() if d.year == 2025),
    *(
        _resp(d, "Overall", 1.5, rate_type="Age-Adjusted", race="White, NH")
        for d in _saturdays()
        if d.year == 2025
    ),
    *(_resp(d, "Overall", 2.0, race="White, NH") for d in _saturdays() if d.year == 2025),
]


def _lake(tmp_path: Path, reg: Registry, ds: str, url: str, records: list[dict]) -> None:
    f = tmp_path / f"{ds}.ndjson"
    write_ndjson(f, records)
    build_snapshot(tmp_path / "lake", reg.get(ds), [raw_fetch(url, records)], [f])
