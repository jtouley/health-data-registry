"""The Michigan dashboards' semantic models, compiled and run on hand-written rows (adding-dbt-unit-test).

These load the real registry (catalog/, contracts/, semantic/) and hold synthetic records in memory, the way a live
read does (the sources are never stored). The numbers are made up; only the layout follows each dashboard. They
pin hard rule 2 (ADR 0018): a suppressed day is never a number, and its period's sum says how many were left out;
Detroit is never added to Michigan, nor one
condition to another; rates and shares are never summed; outbreak measles cases are never added to all cases.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, tools
from health_data_registry.quality import run_rules
from health_data_registry.query import QueryRefused, compile_metric
from health_data_registry.registry import Registry, load_registry
from tests.cdc_data_catalog_lake_helpers import rule_status
from tests.fixture_lake_helpers import fixture_records
from tests.michigan_models_helpers import COVID_ROWS, ROOT, engine

# --------------------------------------------------------------------------------------------- COVID-19 archive


def test_covid_a_week_with_a_suppressed_day_has_no_total(catalogue: Registry, tmp_path: Path) -> None:
    eng = engine(catalogue, tmp_path, "detroit_dhd_covid_archive_daily", COVID_ROWS)
    out = eng.query_metric("detroit_dhd_covid_archive_daily", "daily_covid19_cases",
                           period={"start": "2021-01-10", "end": "2021-01-12"})  # fmt: skip
    """A suppressed day is never a number: the week's sum is of the reported days only (30 + 40), with the
    suppressed day counted beside it and its published marker named (ADR 0018; #186 gave no total)."""
    (row,) = out["rows"]
    got = dict(zip(out["columns"], row, strict=True))
    assert got["daily_covid19_cases"] == 70 and got["suppressed_rows"] == 1
    assert got["flag"] == "<16"  # the published marker, never a number
    assert "the sum of its reported values only" in out["method"]


def test_covid_a_clean_week_adds_only_the_daily_bars(catalogue: Registry, tmp_path: Path) -> None:
    eng = engine(catalogue, tmp_path, "detroit_dhd_covid_archive_daily", COVID_ROWS)
    out = eng.query_metric("detroit_dhd_covid_archive_daily", "daily_covid19_cases",
                           period={"start": "2021-01-03", "end": "2021-01-09"})  # fmt: skip
    got = dict(zip(out["columns"], out["rows"][0], strict=True))
    assert got["daily_covid19_cases"] == sum(range(23, 30)) and got["suppressed_rows"] == 0  # no 7-day rows


# --------------------------------------------------------------------------------------------- epidemiology


def epi(
    sheet: str, place: str, year: int, cases: int | None, rate: float, flag: str | None = None
) -> dict[str, Any]:
    return {"view": "TB", "worksheet": sheet, "Location (alias)": place, "YEAR(Year)": year,
            "SUM(Cases) (alias)": cases, "SUM(Rate)": rate, "SUM(Cases) flag": flag}  # fmt: skip


EPI_ROWS = [
    epi("TByear", "Detroit Case Rate", 2024, 44, 6.81),
    epi("TByear", "Michigan Case Rate", 2024, 150, 1.5),  # Michigan already includes Detroit's 44
    epi("ChlamydiaYear", "Detroit Case Rate", 2024, 9000, 1400.0),
    epi("TByear", "Detroit Case Rate", 2023, None, 0.5, flag="<6"),
]


@pytest.mark.parametrize(
    "kw",
    [
        {"filters": {"condition": "TByear", "year": 2024}},  # Detroit + Michigan: Detroit counted twice
        {"filters": {"condition": "TByear", "place": ["Detroit Case Rate", "Michigan Case Rate"]}},
        {
            "filters": {"place": "Detroit Case Rate", "year": 2024}
        },  # TB + chlamydia: one number for two diseases
        {"filters": {"place": "Detroit Case Rate"}, "group_by": ["year"]},
    ],
)
def test_epi_annual_cases_are_never_added_across_places_or_conditions(
    catalogue: Registry, kw: dict[str, Any]
) -> None:
    with pytest.raises(QueryRefused) as e:
        compile_metric(catalogue.get("detroit_dhd_epi_annual"), "annual_cases", **kw)
    assert e.value.code == "needs_single_value" and "never added up across" in str(e.value)


def test_needs_single_value_refusal_names_no_metric_or_dimension(catalogue: Registry) -> None:
    """The refusal says in clinical words what can't be added (hard rule 12, #70): the dimension's description
    and its reason, never the metric's or the dimension's internal name."""
    ds = catalogue.get("detroit_dhd_epi_annual")
    with pytest.raises(QueryRefused) as e:
        compile_metric(ds, "annual_cases", filters={"condition": "TByear", "year": 2024})
    msg = str(e.value)
    assert "Michigan's figures include Detroit's" in msg and "Ask for one of them" in msg
    internal = {m.name for m in ds.semantic.metrics} | {d.name for d in ds.semantic.dimensions}
    internal |= {d.column for d in ds.semantic.dimensions}
    assert not [n for n in internal if re.search(rf"\b{re.escape(n)}\b", msg) and n not in ("place", "year")]


def test_epi_annual_cases_one_row_per_place_and_condition(catalogue: Registry, tmp_path: Path) -> None:
    eng = engine(catalogue, tmp_path, "detroit_dhd_epi_annual", EPI_ROWS)
    out = eng.query_metric("detroit_dhd_epi_annual", "annual_cases", filters={"condition": "TByear", "year": 2024},
                           group_by=["place"])  # fmt: skip
    assert [list(r[:2]) for r in out["rows"]] == [["Detroit Case Rate", 44], ["Michigan Case Rate", 150]]
    out = eng.query_metric("detroit_dhd_epi_annual", "annual_cases",
                           filters={"condition": "TByear", "place": "Detroit Case Rate"}, group_by=["year"])  # fmt: skip
    got = {r[0]: dict(zip(out["columns"], r, strict=True)) for r in out["rows"]}
    assert got[2024]["annual_cases"] == 44
    assert got[2023]["annual_cases"] is None and got[2023]["suppressed_rows"] == 1
    assert got[2023]["flag"] == "<6"


def test_epi_rates_are_never_summed(catalogue: Registry, tmp_path: Path) -> None:
    cm = compile_metric(catalogue.get("detroit_dhd_epi_annual"), "annual_case_rate", filters={"condition": "TByear"},
                        group_by=["place", "year"])  # fmt: skip
    assert "sum(" not in cm.sql.lower() and "not summed" in cm.method
    eng = engine(catalogue, tmp_path, "detroit_dhd_epi_annual", EPI_ROWS)
    # Detroit's and Michigan's rates, each as published on its own row, never added (was refused; ADR 0018).
    out = eng.query_metric(
        "detroit_dhd_epi_annual", "annual_case_rate", filters={"condition": "TByear", "year": 2024}
    )
    assert len(out["rows"]) == 2 and "never added up or averaged" in out["method"]


# --------------------------------------------------------------------------------------------- respiratory ED


def ed(diagnosis: str, week: str, share: float) -> dict[str, Any]:
    return {"view": "Illness", "worksheet": "Diagnoses by Week", "Diagnosis1": diagnosis, "WeekEnding Date": week,
            "SUM(Percent)": share, "SUM(Percent) flag": None, "Visit Type": "visits"}  # fmt: skip


def test_ed_shares_are_never_summed(catalogue: Registry, tmp_path: Path) -> None:
    rows = [
        ed("COVID", "2026-11-14", 0.0042),
        ed("RSV", "2026-11-14", 0.003),
        ed("COVID", "2026-11-07", 0.004),
    ]
    cm = compile_metric(
        catalogue.get("detroit_dhd_resp_ed_weekly"), "weekly_share_of_ed_visits", group_by=["week_ending"]
    )
    assert "sum(" not in cm.sql.lower()
    eng = engine(catalogue, tmp_path, "detroit_dhd_resp_ed_weekly", rows)
    # COVID + RSV in one week: two shares, each on its own row, never one added share (was refused; ADR 0018).
    both = eng.query_metric(
        "detroit_dhd_resp_ed_weekly", "weekly_share_of_ed_visits", group_by=["week_ending"]
    )
    assert sorted(r[1] for r in both["rows"] if str(r[0]) == "2026-11-14") == [
        0.3,
        0.42,
    ]  # percents, as the page prints them
    assert "never added up or averaged" in both["method"]
    out = eng.query_metric("detroit_dhd_resp_ed_weekly", "weekly_share_of_ed_visits",
                           filters={"diagnosis": "COVID"}, group_by=["week_ending"])  # fmt: skip
    assert [r[1] for r in out["rows"]] == [0.4, 0.42]


# --------------------------------------------------------------------------------------------- measles


def measles(county: str, total: int, outbreak: int) -> dict[str, Any]:
    return {"view": "Outbreaks", "worksheet": "Outbreak map", "Year (str)": 2026, "County (alias)": county,
            "SUM(County case count) (alias)": total, "SUM(Outbreak case count) (alias)": outbreak}  # fmt: skip


def test_outbreak_measles_cases_are_never_added_to_all_cases(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get("mdhhs_measles_county")
    outbreak = compile_metric(ds, "outbreak_measles_cases_reported")
    total = compile_metric(ds, "measles_cases_reported")
    assert '"outbreak_cases"' in outbreak.sql and '"total_cases"' not in outbreak.sql
    assert '"total_cases"' in total.sql and '"outbreak_cases"' not in total.sql
    eng = engine(catalogue, tmp_path, "mdhhs_measles_county",
                 [measles("Washtenaw", 30, 24), measles("St. Joseph", 7, 0), measles("Alcona", 0, 0)])  # fmt: skip
    for metric, want in (
        ("measles_cases_reported", [0, 7, 30]),
        ("outbreak_measles_cases_reported", [0, 0, 24]),
    ):
        got = eng.query_metric("mdhhs_measles_county", metric, group_by=["county"])["rows"]
        assert sorted(r[1] for r in got) == want


# ------------------------------------------------ COVID-19 deaths by day; cases and deaths by age, sex, race, ethnicity

DAILY, GROUPS = "detroit_dhd_covid_deaths_daily", "detroit_dhd_covid_demographics"
FIXTURES = ROOT / "tests" / "fixtures" / "transform" / "raw_records"


def rows(dataset: str) -> list[dict[str, Any]]:
    """The synthetic rows dbt is built on, so the tools and the marts are tested on the same ones."""
    (path,) = (FIXTURES / dataset).glob("*.ndjson")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def ask(catalogue: Registry, tmp_path: Path, dataset: str, **kw: Any) -> dict[str, Any]:
    out = tools.get_series(catalogue, engine(catalogue, tmp_path, dataset, rows(dataset)), condition="COVID-19",
                           locations=["Detroit"], source_id=dataset, fmt="json", **kw)  # fmt: skip
    assert isinstance(out, dict)
    return {**out, "rows": [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]}


def figures(out: dict[str, Any]) -> dict[str, float | None]:
    return {r["condition"]: r["value"] for r in out["rows"]}


def test_a_day_shown_as_a_marker_has_no_number(catalogue: Registry, tmp_path: Path) -> None:
    got = ask(catalogue, tmp_path, DAILY, measure="deaths")["rows"]
    assert [(str(r["year"]), r["value"], r["flag"]) for r in got] == [
        ("2021-01-03", 21, None), ("2021-01-04", 17, None), ("2021-01-05", None, "<16"),
    ]  # fmt: skip


def test_a_year_of_daily_deaths_says_how_many_days_had_no_number(catalogue: Registry, tmp_path: Path) -> None:
    """With no population to divide by, the count is still shown, and so is why it may be too low."""
    out = analysis.get_rate(catalogue, engine(catalogue, tmp_path, DAILY, rows(DAILY)), condition="COVID-19 deaths", year=2021,
                            locations=["Detroit"], source_id=DAILY)  # fmt: skip
    # The publisher suppresses small values, so the sum is a minimum (#543).
    assert "at least 38: the publisher shows 1 value as '<16'" in str(out)


def test_the_all_time_totals_are_read_and_kept_apart(catalogue: Registry, tmp_path: Path) -> None:
    out = ask(catalogue, tmp_path, GROUPS, measure="deaths")
    got = figures(out)
    assert {r["year"] for r in out["rows"]} == {"All Time"}
    assert sorted(v for k, v in got.items() if "people" not in k and v is not None) == [20, 100]
    # It does count cases, so the answer never says otherwise.
    assert not any("counts no cases" in n for n in out["notes"])


@pytest.mark.parametrize(
    ("asked", "measure", "value"),
    [
        ({"sex": "women"}, "deaths", 40),
        ({"sex": "men"}, "cases", 80),
        ({"age_group": "80+"}, "deaths", 90),
        # The race chart of deaths carries a share in 'Total Records': the count is read, never the share.
        ({"race_ethnicity": "Black"}, "deaths", 70),
        ({"race_ethnicity": "Black"}, "cases", 150),
        ({"race_ethnicity": "Hispanic"}, "deaths", 35),
        ({"race_ethnicity": "Hispanic"}, "cases", 25),
    ],
)
def test_a_group_is_read_from_its_own_chart(
    catalogue: Registry, tmp_path: Path, asked: dict[str, str], measure: str, value: int
) -> None:
    assert [r["value"] for r in ask(catalogue, tmp_path, GROUPS, measure=measure, **asked)["rows"]] == [value]


def test_a_suppressed_group_keeps_its_marker(catalogue: Registry, tmp_path: Path) -> None:
    (row,) = ask(catalogue, tmp_path, GROUPS, measure="deaths", age_group="< 20")["rows"]
    assert row["value"] is None and row["flag"] == "<16"


def test_an_all_time_figure_is_never_given_a_year_or_a_trend(catalogue: Registry, tmp_path: Path) -> None:
    eng = engine(catalogue, tmp_path, GROUPS, rows(GROUPS))
    s = next(s for s in catalogue.get(GROUPS).semantic.series if s.metric == "all_time_deaths")
    with pytest.raises(QueryRefused, match="one figure for its whole period") as e:
        analysis.read_series(eng, catalogue.get(GROUPS), s, ["Detroit"], None, None)
    assert "Use get_series to see the figure" in str(e.value)
    out = str(
        analysis.get_trend(catalogue, eng, condition="COVID-19 deaths", location="Detroit", source_id=GROUPS)
    )
    assert "one figure for its whole period" in out


@pytest.mark.parametrize(
    "years", [{"year_start": 2021, "year_end": 2021}, {"year_start": 2023}, {"year_end": 2026}]
)
def test_a_year_asked_of_the_all_time_source_shows_the_total_and_what_it_covers(
    catalogue: Registry, tmp_path: Path, years: dict[str, int]
) -> None:
    """Never dropped by a range, and never read as counted from, or up to, the years asked (ADR 0018)."""
    out = ask(catalogue, tmp_path, GROUPS, measure="deaths", **years)
    assert {r["year"] for r in out["rows"]} == {"All Time"}
    assert all("one total for the whole period 'All Time'" in r["period_status"] for r in out["rows"])
    assert any("They are not limited to the years you asked" in n for n in out["notes"])
    assert not any(
        "They are not limited" in n for n in ask(catalogue, tmp_path, GROUPS, measure="deaths")["notes"]
    )


def test_the_gbd_aligned_rows_of_an_all_time_total_say_so_for_years_asked(
    catalogue: Registry, tmp_path: Path
) -> None:
    out = tools.get_aligned_with_gbd(catalogue, engine(catalogue, tmp_path, GROUPS, rows(GROUPS)), condition="COVID-19 deaths",
                                     locations=["Detroit"], year_start=2023, fmt="json")  # fmt: skip
    assert "All Time" in str(out) and "They are not limited to the years you asked" in str(out)


def test_a_yearly_trend_from_an_all_time_total_is_declined_for_any_years(
    catalogue: Registry, tmp_path: Path
) -> None:
    out = str(analysis.get_trend(catalogue, engine(catalogue, tmp_path, GROUPS, rows(GROUPS)), condition="COVID-19 deaths",
                                 location="Detroit", year_start=2020, year_end=2026, source_id=GROUPS))  # fmt: skip
    assert "one figure for its whole period" in out


def _checked(catalogue: Registry, records: list[dict[str, Any]]) -> set[str]:
    """The demographics contract's own rules that fail on these rows."""
    contract = catalogue.get(GROUPS).contract
    con = duckdb.connect()
    cols = ", ".join(f'"{c.name}" {c.physical_type}' for c in contract.columns)
    con.execute(f"create table t ({cols})")
    for r in records:
        values = [r.get(c.source_field) for c in contract.columns]
        con.execute(f"insert into t values ({', '.join('?' for _ in values)})", values)
    return {r["test"] for r in run_rules(con, "t", contract.quality).results if r["status"] == "fail"}


def _headline(totals: dict[str, int]) -> list[dict[str, Any]]:
    fields = {c.name: c.source_field for c in load_registry(ROOT).get(GROUPS).contract.columns}
    measure = {"Cases": "total_records", "Deaths": "deaths", "Cases (probable) (2)": "probable_records",
               "Deaths (probable) (3)": "probable_deaths"}  # fmt: skip
    return [{fields["worksheet"]: sheet, fields["view"]: "v", fields["period"]: "All Time", fields[measure[sheet]]: n}
            for sheet, n in totals.items()]  # fmt: skip


ARCHIVED = {"Cases": 188357, "Deaths": 3855, "Cases (probable) (2)": 18031, "Deaths (probable) (3)": 232}


def test_a_total_below_the_archive_means_a_shorter_period_is_shown(catalogue: Registry) -> None:
    assert "all_time_totals_not_below_archive" not in _checked(catalogue, _headline(ARCHIVED))
    for sheet, n in ARCHIVED.items():
        assert "all_time_totals_not_below_archive" in _checked(
            catalogue, _headline({**ARCHIVED, sheet: n - 1})
        ), sheet


def test_an_unread_probable_total_or_case_group_is_a_read_failure(catalogue: Registry) -> None:
    fields = {c.name: c.source_field for c in catalogue.get(GROUPS).contract.columns}
    short = {k: v for k, v in ARCHIVED.items() if k != "Deaths (probable) (3)"}
    assert "headline_totals_present" in _checked(catalogue, _headline(short))
    group = {
        fields["worksheet"]: "Sex Donut",
        fields["view"]: "v",
        fields["period"]: "All Time",
        fields["sex"]: "Male",
    }
    assert "empty_cases_only_where_flagged" in _checked(catalogue, [*_headline(ARCHIVED), group])
    marked = {**group, fields["total_records_flag"]: "<16"}
    assert "empty_cases_only_where_flagged" not in _checked(catalogue, [*_headline(ARCHIVED), marked])


@pytest.mark.parametrize(("virus", "condition"), [("flu", "Influenza"), ("covid", "COVID-19")])
def test_a_coverage_trend_never_runs_across_the_start_of_a_new_season(
    tmp_path: Path, virus: str, condition: str
) -> None:
    """Coverage counts up within a season and starts again from near zero in the next, so one line through both would
    call it falling while it rises. Each season is fitted on its own and named, and the label says it restarts."""
    source = f"mdhhs_resp_imm_{virus}_state_coverage"
    sent = fixture_records(source)[1]

    def week(start: date, n: int, season: str, percent: float) -> dict[str, Any]:
        day = start + timedelta(weeks=n)
        return sent | {
            "ATTR(Season) (alias)": season,
            "ATTR(Week End Date) (alias)": f"{day.month}/{day.day}/{day.year}",
            "SUM(Cumulative Cvg) (alias)": f"{percent:.1f}",
        }

    old = [week(date(2026, 5, 2), n, "2025-2026", 20 + n / 10) for n in range(9)]
    new = [week(date(2026, 7, 4), n, "2026-2027", n + 0.1) for n in range(6)]
    eng = engine(load_registry(ROOT), tmp_path, source, [*old, *new])
    out = analysis.get_trend(eng.registry, eng, condition=condition, location="Michigan", source_id=source)
    rows = list(csv.DictReader(line for line in str(out).splitlines() if line and line[0] != "#"))
    assert [(r["Condition"].split(" [")[1], float(r["Change"])) for r in rows] == [
        ("season: 2025-2026]", 0.1),
        ("season: 2026-2027]", 1.0),
    ]
    assert all("starts again from near zero when a new season begins" in r["Condition"] for r in rows)


def hiv(label: str, value: str, year: str = "2023") -> dict[str, Any]:
    return {"view": "HIV", "worksheet": "HIV Line", "Measure Names (alias)": label, "Measure Values": value,
            "YEAR(Year)": year}  # fmt: skip


@pytest.mark.parametrize("source", [None, "detroit_dhd_hiv_annual"])
def test_a_question_about_hiv_never_reads_the_death_rate_unasked(
    catalogue: Registry, tmp_path: Path, source: str | None
) -> None:
    rows = [hiv("Detroit Case Rate", "20.0", str(y)) for y in (2021, 2022, 2023)]
    rows += [hiv("Detroit Death Rate", "3.0", str(y)) for y in (2021, 2022, 2023)]
    eng = engine(catalogue, tmp_path, "detroit_dhd_hiv_annual", rows)
    asks: dict[str, Callable[[str], object]] = {
        "series": lambda c: tools.get_series(
            eng.registry, eng, condition=c, locations=["Detroit"], source_id=source
        ),
        "rate": lambda c: analysis.get_rate(
            eng.registry, eng, condition=c, year=2023, locations=["Detroit"], source_id=source
        ),
        "trend": lambda c: analysis.get_trend(
            eng.registry, eng, condition=c, location="Detroit", source_id=source
        ),
    }
    for name, ask in asks.items():
        said = {
            c: "\n".join(
                line for line in str(ask(c)).splitlines() if line and not line.startswith(("#", "Note"))
            )
            for c in ("HIV", "HIV deaths")
        }
        assert "New HIV diagnosis rate" in said["HIV"], name
        assert "HIV death rate" not in said["HIV"], name
        assert "HIV death rate" in said["HIV deaths"], name
        assert "New HIV diagnosis rate" not in said["HIV deaths"], name


def test_one_week_under_two_seasons_repeats_the_key_and_fails_the_grain_check() -> None:
    """The contract's key is illness, week and visit type, with no season, so the same week under two seasons
    repeats it. Its grain rule has to fail on that, as it says in plain words; neither row is dropped."""
    week = {"diagnosis": "COVID", "week_ending": "2026-10-03", "visit_type": "Emergency department visits"}
    twice = [{**week, "season": s} for s in ("2025-2026", "2026-2027")]
    source, rule = "detroit_dhd_resp_ed_weekly", "one_row_per_diagnosis_week"
    assert rule_status(source, twice, rule) == "fail"
    assert rule_status(source, twice[:1], rule) == "pass"


def test_the_visit_type_comes_from_the_filter_read_never_the_axis_title(
    catalogue: Registry, tmp_path: Path
) -> None:
    visit = ed("COVID", "2026-11-14", 0.0042)
    admitted = {**ed("COVID", "2026-11-14", 0.009), "Visit Type": "inpt", "Y Axis Title": ""}
    eng = engine(catalogue, tmp_path, "detroit_dhd_resp_ed_weekly", [visit, admitted])
    out = eng.query_metric("detroit_dhd_resp_ed_weekly", "weekly_share_of_ed_visits",
                           filters={"visit_type": "Emergency department visits"}, group_by=["week_ending"])  # fmt: skip
    assert [r[1] for r in out["rows"]] == [0.42]
