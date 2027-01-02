"""The analysis tools on figures the publisher computes itself: weekly rates and percents, yearly percents with
their published intervals, and the publisher's own age-adjusted rate (MCP test report resp, problem 1; hai,
problems 1 and 5; hepvax, items 13 and 22; live, problem 6).

Synthetic records only (hard rule 5): the values are made up; the field names and codes are the publishers'.
Each test asks the question from the report, with the same tool call.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published, stats, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.live_only_helpers import csv_rows
from tests.published_measures_helpers import RESP, RESP_RECORDS, ROOT, _flu, _lake, _resp

NHANES = "cdc_nhanes_id_prevalence"


NHANES_BASE = {"taxonomy": "Infectious diseases", "estimate_type": "Percent of population, crude",
               "footnote_id_list": "FN", "topic": "Herpes simplex virus type 2", "classification": "Total",
               "group": "Total", "subgroup": "20-49 years", "nesting_label": "Total"}  # fmt: skip
NHANES_RECORDS = [
    {**NHANES_BASE, "time_period": cycle, "estimate": est, "estimate_lci": lo, "estimate_uci": hi,
     "standard_error": "1.0"}
    for cycle, est, lo, hi in [
        ("2011-2012", "16.0", "14.0", "18.0"),
        ("2013-2014", "15.0", "13.0", "17.0"),
        ("2015-2016", "14.0", "12.0", "16.0"),
        ("2017-2018", "13.0", "11.0", "15.0"),
    ]
]  # fmt: skip


@pytest.fixture(scope="module")
def real(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    tmp = tmp_path_factory.mktemp("published")
    (tmp / "lake").mkdir()
    reg = load_registry(ROOT)
    _lake(tmp, reg, RESP, "https://data.cdc.gov/resource/kvib-3txy.json", RESP_RECORDS)
    _lake(tmp, reg, NHANES, "https://data.cdc.gov/resource/v7tk-n6v3.json", NHANES_RECORDS)
    return reg, Engine(registry=reg, lake=tmp / "lake", hub=None, fetch_at_run_time=False)


def _text(out: Any) -> str:
    return out if isinstance(out, str) else str(out.render("csv"))


# ---------------------------------------------------------------------------------- stats, from worked examples


def test_mmwr_weeks_follow_cdcs_rule() -> None:
    assert stats.mmwr_week(date(2025, 1, 4)) == (2025, 1)
    assert stats.mmwr_week(date(2021, 1, 2)) == (2020, 53)  # 2020 had 53 MMWR weeks
    assert stats.mmwr_week(date(2026, 11, 21)) == (2026, 46)
    assert stats.mmwr_week(date(2026, 11, 17)) == (2026, 46)  # any day of the week gives its week


def test_t_quantile_matches_published_tables() -> None:
    assert stats.t_quantile(0.975, 10) == pytest.approx(2.228139, abs=1e-5)
    assert stats.t_quantile(0.975, 2) == pytest.approx(4.302653, abs=1e-5)
    assert stats.t_quantile(0.5, 7) == pytest.approx(0.0, abs=1e-6)


def test_log_linear_trend_of_a_doubling_rate_is_100_percent() -> None:
    fit = stats.least_squares_trend([1, 2, 3, 4], [1, 2, 4, 8], log_scale=True)
    assert fit.change == pytest.approx(100.0) and fit.lower == pytest.approx(100.0)


def test_linear_trend_gives_points_per_period_with_a_t_interval() -> None:
    fit = stats.least_squares_trend([0, 1, 2, 3], [10.0, 9.0, 8.5, 7.0], log_scale=False)
    assert fit.change == pytest.approx(-0.95)
    # SE(b) = sqrt(RSS / (n - 2) / Sxx): the line is 10.05 - 0.95 t, residuals -0.05, -0.1, 0.35, -0.2; Sxx = 5.
    se = math.sqrt((0.05**2 + 0.1**2 + 0.35**2 + 0.2**2) / 2 / 5)
    assert fit.upper - fit.change == pytest.approx(stats.t_quantile(0.975, 2) * se)


def test_weighted_trend_with_equal_intervals_is_the_plain_fit_widened_never_narrowed() -> None:
    t, v = [0.0, 1.0, 2.0, 3.0], [10.0, 9.0, 8.5, 7.0]
    plain = stats.least_squares_trend(t, v, log_scale=False)
    w = stats.least_squares_trend(t, v, log_scale=False, intervals=[(x - 0.01, x + 0.01) for x in v])
    assert w.change == pytest.approx(plain.change)
    # Intervals far narrower than the scatter: the scatter decides, exactly as the unweighted fit.
    assert w.upper == pytest.approx(plain.upper)


def test_altman_bland_ratio_and_difference_from_published_intervals() -> None:
    z = stats.normal_quantile(0.975)
    r = stats.ratio_of_estimates(10.0, (5.0, 20.0), 10.0, (5.0, 20.0))
    se = math.log(4.0) / (2 * z)
    assert r.value == 1.0 and r.upper == pytest.approx(math.exp(z * math.sqrt(2) * se))
    d = stats.difference_of_estimates(10.0, (8.0, 12.0), 5.0, (3.0, 7.0))
    assert d.value == 5.0 and d.upper - d.value == pytest.approx(z * math.sqrt(2) * (2.0 / z))


def test_periods_are_read_from_the_values() -> None:
    assert published.period("2026-11-21", "week").weekly
    assert published.period(date(2026, 11, 21), "week").calendar_year == 2026
    assert published.period(2022, "year").year == 2022.0
    assert published.period("2015-2016", "survey_cycle").year == 2015.5
    assert published.period("2023-24", "school_year").year == 2023.5
    assert not published.period("2026-11-21", None).weekly  # nothing is guessed without a declared grain
    assert published.period("Overall", "season").year is None
    # A reporting period named by its last day reads as the year it ends in, never as a week.
    assert published.period(date(2025, 12, 31), "period_end").calendar_year == 2025
    assert not published.period("2025-06-30", "period_end").weekly
    assert published.period("2025-06-30", "period_end").year == 2025.0
    assert published.period("06/30/2025", "period_end").year is None  # not a date: kept by its label only


# ---------------------------------------------------------------------------------- the tools


def test_check_signal_on_a_weekly_rate_uses_historical_limits(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    # resp Q10: check_signal {"condition": "FluSurv-NET", "location": "Overall", "year": 2026, "week": 46}
    out = analysis.check_signal(reg, eng, condition="FluSurv-NET", location="Overall", year=2026, week=46)
    text = _text(out)
    assert "yearly counts" not in text and "No loaded source has weekly counts" not in text
    [row] = csv_rows(out)
    assert row["signal"].startswith("above historical limits")
    assert float(row["current_4_week_mean"]) == pytest.approx(5.0 * (1 + 1.1 + 1.1**2 + 1.1**3) / 4, rel=1e-3)
    assert row["unit"] == "per 100,000 population" and row["source_id"] == RESP
    assert "Stroup" in text and "4-week mean" in text


def test_check_signal_for_a_week_not_published_yet_names_the_latest_week(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    out = analysis.check_signal(reg, eng, condition="FluSurv-NET", location="Overall", year=2026, week=47)
    [row] = csv_rows(out)
    assert "MMWR week 46 of 2026" in row["signal"] and "week=46" in row["signal"]


def test_get_trend_on_a_weekly_rate_is_a_log_linear_fit_over_the_latest_weeks(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    # resp Q8: get_trend {"condition": "COVID-NET"...} - here the flu network, whose last weeks rise 10% a week.
    out = analysis.get_trend(reg, eng, condition="FluSurv-NET", location="Overall", weeks=4)
    [row] = csv_rows(out)
    assert row["points_used"] == "4" and float(row["change"]) == pytest.approx(10.0, rel=1e-3)
    assert "percent change per week" in row["change_is"]
    assert "SEER*Stat" in _text(out) and "as case counts" not in _text(out)


def test_get_trend_on_a_percent_with_published_intervals_is_linear_and_weighted(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    # hepvax item 13: the HSV-2 trend.
    out = analysis.get_trend(reg, eng, condition="HSV-2 antibody seroprevalence, adults 20-49 (NHANES, percent)",
                             location="United States")  # fmt: skip
    [row] = csv_rows(out)
    assert float(row["change"]) == pytest.approx(-0.5)  # one point per two-year cycle
    assert "change per year in %" in row["change_is"] and "published 95% interval" in row["change_is"]
    assert "Joinpoint" in _text(out)


def test_compare_rates_on_weekly_rates_uses_the_same_mmwr_week(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    # resp Q7: compare_rates {"condition": "FluSurv-NET", "location": "Overall", "year": 2025, "other_year": 2024}
    out = analysis.compare_rates(
        reg, eng, condition="FluSurv-NET", location="Overall", year=2025, other_year=2024
    )
    rows = {r["what"].split(" (")[0]: r for r in csv_rows(out)}
    assert float(rows["ratio"]["estimate"]) == pytest.approx(4.0 / _flu(date(2024, 12, 28)), rel=1e-3)
    assert "no interval" in rows["ratio"]["flags"]
    assert "MMWR week 52" in _text(out)


def test_compare_rates_sets_one_week_beside_another_in_the_same_year(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    ask: dict[str, Any] = {"condition": "FluSurv-NET", "location": "Overall", "year": 2026}
    rows = csv_rows(analysis.compare_rates(reg, eng, **ask, week=46, other_week=45))
    figures = [float(r["estimate"]) for r in rows[:2]]
    assert figures[0] / figures[1] == pytest.approx(1.1, rel=1e-3)  # each fixture week is 1.1 times the last
    assert "week 46" in str(rows[0]) and "week 45" in str(rows[1])
    assert "MMWR week 46 against week 45" in _text(
        analysis.compare_rates(reg, eng, **ask, week=46, other_week=45)
    )
    alone = analysis.compare_rates(reg, eng, **ask, other_week=45, fmt="json")
    assert isinstance(alone, dict) and "week and other_week" in alone["next_step"]


def test_compare_rates_on_percents_with_published_intervals(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.compare_rates(reg, eng, condition="HSV-2 antibody seroprevalence, adults 20-49 (NHANES, percent)",
                                 location="United States", year=2017, other_year=2011)  # fmt: skip
    rows = {r["what"].split(" (")[0]: r for r in csv_rows(out)}
    d = stats.difference_of_estimates(13.0, (11.0, 15.0), 16.0, (14.0, 18.0))
    assert float(rows["difference"]["estimate"]) == pytest.approx(-3.0)
    assert float(rows["difference"]["lower_95"]) == pytest.approx(d.lower, rel=1e-3)
    assert "Altman and Bland" in _text(out)
    # A difference of two percents is in percentage points; the relative change beside it is a percent.
    assert rows["difference"]["unit"] == "percentage points"
    assert rows["percent change"]["unit"] == "%"


def test_a_share_of_one_is_said_as_a_percent_only_once_its_unit_is_settled(
    real: tuple[Registry, Engine],
) -> None:
    assert tools.in_percent("proportion (0-1)", 0.0042) == "= 0.42%"
    assert tools.in_percent("proportion (0-1)", 0.5, 0.4, 0.6) == "= 50% (40 to 60)"
    assert tools.in_percent("proportion (0-1)", 0.0002, points=True) == "= 0.02 percentage points"
    assert tools.in_percent("percent", 4.2) == "" and tools.in_percent("proportion (0-1)", None) == ""
    # Detroit's emergency visit shares are served as the percent the page prints, so no percent is worked out again.
    ds = real[0].get("detroit_dhd_resp_ed_weekly")
    unit = published.unit(ds, ds.semantic.series[0])
    assert unit.startswith("percent (0 to 100)") and tools.in_percent(unit, 0.42) == ""


def test_a_two_digit_span_end_crosses_the_century() -> None:
    assert published.period("1999-00", "school_year").year == 1999.5
    assert published.period("2099-00", "season").year == 2099.5
    assert published.period("2023-24", "season").year == 2023.5


def test_the_hosted_deadline_is_never_turned_into_a_partial_answer(
    real: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.deadline import DeadlineExceeded

    reg, eng = real

    def too_slow(*a: Any, **k: Any) -> Any:
        raise DeadlineExceeded(30.0)

    monkeypatch.setattr(published, "read", too_slow)
    with pytest.raises(DeadlineExceeded):
        published.get_trend(reg, eng, condition="FluSurv-NET", location="Overall", year_start=2025, year_end=2026,
                            weeks=None, include_provisional=False, fmt="csv")  # fmt: skip


def test_a_refusal_that_is_not_about_reading_the_source_is_the_answers_own(
    real: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.query import QueryRefused

    reg, eng = real

    def refused(*a: Any, **k: Any) -> Any:
        raise QueryRefused("too_many_rows", "too many rows")

    monkeypatch.setattr(published, "read", refused)
    with pytest.raises(QueryRefused):
        published.get_rate(reg, eng, condition="FluSurv-NET", year=2025, locations=["Overall"], fmt="csv")

    def unreachable(*a: Any, **k: Any) -> Any:
        raise QueryRefused("no_snapshot", "not loaded")

    monkeypatch.setattr(published, "read", unreachable)
    out = published.get_rate(reg, eng, condition="FluSurv-NET", year=2025, locations=["Overall"], fmt="csv")
    assert "left out of this answer because it couldn't be read just now" in _text(out)


def test_an_empty_answer_and_a_refusal_name_the_next_step(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.get_rate(reg, eng, condition="FluSurv-NET", year=2010, locations=["Overall"])
    assert "No published figures for 'FluSurv-NET' in Overall in 2010. describe_dataset lists" in _text(out)
    empty = published.compare_rates(reg, eng, condition="FluSurv-NET", location="Overall", year=2010,
                                    other_location=None, other_year=2011, week=None, fmt="csv")  # fmt: skip
    assert "No published figures for 'FluSurv-NET' in Overall in 2010 and 2011" in _text(empty)
    weeks = published.get_trend(reg, eng, condition="FluSurv-NET", location="Overall", year_start=2025,
                                year_end=2026, weeks=2, include_provisional=False, fmt="json")  # fmt: skip
    assert isinstance(weeks, dict) and weeks["next_step"] == "Ask again with weeks=3 or more."
    groups = published.compare_rates(reg, eng, condition="FluSurv-NET", location="Overall", year=2025,
                                     other_location=None, other_year=None, week=None, fmt="json",
                                     group_by="sex")  # fmt: skip
    assert isinstance(groups, dict) and "group_by, group and other_group" in groups["next_step"]


def test_a_weekly_trend_is_never_called_annual(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.get_trend(
        reg, eng, condition="FluSurv-NET", location="Overall", year_start=2026, year_end=2026
    )
    text = _text(out)
    assert "APC" not in text and "percent change per period (per week for a weekly series" in text


def test_get_rate_returns_the_published_rate_rows(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    # resp Q6: get_rate {"condition": "Influenza hospitalisations", "year": 2025, "locations": ["Georgia"]}
    out = analysis.get_rate(
        reg, eng, condition="Influenza hospitalisations", year=2025, locations=["Georgia"]
    )
    rows = csv_rows(out)
    assert rows and {r["location"] for r in rows} == {"Georgia"} and {r["value"] for r in rows} == {"2.0"}
    assert "Did you mean" not in _text(out) and "as case counts" not in _text(out)


def test_age_adjust_shows_cdcs_own_age_adjusted_rate_beside_its_crude_rate(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    # resp Q9: age_adjust {"condition": "FluSurv-NET", "location": "Overall", "year": 2025}
    out = analysis.age_adjust(reg, eng, condition="FluSurv-NET", location="Overall", year=2025, fmt="json")
    rows = out["rows"] if isinstance(out, dict) else []
    cols = out["columns"]
    figs = {
        (r[cols.index("group")], r[cols.index("figure")].split(":")[0]): r[cols.index("value")] for r in rows
    }
    assert figs[("Black, NH", "the publisher's age-adjusted figure")] == 3.0
    assert figs[("Black, NH", "the publisher's crude (not age-adjusted) figure")] == 2.5
    assert any("Use get_rate" in n for n in out["notes"]) is False


def test_age_adjust_never_says_a_figure_is_beside_when_none_was_published(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    # A place with crude rates and no age-adjusted row, as RSV in Michigan was asked.
    out = analysis.age_adjust(reg, eng, condition="FluSurv-NET", location="Georgia", year=2025, fmt="json")
    assert isinstance(out, dict) and out["rows"], out
    said = " ".join(out["notes"])
    assert "shown beside its crude rate" not in said and "beside its crude figure" not in said, said
    assert "has no row for Georgia in 2025" in said, said


def test_no_series_asks_cdc_for_an_age_adjusted_rate_of_every_race(real: tuple[Registry, Engine]) -> None:
    # CDC publishes its age-adjusted rates only by race and ethnicity, so such a series was always empty.
    reg, _ = real
    ds = reg.get("cdc_respnet")
    assert not [
        s.label
        for s in ds.semantic.series
        if "Age-Adjusted'" in " ".join(ds.semantic.metric(s.metric).filters)
        and s.filters.get("race_ethnicity") == "All"
    ]


def test_a_place_the_source_does_not_cover_is_named_not_dropped(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.get_trend(reg, eng, condition="HSV-2 antibody seroprevalence, adults 20-49 (NHANES, percent)",
                             location="Ohio")  # fmt: skip
    assert "no figures for Ohio" in _text(out)


def test_either_keeps_a_count_answer_and_names_the_published_series(real: tuple[Registry, Engine]) -> None:
    reg, _ = real
    pub = published.matches(reg, "FluSurv-NET")
    from health_data_registry.tools import Result, message

    counted = published.either(
        "csv", "FluSurv-NET", pub, lambda f: Result(["a"], [[1]]), lambda p: "published"
    )
    assert isinstance(counted, Result) and "also match 'FluSurv-NET'" in counted.notes[-1]
    declined = published.either(
        "csv", "x", pub, lambda f: message("too few weeks", f, refused="too_few_points"), lambda p: p
    )
    assert declined == ["Counts for 'x': too few weeks"]
    none = published.either(
        "csv", "x", pub, lambda f: message("no", f, refused="unknown_condition"), lambda p: p
    )
    assert none == []
    plain_out = published.either(
        "csv", "x", [], lambda f: message("no", f, refused="unknown_condition"), lambda p: p
    )
    assert isinstance(plain_out, str) and plain_out.startswith("no")


def test_a_group_or_week_with_no_figure_is_the_side_that_is_named(tmp_path: Path) -> None:
    reg = load_registry(ROOT)
    other = _resp(date(2024, 6, 1), "Overall", 1.0, race="Hispanic/Latino")  # this group, another year only
    _lake(tmp_path, reg, RESP, "https://data.cdc.gov/resource/x.json", [*RESP_RECORDS, other])
    eng = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    out = analysis.compare_rates(reg, eng, condition="FluSurv-NET", location="Overall", year=2025,
                                 group_by="race_ethnicity", group="Black, NH", other_group="Hispanic/Latino")  # fmt: skip
    assert "no figure for Overall Hispanic/Latino in 2025" in _text(out)


def test_count_rows_carried_as_a_note_keep_their_sources_cited(real: tuple[Registry, Engine]) -> None:
    from health_data_registry.tools import Result

    pub = published.matches(real[0], "FluSurv-NET")
    out = published.either(
        "csv", "x", pub, lambda f: Result(["source_id"], [["counted"]]),
        lambda notes: Result(["source_id"], [["own"]], notes, shown={"own"}), answered=lambda r: False,
    )  # fmt: skip
    assert isinstance(out, Result) and out.shown is None and "source_id=counted" in " ".join(out.notes)


def test_mmwr_week_matches_the_dbt_mmwr_calendar_on_every_date() -> None:
    """One rule, two places: stats.mmwr_week agrees with transform/models/reference/mmwr_calendar.sql everywhere."""
    import duckdb
    import yaml

    project = yaml.safe_load((ROOT / "transform" / "dbt_project.yml").read_text())
    sql = (ROOT / "transform" / "models" / "reference" / "mmwr_calendar.sql").read_text()
    for name in ("mmwr_first_year", "mmwr_last_year"):
        sql = sql.replace("{{ var('" + name + "') }}", str(project["vars"][name]))
    rows = duckdb.sql(sql).fetchall()
    assert rows
    for year, week, start, end in rows:
        assert (end - start).days == 6
        for k in range(7):
            assert stats.mmwr_week(start + timedelta(days=k)) == (year, week)


def test_compare_rates_between_two_groups_gives_crude_and_age_adjusted_ratios(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    # resp question set B, B07-B09: the ratio between two race and ethnicity groups of a published rate.
    out = analysis.compare_rates(reg, eng, condition="FluSurv-NET", location="Overall", year=2025,
                                 group_by="race_ethnicity", group="Black, NH", other_group="White, NH")  # fmt: skip
    ratios = {r["figure"]: r for r in csv_rows(out) if r["what"].startswith("ratio")}
    assert float(ratios["the publisher's crude (not age-adjusted) figure"]["estimate"]) == pytest.approx(1.25)
    assert float(ratios["the publisher's age-adjusted figure"]["estimate"]) == pytest.approx(2.0)
    assert all("no interval" in r["flags"] for r in ratios.values())
    bad = analysis.compare_rates(reg, eng, condition="FluSurv-NET", location="Overall", year=2025,
                                 group_by="colour", group="a", other_group="b")  # fmt: skip
    assert "no group dimension 'colour'" in _text(bad) and "race_ethnicity" in _text(bad)


def test_compare_rates_says_whether_the_published_intervals_overlap_and_that_it_is_not_a_test(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    out = analysis.compare_rates(
        reg, eng, condition="HSV-2", location="United States", year=2017, other_year=2011
    )
    rows = {r["what"].split(" (")[0]: r for r in csv_rows(out)}
    # 11-15 and 14-18 overlap, yet the difference's own interval (-5.8 to -0.17) leaves out 0.
    assert rows["95% intervals overlap"]["estimate"] == "yes"
    assert rows["95% intervals overlap"]["flags"].startswith("not a significance test")
    assert float(rows["difference"]["upper_95"]) < 0
    # Figures without a published interval get no overlap row.
    weekly = analysis.compare_rates(
        reg, eng, condition="FluSurv-NET", location="Overall", year=2025, other_year=2024
    )
    assert not any(r["what"].startswith("95% intervals overlap") for r in csv_rows(weekly))


def test_a_published_trend_is_split_where_the_case_definition_changed() -> None:
    """published._definition_parts: yearly points part at each recorded change (the contract's caseDefinitions), so
    no line is fitted across one; a weekly series and one with no change stay whole; a point whose year can't be
    read stays in the first part, where the fit lists it as left out. Whether the series is weekly is the caller's
    test, so a yearly fit with one weekly point among its years is still split."""
    from datetime import date

    from health_data_registry.published import Period, Point, _definition_parts

    def pt(label: str, year: float | None, day: date | None = None) -> Point:
        return Point("P", Period(label, day, year), 1.0, None, None, "")

    yearly = [pt("2022", 2022), pt("2023", 2023), pt("2024", 2024), pt("2025", 2025), pt("?", None)]
    parts = _definition_parts(yearly, [(2024, "culture only")], weekly=False)
    assert [[p.when.label for p in part] for part in parts] == [["2022", "2023", "?"], ["2024", "2025"]]
    assert _definition_parts(yearly, [], weekly=False) == [yearly]
    two = _definition_parts(yearly[:4], [(2023, "a"), (2025, "b")], weekly=False)
    assert [[p.when.label for p in part] for part in two] == [["2022"], ["2023", "2024"], ["2025"]]
    weekly = [pt("w1", 2024, date(2024, 1, 6)), pt("w2", 2024, date(2024, 1, 13))]
    assert _definition_parts(weekly, [(2024, "x")], weekly=True) == [weekly]
    mixed = [pt("2023", 2023), pt("w1", 2024, date(2024, 1, 6)), pt("2025", 2025)]
    halves = _definition_parts(mixed, [(2024, "x")], weekly=False)
    assert [[p.when.label for p in part] for part in halves] == [["2023"], ["w1", "2025"]]


def test_a_weekly_trend_across_a_definition_change_says_it_was_not_split(
    real: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A weekly published series is fitted whole, so a dated case-definition change inside its weeks is named as
    crossed, never as a split; weeks that don't reach the change get no note about it."""
    reg, eng = real
    monkeypatch.setattr(
        published, "case_definition_years", lambda ds, condition: [(2026, "a new definition")]
    )
    out = analysis.get_trend(
        reg, eng, condition="FluSurv-NET", location="Overall", year_start=2025, year_end=2026, weeks=60
    )
    [row] = csv_rows(out)
    assert "percent change per week" in row["change_is"]
    assert "one fit across the change" in _text(out) and "split there" not in _text(out)
    inside = analysis.get_trend(reg, eng, condition="FluSurv-NET", location="Overall", weeks=4)
    assert "case definition changed" not in _text(inside)
