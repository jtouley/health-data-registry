"""nchs_covid_deaths_age_state (NCHS Provisional COVID-19 Deaths by Sex and Age, data.cdc.gov 9bhg-hcku, discontinued
27 September 2023) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names, NCHS's labels, its suppression
note and the way Socrata leaves a suppressed field out of a row are the publisher's.
"""

from __future__ import annotations

import datetime as dt
import functools
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Discontinued, Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from health_data_registry.tools import series_for
from tests.conftest import raw_fetch
from tests.smoke.fixtures import CENSUS, CENSUS_URL
from tests.test_source_nchs_covid_deaths_week_state import RECORDS as WEEK_RECORDS

ROOT = Path(__file__).resolve().parents[1]
DS = "nchs_covid_deaths_age_state"
URL = "https://data.cdc.gov/resource/9bhg-hcku.json"
NOTE = (
    "One or more data cells have counts between 1-9 and have been suppressed in accordance with NCHS "
    "confidentiality standards."
)
STOPPED = "stopped updating this table on 27 September 2023"
STD = ["Under 1 year", "1-4 years", "5-14 years", "15-24 years", "25-34 years", "35-44 years", "45-54 years",
       "55-64 years", "65-74 years", "75-84 years", "85 years and over"]  # fmt: skip


def rec(
    group: str, state: str, sex: str, age: str, start: str, end: str, year: str | None, **cells: str
) -> dict:
    """One Socrata row; a field NCHS suppressed is not in it at all, as Socrata sends it."""
    row = {"data_as_of": "2023-09-27T00:00:00.000", "start_date": f"{start}T00:00:00.000",
           "end_date": f"{end}T00:00:00.000", "group": group, "state": state, "sex": sex, "age_group": age, **cells}  # fmt: skip
    if year is not None:
        row["year"] = year
    return row


def full(deaths: int) -> dict[str, str]:
    return {"covid_19_deaths": str(deaths), "total_deaths": str(deaths * 30), "pneumonia_deaths": str(deaths),
            "pneumonia_and_covid_19_deaths": str(deaths // 2), "influenza_deaths": str(deaths // 10),
            "pneumonia_influenza_or_covid": str(deaths * 2)}  # fmt: skip


YEAR = ("2022-01-01", "2022-12-31", "2022")
RECORDS = [
    rec("By Year", "Michigan", "All Sexes", "All Ages", *YEAR, **full(1100)),
    *(rec("By Year", "Michigan", "All Sexes", g, *YEAR, **full(100)) for g in STD),
    rec(
        "By Year",
        "Michigan",
        "All Sexes",
        "0-17 years",
        *YEAR,
        covid_19_deaths="12",
        total_deaths="800",
        pneumonia_deaths="15",
        pneumonia_and_covid_19_deaths="0",
        pneumonia_influenza_or_covid="30",
        footnote=NOTE,
    ),  # fmt: skip
    rec("By Year", "Michigan", "Female", "All Ages", *YEAR, **full(500)),
    rec("By Year", "Michigan", "Male", "All Ages", *YEAR, **full(600)),
    rec("By Year", "Michigan", "All Sexes", "All Ages", "2023-01-01", "2023-09-23", "2023", **full(400)),
    rec(
        "By Month",
        "Michigan",
        "All Sexes",
        "All Ages",
        "2022-01-01",
        "2022-01-31",
        "2022",
        month="1",
        **full(90),
    ),
    rec("By Total", "Michigan", "All Sexes", "All Ages", "2020-01-01", "2023-09-23", None, **full(9000)),
]
POP = [{"SUMLEV": "040", "REGION": "2", "DIVISION": "3", "STATE": "26", "COUNTY": "000", "STNAME": "Michigan",
        "CTYNAME": "Michigan", "YEAR": str(y), "POPESTIMATE": "10000000"} for y in (2022, 2023)]  # fmt: skip


@functools.cache
def _registry() -> Registry:
    return load_registry(ROOT)


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = _registry()
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(URL, RECORDS)], [f])
    p = tmp_path / "pop.ndjson"
    write_ndjson(p, POP)
    build_snapshot(lake, reg.get(CENSUS), [raw_fetch(CENSUS_URL, POP)], [p])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_the_catalog_quotes_nchs_on_the_end_of_the_table() -> None:
    d = _registry().get(DS).entry.discontinued
    assert d is not None and str(d.date) == "2023-09-27"
    assert d.statement.startswith("Effective September 27, 2023, this dataset will no longer be updated.")
    assert "Discontinued" in _registry().get(DS).entry.caveats[0]


