"""Live contract test for cdc_flu_vaccine_effectiveness: CDC's season table on its vaccine effectiveness page."""

from __future__ import annotations

import pytest

from tests.integration import _live

pytestmark = pytest.mark.network

DS = "cdc_flu_vaccine_effectiveness"


@pytest.fixture(scope="module")
def effectiveness_rows():
    return _live.as_refreshed(DS)


def test_one_row_per_season(effectiveness_rows):
    seasons = [r["Influenza Season†"] for r in effectiveness_rows]
    assert len(seasons) == len(set(seasons))
    assert len(seasons) >= 22


def test_only_a_whole_percent_or_the_declared_code(effectiveness_rows):
    for r in effectiveness_rows:
        ve = r["Adjusted Overall VE (%)"]
        assert ve == "n/a" or ve.lstrip("-").isdigit(), r
