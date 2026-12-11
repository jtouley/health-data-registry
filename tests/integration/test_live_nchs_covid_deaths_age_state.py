"""Live contract test for nchs_covid_deaths_age_state (NCHS Provisional COVID-19 Deaths by Sex and Age, data.cdc.gov
9bhg-hcku, discontinued 27 September 2023).

Socrata leaves a null field out of a row, and NCHS suppresses counts from 1 to 9, so every optional value is read with
.get() and an empty one is skipped, as the contract's own rules skip it. The publisher's column `group` is a SoQL
keyword, so the queries here quote it with backticks, as the adapter does.
"""

from __future__ import annotations

import pytest

from tests.integration import _live

DS = "nchs_covid_deaths_age_state"
COUNTS = (
    "covid_19_deaths",
    "pneumonia_deaths",
    "influenza_deaths",
    "pneumonia_and_covid_19_deaths",
    "pneumonia_influenza_or_covid",
    "total_deaths",
)
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = "SELECT * WHERE `group` = 'By Year' AND sex = 'All Sexes' AND age_group = 'All Ages' ORDER BY end_date DESC LIMIT 300"
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$query": query}))
    return cat, con, sem, rows, meta


def _number(r: dict, field: str) -> float | None:
    v = r.get(field)
    return None if v in (None, "") else float(v)


def _get(cat: dict, query: str) -> list[dict]:
    return _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$query": query}))


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_the_metadata_still_states_the_facts_the_contract_quotes(live):
    _cat, _con, _sem, _rows, meta = live
    desc = {c["fieldName"]: " ".join(str(c.get("description") or "").split()) for c in meta["columns"]}
    assert "Suppressed counts (1-9)" in desc["footnote"]
    assert "Age group" in desc["age_group"] and "Sex" in desc["sex"]
    assert "Jurisdiction of occurrence" in desc["state"]
    assert "U07.1" in desc["covid_19_deaths"]
    assert "J09-J11" in desc["influenza_deaths"]
    assert "J12.0-J18.9" in desc["pneumonia_deaths"]
    assert meta.get("licenseId") == "USGOV_WORKS"


def test_the_kinds_of_period_and_the_places_are_the_ones_the_contract_lists(live):
    cat, _con, _sem, _rows, _ = live
    kinds = {r.get("group") for r in _get(cat, "SELECT `group` GROUP BY `group` LIMIT 10")}
    assert kinds == {"By Month", "By Year", "By Total"}
    places = {r.get("state") for r in _get(cat, "SELECT state GROUP BY state LIMIT 100")}
    assert len(places) == 54 and {"United States", "New York", "New York City", "Puerto Rico"} <= places


def test_the_grain_is_unique(live):
    cat, _con, _sem, _rows, _ = live
    dupes = _get(
        cat,
        "SELECT state, sex, age_group, `group`, start_date, end_date, count(*) AS n "
        "GROUP BY state, sex, age_group, `group`, start_date, end_date "
        "HAVING count(*) > 1 LIMIT 5",
    )
    assert dupes == []


def test_small_counts_are_suppressed_outside_the_nation(live):
    cat, _con, _sem, _rows, _ = live
    where = " OR ".join(f"({c} >= 1 AND {c} <= 9)" for c in COUNTS)
    found = _get(cat, f"SELECT count(*) AS n WHERE state != 'United States' AND ({where})")
    assert int(found[0]["n"]) == 0


def test_the_nation_is_the_sum_of_its_jurisdictions_for_a_finished_year(live):
    cat, _con, _sem, _rows, _ = live
    year = "2022"
    parts = _get(
        cat,
        f"SELECT sum(total_deaths) AS s WHERE `group` = 'By Year' AND year = '{year}' "
        "AND sex = 'All Sexes' AND age_group = 'All Ages' AND state NOT IN ('United States', 'Puerto Rico')",
    )
    nation = _get(
        cat, f"SELECT total_deaths WHERE `group` = 'By Year' AND year = '{year}' AND state = 'United States'"
    )
    assert float(parts[0]["s"]) == float(nation[0]["total_deaths"])


def test_codebook_facts_hold_on_the_latest_yearly_rows(live):
    _cat, _con, _sem, rows, _ = live
    for r in rows:
        total = _number(r, "total_deaths")
        for c in COUNTS[:-1]:
            v = _number(r, c)
            if v is not None and total is not None:
                assert v <= total, (c, r)
        empty = any(_number(r, c) is None for c in COUNTS)
        assert empty == bool(r.get("footnote")), r
        if r.get("group") == "By Year":
            assert r["start_date"][5:10] == "01-01" and r["start_date"][:4] == r["year"], r


def test_the_table_still_says_it_stopped(live):
    _cat, _con, _sem, _rows, meta = live
    assert "Effective September 27, 2023, this dataset will no longer be updated." in meta["description"]


def test_the_standard_age_groups_add_up_to_all_ages(live):
    cat, _con, _sem, _rows, _ = live
    std = ("'Under 1 year','1-4 years','5-14 years','15-24 years','25-34 years','35-44 years','45-54 years',"
           "'55-64 years','65-74 years','75-84 years','85 years and over'")  # fmt: skip
    where = "`group` = 'By Year' AND year = '2022' AND sex = 'All Sexes' AND state = 'United States'"
    parts = _get(cat, f"SELECT sum(total_deaths) AS s WHERE {where} AND age_group IN ({std})")
    whole = _get(cat, f"SELECT total_deaths WHERE {where} AND age_group = 'All Ages'")
    assert float(parts[0]["s"]) == float(whole[0]["total_deaths"])


def test_latest_michigan_covid_deaths_two_ways(live):
    _cat, con, sem, rows, _ = live
    want = [r for r in rows if r.get("state") == "Michigan" and r.get("group") == "By Year"
            and _number(r, "covid_19_deaths") is not None]  # fmt: skip
    latest = max(want, key=lambda r: r["end_date"])
    value = _live.duckdb_metric(
        con,
        sem,
        rows,
        "yearly_covid_deaths",
        {
            "state": "Michigan",
            "period_group": "By Year",
            "year": int(latest["year"]),
            "sex": "All Sexes",
            "age_group": "All Ages",
        },  # fmt: skip
    )
    assert value == float(latest["covid_19_deaths"])
