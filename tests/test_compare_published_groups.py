"""Groups a publisher splits its own percents by (#1272): infection type, unit, facility and the rest of NHSN's
table, compared and trended from the publisher's own rows; "no published figures" only when there are none."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry.analysis import compare_rates, get_trend
from health_data_registry.query import Engine
from health_data_registry.tools import get_series
from tests import nhsn_ar_helpers
from tests.live_only_helpers import csv_rows
from tests.nhsn_ar_helpers import CEFEPIME, DS, REG

ar_eng = nhsn_ar_helpers.ar_eng


def _text(out: Any) -> str:
    return out if isinstance(out, str) else str(out.render("csv"))


def _compare(eng: Engine, group_by: str, group: str, other: str, **kw: Any) -> Any:
    return compare_rates(
        REG, eng, condition=CEFEPIME, location="United States", year=2025, group_by=group_by, group=group,
        other_group=other, **kw,
    )  # fmt: skip


def _figures(out: Any) -> list[float]:
    """The publisher's figures an answer shows, leaving out the ratio and difference worked out from them."""
    computed = ("ratio", "difference", "percent change", "95% intervals")
    return [float(r["estimate"]) for r in csv_rows(out) if not r["what"].startswith(computed)]


@pytest.mark.parametrize(
    ("group_by", "group", "other", "figures"),
    [
        ("hai_type", "CAUTI", "SSI", [23.0, 12.0]),
        ("facility_type", "General", "LTAC", [15.0, 28.0]),
        ("unit_type", "ICU", "Onc", [24.0, 30.0, 25.0, 22.0]),
        ("surgical_procedure", "COLO", "HPRO", [11.0, 9.0]),
        ("teaching_status", "Yes", "No", [17.0, 13.0]),
        ("hospital_size", "High", "Low", [16.0, 14.0]),
        ("sex", "women", "men", [14.5, 18.0]),
        ("age_group", "Adults", "Pediatric", [15.8, 20.0]),
    ],
)
def test_every_group_compare_rates_offers_returns_the_publishers_figures(
    ar_eng: Engine, group_by: str, group: str, other: str, figures: list[float]
) -> None:
    out = _compare(ar_eng, group_by, group, other)
    assert sorted(_figures(out)) == sorted(figures), _text(out)
    assert "No published figures" not in _text(out)


def test_a_split_printed_inside_another_is_compared_in_each_and_named(ar_eng: Engine) -> None:
    text = _text(_compare(ar_eng, "unit_type", "ICU", "Onc"))
    assert "within infection type CAUTI" in text and "within infection type CLABSI" in text
    assert "only within another split" in text


def test_one_group_between_two_years_is_compared(ar_eng: Engine) -> None:
    out = compare_rates(
        REG, ar_eng, condition=CEFEPIME, location="United States", year=2025, other_year=2019,
        group_by="hai_type", group="CAUTI",
    )  # fmt: skip
    assert _figures(out) == [23.0, 23.0]
    assert "the case definition changed in 2020" in _text(out)


def test_a_group_the_publisher_does_not_print_is_named_never_called_unpublished(ar_eng: Engine) -> None:
    text = _text(_compare(ar_eng, "hai_type", "CAUTI", "VAP"))
    assert "'VAP' are not among" in text and "'SSI'" in text
    assert "No published figures" not in text


def test_a_split_this_tool_cannot_compare_says_so(ar_eng: Engine) -> None:
    text = _text(_compare(ar_eng, "geographic_level", "national", "state"))
    assert "isn't available as a group through this tool" in text
    assert "No published figures" not in text


def test_no_published_figures_is_said_only_when_there_are_none(ar_eng: Engine) -> None:
    out = compare_rates(
        REG, ar_eng, condition=CEFEPIME, location="United States", year=2009, group_by="hai_type",
        group="CAUTI", other_group="SSI",
    )  # fmt: skip
    assert "No published figures" in _text(out)


def test_get_trend_for_one_group(ar_eng: Engine) -> None:
    out = get_trend(
        REG, ar_eng, condition=CEFEPIME, location="United States", group_by="hai_type", group="CAUTI"
    )
    whole, latest = csv_rows(out)
    assert "infection type: CAUTI" in whole["condition"] and latest["period"] == "2020 to 2025"
    assert float(latest["change"]) == pytest.approx(0.0)


def test_get_series_for_one_group(ar_eng: Engine) -> None:
    out = get_series(
        REG, ar_eng, condition=CEFEPIME, locations=["United States"], year_start=2024, year_end=2025,
        source_id=DS, group_by="surgical_procedure", group="colo",
    )  # fmt: skip
    assert [r["value"] for r in csv_rows(out)] == ["11.0", "11.0"]
    assert "only within another split" in _text(out)


@pytest.mark.parametrize("tool", ["get_series", "get_trend"])
def test_group_by_without_a_group_asks_for_both(ar_eng: Engine, tool: str) -> None:
    ask: dict[str, Any] = {"condition": CEFEPIME, "group_by": "hai_type"}
    out = (
        get_series(REG, ar_eng, **ask)
        if tool == "get_series"
        else get_trend(REG, ar_eng, location="United States", **ask)
    )
    assert "give both group_by" in _text(out)
