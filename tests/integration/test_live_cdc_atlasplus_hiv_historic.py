"""Live contract test for cdc_atlasplus_hiv_historic (CDC's AtlasPlus Historical Data Extract CSV, www.cdc.gov).

Fetches the file at test time with the project's own guard, reads it through the adapter from its header on row 21,
writes nothing to disk, and checks the contract's structural facts: the bytes still match the catalog's pin (CDC
says the file is no longer updated), every row is the United States, and the 'Sex' column holds only CDC's gender
identity categories.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

DS = "cdc_atlasplus_hiv_historic"
pytestmark = pytest.mark.network

Live = tuple[list[str], list[dict[str, Any]], str]


@pytest.fixture(scope="module")
def live() -> Live:
    entry = load_registry().get(DS).entry
    cfg = entry.source.config()
    assert isinstance(cfg, HttpsFileConfig)
    got = fetch(entry.source.api_url, allowed_hosts=frozenset({entry.source.host}), timeout=_live.TIMEOUT_S)
    header, records, _prov = read_records(entry, cfg, got.content)
    return header, [dict(r) for r in records], hashlib.sha256(got.content).hexdigest()


def test_the_file_is_the_one_the_catalog_pins(live: Live) -> None:
    cfg = load_registry().get(DS).entry.source.config()
    assert isinstance(cfg, HttpsFileConfig)
    assert live[2] == cfg.expected_sha256


def test_contract_fields_are_served(live: Live) -> None:
    header, records, _sha = live
    _cat, con, _sem = _live.load(DS)
    added = {"document_url", "document_sha256", "document_retrieved_at"}
    # Every record, so the MMP and care rows (far down the file) are checked too.
    stub = [{**r, **dict.fromkeys(added, "x")} for r in records]
    _live.check_structure(con, stub, set(header) | added)


def test_the_rows_are_cdcs_total_and_national(live: Live) -> None:
    _header, records, _sha = live
    assert len(records) == 237_496  # CDC's own 'Total Rows' in the file's summary
    assert {r["Geography"] for r in records} == {"US"}
    assert {r["Year"] for r in records} == {str(y) for y in range(2014, 2025)}


def test_sex_holds_only_gender_identity_categories(live: Live) -> None:
    _header, records, _sha = live
    assert {r["Sex"] for r in records} == {
        "All gender identities", "Man", "Woman", "Transgender woman", "Transgender man",
        "Additional gender identity (AGI)", "Transgender",
    }  # fmt: skip


def test_text_in_place_of_a_number_is_cdcs_one_phrase(live: Live) -> None:
    _header, records, _sha = live
    for col in ("Cases", "Rate per 100000"):
        texts = {r[col] for r in records if not r[col].replace(".", "", 1).isdigit()}
        assert texts == {"Data not available"}, col
