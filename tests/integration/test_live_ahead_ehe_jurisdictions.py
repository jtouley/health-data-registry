"""Live contract test for ahead_ehe_jurisdictions (AHEAD's 'Download All Data' workbook, Jurisdiction totals sheet).

Fetches the workbook at test time with the project's own guard (HTTPS, the catalogued host only), reads it through
the catalog's https_file config, keeps it in memory and writes nothing. Checks the contract's structural facts: the
declared columns, the footer length the catalog skips (every indicator-year still has every place), one row per
state, county, year and indicator, the 50 county names the contract lists (each in one state), the indicator and
denominator labels, incidence rounding (note XII.b), and the PrEP and other shares as count / denominator
(note XIV.d).
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

DS = "ahead_ehe_jurisdictions"
pytestmark = pytest.mark.network

Live = tuple[list[str], list[dict[str, Any]]]


def _num(v: Any) -> float | None:
    return None if v in (None, "") else float(v)


@pytest.fixture(scope="module")
def live() -> Live:
    entry = load_registry().get(DS).entry
    cfg = entry.source.config()
    assert isinstance(cfg, HttpsFileConfig)
    got = fetch(entry.source.api_url, allowed_hosts=frozenset({entry.source.host}), timeout=_live.TIMEOUT_S)
    header, records, _prov = read_records(entry, cfg, got.content)
    return header, [dict(r) for r in records]


def test_contract_fields_are_served(live: Live) -> None:
    header, records = live
    _cat, con, _sem = _live.load(DS)
    added = {"document_url", "document_sha256", "document_retrieved_at"}  # the adapter's, not AHEAD's
    stub = [{**r, **dict.fromkeys(added, "x")} for r in records]
    _live.check_structure(con, stub, set(header) | added)


def test_the_footer_skip_ends_exactly_at_the_data(live: Live) -> None:
    """A note row read as data would have no year; a data row cut off would leave an indicator-year short."""
    _header, records = live
    assert all(r.get("year") not in (None, "") for r in records), "a note row was read as data"
    places = {(r["state"], r["county"]) for r in records}
    per = Counter((r["year"], r["indicator"]) for r in records)
    assert per and set(per.values()) == {len(places)}, (
        "an indicator-year is missing places: check skip_footer_rows"
    )
    assert len(places) == 50, "AHEAD's EHE counties changed: update the catalog's grain and caveats"
    assert ("Michigan", "Wayne County") in places


def test_one_row_per_county_year_and_indicator(live: Live) -> None:
    _header, records = live
    keys = [(r["state"], r["county"], r["year"], r["indicator"]) for r in records]
    assert len(keys) == len(set(keys))


def test_the_county_names_are_the_contracts_and_each_is_in_one_state(live: Live) -> None:
    """The county enum decides which questions read this source live, so it must be the sheet's names exactly."""
    _header, records = live
    _cat, con, _sem = _live.load(DS)
    enums = {p["name"]: {e["value"] for e in p.get("enum", [])} for p in _live.properties(con)}
    assert {r["county"] for r in records} == enums["county"]
    states = {(r["state"], r["county"]) for r in records}
    assert len({c for _s, c in states}) == len(states), "a county name is in two states"


def test_labels_are_the_contracts(live: Live) -> None:
    _header, records = live
    _cat, con, _sem = _live.load(DS)
    enums = {p["name"]: {e["value"] for e in p.get("enum", [])} for p in _live.properties(con)}
    assert {r["indicator"] for r in records} <= enums["indicator"]
    assert {r["metric"] for r in records} <= enums["counted"]
    assert {r["population_description"] for r in records if r["population_description"]} <= enums[
        "denominator_description"
    ]


def test_incidence_is_rounded_and_shares_match_their_counts(live: Live) -> None:
    _header, records = live
    for r in records:
        n, d, pct = _num(r["count"]), _num(r["population"]), _num(r["percentage"])
        if r["indicator"] == "Incidence" and n is not None:
            assert n % (100 if n > 1000 else 10) == 0, r
        if r["indicator"] in ("PrEP coverage", "Linkage to care", "Viral suppression") and pct is not None:
            assert n is not None and d, r
            assert abs(pct - 100.0 * n / d) <= 0.06, r


@pytest.mark.parametrize(
    ("metric", "indicator"),
    [("viral_suppression", "Viral suppression"), ("prep_coverage", "PrEP coverage")],
)
def test_wayne_countys_latest_share_two_ways(live: Live, metric: str, indicator: str) -> None:
    _header, records = live
    _cat, con, sem = _live.load(DS)
    mine = [
        r
        for r in records
        if r["county"] == "Wayne County" and r["indicator"] == indicator and r["percentage"] not in (None, "")
    ]
    assert mine, f"no {indicator} for Wayne County"
    latest = max(mine, key=lambda r: int(r["year"]))
    sql = _live.duckdb_metric(
        con, sem, records, metric, {"county": "Wayne County", "year": int(latest["year"])}
    )
    assert sql == float(latest["percentage"])
