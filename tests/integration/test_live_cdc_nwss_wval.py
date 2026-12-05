"""Live contract test for cdc_nwss_wval (CDC NWSS wastewater viral activity level, data.cdc.gov atcp-73re).

Socrata leaves a null field out of a row, so every optional value is read with .get() and an empty one is skipped,
as the contract's own rules skip it.
"""

from __future__ import annotations

import datetime as dt

import pytest

from tests.integration import _live

DS = "cdc_nwss_wval"
pytestmark = pytest.mark.network

# CDC's WVAL methods page (https://www.cdc.gov/wastewater/about/wval.html, read 2026-12-02): each category's upper
# value per virus, in the contract's site_wval_category description and rule category_matches_cdc_cutoffs.
CUTOFFS = {
    "SARS-CoV-2": (2.6, 4.9, 7.9, 11.6),
    "Influenza A virus": (2.4, 5.5, 10.2, 15.6),
    "RSV": (1.7, 3.4, 5.4, 8.1),
}
CATEGORIES = ("Very Low", "Low", "Moderate", "High", "Very High")


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = "SELECT * WHERE state_territory IN ('Michigan', 'Ohio') ORDER BY week_end DESC LIMIT 300"
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$query": query}))
    return cat, con, sem, rows, meta


def _number(r: dict, field: str) -> float | None:
    v = r.get(field)
    return None if v in (None, "") else float(v)


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_the_metadata_still_states_the_facts_the_contract_quotes(live):
    _cat, _con, _sem, _rows, meta = live
    cols = {c["fieldName"]: " ".join(str(c.get("description") or "").split()) for c in meta["columns"]}
    assert "always a Saturday" in cols["week_end"]
    assert "very low, low, moderate, high, very high" in cols["site_wval_category"]
    assert "limited/no data" in cols["site_wval_category"]
    assert "anonymous identifier" in cols["site"]
    assert meta["license"]["name"] == "Public Domain U.S. Government"


def test_every_virus_is_catalogued(live):
    cat, _con, _sem, _rows, _ = live
    query = {"$query": "SELECT pathogen_target GROUP BY pathogen_target LIMIT 100"}
    served = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))
    assert {r.get("pathogen_target") for r in served} <= set(cat["conditions"]["labels"])


def test_the_grain_is_unique(live):
    """site x pathogen_target x week_end is the contract's key: no repeat over the whole table."""
    cat, _con, _sem, _rows, _ = live
    query = {
        "$query": "SELECT site, pathogen_target, week_end, count(*) AS n "
        "GROUP BY site, pathogen_target, week_end HAVING count(*) > 1 LIMIT 5"
    }
    assert _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query)) == []


def test_codebook_facts_hold_on_the_latest_rows(live):
    _cat, _con, _sem, rows, _ = live
    for r in rows:
        assert dt.date.fromisoformat(r["week_end"][:10]).weekday() == 5, r
        wval, category = _number(r, "site_wval"), r.get("site_wval_category")
        if wval is None or category not in CATEGORIES:
            continue
        if r.get("pathogen_target") not in CUTOFFS:
            continue  # a new virus: test_every_virus_is_catalogued reports it
        cuts = CUTOFFS[r["pathogen_target"]]
        # The level is published to two decimals; as in the contract rule, a category fits if it matches the
        # cut-offs at 0.005 below or above the published value.
        expected = {
            next((c for c, top in zip(CATEGORIES, cuts, strict=False) if v <= top), "Very High")
            for v in (wval - 0.005, wval + 0.005)
        }
        assert category in expected, r


def test_latest_michigan_sars_cov_2_level_two_ways(live):
    """Its own query, so the shared fixture's row limit can't leave Michigan SARS-CoV-2 out."""
    cat, con, sem, _rows, _ = live
    query = (
        "SELECT * WHERE state_territory = 'Michigan' AND pathogen_target = 'SARS-CoV-2' "
        "AND site_wval IS NOT NULL ORDER BY week_end DESC LIMIT 50"
    )
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$query": query}))
    mi = [r for r in rows if _number(r, "site_wval") is not None]
    assert mi, "CDC's table has no Michigan SARS-CoV-2 row with an activity level"
    latest = max(mi, key=lambda r: r["week_end"])
    value = _live.duckdb_metric(
        con,
        sem,
        rows,
        "site_wastewater_viral_activity_level",
        {"pathogen_target": "SARS-CoV-2", "site": latest["site"], "week_end": latest["week_end"][:10]},
    )
    assert value == float(latest["site_wval"])
