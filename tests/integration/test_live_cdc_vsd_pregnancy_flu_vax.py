"""Live contract test for cdc_vsd_pregnancy_flu_vax: data.cdc.gov 8fbp-accd, read the way a refresh reads it."""

from __future__ import annotations

import pytest

from tests.integration import _live

pytestmark = pytest.mark.network

DS = "cdc_vsd_pregnancy_flu_vax"


@pytest.fixture(scope="module")
def pregnancy_vax_rows():
    return _live.as_refreshed(DS)


def test_one_row_per_week_and_group(pregnancy_vax_rows):
    keys = [(r["week_ending_date"], r["race_and_ethnicity"]) for r in pregnancy_vax_rows]
    assert len(keys) == len(set(keys))


def test_percentages_lie_between_0_and_100_and_overall_is_published(pregnancy_vax_rows):
    assert all(0 <= float(r["percent"]) <= 100 for r in pregnancy_vax_rows if r.get("percent"))
    assert any(r["race_and_ethnicity"] == "Overall" for r in pregnancy_vax_rows)
