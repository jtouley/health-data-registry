"""A question naming a grouping and no one group gets every group the publisher prints, side by side (#881). The
publishers' own labels and synthetic values (hard rule 5); nothing is added up here."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from tests import source_cdc_abcs_group_a_strep_helpers as gas
from tests import source_cdc_abcs_meningococcal_helpers as imd
from tests import source_cdc_lyme_county_helpers as lyme
from tests.breakdown_helpers import REG, _engine, _rows
from tests.nhanes_grouping_helpers import DS as NHANES
from tests.nhanes_grouping_helpers import RECORDS as NHANES_RECORDS


@pytest.mark.parametrize(
    ("question", "kinds", "core"),
    [
        ("tuberculosis by race", ["race_ethnicity"], "tuberculosis"),
        ("tuberculosis by race/ethnicity", ["race_ethnicity"], "tuberculosis"),
        ("Lyme disease by sex and age group", ["sex", "age_group"], "Lyme disease"),
        ("HSV-2 by gender", ["sex"], "HSV-2"),
        ("tuberculosis across age groups", ["age_group"], "tuberculosis"),
        ("tuberculosis by sex, race, and age", ["sex", "age_group", "race_ethnicity"], "tuberculosis"),
        ("tuberculosis by sex, & race", ["sex", "race_ethnicity"], "tuberculosis"),
        ("tuberculosis by age-group", ["age_group"], "tuberculosis"),
        ("HIV diagnoses by gender identity", ["sex"], "HIV diagnoses"),
        ("HIV diagnoses by age at diagnosis", ["age_group"], "HIV diagnoses"),
        ("tuberculosis in each age group", ["age_group"], "tuberculosis"),
        ("tuberculosis in women", [], "tuberculosis in women"),
        ("HIV transmission: sex with men", [], "HIV transmission: sex with men"),
        ("COVID-19 deaths, ages 65 and older", [], "COVID-19 deaths, ages 65 and older"),
        ("tuberculosis in Hispanic adults", [], "tuberculosis in Hispanic adults"),
        ("age-adjusted tuberculosis rate", [], "age-adjusted tuberculosis rate"),
        ("sexually transmitted infections", [], "sexually transmitted infections"),
    ],
)
def test_only_a_grouping_is_read_as_one(question: str, kinds: list[str], core: str) -> None:
    assert tools.groupings_named(REG, question) == (kinds, core)


# (source, its records, condition, grouping, labels that must be side by side)
CASES = [
    (gas.DS, gas.RECORDS, gas.BUG, "age", [", ages ≥65 years old"]),
    (gas.DS, gas.RECORDS, gas.BUG, "sex", [", Female"]),
    (imd.DS, imd.RECORDS, imd.BUG, "sex", [", Female"]),
    (lyme.NOW, lyme.RECORDS[lyme.NOW], "Lyme disease", "sex", [", Female", ", Male"]),
]


@pytest.mark.parametrize(("ds", "records", "condition", "kind", "endings"), CASES)
def test_every_group_is_beside_the_figure_for_everyone(
    tmp_path: Path, ds: str, records: list[dict[str, Any]], condition: str, kind: str, endings: list[str]
) -> None:
    eng = _engine(tmp_path, {ds: records})
    plain = _rows(tools.get_series(REG, eng, condition=condition, source_id=ds, fmt="json"))
    got = _rows(tools.get_series(REG, eng, condition=f"{condition} by {kind}", source_id=ds, fmt="json"))
    named = {r["condition"] for r in got}
    assert {r["condition"] for r in plain} <= named
    for ending in endings:
        assert any(c.endswith(ending) for c in named), (ending, named)


def test_nchs_sex_and_age_rows_come_with_each_grouping(tmp_path: Path) -> None:
    out = tools.get_series(
        REG,
        _engine(tmp_path, {NHANES: NHANES_RECORDS}),
        condition="HSV-2 by sex and age",
        source_id=NHANES,
        fmt="json",
    )
    assert sorted(r["value"] for r in _rows(out)) == [5.0, 7.0, 9.0, 14.0, 18.0, 19.0]


def _asked(tmp_path: Path, ds: str, records: list[dict[str, Any]], condition: str, **asked: str) -> Any:
    eng = _engine(tmp_path, {ds: records})
    return tools.get_series(REG, eng, condition=condition, source_id=ds, fmt="json", **asked)


def test_group_rows_are_said_to_be_part_of_the_total(tmp_path: Path) -> None:
    out = _asked(tmp_path, NHANES, NHANES_RECORDS, "HSV-2 by sex and age")
    notes = " ".join(out["notes"])
    assert "don't add them" in notes and "count the same people again" in notes
    assert "different condition labels" not in notes


def test_a_grouped_question_keeps_the_notes_on_how_the_name_was_read(tmp_path: Path) -> None:
    plain = _asked(tmp_path / "plain", NHANES, NHANES_RECORDS, "HSV-2")
    grouped = _asked(tmp_path / "grouped", NHANES, NHANES_RECORDS, "HSV-2 by sex")
    read_as = [n for n in plain["notes"] if "is read as" in n]
    assert read_as and set(read_as) <= set(grouped["notes"])


def test_a_group_asked_is_read_when_another_grouping_is_named(tmp_path: Path) -> None:
    out = _asked(tmp_path, NHANES, NHANES_RECORDS, "HSV-2 by age", sex="Female")
    assert [r["value"] for r in _rows(out)] == [18.0]
    assert any("aren't also split by age group" in n for n in out["notes"]), out["notes"]


def test_three_kinds_are_never_crossed(tmp_path: Path) -> None:
    out = _asked(
        tmp_path, NHANES, NHANES_RECORDS, "HSV-2", sex="Female", age_group="20-29", race_ethnicity="Hispanic"
    )
    notes = " ".join(out["notes"])
    assert "by sex and age group and by race and ethnicity together" in notes, notes
    assert "series of its own for other groups" not in notes
    assert 9.0 not in [r["value"] for r in _rows(out)]


def test_a_source_without_the_split_keeps_its_figure_and_says_so(tmp_path: Path) -> None:
    out = _asked(tmp_path, imd.DS, imd.RECORDS, f"{imd.BUG} by race")
    assert _rows(out)
    assert any("not split by race and ethnicity here" in n for n in out["notes"]), out["notes"]


def test_a_combined_grouping_is_kept_apart_from_a_single_one() -> None:
    model = REG.get(NHANES).semantic
    single = model.breakdowns[0]
    same = model.combined_breakdowns[0].model_dump() | {"filters": single.filters, "metrics": single.metrics}
    with pytest.raises(ValueError, match="with the same filters"):
        type(model).model_validate(model.model_dump() | {"combined_breakdowns": [same]})
