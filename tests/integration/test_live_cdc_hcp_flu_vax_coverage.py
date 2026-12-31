"""Live contract test for cdc_hcp_flu_vax_coverage (data.cdc.gov xerk-pcm8)."""

from __future__ import annotations

import pytest

from tests.integration import _vax_live

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def cdc_hcp_flu_vax_coverage_live():
    return _vax_live.read(
        "cdc_hcp_flu_vax_coverage",
        ("vaccine", "geography_type", "geography", "year_season", "dimension"),
    )


def test_the_table_is_as_the_contract_says(cdc_hcp_flu_vax_coverage_live):
    _vax_live.check_table(cdc_hcp_flu_vax_coverage_live)


def test_the_interval_column_is_still_empty(cdc_hcp_flu_vax_coverage_live):
    # The contract and the catalog caveat say CDC fills no interval; one appearing is news to act on.
    assert not [r for r in cdc_hcp_flu_vax_coverage_live.rows if r.get("_95_ci")]


def test_latest_michigan_estimate_two_ways(cdc_hcp_flu_vax_coverage_live):
    _vax_live.check_latest_michigan(
        cdc_hcp_flu_vax_coverage_live,
        "personnel_influenza_vaccination_coverage",
        {"dimension": "All Health Care Personnel"},
    )
