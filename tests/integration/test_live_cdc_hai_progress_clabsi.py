"""Live contract test for cdc_hai_progress_clabsi: CDC's 2024 HAI Progress Report workbook, Table 3a."""

from __future__ import annotations

import pytest

from tests.integration import _live

pytestmark = pytest.mark.network

DS = "cdc_hai_progress_clabsi"


@pytest.fixture(scope="module")
def clabsi_rows():
    return _live.as_refreshed(DS)


def test_one_row_per_area_and_the_national_row(clabsi_rows):
    states = [r["State"] for r in clabsi_rows]
    assert len(states) == len(set(states))
    assert "All US" in states
    assert {r["report_year"] for r in clabsi_rows} == {"2024"}


def test_each_ratio_sits_inside_its_interval(clabsi_rows):
    for r in clabsi_rows:
        if r["SIR"] != ".":
            assert (
                float(r["95% CI for SIR | Lower"]) <= float(r["SIR"]) <= float(r["95% CI for SIR | Upper"])
            ), r
