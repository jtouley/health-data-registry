"""Live contract test for cdc_fluvaxview_coverage (FluVaxView, data.cdc.gov vh55-3he6).

The table is large (252,501 rows on 2026-12-02), so these checks read one state's rows, every season and month.
"""

from __future__ import annotations

import re
from collections import Counter

import pytest

from tests.integration import _live

DS = "cdc_fluvaxview_coverage"
LIMIT = 50000
STATE = "Michigan"
CODES = {"NR *", "NR †", "NA", "NR"}
# Kept as published and reported, never read as CDC's mark (contract open question 'Garbled mark').
GARBLED = {"NR â€"}
KEY = ("vaccine", "geography_type", "fips", "year_season", "month", "dimension_type", "dimension")
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def live():
    cat, con, sem = _live.load(DS)
    meta = _live.get_json(cat, f"https://{cat['source']['host']}/api/views/{cat['source']['dataset']}.json")
    query = {"$limit": str(LIMIT), "$where": f"geography = '{STATE}'", "$order": ", ".join(KEY)}
    rows = _live.get_json(cat, _live.with_query(cat["source"]["api_url"], query))
    assert len(rows) < LIMIT, (
        "one state's rows outgrew one page; page through them before trusting these checks"
    )
    return cat, con, sem, rows, meta


def test_contract_structure(live):
    _cat, con, _sem, rows, meta = live
    # The estimate field holds a number or CDC's code (estimate_flag reads the codes); structure is checked on the
    # rows with a number, and the codes in the next test.
    numbered = [r for r in rows if _live.plain_number(r.get("coverage_estimate", "")) is not None]
    _live.check_structure(con, numbered, [c["fieldName"] for c in meta["columns"]])


def test_every_estimate_is_a_number_or_a_listed_code(live):
    *_, rows, _meta = live
    texts = {str(r.get("coverage_estimate", "")).strip() for r in rows}
    codes = {t for t in texts if _live.plain_number(t) is None}
    assert codes <= CODES | {g.strip() for g in GARBLED} | {""}, codes - CODES
    assert all(0 <= _live.plain_number(t) <= 100 for t in texts if _live.plain_number(t) is not None)


def test_vaccines_and_place_types_are_the_listed_ones(live):
    cat, _con, _sem, rows, _ = live
    assert {r.get("vaccine") for r in rows} <= set(cat["conditions"]["labels"])
    assert {r.get("geography_type") for r in rows} <= {
        "HHS Regions/National",
        "States/Local Areas",
        "Counties",
    }


def test_intervals_are_lower_to_upper_text_or_a_code(live):
    *_, rows, _meta = live
    form = re.compile(r"-?\d+(\.\d+)? to -?\d+(\.\d+)?( ‡)?")
    odd = {r["_95_ci"] for r in rows if r.get("_95_ci") and not form.fullmatch(r["_95_ci"].strip())}
    # Anything else is a mark garbled at CDC ('â€¡'), kept as published (contract open question 'Garbled mark').
    rest = {o.strip() for o in odd} - {"NR *", "NR †"}
    assert all("â€" in o for o in rest), rest


def test_sample_size_and_month_are_whole_numbers(live):
    # Staging casts both to integers, so a code such as 'NR' here would stop the build: CDC writes none today
    # (sample size is empty on some rows, month never).
    *_, rows, _meta = live
    assert all(re.fullmatch(r"\d+", str(r.get("month", ""))) for r in rows)
    sizes = {str(r.get("population_sample_size", "")).strip() for r in rows}
    assert all(re.fullmatch(r"\d+", s) for s in sizes - {""}), sizes


def test_the_greater_than_age_labels_are_2023_24_only(live):
    # The catalog caveat says the 'Greater than' labels stand in for three '>=' groups in 2023-24 only, so the
    # series for those groups have no 2023-24 row (contract open question 'Age groups').
    *_, rows, _meta = live
    greater = {"Greater than 6 Months flu", "Greater than 18 Years flu", "Greater 65"}
    seasons = {r.get("year_season") for r in rows if r.get("dimension") in greater}
    assert seasons <= {"2023-24"}, seasons


def test_one_row_per_cell(live):
    *_, rows, _meta = live
    keys = Counter(tuple(r.get(k) for k in KEY) for r in rows)
    assert max(keys.values()) == 1


def test_licence_and_footnotes_are_as_the_contract_records(live):
    _cat, con, _sem, _rows, meta = live
    # No licence named: the catalog's public-domain reading (17 USC 105) is the contract's open question; a licence
    # appearing here is news for the maintainer.
    assert meta.get("license") is None
    key = next(p["value"] for p in _live.schema(con)["customProperties"] if p["property"] == "footnoteKey")
    assert meta["metadata"]["custom_fields"]["Data Quality"]["Footnotes"].strip() == key


def test_latest_end_of_season_estimate_two_ways(live):
    _cat, con, sem, rows, _ = live
    may = [
        r for r in rows
        if r.get("vaccine") == "Seasonal Influenza" and r.get("month") == "5" and r.get("dimension") == ">=6 Months"
        and r.get("dimension_type") == "Age" and _live.plain_number(r.get("coverage_estimate", "")) is not None
    ]  # fmt: skip
    assert may, f"no end-of-season estimate for {STATE}"
    last = max(may, key=lambda r: r["year_season"])
    got = _live.duckdb_metric(
        con,
        sem,
        rows,
        "flu_vaccination_coverage",
        {
            "vaccine": "Seasonal Influenza",
            "geography_type": last["geography_type"],
            "fips": last["fips"],
            "year_season": last["year_season"],
            "through_month": 5,
            "dimension_type": "Age",
            "dimension": ">=6 Months",
        },
    )
    assert got == float(last["coverage_estimate"])
