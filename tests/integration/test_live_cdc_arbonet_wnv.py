"""Live contract test for cdc_arbonet_wnv (ArboNET West Nile virus cases by state and year, www.cdc.gov).

Fetches the CSV at test time with the project's own guard, reads it through the adapter, writes nothing to disk,
and checks the contract's structural facts: the declared columns, the two types of case, one row per type, year
and state, years as four digits or CDC's one cumulative period, neuroinvasive never above all cases, and each
cumulative row equal to its yearly rows.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

DS = "cdc_arbonet_wnv"
pytestmark = pytest.mark.network

Live = tuple[list[str], list[dict[str, Any]]]
ALL, NEURO = "All disease cases", "Neuroinvasive disease cases"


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
    added = {"document_url", "document_sha256", "document_retrieved_at"}  # the adapter's, not the publisher's
    stub = [{**r, **dict.fromkeys(added, "x")} for r in records]
    _live.check_structure(con, stub, set(header) | added)


def test_the_layout_the_contract_reads(live: Live) -> None:
    _header, records = live
    keys = [(r["Type"], r["Year"], r["State"]) for r in records]
    assert len(keys) == len(set(keys))
    assert {r["Type"] for r in records} == {ALL, NEURO}
    assert all(re.fullmatch(r"[0-9]{4}(-[0-9]{4})?", r["Year"]) for r in records)
    assert len({r["Year"] for r in records if "-" in r["Year"]}) == 1  # one cumulative period
    assert all(r["Reported Cases"].isdigit() and int(r["Reported Cases"]) >= 1 for r in records)


def test_neuroinvasive_is_part_of_all_cases_and_the_period_totals_its_years(live: Live) -> None:
    _header, records = live
    count = {(r["Type"], r["Year"], r["State"]): int(r["Reported Cases"]) for r in records}
    for (t, y, s), n in count.items():
        if t == NEURO:
            every = count.get((ALL, y, s))
            assert every is not None, f"a neuroinvasive row with no all-cases row: {(y, s)}"
            assert n <= every, (y, s)
    years: dict[tuple[str, str], int] = defaultdict(int)
    for (t, y, s), n in count.items():
        if "-" not in y:
            years[(t, s)] += n
    for (t, y, s), n in count.items():
        if "-" in y:
            assert years[(t, s)] == n, (t, s)
