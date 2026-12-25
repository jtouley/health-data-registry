"""RESP-NET's season series: CDC's own cumulative rate at each season's last published week, never a sum of weeks.

Synthetic records only (hard rule 5): the values are made up; the field names and codes are the publisher's.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.csv_answer_helpers import rows_of as _rows

ROOT = Path(__file__).resolve().parents[1]
RESP = "cdc_respnet"
# Season 2023-24 is published every week to its end; 2024-25's cumulative rate stops at 2025-03-29, and its later
# weeks are published with no number.
S1 = (date(2023, 10, 7), date(2024, 9, 28))
S2 = (date(2024, 10, 5), date(2025, 5, 31))
S2_LAST_NUMBER = date(2025, 3, 29)


def _weeks(first: date, last: date) -> list[date]:
    out, d = [], first
    while d <= last:
        out.append(d)
        d += timedelta(days=7)
    return out


def _row(d: date, season: str, value: float | None, *, rate_type: str = "Observed", race: str = "All",
         data_type: str = "Cumulative Rate") -> dict:  # fmt: skip
    row = {
        "surveillance_network": "FluSurv-NET", "season": season, "date_type": "Week Ending Date",
        "date": d.isoformat(), "age_category": "Overall", "race": race, "sex": "All", "state": "Overall",
        "data_type": data_type, "estimate_type": "Rate", "rate_type": rate_type,
    }  # fmt: skip
    return row if value is None else {**row, "estimate": str(value)}


def _season_rows(first: date, last: date, season: str, *, stop: date | None = None, **kw: Any) -> list[dict]:
    """A cumulative rate rising by 0.5 a week from 0.5, empty after `stop`."""
    return [
        _row(d, season, None if stop and d > stop else 0.5 * (i + 1), **kw)
        for i, d in enumerate(_weeks(first, last))
    ]


RECORDS = [
    *_season_rows(*S1, "2023-24"),
    *_season_rows(*S2, "2024-25", stop=S2_LAST_NUMBER),
    # CDC's estimated rates sit beside the observed ones; the season series never reads them.
    *(_row(d, "2023-24", 999.0, rate_type="Estimated") for d in _weeks(*S1)),
    # The weekly rate, so a weekly question still has its weekly series.
    *(_row(d, "2023-24", 1.0, data_type="Weekly Rate") for d in _weeks(*S1)),
    # CDC's age-adjusted cumulative rate, by race and ethnicity group, beside the crude one of the same group.
    *_season_rows(*S1, "2023-24", rate_type="Age-Adjusted", race="Black, NH"),
    *_season_rows(*S1, "2023-24", race="Black, NH"),
]


@pytest.fixture
def one_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two years of weekly and season rows with their notes can run past the default page; a test that reads the
    whole answer asks for it on one page."""
    monkeypatch.setenv("HDR_PAGE_CHARS", "400000")


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    tmp = tmp_path_factory.mktemp("seasons")
    (tmp / "lake").mkdir()
    reg = load_registry(ROOT)
    f = tmp / f"{RESP}.ndjson"
    write_ndjson(f, RECORDS)
    url = "https://data.cdc.gov/resource/kvib-3txy.json"
    build_snapshot(tmp / "lake", reg.get(RESP), [raw_fetch(url, RECORDS)], [f])
    return reg, Engine(registry=reg, lake=tmp / "lake", hub=None, fetch_at_run_time=False)


def _text(out: Any) -> str:
    return out if isinstance(out, str) else str(out.render("csv"))


def _season_rows_of(out: Any) -> list[dict[str, str]]:
    return [r for r in _rows(out) if "for the season" in r["condition"]]


@pytest.mark.usefixtures("one_page")
def test_a_season_is_its_cumulative_rate_at_the_last_week_never_a_sum(lake: tuple[Registry, Engine]) -> None:
    reg, eng = lake
    out = analysis.get_rate(
        reg, eng, condition="FluSurv-NET", year=2023, year_end=2024, locations=["Overall"]
    )
    by_season = {r["period"]: r for r in _season_rows_of(out)}
    s1 = by_season["2023-24"]
    n = len(_weeks(*S1))
    assert float(s1["value"]) == pytest.approx(0.5 * n)  # the last week's cumulative rate, not a sum of weeks
    assert "2024-09-28" in s1["period_status"]  # labelled with the week it comes from
    # A cumulative rate is described as a rate, and with no sign from CDC that the season is final.
    assert s1["period_status"].startswith("provisional: cumulative rate as last published")
    assert "running total" not in s1["period_status"]
    assert "999" not in _text(out)  # CDC's estimated rates are never read


def test_a_two_year_answer_that_runs_past_one_page_says_so_first(lake: tuple[Registry, Engine]) -> None:
    """At the default page size the weekly rows fill page 1 and the season rows come after them, so page 1 must say
    there is more and name the call for it."""
    reg, eng = lake
    out = _text(
        analysis.get_rate(reg, eng, condition="FluSurv-NET", year=2023, year_end=2024, locations=["Overall"])
    )
    assert "Page 1 of 2" in out.splitlines()[0]
    assert "Next" in out and "page=2" in out


def test_a_season_whose_later_weeks_have_no_number_is_incomplete(lake: tuple[Registry, Engine]) -> None:
    reg, eng = lake
    out = analysis.get_rate(reg, eng, condition="FluSurv-NET", year=2024, locations=["Overall"])
    [s2] = [r for r in _season_rows_of(out) if r["period"] == "2024-25"]
    assert float(s2["value"]) == pytest.approx(0.5 * len(_weeks(S2[0], S2_LAST_NUMBER)))
    assert s2["period_status"].startswith("incomplete: cumulative rate last published at week 2025-03-29")
    assert "not the whole period" in s2["flags"]


