"""Live contract test for cdc_sti_annual (STI Surveillance, 2024 provisional data files, www.cdc.gov).

Fetches the zip at test time with the project's own guard, reads its six catalogued members through the adapter,
writes nothing to disk, and checks the contract's structural facts: the declared columns, one row per file,
infection, year, sex and stage, each file's own labels, and '2024*' as the only marked (provisional) year, the
footer rows left out.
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
    added = {"document_url", "document_sha256", "document_retrieved_at", "data_file"}  # the adapter's
    stub = [{**r, **dict.fromkeys(added, "x")} for r in records]
    _live.check_structure(con, stub, set(header) | added)


def _file(records: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [r for r in records if r["data_file"] == f"Public Spreadsheets/{name} (US 2015-2024).xlsx"]


def test_one_row_per_infection_and_year_with_only_2024_marked(live: Live) -> None:
    _header, records = live
    cases = _file(records, "STI - Cases by Year")
    keys = [(r["STI"], r["Year"]) for r in cases]
    assert len(keys) == len(set(keys)) == 30
    assert {r["STI"] for r in cases} == {"Chlamydia", "Gonorrhea", "Total syphilis"}
    assert {r["Year"] for r in records if not r["Year"].isdigit()} == {"2024*"}
    assert all(r["Cases"].isdigit() for r in cases)  # the footer note never reads as a row
    assert len(records) == 180


@pytest.mark.parametrize(
    ("name", "sti"),
    [("CT - Rates by Sex", "Chlamydia"), ("GC - Rates by Sex", "Gonorrhea"),
     ("PS Syphilis - Rates by Sex", "Primary and secondary syphilis")],
)  # fmt: skip
def test_each_rate_file_is_one_infection_by_year_and_sex(live: Live, name: str, sti: str) -> None:
    rows = _file(live[1], name)
    assert len({(r["Year"], r["Sex"]) for r in rows}) == len(rows) == 30
    assert {r["STI"] for r in rows} == {sti} and {r["Sex"] for r in rows} == {"Men", "Women", "Total"}
    assert all(float(r["Rate"]) >= 0 for r in rows)


@pytest.mark.parametrize(("name", "sex"), [("Syphilis - Cases Women by Stage and Year", "Female"),
                                           ("Syphilis - Cases Men by Stage and Year", "Male")])  # fmt: skip
def test_each_stage_file_is_one_sex_by_year_and_stage(live: Live, name: str, sex: str) -> None:
    rows = _file(live[1], name)
    assert len({(r["Year"], r["Syphilis Stage"]) for r in rows}) == len(rows) == 30
    assert {r["Sex"] for r in rows} == {sex} and "STI" not in rows[0]
    assert {r["Syphilis Stage"] for r in rows} == {
        "Primary and secondary", "Early non-primary non-secondary", "Unknown duration or late"
    }  # fmt: skip
    assert all(r["Cases"].isdigit() for r in rows)
