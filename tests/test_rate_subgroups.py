"""get_rate and compare_rates for one subgroup, read through the models' declared breakdowns (the maintainer's
priority of 12 Dec 2026, "Doctors need gender and race break downs").

A group's figure is always the publisher's own row for that group, under its own label, matched as get_series
matches it; a count is never divided by the whole population for one group's rate. Synthetic records only (hard
rule 5), on the real catalog, contracts and semantic models.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, cli
from health_data_registry.published import _breakdown_caveats, _breakdown_split
from health_data_registry.query import Engine, QueryRefused
from tests import mdhhs_pdf_helpers as mdhhs
from tests import published_measures_helpers as resp
from tests import source_cdc_abcs_group_a_strep_helpers as gas
from tests import source_cdc_lyme_county_helpers as lyme
from tests.breakdown_helpers import REG, _engine, _rows
from tests.conftest import raw_fetch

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
    assert any("'Female', 'Male'" in n and "What to do next" in n for n in out["nearest_served"]), out[
        "nearest_served"
    ]


def test_get_rate_never_divides_a_groups_count_by_everyone(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {lyme.NOW: lyme.RECORDS[lyme.NOW]})
    out = analysis.get_rate(REG, eng, condition="Lyme disease", year=2023, locations=["Michigan"],
                            source_id=lyme.NOW, sex="women", fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "no_population_by_group", out
    assert "get_series with sex" in out["next_step"]


def _sides(out: Any) -> dict[str, float]:
    """Each side's figure by the group and year that end its name, and the ratio."""
    got = _rows(out)
    computed = ("ratio", "difference", "percent", "95%")
    sides = {
        r["what"].split(") ")[-1].removeprefix("South Africa "): r["estimate"]
        for r in got
        if not r["what"].startswith(computed)
    }
    ratio = [r["estimate"] for r in got if r["what"].startswith("ratio")]
    return {**sides, "ratio": ratio[0]} if ratio else sides


def test_compare_rates_compares_two_groups_a_breakdown_declares(tmp_path: Path) -> None:
    # No group_metric is set on these series: the sex breakdown alone lets the two groups be compared.
    eng = _gas(tmp_path)
    out = analysis.compare_rates(REG, eng, condition=gas.BUG, location=AREA, year=2022, source_id=gas.DS,
                                 group_by="sex", group="women", other_group="men", fmt="json")  # fmt: skip
    assert _sides(out) == {"Female 2022": 7.0, "Male 2022": 9.0, "ratio": 0.7778}  # 4 significant figures
    assert all(r["condition"].endswith(" vs Male") for r in _rows(out))


def test_compare_rates_compares_two_age_groups(tmp_path: Path) -> None:
    eng = _gas(tmp_path)
    out = analysis.compare_rates(REG, eng, condition=gas.BUG, location=AREA, year=2022, source_id=gas.DS,
                                 group_by="age_group", group="65+", other_group="18-34", fmt="json")  # fmt: skip
    assert _sides(out) == {"≥65 years old 2022": 20.0, "18-34 years old 2022": 4.0, "ratio": 5.0}


def test_a_column_two_breakdowns_read_names_neither() -> None:
    # ABCs reads its age and sex groups from one column (stratum), so group_by="stratum" never guesses which.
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
    assert any("'Female'" in n and "'men'" in n and "What to do next" in n for n in out["notes"]), out[
        "notes"
    ]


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


WHO = "who_gho_hiv_incidence"


def _who(tmp_path: Path) -> Engine:
    """WHO read live (never stored): both sexes, female and male, two years; a fake publisher answers in memory."""
    rows = [
        {"Id": i, "IndicatorCode": "SDGHIV", "SpatialDimType": "COUNTRY", "SpatialDim": "ZAF",
         "TimeDimType": "YEAR", "Dim1Type": "SEX", "Dim1": sex, "TimeDim": year, "NumericValue": v,
         "Low": v - 0.5, "High": v + 0.5, "Value": str(v), "Date": "2026-07-31T13:20:25.203+02:00"}
        for i, (year, sex, v) in enumerate(
            [(2023, "SEX_BTSX", 4.0), (2023, "SEX_FMLE", 5.0), (2023, "SEX_MLE", 3.0), (2024, "SEX_FMLE", 4.5)]
        )
    ]  # fmt: skip

    def get(url: str) -> Any:
        return raw_fetch(url, {"value": rows})

    return Engine(registry=REG, lake=tmp_path / "lake", hub=None, fetch_at_run_time=True, getter=get)


