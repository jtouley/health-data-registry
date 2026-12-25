"""NCHS's "Sex and age group" rows (#807): read when a question asks for both sex and age group, matched only to
NCHS's own labels ("Female: 20-29 years"). Synthetic values; NCHS's field names and labels (hard rule 5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import CombinedBreakdown
from tests.breakdown_helpers import REG, _engine, _rows
from tests.nhanes_grouping_helpers import DS, RECORDS


@pytest.mark.parametrize(("sex", "age"), [("women", "20-29"), ("Female", "20-29 years")])
def test_sex_and_age_together_read_nchs_own_row(tmp_path: Path, sex: str, age: str) -> None:
    out = tools.get_series(
        REG, _engine(tmp_path, {DS: RECORDS}), condition="HSV-2", source_id=DS, sex=sex, age_group=age,
        fmt="json",
    )  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [9.0]
    assert got[0]["condition"].endswith(", Female: 20-29 years")


def test_a_pair_nchs_does_not_print_lists_the_ones_it_does(tmp_path: Path) -> None:
    out: Any = tools.get_series(
        REG, _engine(tmp_path, {DS: RECORDS}), condition="HSV-2", source_id=DS, sex="men", age_group="30-39",
        fmt="json",
    )  # fmt: skip
    assert "for everyone, not for the group asked" in out["notes"][0], out
    assert any("'Male: 20-29 years'" in n for n in out["notes"]), out["notes"]
    assert any("for example sex 'Female' and age_group '20-29 years'" in n for n in out["notes"]), out[
        "notes"
    ]


def test_describe_dataset_says_sex_and_age_work_together() -> None:
    eng = Engine(registry=REG, lake=Path("unused"), hub=None, fetch_at_run_time=False)
    said = str(tools.describe_dataset(REG, DS, eng))
    assert "by sex and age group together" in said


def test_one_kind_alone_still_reads_its_own_grouping(tmp_path: Path) -> None:
    out = tools.get_series(
        REG, _engine(tmp_path, {DS: RECORDS}), condition="HSV-2", source_id=DS, sex="women", fmt="json"
    )
    assert [r["value"] for r in _rows(out)] == [18.0]


def test_a_combined_grouping_names_two_kinds() -> None:
    declared = REG.get(DS).semantic.combined_breakdowns[0].model_dump()
    with pytest.raises(ValueError, match="second kind"):
        CombinedBreakdown.model_validate(declared | {"and_by": declared["by"]})
    with pytest.raises(ValueError, match="as the publisher prints them"):
        CombinedBreakdown.model_validate(declared | {"value_labels": {"Female: 20-29 years": "young women"}})
