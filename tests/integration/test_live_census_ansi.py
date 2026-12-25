"""Live contract tests for the Census 2020 ANSI place-code lists (www2.census.gov).

Fetches each pipe-delimited file at test time, writes nothing to disk, and checks the contract's
structural facts: declared columns still served, one row count as last read, Michigan and Georgia named.
"""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

pytestmark = pytest.mark.network

LISTS = (
    ("census_ansi_state", 57),
    ("census_ansi_county", 3235),
    ("census_ansi_place", 32188),
)


def _records(ds: str) -> tuple[list[str], list[dict[str, Any]]]:
    cat, _con, _sem = _live.load(ds)
    entry = load_registry().get(ds).entry
    cfg = entry.source.config()
    assert isinstance(cfg, HttpsFileConfig) and cfg.delimiter == "|"
    header, records, _prov = read_records(entry, cfg, _live.get_bytes(cat, cat["source"]["api_url"]))
    return header, [dict(r) for r in records]


@pytest.mark.parametrize(("ds", "n"), LISTS)
def test_ansi_list_still_matches_its_contract(ds: str, n: int) -> None:
    header, records = _records(ds)
    _cat, con, _sem = _live.load(ds)
    # read_records returns publisher columns; the crawl adds document_* after the fetch.
    added = {"document_url", "document_sha256", "document_retrieved_at"}
    stub = [{**r, **dict.fromkeys(added, "x")} for r in records[:200]]
    _live.check_structure(con, stub, set(header) | added)
    assert len(records) == n


def test_state_list_names_michigan_and_georgia() -> None:
    _header, records = _records("census_ansi_state")
    by_postal = {r["STATE"]: r for r in records}
    assert by_postal["MI"]["STATE_NAME"] == "Michigan" and by_postal["MI"]["STATEFP"] == "26"
    assert by_postal["GA"]["STATE_NAME"] == "Georgia" and by_postal["GA"]["STATEFP"] == "13"
