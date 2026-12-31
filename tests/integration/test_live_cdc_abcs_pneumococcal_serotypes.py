"""Live contract test for cdc_abcs_pneumococcal_serotypes (ABCs pneumococcal cases by serotype, data.cdc.gov qvzb-qs6p)."""

from __future__ import annotations

import pytest

from tests.integration import _live

DS = "cdc_abcs_pneumococcal_serotypes"
pytestmark = pytest.mark.network


def test_contract_structure_and_the_facts_it_quotes():
    cat, con, _sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$limit": "50000"}))
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])
    assert "All_Sites" in meta["description"]
    assert "Zero cell rows were not included" in str(meta["metadata"])
    assert len(rows) < 50000  # the whole table came in one page
    totals: dict[tuple[str, str, str], int] = {}
    for r in rows:
        n = int(r["frequency_count"])
        assert n >= 1
        key = (r["year"], r["age_group_years"], r["ipd_serotype"])
        totals[key] = totals.get(key, 0) + (n if r["site"] == "All_Sites" else -n)
    assert set(totals.values()) == {0}
