"""cdc_nvsn_positivity (NVSN percent positivity in children, data.cdc.gov kipu-qxy8) through the real catalog, on
the made-up records of its transform fixture."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixture_lake_helpers import passing, series, suggested

DS = "cdc_nvsn_positivity"
FEW = "Calculation is based on fewer than 10 patients in the denominator"


@pytest.mark.parametrize("question", ["RSV positivity in children", "RSV in infants"])
def test_a_question_about_viruses_in_children_finds_this_source(question: str) -> None:
    row = suggested(question, DS)
    assert row is not None and row["can_answer"] != "no", row


def test_a_sub_group_s_small_denominator_keeps_cdc_s_footnote(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    [row] = series(engine, condition="RSV", age_group="0-2 months", source_id=DS)
    assert row["value"] == 0.0
    assert row["flag"] == FEW
    assert row["condition"].endswith(", ages 0-2 months")


def test_all_ages_is_cdc_s_own_row(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    rows = series(engine, condition="RSV in children", source_id=DS)
    assert [r["value"] for r in rows] == [6.1, 8.4]
