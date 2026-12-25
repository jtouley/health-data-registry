"""Live contract test for cdc_nrevss_rsv_2010_2020 (NREVSS RSV tests and detections by HHS region, data.cdc.gov
52kb-ccu2)."""

from __future__ import annotations

import datetime

import pytest

from tests.integration import _live

DS = "cdc_nrevss_rsv_2010_2020"
pytestmark = pytest.mark.network
KEY = "testtype, repweekdate, hhs_region"


@pytest.fixture(scope="module")
def rsv_table():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = "SELECT * ORDER BY :id LIMIT 500"
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$query": query}))
    return cat, con, sem, rows, meta


def test_contract_structure(rsv_table):
    _cat, con, _sem, rows, meta = rsv_table
    # region is made by staging (label_columns) from hhs_region; the publisher sends no such field.
    sent = {
        **con,
        "schema": [
            {**_live.schema(con), "properties": [p for p in _live.properties(con) if p["name"] != "region"]}
        ],
    }
    _live.check_structure(sent, rows, [c["fieldName"] for c in meta["columns"]])


def test_the_licence_and_footnote_the_contract_quotes_still_hold(rsv_table):
    _cat, _con, _sem, _rows, meta = rsv_table
    assert meta["license"]["name"] == "Public Domain U.S. Government"
    footnote = meta["metadata"]["custom_fields"]["Data Quality"]["Footnotes"]
    assert "3 standard deviations" in footnote


def test_the_week_date_is_still_day_month_abbreviation_year(rsv_table):
    _cat, _con, _sem, rows, _meta = rsv_table
    for r in rows:
        day = datetime.datetime.strptime(r["repweekdate"], "%d%b%Y")
        assert day.weekday() == 5, r


def test_the_grain_is_unique(rsv_table):
    cat, _con, _sem, _rows, _ = rsv_table
    query = {"$query": f"SELECT {KEY}, count(*) AS n GROUP BY {KEY} HAVING count(*) > 1 LIMIT 5"}
    assert _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query)) == []


def test_only_the_ten_regions_and_two_test_types(rsv_table):
    cat, _con, _sem, _rows, _ = rsv_table
    query = {"$query": "SELECT hhs_region, testtype GROUP BY hhs_region, testtype LIMIT 100"}
    served = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))
    assert {r["hhs_region"] for r in served} == {str(n) for n in range(1, 11)}
    assert {r["testtype"] for r in served} == {"Antigen", "PCR"}
