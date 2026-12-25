"""Live contract test for mdhhs_sti_county (MDHHS STI trend tables, vitalstats.michigan.gov).

Reads the four pages a Wayne County vs Michigan question needs (cases and rates for each place), at least 10 seconds
apart as the government-host access policy requires, with the project's own guard and honest user agent. Nothing is
written to disk: michigan.gov's terms forbid copying, so the pages and the rows built from them live in memory only,
for this test. It checks the catalog's layout (table, sections, heading, year columns, the rate separator) and runs
the source's own models and quality rules over the rows in memory, as a clinician's live read does.
"""

from __future__ import annotations

import time
from typing import Any

import duckdb
import pytest

from health_data_registry.adapters import pages
from health_data_registry.fetch import fetch
from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.registry import load_registry
from health_data_registry.store import RawFetch
from tests.integration import _live

DS = "mdhhs_sti_county"
PACE_S = 10.0  # the government-host access policy's minimum (crawl.MIN_INTERVAL_S); never shorter
pytestmark = pytest.mark.network

Read = tuple[list[dict[str, Any]], list[RawFetch]]


@pytest.fixture(scope="module")
def live() -> Read:
    ds = load_registry().get(DS)
    host = ds.entry.source.host
    fetched: list[RawFetch] = []
    last = [0.0]

    def get(url: str) -> RawFetch:
        wait = PACE_S - (time.monotonic() - last[0])
        if fetched and wait > 0:
            time.sleep(wait)
        got = fetch(url, allowed_hosts=frozenset({host}), timeout=_live.TIMEOUT_S)
        last[0] = time.monotonic()
        raw = RawFetch(url=url, content=got.content, sha256=got.sha256, retrieved_at=got.retrieved_at)
        fetched.append(raw)
        return raw

    # Michigan and Wayne County (a place is its kind and its code together), both statistics: 4 pages
    scope = {"area_type": frozenset({"S", "C"}), "area_code": frozenset({"0", "82"})}
    records = [
        {k: (None if v is None else str(v)) for k, v in r.items()}
        for page in pages(ds.entry, get, scope=scope, live=True)
        for r in page.records
    ]
    return records, fetched


def test_only_the_pages_the_question_needs_are_read(live: Read) -> None:
    _records, fetched = live
    assert len(fetched) == 4
    assert all(
        f.url.startswith("https://vitalstats.michigan.gov/osr/std/STDMasterTrends.asp?") for f in fetched
    )


def test_the_layout_is_the_one_the_catalog_describes(live: Read) -> None:
    records, _fetched = live
    assert {r["area_name"] for r in records} == {"Michigan", "Wayne County, Michigan"}
    sections = {r["section"].split(" Cases")[0] for r in records}
    assert sections == {
        f"{w} of {i}"
        for w in ("Number", "Rate")
        for i in ("Chlamydia", "Gonorrhea", "Primary & Secondary Syphilis", "All Syphilis")
    }
    years = {str(y) for y in range(2001, 2025)}
    assert all(years <= set(r) for r in records)
    rate_cells = [r[y] for r in records if r["statistic"] == "R" and r["Gender"] for y in years]
    printed = [c for c in rate_cells if c and c.strip() not in ("*", "-")]
    assert printed and all(c.count("�") == 1 for c in printed)  # the rate, the separator, the margin


def test_the_models_and_rules_run_in_memory_and_keep_every_row(live: Read) -> None:
    records, fetched = live
    ds = load_registry().get(DS)
    con = duckdb.connect(":memory:")
    staged = load_live(
        con, ds, records, provenance=LiveProvenance("live-test", tuple(f.sha256 for f in fetched))
    )
    q = staged.quality
    assert not q.rule_errors and not q.never_ran
    failed = [r for r in q.results if r.get("status") not in ("pass", "warn")]
    assert failed == []  # every rule of the contract held on MDHHS's own pages
    rows = con.execute(f'SELECT count(*), count(DISTINCT place_key) FROM "{DS}"').fetchone()
    assert rows == (len(records) * 24, 2)
    wayne = con.execute(
        f"""SELECT value FROM "{DS}" WHERE place_key = 'US-26163' AND infection = 'Chlamydia'
            AND measure = 'cases' AND sex = 'Total' AND year = 2024"""
    ).fetchone()
    assert wayne is not None and wayne[0] is not None and wayne[0] > 0
