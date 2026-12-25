"""Live contract test for cdc_nrevss_enteric_positivity (NREVSS enteric virus percent positive, data.cdc.gov
yewv-3x24)."""

from __future__ import annotations

import datetime as dt

import pytest

from tests.integration import _live
from tests.nrevss_helpers import live_slice

DS = "cdc_nrevss_enteric_positivity"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def enteric_positivity_live():
    return live_slice(DS, "mmwrweek_end DESC")


def test_contract_structure(enteric_positivity_live):
    _cat, con, _sem, rows, meta = enteric_positivity_live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_codebook_facts_the_contract_quotes_still_hold(enteric_positivity_live):
    """The 3-week centred moving average and the three viruses are what every label here rests on."""
    _cat, _con, _sem, rows, meta = enteric_positivity_live
    assert "centered, 3-week moving average" in meta["description"]
    assert "3-week centered moving average" in next(
        c["description"] for c in meta["columns"] if c["fieldName"] == "percent_positive_3wma"
    )
    assert {r["pathogen"] for r in rows} <= {"Enteric_Adenovirus", "Norovirus", "Rotavirus"}
    assert {r["level"] for r in rows} <= {"National", "NE", "MID", "SOUTH", "WEST"}
    for r in rows:
        assert dt.date.fromisoformat(r["mmwrweek_end"][:10]).weekday() == 5  # Saturday
        assert 0 <= float(r["percent_positive_3wma"]) <= 100


def test_latest_national_norovirus_average_two_ways(enteric_positivity_live):
    _cat, con, sem, rows, _ = enteric_positivity_live
    noro = [r for r in rows if r["pathogen"] == "Norovirus" and r["level"] == "National"]
    latest = max(noro, key=lambda r: r["mmwrweek_end"])
    sql = _live.duckdb_metric(
        con,
        sem,
        rows,
        "percent_tests_positive_3_week_average",
        {"pathogen": "Norovirus", "level": "National", "week_end": latest["mmwrweek_end"][:10]},
    )
    assert sql == float(latest["percent_positive_3wma"])
