"""Every contract rule passes on a source test's own publisher-shaped records (#1001).

The per-source test files below each build a snapshot of their hand-written RECORDS with their own `_build`; this
file runs the one check they all repeated, once per file and by its name. Each file's tests that a rule fires on
the case it is written for stay in that file."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

SOURCE_TESTS = (
    "cdc_adult_vax_coverage",
    "cdc_covid_adult_coverage",
    "cdc_nors_outbreaks",
    "cdc_nssp_lab_positivity",
    "cdc_nwss_wval",
    "cdc_rsv_adult_coverage",
    "hhs_hospital_capacity_facility",
    "nchs_resp_deaths_pct",
)


@pytest.mark.parametrize("name", SOURCE_TESTS)
def test_every_rule_passes_on_publisher_shaped_rows(tmp_path: Path, name: str) -> None:
    source = importlib.import_module(f"tests.test_source_{name}")
    assert name == source.DS
    _, _, _, manifest = source._build(tmp_path, source.RECORDS)
    assert {r["status"] for r in manifest.quality["results"]} == {"pass"}
    assert manifest.quality["rule_errors"] == []
