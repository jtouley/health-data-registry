"""Live contract test for cdc_covid_variants (CDC SARS-CoV-2 variant proportions, data.cdc.gov jr58-6ysp)."""

from __future__ import annotations

import datetime as dt

import pytest

from tests.integration import _live

DS = "cdc_covid_variants"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    rows = _live.get_json(
        cat,
        _live.with_query(
            cat["source"]["api_url"],
            {"$query": "SELECT * ORDER BY creation_date DESC, week_ending DESC, usa_or_hhsregion LIMIT 200"},
        ),
    )
    return cat, con, sem, rows, meta


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_codebook_facts_the_contract_quotes_still_hold(live):
    """The place, kind-of-estimate, period-length and flag wording are the publisher's column descriptions; the
    contract quotes them, and its rules and series read their values."""
    _cat, _con, _sem, rows, meta = live
    desc = {c["fieldName"]: c.get("description") or "" for c in meta["columns"]}
    assert "HHS regions 1" in desc["usa_or_hhsregion"] and "“USA”" in desc["usa_or_hhsregion"]
    assert "Saturday" in desc["week_ending"]
    # CDC's description closes "weighted with a single quote ('weighted data ("weighted')'), so that kind is
    # matched without its closing mark.
    for kind in ('"empiric"', '"weighted', '"smoothed"'):
        assert kind in desc["modeltype"]
    for length in ('"4_week"', '"weekly"', '"biweekly"'):
        assert length in desc["time_interval"]
    assert "fewer than 10 sequences" in desc["count_lt10"]
    assert meta["license"]["name"] == "Public Domain U.S. Government"
    places = {"USA", *(str(n) for n in range(1, 11))}
    for r in rows:
        assert r["usa_or_hhsregion"] in places
        assert r["modeltype"] in {"empiric", "weighted", "smoothed"}
        assert r["time_interval"] in {"4_week", "biweekly", "weekly"}
        assert r["count_lt10"] in {"0", "0.0", "1", "1.0", "NULL"}
        assert dt.date.fromisoformat(r["week_ending"][:10]).weekday() == 5  # Saturday
        assert -1e-9 <= float(r["share"]) <= 1 + 1e-9


def test_one_share_two_ways(live):
    """A share read through the contract's renaming and casting equals the publisher's own cell."""
    _cat, con, sem, rows, _ = live
    r = rows[0]
    got = _live.duckdb_metric(
        con,
        sem,
        rows,
        "variant_share",
        {
            "region": r["usa_or_hhsregion"],
            "week_ending": r["week_ending"][:10],
            "variant": r["variant"],
            "model_type": r["modeltype"],
            "time_interval": r["time_interval"],
            "release_date": r["creation_date"][:10],
        },
    )
    assert got == float(r["share"])
