"""The live checks shared by CDC's two modelled burden range tables (ahrf-yqdt, sumd-iwm8)."""

from __future__ import annotations

import datetime as dt

from tests.integration import _live


def check_burden_ranges(dataset_id: str) -> None:
    """The contract's columns are served, there is still no point estimate, and every row is one interval."""
    cat, con, _sem = _live.load(dataset_id)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$limit": "5000"}))
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])
    assert {c["fieldName"] for c in meta["columns"]} == {"burden", "season", "date", "low", "high"}
    assert "subject to change" in meta["description"]
    for r in rows:
        assert float(r["low"]) <= float(r["high"])
        assert dt.date.fromisoformat(r["date"][:10]).weekday() == 5  # Saturday
