"""Live contract test for cdc_hiv_surveillance_report (NHSS data release workbook, Table 16, www.cdc.gov).

Fetches the workbook at test time with the project's own guard, reads Table 16 through the adapter (its three-row
header joined, its title's years read), writes nothing to disk, and checks the contract's structural facts.
"""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

DS = "cdc_hiv_surveillance_report"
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
    added = {"document_url", "document_sha256", "document_retrieved_at", "sheet_row", "diagnosis_year",
             "prevalence_year_end"}  # fmt: skip
    stub = [
        {**r, **dict.fromkeys({"document_url", "document_sha256", "document_retrieved_at"}, "x")}
        for r in records
    ]
    _live.check_structure(con, stub, set(header) | added)


def test_the_rows_are_the_states_dc_territories_and_cdcs_totals(live: Live) -> None:
    _header, records = live
    areas = [r["Area of residence"] for r in records]
    assert len(records) == 62
    assert areas.count("Subtotal") == 2 and areas[-1] == "Total"
    assert {r["diagnosis_year"] for r in records} == {r["prevalence_year_end"] for r in records} == {"2024"}


def test_each_total_column_is_its_two_age_groups(live: Live) -> None:
    _header, records = live
    d = "Diagnosis, 2024a | "
    for r in records:
        parts = [r[f"{d}{g} | No."] for g in ("Persons aged ≥ 13 years", "Children (< 13 years)", "Total")]
        if all(p and p.strip() for p in parts):
            assert int(parts[0]) + int(parts[1]) == int(parts[2]), r["Area of residence"]


def test_the_fetch_is_https_to_the_catalogued_cdc_host() -> None:
    entry = load_registry().get(DS).entry
    assert entry.source.host == "www.cdc.gov"
    assert entry.source.api_url.startswith("https://www.cdc.gov/")


def test_the_territories_are_the_seven_areas_under_cdcs_heading(live: Live) -> None:
    """The mart's place_level reads these seven names as territories or freely associated states (its derivedBy):
    they are the rows CDC prints between its heading and the second Subtotal."""
    _header, records = live
    areas = [r["Area of residence"] for r in records]
    heading = areas.index("U.S. territories and freely associated states")
    second_subtotal = len(areas) - 1 - areas[::-1].index("Subtotal")
    assert areas[heading + 1 : second_subtotal] == [
        "American Samoa", "Guam", "Northern Mariana Islands", "Puerto Rico", "Republic of the Marshall Islands",
        "Republic of Palau", "U.S. Virgin Islands",
    ]  # fmt: skip
