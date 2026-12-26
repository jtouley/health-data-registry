"""#433 and #435 on the read path: a year only the next year's table prints is given as that table's restatement,
never as the year's own count, and a condition CDC re-cased between years is read as one. Synthetic rows only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests.compare_publications_helpers import _serve, _table
from tests.release_blockers_helpers import LEGIO, rows
from tests.smoke.fixtures import nndss

OWN, NEXT = "year_end_ytd", "subsequent_year_restatement"
LOWER, UPPER = "Coccidioidomycosis, total", "Coccidioidomycosis, Total"


def _mpox_only_from_2024(tmp: Path) -> tuple[Registry, Engine]:
    """2023's own tables don't print Mpox; 2024's print it, with 2023's figure beside it."""
    return _serve(tmp, [
        *_table(2023, 52, {"OHIO": ("5", None)}, label=LEGIO),
        *_table(2024, 52, {"OHIO": ("6", "4")}, label=LEGIO),
        *_table(2024, 52, {"OHIO": ("9", "7")}, label="Mpox"),
    ])  # fmt: skip


def _series(served: tuple[Registry, Engine], condition: str, **kw: Any) -> dict[str, Any]:
    reg, eng = served
    out = tools.get_series(reg, eng, condition=condition, locations=["Ohio"], fmt="json", **kw)
    assert isinstance(out, dict) and "rows" in out, out
    return out


def _figures(out: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(r["year"], r["observation_type"], r["value"], r["condition"]) for r in rows(out)]


def test_a_year_only_the_next_table_prints_is_its_restatement_alone(tmp_path: Path) -> None:
    served = _mpox_only_from_2024(tmp_path)
    out = _series(served, "Mpox")
    assert _figures(out) == [(2023, NEXT, 7, "Mpox"), (2024, OWN, 9, "Mpox")]
    status = rows(out)[0]["period_status"]
    assert "the 2023 table has no row for it" in status and "not the year's own count" in status
    assert "own 2023 table has no row for 'Mpox'" in " ".join(out["notes"])
    assert _figures(_series(served, "Mpox", year_start=2023, year_end=2023)) == [(2023, NEXT, 7, "Mpox")]


def test_the_gbd_aligned_rows_say_the_figure_is_not_the_years_own(tmp_path: Path) -> None:
    reg, eng = _mpox_only_from_2024(tmp_path)
    out = tools.get_aligned_with_gbd(
        reg, eng, condition="Mpox", locations=["Ohio"], year_end=2023, fmt="json"
    )
    assert [(r["year"], r["observation_type"], r["observed_value"]) for r in rows(out)] == [(2023, NEXT, 7)]
    assert "own 2023 table has no row for 'Mpox'" in " ".join(out["notes"])


def test_the_rate_and_trend_tools_never_work_from_a_year_with_no_figure_of_its_own(tmp_path: Path) -> None:
    reg, eng = _mpox_only_from_2024(tmp_path)
    ds = reg.get("cdc_nndss_weekly")
    (s,) = [x for _ds, x in tools.series_for(reg, "Mpox") if x.metric == "annual_cases"]
    got, _unmatched = analysis.read_series(eng, ds, s, ["Ohio"], None, None)
    assert [(o.year, o.observation, o.value) for o in got] == [
        (2024, OWN, 9.0),
    ]


def test_a_recased_label_finds_its_restated_figure_and_reads_as_an_ended_year(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2024, 52, {"OHIO": ("50", None)}, label=LOWER),
        *_table(2025, 52, {"Ohio": ("9", "55")}, label=UPPER),
    ])  # fmt: skip
    for asked in (LOWER, UPPER):
        out = _series(served, asked)
        assert sorted(_figures(out)) == sorted([
            (2024, OWN, 50, LOWER), (2024, NEXT, 55, LOWER), (2025, OWN, 9, UPPER)
        ]), asked  # fmt: skip
        (own,) = [r for r in rows(out) if r["year"] == 2024 and r["observation_type"] == OWN]
        assert own["period_status"].startswith("provisional: as published at year end")
        said = [n for n in out["notes"] if f"'{LOWER}'" in n and f"'{UPPER}'" in n and "2024's tables" in n]
        assert len(said) == 1
        assert not any("never added to the other" in n for n in out["notes"])


def test_a_label_recased_within_a_year_is_that_years_one_figure(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2025, 10, {"OHIO": ("3", None)}, label=LOWER),
        *_table(2025, 52, {"OHIO": ("9", None)}, label=UPPER),
    ])  # fmt: skip
    assert _figures(_series(served, LOWER)) == [(2025, OWN, 9, UPPER)]


def _weeks(year: int, weeks: range, label: str, cases: str) -> list[dict[str, Any]]:
    return [r for w in weeks for r in _table(year, w, {"OHIO": (None, None)}, label=label)
            if r["states"] != "OHIO"] + [nndss("OHIO", label, year, w, m1=cases) for w in weeks]  # fmt: skip


def _signal(served: tuple[Registry, Engine], condition: str) -> dict[str, Any]:
    reg, eng = served
    out = analysis.check_signal(
        reg, eng, condition=condition, location="Ohio", year=2025, week=20, fmt="json"
    )
    assert isinstance(out, dict) and "rows" in out, out
    return out


def test_a_signal_checks_history_is_read_across_a_recased_label(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_weeks(2024, range(13, 25), LOWER, "10"),
        *_weeks(2025, range(17, 21), UPPER, "20"),
    ])  # fmt: skip
    for asked in (LOWER, UPPER):
        out = _signal(served, asked)
        (row,) = rows(out)
        assert (row["current_4_week_total"], row["historical_mean"]) == (80, 40), asked
        assert row["periods_used"].startswith("3 historical 4-week totals")
        said = [n for n in out["notes"] if f"'{LOWER}'" in n and f"'{UPPER}'" in n and "tables print" in n]
        assert len(said) == 1


def test_a_signal_check_never_adds_two_spellings_of_one_week(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_weeks(2024, range(13, 25), LOWER, "10"),
        *_weeks(2024, range(18, 19), UPPER, "90"),
        *_weeks(2025, range(17, 21), UPPER, "20"),
    ])  # fmt: skip
    for asked, mean in ((LOWER, 40), (UPPER, 200 / 3)):
        out = _signal(served, asked)
        (row,) = rows(out)
        assert row["historical_mean"] == pytest.approx(mean, abs=0.01), asked
        (note,) = [n for n in out["notes"] if "not added" in n]
        assert "2024 week 18" in note and f"'{asked}'" in note
