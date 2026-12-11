"""nchs_covid_deaths_week_state (NCHS Provisional COVID-19 Death Counts by Week Ending Date and State, data.cdc.gov
r8kw-7aab) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names, NCHS's labels, its suppression
note and the way Socrata leaves a suppressed field out of a row are the publisher's.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, quality
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, load_registry, parse_contract
from health_data_registry.store import build_snapshot, write_ndjson
from health_data_registry.tools import series_for
from tests.conftest import raw_fetch
from tests.smoke.fixtures import CENSUS, CENSUS_URL

ROOT = Path(__file__).resolve().parents[1]
DS = "nchs_covid_deaths_week_state"
URL = "https://data.cdc.gov/resource/r8kw-7aab.json"
NOTE = (
    "One or more data cells have counts between 1-9 and have been suppressed in accordance with NCHS "
    "confidentiality standards."
)
FULL = {
    "covid_19_deaths": "300",
    "total_deaths": "90000",
    "pneumonia_deaths": "5000",
    "pneumonia_and_covid_19_deaths": "120",
    "influenza_deaths": "250",
    "pneumonia_influenza_or_covid_19_deaths": "5400",
}


def rec(group: str, state: str, start: str, end: str, year: str | None, **cells: str) -> dict[str, str]:
    """One Socrata row; a field NCHS suppressed or left empty is not in it at all, as Socrata sends it."""
    row = {
        "data_as_of": "2026-01-07T00:00:00.000",
        "start_date": f"{start}T00:00:00.000",
        "end_date": f"{end}T00:00:00.000",
        "group": group,
        "state": state,
        "percent_of_expected_deaths": "100.0",
        **cells,
    }
    if year is not None:
        row["year"] = year
    return row


RECORDS = [
    rec(
        "By Year",
        "United States",
        "2025-01-01",
        "2025-12-31",
        "2025",
        **{k: str(int(v) * 3) for k, v in FULL.items()},
    ),
    rec("By Year", "Michigan", "2025-01-01", "2025-12-31", "2025", **FULL),
    # The year in progress: NCHS's yearly row stops at the last day it has counted, and COVID-19 is suppressed.
    rec(
        "By Year",
        "Michigan",
        "2026-01-01",
        "2026-01-03",
        "2026",
        total_deaths="2000",
        pneumonia_deaths="110",
        pneumonia_influenza_or_covid_19_deaths="130",
        influenza_deaths="12",
        footnote=NOTE,
    ),  # fmt: skip
    rec("By Year", "New York", "2025-01-01", "2025-12-31", "2025", **FULL),
    rec("By Year", "New York City", "2025-01-01", "2025-12-31", "2025", **FULL),
    rec(
        "By Week",
        "Michigan",
        "2025-12-28",
        "2026-01-03",
        "2025/2026",
        mmwr_week="53",
        week_ending_date="2026-01-03T00:00:00.000",
        total_deaths="1900",
        pneumonia_deaths="105",
        pneumonia_influenza_or_covid_19_deaths="120",
        footnote=NOTE,
    ),  # fmt: skip
    rec("By Month", "Michigan", "2025-12-01", "2025-12-31", "2025", month="12", **FULL),
    {
        **rec("By Total", "Michigan", "2020-01-01", "2026-01-03", None, **FULL),
        "percent_of_expected_deaths": "",
    },
]
# A synthetic Census denominator for Michigan and New York (Census estimates run to 2025); the nation's is their sum.
POP = [{"SUMLEV": "040", "REGION": "1", "DIVISION": "2", "STATE": st, "COUNTY": "000", "STNAME": name,
        "CTYNAME": name, "YEAR": str(y), "POPESTIMATE": "10000000"}
       for y in (2025,) for st, name in (("26", "Michigan"), ("36", "New York"))]  # fmt: skip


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


def _rate(reg: Registry, eng: Engine, condition: str, year: int, place: str) -> dict[str, Any]:
    out = analysis.get_rate(
        reg, eng, condition=condition, year=year, locations=[place], source_id=DS, fmt="json"
    )
    rows = _table(out)
    assert len(rows) == 1, rows
    return rows[0]


def test_a_plain_disease_question_never_gets_a_death_count() -> None:
    for question in ("COVID-19", "Influenza", "Pneumonia"):
        assert [s.label for d, s in series_for(_registry(), question) if d.id == DS] == [], question


@pytest.mark.parametrize(
    ("question", "metric"),
    [
        ("COVID-19 deaths", "yearly_covid_deaths"),
        ("deaths from COVID-19", "yearly_covid_deaths"),
        ("influenza deaths", "yearly_influenza_deaths"),
        ("pneumonia mortality", "yearly_pneumonia_deaths"),
        ("deaths with pneumonia, influenza or COVID-19", "yearly_pic_deaths"),
    ],
)
def test_a_deaths_question_gets_only_its_own_cause(question: str, metric: str) -> None:
    mine = [s.metric for d, s in series_for(_registry(), question) if d.id == DS]
    assert mine == [metric], (question, mine)


def test_a_years_deaths_become_a_crude_death_rate(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    row = _rate(reg, eng, "COVID-19 deaths", 2025, "Michigan")
    assert row["cases"] == 300 and row["population"] == 10000000, row
    assert row["rate_per_100k"] == pytest.approx(3.0), row
    assert not row["period_status"], row


def test_the_year_in_progress_says_how_far_it_runs(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    row = _rate(reg, eng, "Influenza deaths", 2026, "Michigan")
    assert row["cases"] == 12, row
    assert row["period_status"] == "provisional: covers only through 2026-01-03, not the whole year", row
    assert any("provisional" in f for f in row["flags"].split("; ") if row["flags"]), row


def test_a_suppressed_count_is_never_zero_and_gets_no_rate(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    row = _rate(reg, eng, "COVID-19 deaths", 2026, "Michigan")
    assert row["cases"] is None and row["rate_per_100k"] is None, row
    assert "not zero" in row["flags"], row


def test_new_york_without_new_york_city_gets_no_whole_state_rate(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    row = _rate(reg, eng, "COVID-19 deaths", 2025, "New York")
    assert row["cases"] == 300 and row["rate_per_100k"] is None, row
    assert "only part of New York" in row["flags"], row


def test_the_nation_reads_its_own_row(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    row = _rate(reg, eng, "COVID-19 deaths", 2025, "United States")
    assert row["cases"] == 900, row


def test_no_age_adjusted_rate_comes_from_this_source(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.age_adjust(reg, eng, condition="COVID-19 deaths", location="Michigan", year=2025,
                              source_id=DS, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out.get("refused"), out
    assert "age" in str(out.get("message", "")).lower(), out
    caveats = " ".join(reg.get(DS).entry.caveats)
    assert "no age-adjusted rate can be made from this source" in caveats


def test_period_through_must_name_a_date_column() -> None:
    raw = load_registry(ROOT).get(DS).contract.raw
    import copy

    doc = copy.deepcopy(raw)
    year = next(p for p in doc["schema"][0]["properties"] if p["name"] == "year")
    for cp in year["customProperties"]:
        if cp["property"] == "periodThrough":
            cp["value"] = "state"
    with pytest.raises(RegistryError, match="periodThrough"):
        parse_contract(doc, expected_id=DS)


_COLS = {
    "state": "VARCHAR",
    "period_group": "VARCHAR",
    "start_date": "DATE",
    "end_date": "DATE",
    "covid_19_deaths": "BIGINT",
    "pneumonia_deaths": "BIGINT",
    "influenza_deaths": "BIGINT",
    "pneumonia_and_covid_19_deaths": "BIGINT",
    "pneumonia_influenza_or_covid_19_deaths": "BIGINT",
    "total_deaths": "BIGINT",
}
_GOOD = {"state": "Michigan", "period_group": "By Year", "start_date": "2025-01-01", "end_date": "2025-12-31",
         "covid_19_deaths": 300, "pneumonia_deaths": 5000, "influenza_deaths": 250,
         "pneumonia_and_covid_19_deaths": 120, "pneumonia_influenza_or_covid_19_deaths": 5400,
         "total_deaths": 90000}  # fmt: skip


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(_registry().get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in _COLS)})", [r[c] for c in _COLS])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_a_repeated_place_and_period_fails() -> None:
    assert _status([_GOOD], "one_row_per_place_and_period") == "pass"
    assert _status([_GOOD, _GOOD], "one_row_per_place_and_period") == "fail"


def test_a_small_count_outside_the_nation_warns_that_the_rule_changed() -> None:
    rule = "small_counts_suppressed_outside_the_nation"
    assert _status([{**_GOOD, "state": "United States", "influenza_deaths": 4}], rule) == "pass"
    assert _status([{**_GOOD, "influenza_deaths": 4}], rule) == "warn"


def test_a_cause_outnumbering_all_deaths_warns() -> None:
    assert _status([_GOOD], "causes_within_all_deaths") == "pass"
    assert _status([{**_GOOD, "covid_19_deaths": 90001}], "causes_within_all_deaths") == "warn"
