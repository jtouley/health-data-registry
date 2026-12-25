"""Live contract checks for the data.cdc.gov tables added together (one parametrised test per check).

Socrata leaves a null field out of a row, so every optional value is read with .get().
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl

import pytest

from tests.integration import _live

pytestmark = pytest.mark.network

# Each source and the column that orders its rows by date.
SOURCES = {
    "cdc_covidnet_clinical": "season",
    "cdc_nhsn_admission_levels": "weekendingdate",
    "cdc_nhsn_nursing_home_resp": "survweekend",
    "cdc_nssp_ed_demographics": "week_end",
    "cdc_nvsn_positivity": "mmwr_week_end",
    "cdc_nwss_h5": "sample_collect_date",
    "cdc_nwss_measles": "sample_collect_date",
    "cdc_nwss_mpox": "sample_collect_date",
    "cdc_rsvnet_clinical": "season",
}


def _catalog(dataset_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    cat, con, _ = _live.load(dataset_id)
    return cat, con


def _query(cat: dict[str, Any], select: str, tail: str) -> list[dict[str, Any]]:
    """One SoQL query on the source's own table, holding any filter the catalog's link declares."""
    base, _, link = cat["source"]["api_url"].partition("?")
    where = dict(parse_qsl(link)).get("$where")
    query = f"{select}{f' WHERE {where}' if where else ''} {tail}"
    return _live.get_json(cat, _live.with_query(base, {"$query": query}))


@pytest.mark.parametrize("dataset_id", sorted(SOURCES))
def test_contract_structure(dataset_id: str) -> None:
    cat, con = _catalog(dataset_id)
    order = SOURCES[dataset_id]
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    rows = _query(cat, "SELECT *", f"ORDER BY {order} DESC LIMIT 500")
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


@pytest.mark.parametrize("dataset_id", sorted(SOURCES))
def test_the_grain_is_unique(dataset_id: str) -> None:
    cat, con = _catalog(dataset_id)
    key = sorted(
        (p for p in _live.properties(con) if p.get("primaryKey")), key=lambda p: p["primaryKeyPosition"]
    )
    # A table with a column empty on some rows declares no key: every column but the figure tells its rows apart.
    fields = ", ".join(p["name"] for p in key or _live.properties(con)[:-1])
    assert (
        _query(cat, f"SELECT {fields}, count(*) AS n", f"GROUP BY {fields} HAVING count(*) > 1 LIMIT 5") == []
    )
