"""CDC AtlasPlus tuberculosis and acute viral hepatitis through the real catalog, on the made-up records of their
transform fixtures (the ids and labels are AtlasPlus's)."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from tests.fixture_lake_helpers import built, passing, series, suggested

TB, HEP = "cdc_atlasplus_tb", "cdc_atlasplus_hepatitis"


@pytest.mark.parametrize(
    ("question", "ds"),
    [("tuberculosis rate in Michigan since 2000", TB), ("acute hepatitis C by age group", HEP)],
)
def test_a_plain_question_finds_the_source(question: str, ds: str) -> None:
    row = suggested(question, ds)
    assert row is not None and row["can_answer"] != "no", row


def test_tb_reads_cdcs_own_all_groups_row_and_its_birth_status_rows(tmp_path: Path) -> None:
    engine = passing(tmp_path, TB)
    ask = {"condition": "Tuberculosis", "locations": ["Michigan"], "source_id": TB, "measure": "cases"}
    assert [(r["year"], r["value"]) for r in series(engine, **ask)] == [(2022, 150), (2023, 160)]
    born = series(engine, **{**ask, "condition": "Tuberculosis, non-U.S.-born"})
    assert [r["value"] for r in born] == [96]


def test_a_state_split_cdc_does_not_give_is_kept_as_not_available(tmp_path: Path) -> None:
    engine, manifest = built(tmp_path, TB)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    out = tools.query_sql(
        engine, sql=f"SELECT cases, rate FROM {TB} WHERE suppression = 'Data not available'", fmt="json"
    )
    assert isinstance(out, dict) and out["rows"] == [[None, None]], out


def test_hepatitis_a_is_asked_for_by_its_plain_name(tmp_path: Path) -> None:
    engine = passing(tmp_path, HEP)
    rows = series(engine, condition="hepatitis A", locations=["Michigan"], source_id=HEP, measure="cases")
    assert [(r["year"], r["value"]) for r in rows] == [(2022, 60), (2023, 50)]
