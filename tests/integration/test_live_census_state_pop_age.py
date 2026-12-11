"""Live contract test for census_state_pop_age (Census Vintage 2025 SC-EST2025-ALLDATA6, www2.census.gov).

Fetches the file at test time, writes nothing to disk, and checks the contract's structural facts: the file has the
declared columns and codes, the pivot keeps every value, sex 0 and origin 0 are the totals of their parts, and the
6 race groups add up to each state's total in the county file (census_county_pop).
"""

from __future__ import annotations

import os
import ssl
import urllib.parse
import urllib.request
from collections import Counter

import pytest

from health_data_registry.adapters import https_csv
from health_data_registry.registry import CatalogEntry, load_registry
from tests.integration import _live

DS = "census_state_pop_age"
pytestmark = pytest.mark.network


def _get(entry: CatalogEntry) -> bytes:
    url = entry.source.api_url
    parts = urllib.parse.urlsplit(url)
    assert parts.scheme == "https" and parts.hostname == entry.source.host
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    req = urllib.request.Request(url, headers={"User-Agent": "health-data-registry-tests"})  # noqa: S310
    with urllib.request.urlopen(req, timeout=_live.TIMEOUT_S, context=ctx) as resp:  # noqa: S310
        body: bytes = resp.read()
    return body


@pytest.fixture(scope="module")
def live() -> tuple[CatalogEntry, bytes]:
    entry = load_registry().get(DS).entry
    return entry, _get(entry)


def test_contract_fields_are_served(live: tuple[CatalogEntry, bytes]) -> None:
    entry, content = live
    _cat, con, _sem = _live.load(DS)
    records = https_csv.records(entry, content)
    _live.check_structure(con, records[:500], set(records[0]))


def test_the_codes_are_the_file_layouts(live: tuple[CatalogEntry, bytes]) -> None:
    entry, content = live
    _header, rows = https_csv.read_rows(entry, content)
    assert {r["SUMLEV"] for r in rows} == {"040"}
    assert {r["SEX"] for r in rows} == {"0", "1", "2"}
    assert {r["ORIGIN"] for r in rows} == {"0", "1", "2"}
    assert {r["RACE"] for r in rows} == {"1", "2", "3", "4", "5", "6"}
    assert {int(r["AGE"]) for r in rows} == set(range(86))
    assert len({r["STATE"] for r in rows}) == 51  # 50 states and DC; no Puerto Rico in this file


def test_pivot_keeps_every_value(live: tuple[CatalogEntry, bytes]) -> None:
    entry, content = live
    header, rows = https_csv.read_rows(entry, content)
    years = [c[len("POPESTIMATE") :] for c in header if c.startswith("POPESTIMATE")]
    assert years == ["2020", "2021", "2022", "2023", "2024", "2025"]
    records = https_csv.records(entry, content)
    assert len(records) == len(rows) * len(years)
    wide = sorted(r[f"POPESTIMATE{y}"] for r in rows for y in years)
    assert sorted(r["POPESTIMATE"] for r in records) == wide


def test_totals_add_up_and_races_make_the_state_total(live: tuple[CatalogEntry, bytes]) -> None:
    entry, content = live
    _header, rows = https_csv.read_rows(entry, content)
    by_sex: Counter[tuple[str, str, str, str, str]] = Counter()
    by_origin: Counter[tuple[str, str, str, str, str]] = Counter()
    state: Counter[str] = Counter()
    for r in rows:
        v = int(r["POPESTIMATE2025"])
        cell = (r["STATE"], r["RACE"], r["AGE"])
        by_sex[(*cell, r["ORIGIN"], "total" if r["SEX"] == "0" else "parts")] += v
        by_origin[(*cell, r["SEX"], "total" if r["ORIGIN"] == "0" else "parts")] += v
        if r["SEX"] == "0" and r["ORIGIN"] == "0":
            state[r["STATE"]] += v
    for counts in (by_sex, by_origin):
        assert all(counts[(*k[:4], "parts")] == v for k, v in counts.items() if k[4] == "total")
    county = load_registry().get("census_county_pop").entry
    published = {
        r["STATE"]: int(r["POPESTIMATE"])
        for r in https_csv.records(county, _get(county))
        if r["SUMLEV"] == "040" and r["YEAR"] == "2025"
    }
    assert dict(state) == published