def test_a_live_source_answers_and_compares_by_sex_without_storing(tmp_path: Path) -> None:
    eng = _who(tmp_path)
    out = analysis.get_rate(REG, eng, condition="HIV", year=2023, locations=["ZAF"], source_id=WHO,
                            sex="women", fmt="json")  # fmt: skip
    assert [(r["value"], r["lower_95"]) for r in _rows(out)] == [(5.0, 4.5)]
    out = analysis.compare_rates(REG, eng, condition="HIV", location="ZAF", year=2023, source_id=WHO,
                                 group_by="sex", group="women", other_group="men", fmt="json")  # fmt: skip
    assert _sides(out) == {"Female 2023": 5.0, "Male 2023": 3.0, "ratio": 1.667}
    assert not any(tmp_path.joinpath("lake").rglob("*.parquet"))


def test_one_group_is_compared_between_two_years(tmp_path: Path) -> None:
    out = analysis.compare_rates(REG, _who(tmp_path), condition="HIV", location="ZAF", year=2024,
                                 other_year=2023, source_id=WHO, group_by="sex", group="women",
                                 fmt="json")  # fmt: skip
    assert _sides(out) == {"Female 2024": 4.5, "Female 2023": 5.0, "ratio": 0.9}
    assert not any("nothing to compare" in n for n in out["notes"])


def _weekly(tmp_path: Path) -> Engine:
    """RESP-NET weekly flu rates with its race and ethnicity rows, and Female and Male rows beside them."""
    by_sex = [
        {**r, "sex": sex, "estimate": value}
        for r in resp.RESP_RECORDS
        if r["state"] == "Overall"
        and r["race"] == "All"
        and r["rate_type"] == "Observed"
        and r["date"] > "2025"
        for sex, value in (("Female", "3.0"), ("Male", "2.0"))
    ]
    return _engine(tmp_path, {resp.RESP: [*resp.RESP_RECORDS, *by_sex]})


def test_a_weekly_series_compares_groups_in_one_week_and_between_two(tmp_path: Path) -> None:
    eng = _weekly(tmp_path)
    ask: dict[str, Any] = {"condition": "FluSurv-NET", "location": "Overall", "year": 2025,
                           "source_id": resp.RESP, "group_by": "sex", "group": "women", "fmt": "json"}  # fmt: skip
    out = analysis.compare_rates(REG, eng, **ask, other_group="men", week=10)
    got = _rows(out)
    assert [r["estimate"] for r in got[:2]] == [3.0, 2.0] and "MMWR week 10" in got[0]["what"]
    out = analysis.compare_rates(REG, eng, **ask, other_group="men", week=10, other_week=11)
    got = _rows(out)
    assert "week 10" in got[0]["what"] and "week 11" in got[1]["what"]


def test_race_and_ethnicity_compares_with_the_publishers_age_adjusted_figure_beside(tmp_path: Path) -> None:
    out = analysis.compare_rates(REG, _weekly(tmp_path), condition="FluSurv-NET", location="Overall",
                                 year=2025, week=10, source_id=resp.RESP, group_by="race_ethnicity",
                                 group="Black, NH", other_group="White, NH", fmt="json")  # fmt: skip
    ratios = [r["estimate"] for r in _rows(out) if r["what"].startswith("ratio")]
    assert ratios == [1.25, 2.0]  # observed 2.5 / 2.0, then CDC's age-adjusted 3.0 / 1.5


def test_get_rate_reads_each_week_of_a_weekly_series_for_one_group(tmp_path: Path) -> None:
    eng = _weekly(tmp_path)
    ask: dict[str, Any] = {"condition": "FluSurv-NET", "year": 2025, "locations": ["Overall"],
                           "source_id": resp.RESP, "fmt": "json"}  # fmt: skip
    got = [r for r in _rows(analysis.get_rate(REG, eng, **ask, sex="women")) if "MMWR week" in r["period"]]
    assert {r["value"] for r in got} == {3.0} and len(got) == 52
    # CDC's race rows are no declared breakdown of RESP-NET: said, never answered with everyone's figure.
    out = analysis.get_rate(REG, eng, **ask, race_ethnicity="Black, NH")
    assert isinstance(out, dict) and out["refused"] == "no_breakdown", out
    assert any("get_rate can't read" in n for n in out["nearest_served"])


def test_get_rate_and_compare_rates_read_abcs_race_groups(tmp_path: Path) -> None:
    black = next(r for r in gas.RECORDS if r.get("viewby") == "Race")
    eng = _engine(tmp_path, {gas.DS: [*gas.RECORDS, {**black, "viewby2": "White", "value": "5.0"}]})
    out = analysis.get_rate(REG, eng, condition=gas.BUG, year=2022, source_id=gas.DS,
                            race_ethnicity="Black", fmt="json")  # fmt: skip
    assert [r["value"] for r in _rows(out)] == [7.5]
    out = analysis.compare_rates(REG, eng, condition=gas.BUG, location=AREA, year=2022, source_id=gas.DS,
                                 group_by="race_ethnicity", group="Black", other_group="White",
                                 fmt="json")  # fmt: skip
    assert _sides(out) == {"Black 2022": 7.5, "White 2022": 5.0, "ratio": 1.5}


