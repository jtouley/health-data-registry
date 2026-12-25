"""get_rate and compare_rates for one subgroup, read through the models' declared breakdowns (the maintainer's
priority of 12 Dec 2026, "Doctors need gender and race break downs").

A group's figure is always the publisher's own row for that group, under its own label, matched as get_series
matches it; a count is never divided by the whole population for one group's rate. Synthetic records only (hard
rule 5), on the real catalog, contracts and semantic models.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry import analysis
from tests import (
    test_source_cdc_abcs_group_a_strep as gas,
)
from tests import (
    test_source_cdc_lyme_county as lyme,
)
from tests.test_declared_age_sex_breakdowns import REG, _engine, _rows

AREA = "ABCs surveillance areas"  # ABCs publishes one figure for its pooled areas, read for words that name no place


def _gas(tmp_path: Path) -> Any:
    """Group A strep with CDC's Sex view for 2022 (Female 7.0, the module's row, and Male 9.0) and an 18-34 row (4.0)."""
    female = next(r for r in gas.RECORDS if r.get("viewby") == "Sex" and r.get("year") == "2022")
    added = [
        {**female, "viewby2": "Male", "value": "9.0"},
        {**female, "viewby": "Age", "viewby2": "18-34 years old", "value": "4.0"},
    ]
    return _engine(tmp_path, {gas.DS: [*gas.RECORDS, *added]})


def test_get_rate_reads_the_publishers_own_rate_for_one_group(tmp_path: Path) -> None:
    eng = _gas(tmp_path)
    out = analysis.get_rate(REG, eng, condition=gas.BUG, year=2022, source_id=gas.DS, sex="women", fmt="json")
    got = _rows(out)
    assert [(r["period"], r["value"]) for r in got] == [("2022", 7.0)]
    assert got[0]["condition"].endswith(", Female")
    assert got[0]["computed"].startswith("as published")
    out = analysis.get_rate(
        REG, eng, condition=gas.BUG, year=2022, source_id=gas.DS, age_group="65+", fmt="json"
    )
    assert [r["value"] for r in _rows(out)] == [20.0]


def test_get_rate_for_everyone_is_unchanged_by_a_no_subgroup_word(tmp_path: Path) -> None:
    eng = _gas(tmp_path)
    everyone = analysis.get_rate(REG, eng, condition=gas.BUG, year=2022, source_id=gas.DS, fmt="json")
    both = analysis.get_rate(REG, eng, condition=gas.BUG, year=2022, source_id=gas.DS, sex="both", fmt="json")
    assert _rows(both) == _rows(everyone)


def test_get_rate_lists_the_groups_a_source_has_when_none_matches(tmp_path: Path) -> None:
    eng = _gas(tmp_path)
    out = analysis.get_rate(
        REG, eng, condition=gas.BUG, year=2022, source_id=gas.DS, sex="intersex", fmt="json"
    )
    assert isinstance(out, dict) and out["refused"] == "no_breakdown", out
    assert out["available"] == {f"{gas.DS} sex values": "Female, Male"}
    assert out["next_step"]
    assert any("'Female', 'Male'" in n and "Next step" in n for n in out["nearest_served"]), out[
        "nearest_served"
    ]


def test_get_rate_never_divides_a_groups_count_by_everyone(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {lyme.NOW: lyme.RECORDS[lyme.NOW]})
    out = analysis.get_rate(REG, eng, condition="Lyme disease", year=2023, locations=["Michigan"],
                            source_id=lyme.NOW, sex="women", fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "no_population_by_group", out
    assert "get_series with sex" in out["next_step"]


def _sides(out: Any) -> dict[str, float]:
    """Each side's figure by the end of its name (the group and year), and the ratio."""
    got = _rows(out)
    sides = {
        r["what"].split(") ")[-1]: r["estimate"]
        for r in got
        if not r["what"].startswith(("ratio", "difference", "percent"))
    }
    ratio = [r["estimate"] for r in got if r["what"].startswith("ratio")]
    return {**sides, "ratio": ratio[0]} if ratio else sides


def test_compare_rates_compares_two_groups_a_breakdown_declares(tmp_path: Path) -> None:
    # No group_metric is set on these series: the sex breakdown alone lets the two groups be compared.
    eng = _gas(tmp_path)
    out = analysis.compare_rates(REG, eng, condition=gas.BUG, location=AREA, year=2022, source_id=gas.DS,
                                 group_by="sex", group="women", other_group="men", fmt="json")  # fmt: skip
    assert _sides(out) == {"Female 2022": 7.0, "Male 2022": 9.0, "ratio": 0.7778}  # 4 significant figures
    assert all(r["condition"].endswith(", by sex") for r in _rows(out))


def test_compare_rates_compares_two_age_groups(tmp_path: Path) -> None:
    eng = _gas(tmp_path)
    out = analysis.compare_rates(REG, eng, condition=gas.BUG, location=AREA, year=2022, source_id=gas.DS,
                                 group_by="age_group", group="65+", other_group="18-34", fmt="json")  # fmt: skip
    assert _sides(out) == {"≥65 years old 2022": 20.0, "18-34 years old 2022": 4.0, "ratio": 5.0}


def test_a_column_two_breakdowns_read_names_neither() -> None:
    # ABCs reads its age and sex groups from one column (stratum), so group_by="stratum" never guesses which.
    from health_data_registry.published import _breakdown_split

    found = [(REG.get(gas.DS), s) for s in REG.get(gas.DS).semantic.series]
    via, _ = _breakdown_split(found, "stratum")
    assert via == {}
    via, _ = _breakdown_split(found, "sex")
    assert set(via) == {"sex"}


def test_compare_rates_says_which_group_a_source_lacks(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {gas.DS: gas.RECORDS})  # CDC's Female row only
    out = analysis.compare_rates(REG, eng, condition=gas.BUG, location=AREA, year=2022, source_id=gas.DS,
                                 group_by="sex", group="women", other_group="men", fmt="json")  # fmt: skip
    assert _rows(out) == []
    assert any("'Female'" in n and "'men'" in n and "Next step" in n for n in out["notes"]), out["notes"]


def test_compare_rates_never_compares_a_group_with_itself(tmp_path: Path) -> None:
    eng = _gas(tmp_path)
    out = analysis.compare_rates(REG, eng, condition=gas.BUG, location=AREA, year=2022, source_id=gas.DS,
                                 group_by="sex", group="women", other_group="Female", fmt="json")  # fmt: skip
    assert _rows(out) == []
    assert any("nothing to compare" in n for n in out["notes"]), out["notes"]


def test_compare_rates_by_group_of_counts_says_why_there_is_no_rate(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {lyme.NOW: lyme.RECORDS[lyme.NOW]})
    out = analysis.compare_rates(REG, eng, condition="Lyme disease", location="Michigan", year=2023,
                                 source_id=lyme.NOW, group_by="sex", group="women", other_group="men",
                                 fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "no_population_by_group", out
