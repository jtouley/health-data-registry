"""Live contract test for cdc_outpatient_antibiotic_rx (ARPSP IQVIA Antibiotic Use, data.cdc.gov 533q-q3rp).

The data come from IQVIA's commercial data and are never stored: this reads them in memory and writes nothing.
The dataset has no column descriptions, so this checks the structural facts the contract states from CDC's methods
PDF and the data: the columns, one row per class, year, place, age group and sex, the four state classes, the
national classes adding up to all classes within whole-number rounding, and the state rate read two ways. Socrata
leaves an empty field out of a row, so the rate is read with .get().
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration import _live

DS = "cdc_outpatient_antibiotic_rx"
pytestmark = pytest.mark.network
STATE_CLASSES = {"All classes", "Penicillins", "Macrolides", "Cephalosporins", "Fluoroquinolones"}


@pytest.fixture(scope="module")
def cdc_table() -> Any:
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], {"$limit": "5000"}))
    assert len(rows) < 5000, "the test read spans more than one page"
    return cat, con, sem, rows, meta


def test_contract_structure(cdc_table: Any) -> None:
    _cat, con, _sem, rows, meta = cdc_table
    _live.check_structure(con, rows, [c["fieldName"] for c in meta["columns"]])


def test_every_class_age_and_sex_is_in_the_contract(cdc_table: Any) -> None:
    _cat, con, _sem, rows, _meta = cdc_table
    enums = {c["name"]: {e["value"] for e in c.get("enum", [])} for c in _live.properties(con)}
    assert {r["antibiotic_class"] for r in rows} <= enums["antibiotic_class"]
    assert {r["age"] for r in rows} <= enums["age"]
    assert {r["sex"] for r in rows} <= enums["sex"]


def test_one_row_per_class_year_place_age_and_sex(cdc_table: Any) -> None:
    _cat, _con, _sem, rows, _meta = cdc_table
    keys = [(r["antibiotic_class"], r["year"], r["location"], r["age"], r["sex"]) for r in rows]
    assert len(keys) == len(set(keys))


def test_states_have_four_classes_all_ages_and_both_sexes_only(cdc_table: Any) -> None:
    """The codebook's four state classes; all ages and both sexes only is what the caveats say (a tripwire)."""
    _cat, _con, _sem, rows, _meta = cdc_table
    states = [r for r in rows if r["location"] != "National"]
    assert states and {r["antibiotic_class"] for r in states} <= STATE_CLASSES
    assert {(r["age"], r["sex"]) for r in states} == {("All ages", "All Sexes (total)")}
    assert len({r["location"] for r in states}) == 51, "CDC's states changed: update the catalog's geography"


def test_national_classes_add_up_to_all_classes_within_rounding(cdc_table: Any) -> None:
    _cat, _con, _sem, rows, _meta = cdc_table
    cells: dict[tuple[str, str, str], dict[str, float]] = {}
    for r in rows:
        if r["location"] == "National" and r.get("rate") is not None:
            cells.setdefault((r["year"], r["age"], r["sex"]), {})[r["antibiotic_class"]] = float(r["rate"])
    full = {k: v for k, v in cells.items() if len(v) == 11 and "All classes" in v}
    assert full
    for key, v in full.items():
        parts = sum(x for c, x in v.items() if c != "All classes")
        assert abs(parts - v["All classes"]) <= 6, key


@pytest.mark.parametrize("place", ["Michigan", "Mississippi", "National"])
def test_latest_all_classes_rate_two_ways(cdc_table: Any, place: str) -> None:
    _cat, con, sem, rows, _meta = cdc_table
    mine = [
        r
        for r in rows
        if r["location"] == place
        and r["antibiotic_class"] == "All classes"
        and r["age"] == "All ages"
        and r["sex"] == "All Sexes (total)"
        and r.get("rate") is not None
    ]
    assert mine, f"no all-classes rate for {place}"
    latest = max(mine, key=lambda r: int(r["year"]))
    loop = float(latest["rate"])
    assert loop >= 0 and loop == int(loop), "CDC's rates were whole numbers: update the contract"
    sql = _live.duckdb_metric(
        con, sem, rows, "outpatient_antibiotic_rx_rate", {"location": place, "year": int(latest["year"])}
    )
    assert sql == loop
