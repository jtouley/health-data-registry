"""Live contract test for cdc_sti_state_rates (STI Surveillance 2023 data package, stacks.cdc.gov).

Fetches the package at test time with the server's own fetcher, writes nothing to disk, and checks the contract's
structural facts: the pinned package is still served, its four files share one header, every rate is a number or
the one declared code, the code sits exactly where the map category reads 'Unavailable', and one row per cell.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from health_data_registry.adapters import DOCUMENT_FIELDS
from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import CatalogEntry, load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

DS = "cdc_sti_state_rates"
pytestmark = pytest.mark.network
Live = tuple[CatalogEntry, list[str], list[dict[str, Any]]]


@pytest.fixture(scope="module")
def live() -> Live:
    entry = load_registry().get(DS).entry
    cfg = entry.source.config()
    assert isinstance(cfg, HttpsFileConfig)
    got = fetch(entry.source.api_url, allowed_hosts=entry.source.hosts, timeout=_live.TIMEOUT_S)
    assert got.sha256 == cfg.expected_sha256, "the package changed: a maintainer reviews the new one first"
    header, records, _provenance = read_records(entry, cfg, got.content)
    return entry, header, records


def test_contract_fields_are_served(live: Live) -> None:
    _entry, header, records = live
    _cat, con, _sem = _live.load(DS)
    publisher = [p for p in _live.properties(con) if _live.custom(p)["sourceField"] not in DOCUMENT_FIELDS]
    publisher_con = {**con, "schema": [{**_live.schema(con), "properties": publisher}]}
    _live.check_structure(publisher_con, records, header)


def test_conditions_are_the_ones_the_catalog_lists(live: Live) -> None:
    entry, _header, records = live
    assert {r["STI"] for r in records} == set(entry.conditions.labels)


def test_na_is_written_exactly_where_the_category_is_unavailable(live: Live) -> None:
    _entry, _header, records = live
    assert all((r["Rate"] == "NA") == (r["Rate Category"] == "Unavailable") for r in records)
    assert {r["Rate"] for r in records if _live.plain_number(r["Rate"], ",") is None} == {"NA"}


def test_one_row_per_cell(live: Live) -> None:
    _entry, _header, records = live
    keys = Counter((r["STI"], r["Year"], r["State Name"]) for r in records)
    assert len(records) == 2240 and max(keys.values()) == 1
