"""Live contract test for cdc_nrevss_covid_regions (NREVSS COVID-19 percent positive by HHS region, data.cdc.gov
gvsb-yw6g)."""

from __future__ import annotations

import datetime as dt

import pytest

from tests.integration import _live
from tests.nrevss_helpers import live_slice

DS = "cdc_nrevss_covid_regions"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def covid_regions_live():
    return live_slice(DS, "posted DESC, mmwrweek_end DESC")


def test_contract_structure(covid_regions_live):
    _cat, con, _sem, rows, meta = covid_regions_live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_codebook_facts_the_contract_quotes_still_hold(covid_regions_live):
    _cat, _con, _sem, rows, meta = covid_regions_live
    assert "3-week" not in meta["description"]  # these percents are single weeks, unlike the enteric table's
    assert "national and HHS regional levels" in meta["description"]
    levels = {"National", *(f"Region {i}" for i in range(1, 11))}
    assert {r["level"] for r in rows} <= levels
    for r in rows:
        assert dt.date.fromisoformat(r["mmwrweek_end"][:10]).weekday() == 5  # Saturday
        assert 0 <= float(r["percent_pos"]) <= 100


def test_latest_national_percent_two_ways(covid_regions_live):
    _cat, con, sem, rows, _ = covid_regions_live
    newest = max(rows, key=lambda r: (r["mmwrweek_end"], r["posted"]))
    sql = _live.duckdb_metric(
        con,
        sem,
        rows,
        "weekly_percent_tests_positive",
        {"level": newest["level"], "week_end": newest["mmwrweek_end"][:10], "posted": newest["posted"]},
    )
    assert sql == float(newest["percent_pos"])
