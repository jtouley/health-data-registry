"""Live contract test for cdc_preliminary_rsv_burden_estimates (CDC modelled RSV burden ranges, data.cdc.gov sumd-iwm8)."""

from __future__ import annotations

import pytest

from tests.integration._burden import check_burden_ranges

pytestmark = pytest.mark.network


def test_contract_structure_and_the_facts_it_quotes():
    check_burden_ranges("cdc_preliminary_rsv_burden_estimates")