@pytest.mark.parametrize("source", ["http://data.cdc.gov/d/9bhg-hcku", "https://", "https:///d/9bhg-hcku"])
def test_a_discontinued_statement_needs_the_publishers_page(source: str) -> None:
    with pytest.raises(ValueError, match="https"):
        Discontinued(date=dt.date(2023, 9, 27), statement="no longer updated", source=source)


def test_the_discontinued_page_is_on_the_sources_own_host() -> None:
    entry = _registry().get(DS).entry
    raw = entry.model_dump(mode="json", exclude_none=True)
    raw["discontinued"]["source"] = "https://example.org/d/9bhg-hcku"
    with pytest.raises(ValueError, match="not the source's own host"):
        type(entry).model_validate(raw)


def test_every_answer_says_nchs_stopped_the_table(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rate = analysis.get_rate(reg, eng, condition="COVID-19 deaths", year=2022, locations=["Michigan"], source_id=DS,
                             fmt="json")  # fmt: skip
    assert isinstance(rate, dict)
    assert any(STOPPED in n for n in rate.get("notes", [])), rate.get("notes")
    series = tools.get_series(
        reg, eng, condition="COVID-19 deaths", locations=["Michigan"], source_id=DS, fmt="json"
    )
    assert isinstance(series, dict)
    assert any(STOPPED in n for n in series.get("notes", [])), series.get("notes")


def test_a_crude_rate_reads_the_all_ages_row_only(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(analysis.get_rate(reg, eng, condition="COVID-19 deaths", year=2022, locations=["Michigan"],
                                    source_id=DS, fmt="json"))  # fmt: skip
    assert len(rows) == 1 and rows[0]["cases"] == 1100 and rows[0]["population"] == 10000000, rows
    assert rows[0]["rate_per_100k"] == pytest.approx(11.0), rows


def test_2023_says_it_stops_at_23_september(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(analysis.get_rate(reg, eng, condition="COVID-19 deaths", year=2023, locations=["Michigan"],
                                    source_id=DS, fmt="json"))  # fmt: skip
    assert len(rows) == 1 and rows[0]["cases"] == 400, rows
    assert "covers only through 2023-09-23" in str(rows[0]["period_status"]), rows


def test_age_adjust_says_the_population_by_age_is_not_loaded(real: tuple[Registry, Engine]) -> None:
    # The catalog has a population by age group (census_state_pop_age), but this lake holds no load of it: the
    # answer says that source isn't loaded, never that no population by age exists or a rate made without it, and
    # shows the deaths by age as published beside the crude rate instead of refusing (ADR 0018).
    reg, eng = real
    out = analysis.age_adjust(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2022, source_id=DS,
                              fmt="json")  # fmt: skip
    assert isinstance(out, dict) and "refused" not in out, out
    assert "no population by age group is loaded for Michigan in 2022" in out["notes"][0], out
    assert "census_state_pop_age" in out["notes"][0] or "age, sex, race" in out["notes"][0], out
    assert "age_adjusted_rate_per_100k" not in str(out), out


def test_the_age_series_read_only_the_eleven_standard_groups() -> None:
    ages = [s for d, s in series_for(_registry(), "COVID-19 deaths", kind="age") if d.id == DS]
    assert len(ages) == 1 and ages[0].filters["age"] == STD and ages[0].filters["sex"] == "All Sexes", ages


def test_a_part_year_is_never_said_to_change(real: tuple[Registry, Engine]) -> None:
    """NCHS stopped the table, so its 2023 figure is part of a year but will never change."""
    reg, eng = real
    rows = _table(analysis.get_rate(reg, eng, condition="COVID-19 deaths", year=2023, locations=["Michigan"],
                                    source_id=DS, fmt="json"))  # fmt: skip
    assert "may change" not in str(rows[0]["flags"]), rows
    out = analysis.compare_rates(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2023, other_year=2022,
                                 source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and "rows" in out, out
    assert not any("may change" in n for n in out.get("notes", [])), out.get("notes")
    assert any("covers only part of the year" in n for n in out.get("notes", [])), out.get("notes")


def test_a_band_is_never_divided_by_the_whole_state(real: tuple[Registry, Engine]) -> None:
    """get_rate reads the all-ages row only; an age group's count has no rate until a population by age is loaded."""
    reg, eng = real
    plain = [s for d, s in series_for(reg, "COVID-19 deaths") if d.id == DS]
    assert plain and all(s.filters.get("age") == "All Ages" for s in plain), plain
    out = analysis.compare_rates(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2022, group_by="age",
                                 group="85 years and over", other_group="0-17 years", source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out.get("refused") == "no_population_by_group", out
    assert "needs that group's own population" in str(out.get("message")), out
    assert "get_series" in str(out.get("next_step")), out


def test_a_question_about_this_year_is_not_sent_here() -> None:
    reg = _registry()
    out = tools.suggest_datasets(reg, "How many COVID-19 deaths were there in Michigan in 2026?", fmt="json")
    assert isinstance(out, dict)
    mine = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"] if r[0] == DS]
    assert not mine or mine[0]["can_answer"] == "no", mine


@pytest.mark.parametrize("group_by", ["zodiac sign", "place", "year"])
def test_a_group_the_source_does_not_publish_is_not_claimed(
    real: tuple[Registry, Engine], group_by: str
) -> None:
    """The count-only refusal names only a dimension the count series declares; anything else gets the plain
    'no group dimension' answer, which lists the ones there are, and never repeats the words it was sent as a fact."""
    reg, eng = real
    out = analysis.compare_rates(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2022, group_by=group_by,
                                 group="a", other_group="b", source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out.get("refused") != "no_population_by_group", out
    assert f"published as counts (cases, deaths or hospitalized patients) by {group_by}" not in str(out), out


def test_a_group_comparison_without_both_groups_asks_for_them(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.compare_rates(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2022, group_by="sex",
                                 source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out.get("refused") == "nothing_to_compare", out


WEEK = "nchs_covid_deaths_week_state"
WEEK_URL = "https://data.cdc.gov/resource/r8kw-7aab.json"


def test_two_sources_of_one_condition_name_point_to_source_id(
    real: tuple[Registry, Engine], tmp_path: Path
) -> None:
    """The weekly table publishes the same condition names: a comparison across both says to pick one by source_id."""
    reg, eng = real
    week = WEEK_RECORDS + [
        {"data_as_of": "2026-01-07T00:00:00.000", "start_date": f"{y}-01-01T00:00:00.000",
         "end_date": f"{y}-12-31T00:00:00.000", "group": "By Year", "year": str(y), "state": "Michigan",
         "covid_19_deaths": "300", "total_deaths": "90000", "pneumonia_deaths": "5000",
         "pneumonia_and_covid_19_deaths": "120", "influenza_deaths": "250",
         "pneumonia_influenza_or_covid_19_deaths": "5400", "percent_of_expected_deaths": "100.0"}
        for y in (2022, 2023)
    ]  # fmt: skip
    f = tmp_path / "w.ndjson"
    write_ndjson(f, week)
    build_snapshot(eng.lake, reg.get(WEEK), [raw_fetch(WEEK_URL, week)], [f])
    eng = Engine(registry=reg, lake=eng.lake, hub=None, fetch_at_run_time=False)
    out = analysis.compare_rates(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2022, other_year=2023,
                                 fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out.get("refused") == "ambiguous_condition", out
    assert DS in str(out.get("next_step")) and WEEK in str(out.get("next_step")), out
    assert "source_id" in str(out.get("next_step")), out


def test_counts_by_age_of_deaths_say_the_crude_rate_is_a_death_rate(real: tuple[Registry, Engine]) -> None:
    """The counts-by-age answer (no population by age loaded) gives a crude rate too; for deaths it says that rate
    is a death rate, not a case rate (#753)."""
    reg, eng = real
    out = analysis.age_adjust(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2022, source_id=DS,
                              fmt="json")  # fmt: skip
    assert isinstance(out, dict) and "refused" not in out, out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert any(r["age_group"] == "all ages" for r in rows), rows
    assert any("counts deaths, not cases" in n for n in out["notes"]), out["notes"]
