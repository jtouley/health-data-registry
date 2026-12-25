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