def test_words_that_name_several_groups_are_never_picked_among_or_joined(tmp_path: Path) -> None:
    # MDHHS prints race only by sex, so "black" names two of its groups.
    eng = mdhhs.private_engine(tmp_path, "mdhhs_sti_trends")
    ask: dict[str, Any] = {"condition": "Gonorrhea", "location": "Michigan", "year": 2024,
                           "source_id": "mdhhs_sti_trends", "group_by": "race_ethnicity", "fmt": "json"}  # fmt: skip
    out = analysis.compare_rates(eng.registry, eng, **ask, group="black", other_group="white")
    assert _rows(out) == []
    assert any("more than one of the publisher's groups" in n for n in out["notes"]), out["notes"]
    assert not any("No published figures" in n for n in out["notes"]), out["notes"]
    out = analysis.compare_rates(
        eng.registry, eng, **ask, group="Black/AA Female", other_group="White Female"
    )
    assert [r["estimate"] for r in _rows(out)[:2]] == [1.7, 1.7]


def test_groups_that_are_series_of_their_own_are_split_by_their_kind() -> None:
    ds = REG.get("cdc_fluvaxview_coverage")
    via, rest = _breakdown_split([(ds, s) for s in ds.semantic.series], "age_group")
    assert set(via) == {"age_group"}
    assert all(not isinstance(s.filters.get("group"), str) for _, s in rest)


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["get-rate", gas.BUG, "--year", "2022", "--sex", "women"], '      7.0,'),
        (["compare-rates", gas.BUG, "--location", AREA, "--year", "2022", "--group-by", "sex",
          "--group", "women", "--other-group", "men"], "0.7778"),
    ],
)  # fmt: skip
def test_the_command_line_takes_the_subgroup_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    argv: list[str], said: str,
) -> None:  # fmt: skip
    _gas(tmp_path)
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    assert cli.main([*argv, "--source-id", gas.DS, "--json"]) == 0
    assert said in capsys.readouterr().out


def test_age_groups_that_are_series_of_their_own_compare_and_race_rows_compare_once(tmp_path: Path) -> None:
    def row(level: str, group: str, estimate: float) -> dict[str, Any]:
        return {
            "vaccine": "COVID", "geographic_level": "National", "geographic_name": "National",
            "demographic_level": level, "demographic_name": group, "indicator_label": "Up-to-date",
            "indicator_category_label": "Yes", "week_ending": "2025-11-01T00:00:00.000",
            "estimate": str(estimate), "suppression_flag": "0",
        }  # fmt: skip

    eng = _engine(tmp_path, {"cdc_covid_adult_coverage": [
        row("Overall", "18+ years", 12.0), row("Age (3 Level)", "65+ years", 30.0),
        row("Race and Ethnicity", "Hispanic", 8.0), row("Race and Ethnicity", "White, Non-Hispanic", 16.0),
    ]})  # fmt: skip
    ask: dict[str, Any] = {"condition": "COVID-19 vaccination", "location": "United States", "year": 2025,
                           "source_id": "cdc_covid_adult_coverage", "fmt": "json"}  # fmt: skip
    ages = analysis.compare_rates(REG, eng, **ask, group_by="age_group", group="65+", other_group="18+")
    assert [r["estimate"] for r in _rows(ages)][:2] == [30.0, 12.0], ages
    races = analysis.compare_rates(
        REG, eng, **ask, group_by="race_ethnicity", group="Hispanic", other_group="White, Non-Hispanic"
    )
    assert [r["estimate"] for r in _rows(races) if r["what"].startswith("ratio")] == [0.5], races


def test_a_source_that_cannot_be_read_is_never_said_to_lack_the_group(tmp_path: Path) -> None:
    eng = Engine(registry=REG, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    with pytest.raises(QueryRefused) as down:
        analysis.get_rate(REG, eng, condition=gas.BUG, year=2022, source_id=gas.DS, sex="women")
    assert down.value.code == "no_snapshot"


def test_get_rate_never_offers_get_series_for_a_group_no_count_has(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {})
    out = analysis.get_rate(REG, eng, condition="pertussis", year=2023, sex="women", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "no_breakdown", out
    assert "get_series with" not in out["next_step"]


def test_labels_typed_as_printed_keep_the_breakdowns_caveat() -> None:
    sti = REG.get("mdhhs_sti_trends")
    said = _breakdown_caveats([(sti, s) for s in sti.semantic.series], "age_group")
    assert any("unknown age" in n for n in said) and len(said) == len(set(said)), said
