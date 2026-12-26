"""Live contract test for cdc_nursing_home_vax_coverage (data.cdc.gov 8w4j-reb4)."""

from __future__ import annotations

import pytest

from tests.integration import _live, _vax_live

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def cdc_nursing_home_vax_coverage_live():
    return _vax_live.read(
        "cdc_nursing_home_vax_coverage",
        ("vaccine", "geography_type", "geography", "year_season", "dimension_type", "dimension"),
    )


def test_the_table_is_as_the_contract_says(cdc_nursing_home_vax_coverage_live):
    _vax_live.check_table(cdc_nursing_home_vax_coverage_live)


def test_every_estimate_is_a_number_or_a_listed_text(cdc_nursing_home_vax_coverage_live):
    texts = {str(r.get("coverage_estimate", "")).strip() for r in cdc_nursing_home_vax_coverage_live.rows}
    assert {t for t in texts if _live.plain_number(t, ",") is None} <= {"NA", "NR", "."}


def test_latest_michigan_estimate_two_ways(cdc_nursing_home_vax_coverage_live):
    _vax_live.check_latest_michigan(
        cdc_nursing_home_vax_coverage_live,
        "nursing_home_vaccination_coverage",
        {"dimension_type": "All Residents", "dimension": ">=18 Years"},
    )
