"""The Measles Dashboard's ZIP map as answers read it (all figures made up)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.adapters import tableau
from health_data_registry.registry import Registry
from tests.michigan_models_helpers import engine

DS = "detroit_dhd_measles_vaccination"


def zip_row(code: str, printed: str) -> dict[str, Any]:
    return {"view": "Vaccinations", "worksheet": "MMR by Zip", "Zip Code (alias)": code,
            "Measure Names (alias)": "19-35 months (1st dose)", "Measure Values (alias)": printed,
            "period": "2025-2026"}  # fmt: skip


def year_row(year: str, value: str) -> dict[str, Any]:
    return {"view": "Vaccinations", "worksheet": "MMR by Year", "YEAR(Year) (alias)": year,
            "Measure Names (alias)": "MMR (1 dose)", "Measure Values": value}  # fmt: skip


ROWS = [
    zip_row("48201", "61.5%"),
    zip_row("48202", "72.5 %"),
    zip_row("48203", "<5%"),
    year_row("2025", "70"),
]


def answered(catalogue: Registry, tmp_path: Path, condition: str, **kw: Any) -> str:
    eng = engine(catalogue, tmp_path, DS, ROWS)
    got = str(tools.get_series(eng.registry, eng, condition=condition, **kw))
    return "\n".join(line for line in got.splitlines() if not line.startswith("#"))


@pytest.mark.parametrize("condition", ["MMR vaccination coverage", "MMR coverage", "measles vaccination"])
def test_a_zip_code_is_answered_alone(catalogue: Registry, tmp_path: Path, condition: str) -> None:
    said = answered(catalogue, tmp_path, condition, locations=["48201"])
    assert "48201" in said and "61.5" in said and "2025-2026" in said
    assert "48202" not in said


@pytest.mark.parametrize("condition", ["MMR coverage by ZIP code", "MMR vaccination coverage by ZIP code"])
def test_detroit_by_zip_code_answers_every_zip(catalogue: Registry, tmp_path: Path, condition: str) -> None:
    said = answered(catalogue, tmp_path, condition, locations=["Detroit"])
    assert all(code in said for code in ("48201", "48202", "48203"))
    assert "61.5" in said and "72.5" in said and "<5%" in said


def test_the_map_s_period_is_read_from_its_chart_title() -> None:
    title = {"visual": {"visualTitle": {"caption": "MMR Coverage by ZIP Code, 2031-2032"}}}
    assert list(tableau._dashboard_texts({"zones": {"1": title}})) == ["MMR Coverage by ZIP Code, 2031-2032"]
