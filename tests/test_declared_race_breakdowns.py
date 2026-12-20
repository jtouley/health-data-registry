"""Race and ethnicity breakdowns (and the vaccination sources' age groups, and WHO's sex) declared for strata already
loaded: the maintainer's priority of 12 Dec 2026, "Doctors need gender and race break downs".

Each test asks get_series for one group, on the real catalog, contracts and semantic models and each source's own
hand-written records plus one row per group in the publisher's own labels (hard rule 5). Each pins that the answer
is the publisher's own row, under its own label, never a figure worked out here and never another source's group.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests import (
    test_source_cdc_abcs_group_a_strep as gas,
)
from tests import (
    test_source_cdc_abcs_group_b_strep as gbs,
)
from tests import (
    test_source_cdc_abcs_haemophilus_influenzae as hi,
)
from tests import (
    test_source_cdc_abcs_meningococcal as men,
)
from tests import (
    test_source_cdc_abcs_pneumococcal as pneumo,
)
from tests import (
    test_source_cdc_adult_vax_coverage as adult,
)
from tests import (
    test_source_cdc_covid_adult_coverage as covid,
)
from tests import (
    test_source_cdc_fluvaxview_coverage as flu,
)
from tests import (
    test_source_cdc_haicviz_isa as isa,
)
from tests import (
    test_source_cdc_rsv_adult_coverage as rsv,
)
from tests import (
    test_source_nchs_resp_deaths_pct as nchs,
)
from tests import (
    test_source_who_gho_hiv_incidence as who,
)
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
REG = load_registry(ROOT)


def _engine(tmp_path: Path, ds: str, records: list[dict[str, Any]]) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir(parents=True)
    f = tmp_path / f"{ds}.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, REG.get(ds), [raw_fetch(f"https://data.cdc.gov/resource/{ds}.json", records)], [f])
    return Engine(registry=REG, lake=lake)


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def _abcs_race(records: list[dict[str, Any]], year: str, value: str, label: str) -> list[dict[str, Any]]:
    """The module's records with CDC's Race view for one year in place of theirs: one race group and the view's Overall
    row."""
    base = next(r for r in records if r.get("viewby") == "Age" and r.get("year") == year)
    kept = [r for r in records if r.get("viewby") != "Race"]
    return [*kept, {**base, "viewby": "Race", "viewby2": label, "value": value},
            {**base, "viewby": "Race", "viewby2": "Overall", "value": "99.0"}]  # fmt: skip


@pytest.mark.parametrize(
    ("mod", "condition", "year", "asked"),
    [
        (gas, gas.BUG, "2022", "Black"),
        (gbs, gbs.LABEL, "2020", "Black"),
        (men, men.BUG, "2019", "Black"),
        (pneumo, pneumo.BUG, "2023", "Black"),  # its topic is spelled 'Case Rates'
        (hi, hi.BUG, "2023", "Black or African American"),
    ],
)
def test_abcs_reads_cdcs_own_race_row(
    tmp_path: Path, mod: Any, condition: str, year: str, asked: str
) -> None:
    # "Black or African American" is another spelling of the group "Black" (_question_words.yaml); the label says
    # that CDC's race label doesn't say whether it counts Hispanic patients, so it is never read as non-Hispanic.
    eng = _engine(tmp_path, mod.DS, _abcs_race(mod.RECORDS, year, "12.5", "Black"))
    out = tools.get_series(REG, eng, condition=condition, measure="rate", source_id=mod.DS, race_ethnicity=asked,
                           fmt="json")  # fmt: skip
    got = _rows(out)
    assert [(r["year"], r["value"]) for r in got] == [(int(year), 12.5)]  # never the view's Overall row
    assert all(r["condition"].endswith(", Black (CDC's race label; the data don't say whether it counts Hispanic "
                                       "patients)") for r in got)  # fmt: skip


def test_haemophilus_race_rates_are_read_only_per_100000(tmp_path: Path) -> None:
    # #833: a Race-view row in other units (a 2022 count) is never read as the group's rate.
    records = _abcs_race(hi.RECORDS, "2023", "12.5", "Black")
    base = next(r for r in records if r.get("viewby") == "Race" and r.get("viewby2") == "Black")
    eng = _engine(tmp_path, hi.DS, [*records, {**base, "year": "2022", "units": "Counts", "value": "40"}])
    out = tools.get_series(REG, eng, condition=hi.BUG, measure="rate", source_id=hi.DS, race_ethnicity="Black",
                           fmt="json")  # fmt: skip
    assert [r["value"] for r in _rows(out)] == [12.5]


def test_abcs_black_is_never_read_as_non_hispanic_black(tmp_path: Path) -> None:
    eng = _engine(tmp_path, gas.DS, _abcs_race(gas.RECORDS, "2022", "12.5", "Black"))
    out = tools.get_series(REG, eng, condition=gas.BUG, measure="rate", source_id=gas.DS,
                           race_ethnicity="non-Hispanic Black", fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "no_breakdown", out


def test_isa_reads_cdcs_own_race_row(tmp_path: Path) -> None:
    # 2020: CDC's table has no Race rows for 2021 (the contract's open question), and the note says so.
    records = [*isa.RECORDS, isa._row("2020", "Case rates", "Race", "Black", "40.0")]
    eng = _engine(tmp_path, isa.DS, records)
    out = tools.get_series(REG, eng, condition=isa.BUG, measure="rate", source_id=isa.DS, race_ethnicity="Black",
                           fmt="json")  # fmt: skip
    assert [(r["year"], r["value"]) for r in _rows(out)] == [(2020, 40.0)]
    assert any("no Race rows for 2021" in n for n in out["notes"])
    # Qualified as the ABCs race labels are: the contract doesn't say whether CDC's race groups count Hispanic
    # patients (#1068), and the note names no count that a refresh would make wrong.
    assert all("the data don't say whether it counts Hispanic patients" in r["condition"] for r in _rows(out))
    assert not any("16 race rows" in n or "stop at 2020" in n for n in out["notes"])


def test_a_breakdowns_note_is_said_once_per_source(tmp_path: Path) -> None:
    # COVID-19 coverage has two series; asking by an age label it doesn't publish gives its breakdown's note (where
    # the all-adults row sits) once (#1068), not once per series, so it never crowds out other sources' notes.
    eng = _engine(tmp_path, covid.DS, covid.RECORDS)
    out = tools.get_series(REG, eng, condition="COVID-19 vaccination", source_id=covid.DS, age_group="18-29",
                           fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "no_breakdown", out
    said = out["nearest_served"]
    note = [n for n in said if "Overall row" in n]
    assert len(note) == 1, said
    assert len(said) == len(set(said)), said


def test_a_group_label_falls_back_to_the_labels_declared_words() -> None:
    # {group} and {value} fall back the same way (#1068): to the label's declared words, else the label as printed.
    from health_data_registry.registry import Breakdown

    b = Breakdown(by="sex", dimension="sex", label="{label}, {group} ({value})", source="test",
                  value_labels={"F": "female"}, label_groups={"M": "male"})  # fmt: skip
    series = next(s for d in REG for s in d.semantic.series)
    assert b.bind(series, "F").label == f"{series.label}, female (female)"
    assert b.bind(series, "M").label == f"{series.label}, male (M)"


def test_nchs_reads_its_race_row_by_a_declared_spelling(tmp_path: Path) -> None:
    records = [*nchs.RECORDS, nchs.rec("COVID-19", "Race/Ethnicity", "Black, NH", "2026-01-03", "5000.0",
                                       deaths="150.0", percent_deaths="3.0")]  # fmt: skip
    eng = _engine(tmp_path, nchs.DS, records)
    out = tools.get_series(REG, eng, condition="COVID-19 deaths", measure="percent", source_id=nchs.DS,
                           race_ethnicity="non-Hispanic Black", fmt="json")  # fmt: skip
    got = _rows(out)
    assert {r["value"] for r in got} == {3.0}
    assert all("Black, NH" in r["condition"] for r in got)


def test_adult_vaccination_reads_cdcs_race_row_within_its_age_group(tmp_path: Path) -> None:
    eng = _engine(tmp_path, adult.DS, adult.RECORDS)
    out = tools.get_series(REG, eng, condition="Pneumococcal vaccination", locations=["Michigan"],
                           source_id=adult.DS, race_ethnicity="Hispanic", fmt="json")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [55.0]
    # The group sits before the series' method aside, with the age group it is within (#893).
    assert (
        got[0]["condition"]
        == "Pneumococcal vaccination coverage, adults 65 and older, Hispanic (BRFSS, by year)"
    )


def test_adult_vaccination_reads_an_age_group_in_place_of_the_series_own(tmp_path: Path) -> None:
    eng = _engine(tmp_path, adult.DS, adult.RECORDS)
    out = tools.get_series(REG, eng, condition="Tdap vaccination", locations=["Michigan"], source_id=adult.DS,
                           age_group="18+", fmt="json")  # fmt: skip
    assert [r["value"] for r in _rows(out)] == [31.0]


def test_an_adult_vaccination_age_group_keeps_the_series_dose(tmp_path: Path) -> None:
    # #893: Tetanus' "(Td or Tdap)" stays in an age group's label, so it is never read as Tdap alone.
    records = [
        *adult.RECORDS,
        adult.rec("Tetanus", "Michigan", "2022", "58.0", dose="Td or Tdap", age=">=65 Years"),
    ]
    eng = _engine(tmp_path, adult.DS, records)
    out = tools.get_series(REG, eng, condition="Tetanus vaccination", locations=["Michigan"], source_id=adult.DS,
                           age_group="65+", fmt="json")  # fmt: skip
    got = [r for r in _rows(out) if r["value"] == 58.0]
    assert [r["condition"] for r in got] == [
        "Tetanus vaccination coverage (Td or Tdap), CDC age group '>=65 Years' (BRFSS, by year)"
    ]


def test_flu_race_rows_say_their_ages_are_not_stated(tmp_path: Path) -> None:
    eng = _engine(tmp_path, flu.DS, flu.RECORDS)
    out = tools.get_series(REG, eng, condition="Influenza vaccination", locations=["Michigan"], source_id=flu.DS,
                           race_ethnicity="Asian, NH", fmt="json")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [22.5]
    assert "Asian, Non-Hispanic" in got[0]["condition"] and "ages not stated by CDC" in got[0]["condition"]


def test_flu_race_and_age_together_are_never_read_from_one_column(tmp_path: Path) -> None:
    eng = _engine(tmp_path, flu.DS, flu.RECORDS)
    out = tools.get_series(REG, eng, condition="Influenza vaccination", source_id=flu.DS,
                           race_ethnicity="Asian, NH", age_group="18+", fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "no_breakdown", out
    # #893: the next step says to ask for one of the groups listed, so each breakdown's groups are listed.
    listed = out["available"]
    assert "Asian, Non-Hispanic" in listed[f"{flu.DS} race and ethnicity values"], listed
    assert ">=18 Years" in listed[f"{flu.DS} age group values"], listed


def test_covid_race_rows_are_for_all_adults(tmp_path: Path) -> None:
    records = [*covid.RECORDS, covid.rec("National", "National", "2025-11-01",
                                         group=("Race and Ethnicity", "Hispanic"), est="11.0", n="2000")]  # fmt: skip
    eng = _engine(tmp_path, covid.DS, records)
    out = tools.get_series(REG, eng, condition="COVID-19 vaccination", source_id=covid.DS, race_ethnicity="Hispanic",
                           fmt="json")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [11.0]
    assert "all adults the survey covers" in got[0]["condition"] and "65" not in got[0]["condition"]


def test_rsv_race_rows_keep_their_age_group(tmp_path: Path) -> None:
    records = [*rsv.RECORDS, rsv.rec(rsv.OLD, "National", "2025-11-01", group=("Race and Ethnicity", "Hispanic"),
                                     est="0.35", n="900")]  # fmt: skip
    eng = _engine(tmp_path, rsv.DS, records)
    out = tools.get_series(REG, eng, condition="RSV vaccination", source_id=rsv.DS, race_ethnicity="Hispanic",
                           fmt="json")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [0.35]
    # The group comes before the long method aside, right after the age group it is within (#893).
    assert got[0]["condition"] == (
        "RSV vaccination coverage, adults 75 and older, Hispanic (ever vaccinated, NIS-FRVM survey, weekly "
        "cumulative; a proportion from 0 to 1 as CDC publishes it)"
    )


@pytest.mark.parametrize(("asked", "value"), [("women", 5.0), ("men", 3.0), ("SEX_FMLE", 5.0)])
def test_who_reads_its_own_estimate_for_one_sex(tmp_path: Path, asked: str, value: float) -> None:
    eng = Engine(
        registry=REG, lake=tmp_path / "lake", hub=None, fetch_at_run_time=True, getter=who._get(who.ROWS)
    )
    out = tools.get_series(
        REG, eng, condition="HIV", locations=["ZAF"], source_id=who.DS, sex=asked, fmt="json"
    )
    got = _rows(out)
    assert [(r["year"], r["value"]) for r in got] == [(2023, value)]
    assert got[0]["condition"].endswith(
        "female (WHO's code SEX_FMLE)" if value == 5.0 else "male (WHO's code SEX_MLE)"
    )


def test_covid_coverage_by_age_keeps_the_season_warning_and_says_where_all_adults_sit(tmp_path: Path) -> None:
    eng = _engine(tmp_path, covid.DS, covid.RECORDS)
    out = tools.get_series(
        REG, eng, condition="COVID-19 vaccination", source_id=covid.DS, age_group="65+", fmt="json"
    )
    got = _rows(out)
    assert got and all("starts again from zero each autumn" in r["condition"] for r in got)
    assert all("CDC age group '65+ years'" in r["condition"] for r in got)


@pytest.mark.parametrize("asked", ["18+", "18 and older"])
def test_covid_coverage_for_all_adults_reads_cdcs_overall_row(tmp_path: Path, asked: str) -> None:
    # #893: CDC's all-adults '18+ years' row is its Overall row, not one of its Age (3 Level) groups. A question for
    # ages 18 and older reads it, under the all-adults series' own label, and never another age group's row.
    eng = _engine(tmp_path, covid.DS, covid.RECORDS)
    out = tools.get_series(
        REG, eng, condition="COVID-19 vaccination", source_id=covid.DS, age_group=asked, fmt="json"
    )
    got = _rows(out)
    # Every all-adults row, Ohio's suppressed one (no value) included.
    assert sorted((r["location"], str(r["value"])) for r in got) == [
        ("Michigan", "10.1"), ("Ohio", "None"), ("United States", "12.5"), ("United States", "14.0")
    ]  # fmt: skip
    assert all(r["condition"].startswith("COVID-19 vaccination coverage, adults 18 and older (") for r in got)
    assert 30.2 not in {r["value"] for r in got}  # the 65+ group's row
    assert not any("aren't shown" in n for n in out["notes"]), out["notes"]


def test_a_label_naming_the_group_needs_label_groups() -> None:
    from health_data_registry.registry import Breakdown

    with pytest.raises(ValueError, match="label_groups"):
        Breakdown(by="sex", dimension="sex", label="{label}, {group}", source="the contract's sex column")
    b = Breakdown(by="sex", dimension="sex", label="{label}, {group} ({value})", source="x",
                  label_groups={"F": "female"})  # fmt: skip
    assert b.label_groups["F"] == "female"


@pytest.mark.parametrize(
    ("label", "parts"),
    [
        ("Tetanus vaccination coverage (Td or Tdap), adults 18 and older (BRFSS, by year)",
         ("Tetanus vaccination coverage (Td or Tdap)", "Tetanus vaccination coverage (Td or Tdap), adults 18 and older",
          "(BRFSS, by year)")),
        ("RSV vaccination coverage, adults 75 and older (ever vaccinated; a proportion (0 to 1))",
         ("RSV vaccination coverage", "RSV vaccination coverage, adults 75 and older",
          "(ever vaccinated; a proportion (0 to 1))")),
        ("Legionellosis cases, United States", ("Legionellosis cases", "Legionellosis cases, United States", "")),
    ],
)  # fmt: skip
def test_a_series_label_splits_into_its_name_head_and_aside(label: str, parts: tuple[str, str, str]) -> None:
    from health_data_registry.registry import Breakdown, label_parts

    assert label_parts(label) == parts
    # With no aside, "{label_head}, {value} {label_aside}" leaves no trailing space.
    b = Breakdown(by="sex", dimension="sex", label="{label_head}, {value} {label_aside}", source="x")
    series = next(s for d in REG for s in d.semantic.series if not s.label.endswith(")"))
    assert b.bind(series, "Female").label == f"{series.label}, Female"
