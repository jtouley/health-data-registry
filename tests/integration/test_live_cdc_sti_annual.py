"""Live contract test for cdc_sti_annual (STI Surveillance, 2024 provisional data files, www.cdc.gov).

Fetches the zip at test time with the project's own guard, reads its one catalogued member through the adapter,
writes nothing to disk, and checks the contract's structural facts: the declared columns, one row per infection
and year, the three infections, and '2024*' as the only marked (provisional) year, the footer rows left out.
"""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

DS = "cdc_sti_annual"
pytestmark = pytest.mark.network

Live = tuple[list[str], list[dict[str, Any]]]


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


def test_one_row_per_infection_and_year_with_only_2024_marked(live: Live) -> None:
    _header, records = live
    keys = [(r["STI"], r["Year"]) for r in records]
    assert len(keys) == len(set(keys)) == 30
    assert {r["STI"] for r in records} == {"Chlamydia", "Gonorrhea", "Total syphilis"}
    assert {r["Year"] for r in records if not r["Year"].isdigit()} == {"2024*"}
    assert all(r["Cases"].isdigit() for r in records)  # the footer note never reads as a row
