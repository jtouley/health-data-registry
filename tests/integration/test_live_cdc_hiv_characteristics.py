"""Live contract test for cdc_hiv_diagnoses_characteristics and cdc_hiv_prevalence_characteristics (NHSS data release
workbook, Tables 1a and 12a, www.cdc.gov).

Fetches the workbook at test time with the project's own guard, reads each table through the adapter (its two-row
header joined, its headings kept as metadata, its title's place read), writes nothing to disk, and checks the
contracts' structural facts: the five years, the sections, the Total printed last and the regions adding up to it.
"""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from health_data_registry.adapters.https_file import read_records
from health_data_registry.fetch import fetch
from health_data_registry.live import LiveProvenance, load_live
from health_data_registry.registry import load_registry
from health_data_registry.source_config import HttpsFileConfig
from tests.integration import _live

TABLES = {"cdc_hiv_diagnoses_characteristics": "Total", "cdc_hiv_prevalence_characteristics": "Totalk"}
YEARS = ["2020 (COVID-19 pandemic)a", "2021", "2022", "2023", "2024"]
pytestmark = pytest.mark.network

Live = dict[str, tuple[list[str], list[dict[str, Any]]]]


@pytest.fixture(scope="module")
def hiv_characteristics_live() -> Live:
    out: Live = {}
    content: bytes | None = None
    for ds in TABLES:
        entry = load_registry().get(ds).entry
        cfg = entry.source.config()
        assert isinstance(cfg, HttpsFileConfig)
        if content is None:  # both tables are sheets of one workbook
            allowed = frozenset({entry.source.host})
            content = fetch(entry.source.api_url, allowed_hosts=allowed, timeout=_live.TIMEOUT_S).content
        header, records, _prov = read_records(entry, cfg, content)
        out[ds] = (header, [dict(r) for r in records])
    return out


@pytest.mark.parametrize("ds", list(TABLES))
def test_the_contract_stages_the_live_sheet_and_every_rule_holds(
    hiv_characteristics_live: Live, ds: str
) -> None:
    """Staged in memory through the contract (the wide_to_long pivot included), as the lake would stage it."""
    _header, records = hiv_characteristics_live[ds]
    doc = {"document_url": "live-test", "document_sha256": "0" * 64,
           "document_retrieved_at": "2026-12-12T00:00:00+00:00"}  # fmt: skip
    con = duckdb.connect(":memory:")
    staged = load_live(
        con,
        load_registry().get(ds),
        [{**r, **doc} for r in records],
        provenance=LiveProvenance("live-test", ("0" * 64,)),
    )
    q = staged.quality
    assert not q.rule_errors and not q.never_ran
    assert [r for r in q.results if r.get("status") not in ("pass", "warn")] == []
    years = con.execute(f'SELECT count(*), count(DISTINCT year), min(year), max(year) FROM "{ds}"').fetchone()
    assert years == (len(records) * 5, 5, 2020, 2024)  # every printed row once per year


@pytest.mark.parametrize("ds", list(TABLES))
def test_the_sections_years_and_the_total_printed_last(hiv_characteristics_live: Live, ds: str) -> None:
    header, records = hiv_characteristics_live[ds]
    assert [h for h in header if h.endswith(" | No.")] == [f"{y} | No." for y in YEARS]
    assert len(records) == 44
    assert records[-1]["characteristic"] == TABLES[ds]
    assert {r["area"] for r in records} == {"United States"}
    assert [r["characteristic"].strip() for r in records if r["characteristic_group"] == "Sex"] == [
        "Male",
        "Female",
    ]
    assert sum(r["characteristic"].strip() == "Subtotal" for r in records) == 3


@pytest.mark.parametrize("ds", list(TABLES))
def test_the_regions_add_up_to_the_total_each_year(hiv_characteristics_live: Live, ds: str) -> None:
    _header, records = hiv_characteristics_live[ds]
    regions = [r for r in records if r["characteristic_group"] == "Region of residencej"][:-1]
    assert [r["characteristic"] for r in regions] == ["Northeast", "Midwest", "South", "West"]
    for y in YEARS:
        assert sum(int(r[f"{y} | No."]) for r in regions) == int(records[-1][f"{y} | No."]), y
