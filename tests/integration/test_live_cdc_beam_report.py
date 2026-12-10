"""Live contract test for cdc_beam_report (BEAM Dashboard report data, data.cdc.gov jbhn-e8xn).

Socrata leaves a null field out of a row, so every optional value is read with .get() and an empty one is skipped,
as the contract's own rules skip it.
"""

from __future__ import annotations

import pytest

from tests.integration import _live

DS = "cdc_beam_report"
pytestmark = pytest.mark.network
KEY = "year, month, state, source_type, source_site, pathogen, serotype_species"


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = "SELECT * WHERE state IN ('MI', 'OH') ORDER BY year DESC, month DESC LIMIT 500"
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$query": query}))
    return cat, con, sem, rows, meta


def _number(r: dict, field: str) -> float | None:
    v = r.get(field)
    return None if v in (None, "") else float(v)


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_the_licence_and_column_descriptions_the_contract_quotes_still_hold(live):
    _cat, _con, _sem, _rows, meta = live
    assert meta["license"]["name"] == "Public Domain U.S. Government"
    desc = {c["fieldName"]: str(c.get("description") or "").strip() for c in meta["columns"]}
    assert desc["year"] == "Isolation year"
    assert desc["month"] == "Isolation month"
    assert desc["outbreak_associated_isolates"] == "Outbreak-associated isolates"
    assert desc["new_outbreaks_us"] == "Number of unique new multistate outbreaks across the US"


def test_every_pathogen_is_catalogued(live):
    cat, _con, _sem, _rows, _ = live
    query = {"$query": "SELECT pathogen GROUP BY pathogen LIMIT 100"}
    served = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))
    assert {r.get("pathogen") for r in served} <= set(cat["conditions"]["labels"])


def test_the_grain_is_unique(live):
    cat, _con, _sem, _rows, _ = live
    query = {"$query": f"SELECT {KEY}, count(*) AS n GROUP BY {KEY} HAVING count(*) > 1 LIMIT 5"}
    assert _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query)) == []


def test_codebook_facts_hold_on_the_latest_rows(live):
    _cat, _con, _sem, rows, _ = live
    assert rows
    for r in rows:
        assert 1 <= int(r["month"]) <= 12, r
        n = _number(r, "number_of_isolates")
        assert n is not None and n >= 1, r
        for sub in ("outbreak_associated_isolates", "number_of_sequenced_isolates_analyzed_by_narms"):
            v = _number(r, sub)
            assert v is None or v <= n, r


def test_latest_michigan_salmonella_isolates_from_people_two_ways(live):
    _cat, con, sem, rows, _ = live
    mi = [
        r
        for r in rows
        if r["state"] == "MI" and r["pathogen"] == "Salmonella" and r["source_type"] == "Human"
    ]
    year, month = max((int(r["year"]), int(r["month"])) for r in mi)
    want = sum(
        int(float(r["number_of_isolates"])) for r in mi if (int(r["year"]), int(r["month"])) == (year, month)
    )
    got = _live.duckdb_metric(
        con,
        sem,
        rows,
        "isolates",
        {"pathogen": "Salmonella", "source_type": "Human", "state": "MI", "year": year, "month": month},
    )
    assert got == want
