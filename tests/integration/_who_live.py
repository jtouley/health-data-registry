"""Shared live contract check for the WHO GHO indicator sources. WHO data is never stored: a small slice is
fetched at test time and kept in memory."""

from __future__ import annotations

from tests.integration import _live


def check(dataset_id: str) -> None:
    """Recent years for a few countries: every declared field is served, one row per place and year, only the
    catalogued indicator, the metric reads the latest value as published, and bounds hold it where given."""
    cat, con, sem = _live.load(dataset_id)
    flt = "SpatialDim in ('IND','KEN','NGA','PHL','ZAF') and TimeDim ge 2018"
    body = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$filter": flt}))
    rows = body["value"]
    assert rows and "@odata.nextLink" not in body
    _live.check_structure(con, rows, set().union(*(r.keys() for r in rows)))
    assert {r["IndicatorCode"] for r in rows} == {cat["source"]["dataset"]}
    keys = [(r["SpatialDim"], r["TimeDim"], r.get("Dim1")) for r in rows]
    assert len(set(keys)) == len(keys), "more than one row per place and year"
    given = [r for r in rows if r["NumericValue"] is not None]
    assert given, "no value for any of the places asked"
    latest = max(given, key=lambda r: (r["TimeDim"], r["SpatialDim"]))
    metric = sem["series"][0]["metric"]
    where = {"spatial_dim": latest["SpatialDim"], "time_dim": latest["TimeDim"]}
    assert _live.duckdb_metric(con, sem, rows, metric, where) == float(latest["NumericValue"])
    if latest.get("Low") is not None and latest.get("High") is not None:
        assert latest["Low"] <= latest["NumericValue"] <= latest["High"]
