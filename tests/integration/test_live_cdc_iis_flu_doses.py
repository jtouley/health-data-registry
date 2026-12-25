"""Live contract test for cdc_iis_flu_doses (data.cdc.gov ivdz-qhnr). One state's rows."""

from __future__ import annotations

from collections import Counter

import pytest

from tests.integration import _live

DS = "cdc_iis_flu_doses"
KEY = ("current_season", "month", "jurisdiction", "age_group_label")
pytestmark = pytest.mark.network


def test_the_publisher_still_serves_what_the_contract_reads() -> None:
    cat, con, _sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = {"$limit": "5000", "$where": "jurisdiction = 'Michigan'", "$order": ", ".join(KEY)}
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))
    assert 0 < len(rows) < 5000
    numbered = [r for r in rows if _live.plain_number(r.get("estimate", "")) is not None]
    _live.check_structure(con, numbered, [c["fieldName"] for c in meta["columns"]])
    # The column says percent; the values are fractions.
    assert all(0 <= float(r["estimate"]) <= 1 for r in numbered)
    assert max(Counter(tuple(r.get(k) for k in KEY) for r in rows).values()) == 1
