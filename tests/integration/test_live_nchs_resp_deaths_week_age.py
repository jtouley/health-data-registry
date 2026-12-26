"""Live contract test for nchs_resp_deaths_week_age (NCHS weekly provisional death counts by jurisdiction of residence
and age group, data.cdc.gov ynw2-4viq).

Socrata leaves a null field out of a row, and NCHS suppresses counts from 1 to 9, so optional values are read with
.get(). The publisher's column `group` is a SoQL keyword, so queries quote it with backticks, as the adapter does.
"""

from __future__ import annotations

import pytest

from tests.integration import _live

DS = "nchs_resp_deaths_week_age"
COUNTS = (
    "covid_19_deaths",
    "pneumonia_deaths",
    "influenza_deaths",
    "pneumonia_or_influenza",
    "pneumonia_influenza_or_covid",
    "total_deaths",
)
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live_resp_age():
    return _live.load_socrata(DS, "SELECT * ORDER BY week_ending_date DESC LIMIT 500")


def test_contract_structure(live_resp_age):
    _cat, con, _sem, rows, meta = live_resp_age
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_the_metadata_still_states_the_facts_the_contract_quotes(live_resp_age):
    _cat, _con, _sem, _rows, meta = live_resp_age
    desc = {c["fieldName"]: " ".join(str(c.get("description") or "").split()) for c in meta["columns"]}
    assert "Suppressed counts (1-9)" in desc["footnote"]
    assert "Jurisdiction of Residence" in desc["jurisdiction"]
    assert "U07.1" in desc["covid_19_deaths"]
    assert "J09-J11" in desc["influenza_deaths"]
    assert "J12.0-J18.9" in desc["pneumonia_deaths"]
    assert meta.get("licenseId") == "USGOV_WORKS"


def test_every_row_is_weekly_and_the_places_and_ages_are_the_listed_ones(live_resp_age):
    cat, _con, _sem, _rows, _ = live_resp_age
    kinds = _live.soql(cat, "SELECT `group`, indicator GROUP BY `group`, indicator LIMIT 10")
    assert kinds == [{"group": "By Week", "indicator": "Week-ending"}]
    places = {
        r["jurisdiction"] for r in _live.soql(cat, "SELECT jurisdiction GROUP BY jurisdiction LIMIT 100")
    }
    assert len(places) == 63 and {"United States", "New York", "New York City", "HHS Region 1"} <= places
    ages = {r["age_group"] for r in _live.soql(cat, "SELECT age_group GROUP BY age_group LIMIT 10")}
    assert ages == {"All Ages", "0-17 years", "18-64 years", "65 years and over"}


def test_the_grain_is_unique(live_resp_age):
    cat, _con, _sem, _rows, _ = live_resp_age
    dupes = _live.soql(
        cat,
        "SELECT jurisdiction, age_group, week_ending_date, count(*) AS n "
        "GROUP BY jurisdiction, age_group, week_ending_date HAVING count(*) > 1 LIMIT 5",
    )
    assert dupes == []


def test_small_counts_are_suppressed_outside_the_nation(live_resp_age):
    cat, _con, _sem, _rows, _ = live_resp_age
    where = " OR ".join(f"({c} >= 1 AND {c} <= 9)" for c in COUNTS)
    found = _live.soql(cat, f"SELECT count(*) AS n WHERE jurisdiction != 'United States' AND ({where})")
    assert int(found[0]["n"]) == 0


def test_the_nation_is_its_states_and_its_regions(live_resp_age):
    cat, _con, _sem, _rows, _ = live_resp_age
    where = "age_group = 'All Ages' AND week_ending_date = '2022-12-31T00:00:00.000'"
    rows = {
        r["jurisdiction"]: float(r["total_deaths"])
        for r in _live.soql(cat, f"SELECT jurisdiction, total_deaths WHERE {where} LIMIT 100")
    }
    regions = sum(v for j, v in rows.items() if j.startswith("HHS Region"))
    states = sum(v for j, v in rows.items() if not j.startswith("HHS Region") and j != "United States")
    assert regions == states == rows["United States"]


def test_codebook_facts_hold_on_the_latest_rows(live_resp_age):
    _cat, _con, _sem, rows, _ = live_resp_age
    for r in rows:
        total = r.get("total_deaths")
        for c in COUNTS[:-1]:
            if r.get(c) is not None and total is not None:
                assert float(r[c]) <= float(total), (c, r)
        assert any(r.get(c) is None for c in COUNTS) == bool(r.get("footnote")), r


def test_latest_michigan_covid_deaths_two_ways(live_resp_age):
    _cat, con, sem, rows, _ = live_resp_age
    want = [
        r
        for r in rows
        if r.get("jurisdiction") == "Michigan"
        and r["age_group"] == "All Ages"
        and r.get("covid_19_deaths") is not None
    ]
    latest = max(want, key=lambda r: r["week_ending_date"])
    value = _live.duckdb_metric(
        con,
        sem,
        rows,
        "weekly_covid_deaths",
        {
            "jurisdiction": "Michigan",
            "age_group": "All Ages",
            "week_ending_date": latest["week_ending_date"][:10],
        },
    )
    assert value == float(latest["covid_19_deaths"])
