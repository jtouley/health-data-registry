"""Live contract test for cdc_nhsn_hrd (NHSN Weekly Hospital Respiratory Data, data.cdc.gov ua7e-t2fy)."""

from __future__ import annotations

import re

import pytest

from tests.integration import _live

DS = "cdc_nhsn_hrd"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    latest = _live.get_json(
        cat, _live.with_query(cat["source"]["api_url"], {"$query": "SELECT max(weekendingdate) AS w"})
    )[0]["w"]
    rows = _live.get_json(
        cat,
        _live.with_query(
            cat["source"]["api_url"],
            {"$query": f"SELECT * WHERE weekendingdate = '{latest}' LIMIT 500"},
        ),
    )
    return cat, con, sem, rows, meta


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_contract_reads_every_column_cdc_serves(live):
    """The contract declares all of CDC's columns; a new one needs a contract change, not a silent drop."""
    _cat, con, _sem, _rows, meta = live
    declared = {_live.custom(p)["sourceField"] for p in _live.properties(con)}
    assert {c["fieldName"] for c in meta["columns"]} == declared


def test_preliminary_release_still_names_this_table_as_final(live):
    """releaseStatus quotes the preliminary release's description; if CDC rewords it, the contract needs a look."""
    cat, *_ = live
    prelim = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/mpgq-jmmr.json")
    assert "considered final for a given reporting week" in prelim["description"]
    assert cat["source"]["dataset"] in prelim["description"]


def test_places_are_usa_regions_and_postal_codes(live):
    _cat, _con, _sem, rows, _ = live
    places = {r["jurisdiction"] for r in rows}
    assert "USA" in places
    assert {f"Region {n}" for n in range(1, 11)} <= places
    assert all(p == "USA" or p.startswith("Region ") or re.fullmatch(r"[A-Z]{2}", p) for p in places)


def test_michigan_covid_admissions_two_ways(live):
    cat, con, sem, _rows, _ = live
    # The latest week Michigan has a COVID-19 admissions figure: the newest week can still be empty while hospitals
    # report.
    found = _live.get_json(
        cat,
        _live.with_query(
            cat["source"]["api_url"],
            {
                "$query": "SELECT * WHERE jurisdiction = 'MI' AND totalconfc19newadm IS NOT NULL "
                "ORDER BY weekendingdate DESC LIMIT 1"
            },
        ),
    )
    assert found, "CDC's table has no week with COVID-19 admissions for Michigan"
    mi = found[0]
    got = _live.duckdb_metric(
        con,
        sem,
        found,
        "covid_hospital_admissions",
        {"jurisdiction": "MI", "week_end": mi["weekendingdate"][:10]},
    )
    assert got == float(mi["totalconfc19newadm"])