@pytest.mark.usefixtures("one_page")
def test_get_rate_reads_every_year_through_year_end(lake: tuple[Registry, Engine]) -> None:
    reg, eng = lake
    out = analysis.get_rate(
        reg, eng, condition="FluSurv-NET", year=2023, year_end=2024, locations=["Overall"]
    )
    assert {"2023-24", "2024-25"} <= {r["period"] for r in _season_rows_of(out)}


def test_age_adjusted_season_rate_is_shown_per_group_beside_the_crude_one(
    lake: tuple[Registry, Engine],
) -> None:
    reg, eng = lake
    out = analysis.age_adjust(reg, eng, condition="FluSurv-NET", location="Overall", year=2023)
    # The group comes back as CDC's label key (the running figure is read per label key, query._compile_cumulative).
    rows = [
        r for r in _season_rows_of(out) if r["period"] == "2023-24" and r["group"].casefold() == "black, nh"
    ]
    assert {r["location"] for r in rows} == {"Overall"}  # the place is named as asked
    figures = {r["figure"].split(":")[0]: float(r["value"]) for r in rows}
    n = len(_weeks(*S1))
    assert figures == {
        "the publisher's age-adjusted figure": pytest.approx(0.5 * n),
        "the publisher's crude (not age-adjusted) figure": pytest.approx(0.5 * n),
    }
    notes = [line for line in _text(out).splitlines() if line.startswith("# ")]
    assert notes[0].startswith("# The publisher's own age-adjusted rate is shown beside its crude rate")


def test_a_weekly_question_still_gets_the_weekly_series(lake: tuple[Registry, Engine]) -> None:
    reg, eng = lake
    out = analysis.check_signal(reg, eng, condition="FluSurv-NET", location="Overall", year=2024, week=20)
    rows = _rows(out)
    weekly = [r for r in rows if "for the season" not in r["condition"]]
    season = [r for r in rows if "for the season" in r["condition"]]
    assert weekly, _text(out)
    assert all(r["signal"].startswith("not checked: this series is not published weekly") for r in season)


def test_query_sql_refuses_a_sum_of_weekly_rates_across_weeks(lake: tuple[Registry, Engine]) -> None:
    from health_data_registry.sql_guard import SqlRefused

    _, eng = lake
    with pytest.raises(SqlRefused):
        eng.query_sql(
            "SELECT season, SUM(estimate) FROM cdc_respnet WHERE surveillance_network = 'FluSurv-NET' "
            "AND state = 'Overall' AND age_category = 'Overall' AND sex = 'All' AND race = 'All' "
            "AND rate_type = 'Observed' AND data_type = 'Weekly Rate' AND date_type = 'Week Ending Date' "
            "GROUP BY season"
        )


def _respnet_model() -> dict[str, Any]:
    import yaml

    loaded: dict[str, Any] = yaml.safe_load((ROOT / "semantic" / f"{RESP}.yaml").read_text())
    return loaded


def test_a_running_rate_names_its_interval_or_says_why_not() -> None:
    from health_data_registry.registry import SemanticModel

    model = _respnet_model()
    season = next(m for m in model["metrics"] if m["name"] == "season_hospitalization_rate")
    del season["uncertainty"], season["uncertainty_reason"]
    with pytest.raises(ValueError, match="reads a running_rate: name its uncertainty bound measures"):
        SemanticModel.model_validate(model)


def test_a_running_figure_cant_carry_bounds_it_would_drop() -> None:
    from health_data_registry.registry import SemanticModel

    model = _respnet_model()
    model["measures"] += [
        {"name": "lo", "column": "estimate", "kind": "lower_bound", "unit": "per 100,000 population"},
        {"name": "hi", "column": "estimate", "kind": "upper_bound", "unit": "per 100,000 population"},
    ]
    season = next(m for m in model["metrics"] if m["name"] == "season_hospitalization_rate")
    del season["uncertainty_reason"]
    season["uncertainty"] = {"lower": "lo", "upper": "hi"}
    with pytest.raises(ValueError, match="cumulative_latest can't carry uncertainty bounds yet"):
        SemanticModel.model_validate(model)


def test_every_published_series_declares_its_time_grain() -> None:
    """The analysis tools read a published figure's period only as its declared grain (published.period)."""
    reg = load_registry(ROOT)
    missing = [
        f"{ds.id}: {s.condition}"
        for ds in reg
        for s in ds.semantic.series
        if s.measure in ("rate", "percent", "estimate")
        and ds.semantic.dimension(s.time_dimension).grain is None
    ]
    assert missing == []


def test_no_dbt_period_model_is_generated_for_a_running_rate() -> None:
    """transform_gen's period models read a running count by a numbered period (next period = +1); a season's
    cumulative rate gets none until a season end is declared (#437)."""
    from health_data_registry.transform_gen import period_model_names

    reg = load_registry(ROOT)
    assert period_model_names(reg.get(RESP)) == []
    assert period_model_names(reg.get("cdc_nndss_weekly"))  # running counts still get theirs


def test_a_season_rate_says_the_publisher_calls_the_data_preliminary(lake: tuple[Registry, Engine]) -> None:
    reg, eng = lake
    out = analysis.get_rate(reg, eng, condition="FluSurv-NET", year=2024, locations=["Overall"])
    [status] = [r["period_status"] for r in _season_rows_of(out) if r["period"] == "2024-25"]
    assert status.startswith("incomplete:") and "Data are preliminary and subject to change" in status
