"""Live contract test for cdc_arln_cauris (ARPSP C. Auris, data.cdc.gov mdwz-ar4b).

Checks the structural facts the contract states from the data itself, since the dataset has no column descriptions:
the columns, the one row per drug, year and place, the share as resistant / tested, and the United States row as
the state rows plus the rows with no state. Socrata leaves a null field out of a row, so optional values use .get().
"""

from __future__ import annotations

import pytest

from tests.integration import _live

DS = "cdc_arln_cauris"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$limit": "2000"}))
    return cat, con, sem, rows, meta


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_every_drug_is_in_the_contract(live):
    _cat, con, _sem, rows, _meta = live
    (drug,) = [c for c in con["schema"][0]["properties"] if c["name"] == "drug"]
    assert {r["drug"] for r in rows} <= {e["value"] for e in drug["enum"]}


def test_one_row_per_drug_year_and_place(live):
    _cat, _con, _sem, rows, _meta = live
    keys = [(r["drugid"], r["eventyearid"], r["geographyid"]) for r in rows]
    assert len(keys) == len(set(keys))


def test_the_share_is_resistant_over_tested(live):
    _cat, _con, _sem, rows, _meta = live
    for r in rows:
        n, k, share = (
            int(r["number_of_isolates"]),
            int(r["number_of_resistant_isolates"]),
            float(r["percent_resistant"]),
        )
        assert k <= n and abs(share - k / n) <= 0.0001, r


def test_the_us_row_is_the_states_plus_the_rows_with_no_state(live):
    _cat, _con, _sem, rows, _meta = live
    us: dict[tuple[str, str], int] = {}
    parts: dict[tuple[str, str], int] = {}
    for r in rows:
        key = (r["drug"], r["year"])
        if r.get("state_abbreviation") == "US":
            us[key] = int(r["number_of_isolates"])
        else:
            parts[key] = parts.get(key, 0) + int(r["number_of_isolates"])
    assert us and us == {k: parts.get(k, 0) for k in us}
