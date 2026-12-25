"""Age and sex breakdowns declared for strata already loaded (the maintainer's priority of 12 Dec 2026: "Doctors need
gender and race break downs").

Each source here already loaded its publisher's age and sex rows, but no series read them. Each test asks
get_series for one subgroup on the real catalog, contracts and semantic models and each source's own hand-written
records (hard rule 5), and pins that the answer is the publisher's own row for that group, labelled with the
publisher's label, never a figure worked out here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests import source_cdc_abcs_group_a_strep_helpers as gas
from tests import source_cdc_abcs_group_b_strep_helpers as gbs
from tests import source_cdc_abcs_meningococcal_helpers as imd
from tests import source_cdc_abcs_pneumococcal_helpers as ipd
from tests import source_cdc_haicviz_isa_helpers as isa
from tests import source_cdc_haicviz_mugsi_helpers as mugsi
from tests import source_cdc_lyme_county_helpers as lyme
from tests import source_nchs_resp_deaths_pct_helpers as nchs
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
REG = load_registry(ROOT)


def _engine(tmp_path: Path, records: dict[str, list[dict[str, Any]]]) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir(parents=True)
    for ds, rows in records.items():
        f = tmp_path / f"{ds}.ndjson"
        write_ndjson(f, rows)
        build_snapshot(lake, REG.get(ds), [raw_fetch(f"https://data.cdc.gov/resource/{ds}.json", rows)], [f])
    return Engine(registry=REG, lake=lake)


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


# (source, its records, condition, subgroup argument, asked, the publisher's row: (year, value), label ending)
CASES = [
    (gas.DS, gas.RECORDS, gas.BUG, "age_group", "65+", (2022, 20.0), ", ages ≥65 years old"),
    (gas.DS, gas.RECORDS, gas.BUG, "sex", "women", (2022, 7.0), ", Female"),
    (gbs.DS, gbs.RECORDS, gbs.LABEL, "age_group", "65+", (2020, 22.0), ", ages ≥65 years old"),
    (imd.DS, imd.RECORDS, imd.BUG, "age_group", "18-22", (2019, 0.40), ", ages 18-22 years old"),
    (imd.DS, imd.RECORDS, imd.BUG, "sex", "Female", (2019, 0.12), ", Female"),
    (ipd.DS, ipd.RECORDS, ipd.BUG, "age_group", "65+", (2023, 30.0), ", ages ≥65 years old"),
    (isa.DS, isa.RECORDS, isa.BUG, "age_group", "over 65", (2021, 55.0), ", ages > 65 years"),
]


@pytest.mark.parametrize(("ds", "records", "condition", "kind", "asked", "row", "ending"), CASES)
def test_a_subgroup_question_reads_the_publishers_own_row(
    tmp_path: Path, ds: str, records: list[dict[str, Any]], condition: str, kind: str, asked: str,
    row: tuple[int, float], ending: str,
) -> None:  # fmt: skip
    eng = _engine(tmp_path, {ds: records})
    out = tools.get_series(
        REG, eng, condition=condition, measure="rate", source_id=ds, fmt="json", **{kind: asked}
    )
    got = _rows(out)
    assert [(r["year"], r["value"]) for r in got] == [row]
    assert all(r["condition"].endswith(ending) for r in got), got


def test_a_publisher_without_a_sex_view_says_so(tmp_path: Path) -> None:
    # CDC publishes group B strep and pneumococcal rates by age and race only: no sex row is ever worked out.
    for mod, condition in ((gbs, gbs.LABEL), (ipd, ipd.BUG)):
        eng = _engine(tmp_path / mod.DS, {mod.DS: mod.RECORDS})
        out = tools.get_series(REG, eng, condition=condition, source_id=mod.DS, sex="women", fmt="json")
        # Everyone's rows, said to be everyone's.
        assert isinstance(out, dict) and "for everyone, not for the group asked" in out["notes"][0], out


def test_mugsi_reads_each_organisms_own_age_row(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {mugsi.DS: mugsi.RECORDS})
    out = tools.get_series(
        REG, eng, condition="CRE", measure="rate", source_id=mugsi.DS, age_group="80+", fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _rows(out)] == [(2022, 30.2)]


def test_mugsi_keeps_cdcs_empty_sex_cell_empty(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {mugsi.DS: mugsi.RECORDS})
    out = tools.get_series(
        REG, eng, condition="CRAB", measure="rate", source_id=mugsi.DS, sex="men", fmt="json"
    )
    assert [(r["year"], r["value"]) for r in _rows(out)] == [(2022, None)]  # never a 0


def test_lyme_adds_only_the_cases_cdc_records_in_the_group(tmp_path: Path) -> None:
    # 2023, Michigan: a confirmed woman 20+ (3), a probable boy 0-19 (2), and a case whose sex and age CDC
    # suppressed (1), which is in no group.
    eng = _engine(tmp_path, {lyme.NOW: lyme.RECORDS[lyme.NOW]})
    out = tools.get_series(
        REG,
        eng,
        condition="Lyme disease",
        locations=["Michigan"],
        source_id=lyme.NOW,
        sex="women",
        fmt="json",
    )
    got = {(r["condition"], r["value"]) for r in _rows(out)}
    assert ("Lyme disease cases, confirmed and probable (2022 onward case definition), Female", 3) in got
    # Said in the answer, not only in the model: a case whose sex CDC suppressed is in no group.
    assert any("in no sex group" in n for n in out["notes"]), out["notes"]
    out = tools.get_series(
        REG,
        eng,
        condition="Lyme disease",
        locations=["Michigan"],
        source_id=lyme.NOW,
        age_group="0-19",
        fmt="json",
    )
    got = {(r["condition"], r["value"]) for r in _rows(out)}
    assert ("Lyme disease cases, confirmed and probable (2022 onward case definition), ages 0-19", 2) in got
    assert any("in no age group" in n for n in out["notes"]), out["notes"]


_AR = {"source": "state", "year": "2022", "geography": "Michigan", "event_type": "All Infectious Event Type Data",
       "phenotype": "Methicillin-resistant Staphylococcus aureus", "teaching_hospital": "All Teaching Hospitals Data",
       "hospital_size": "All Hospital Size Data", "facility": "All Facility Data", "procedure": "All Procedure Data",
       "location": "All Location within Hospital Data", "suppressed": "N", "display_tested": "Y"}  # fmt: skip
AR_ROWS = [
    {**_AR, "age_category": "All Ages Data", "sex": "All Sexes (total)", "isolates_tested": "1000",
     "resistant_isolates": "400", "percent_resistant": "40.0", "lower_confidence_interval": "37.0",
     "upper_confidence_interval": "43.0"},
    {**_AR, "age_category": "All Ages Data", "sex": "Female", "isolates_tested": "450", "resistant_isolates": "162",
     "percent_resistant": "36.0", "lower_confidence_interval": "31.6", "upper_confidence_interval": "40.6"},
    {**_AR, "age_category": "Pediatric", "sex": "All Sexes (total)", "isolates_tested": "80",
     "resistant_isolates": "24", "percent_resistant": "30.0", "lower_confidence_interval": "20.3",
     "upper_confidence_interval": "41.3"},
    # A row pinned on another stratifier (one infection type): never read as the women's or children's figure.
    {**_AR, "event_type": "CLABSI", "age_category": "All Ages Data", "sex": "Female", "isolates_tested": "100",
     "resistant_isolates": "50", "percent_resistant": "50.0", "lower_confidence_interval": "39.8",
     "upper_confidence_interval": "60.2"},
]  # fmt: skip


@pytest.mark.parametrize(
    ("kind", "asked", "row"),
    [
        ("sex", "women", (36.0, 31.6, 40.6, ", Female")),
        ("age_group", "Pediatric", (30.0, 20.3, 41.3, ", Pediatric")),
    ],
)
def test_nhsn_reads_its_own_subgroup_cell_with_its_interval(
    tmp_path: Path, kind: str, asked: str, row: tuple[float, float, float, str]
) -> None:
    eng = _engine(tmp_path, {"cdc_nhsn_ar_hai": AR_ROWS})
    out = tools.get_series(
        REG, eng, condition="Methicillin-resistant Staphylococcus aureus", locations=["Michigan"],
        source_id="cdc_nhsn_ar_hai", fmt="json", **{kind: asked},
    )  # fmt: skip
    got = [(r["value"], r["lower"], r["upper"], r["condition"]) for r in _rows(out)]
    assert len(got) == 1 and got[0][:3] == row[:3] and got[0][3].endswith(row[3]), got


def test_nhsn_sex_and_age_together_are_never_read_from_one_cell(tmp_path: Path) -> None:
    # The by-sex metric holds all ages: binding an age group on top of it would ask for two ages at once and come
    # back empty without a word. It is said instead.
    eng = _engine(tmp_path, {"cdc_nhsn_ar_hai": AR_ROWS})
    out = tools.get_series(
        REG, eng, condition="Methicillin-resistant Staphylococcus aureus", locations=["Michigan"],
        source_id="cdc_nhsn_ar_hai", sex="women", age_group="Pediatric", fmt="json",
    )  # fmt: skip
    assert isinstance(out, dict) and "for everyone, not for the group asked" in out["notes"][0], out
    assert any("by sex and by age group together yet" in n for n in out["notes"])


@pytest.mark.parametrize(("asked", "label"), [("65+", "65+ years"), ("65 years old and older", "65+ years")])
def test_nchs_age_group_picks_its_own_series(tmp_path: Path, asked: str, label: str) -> None:
    eng = _engine(tmp_path, {nchs.DS: nchs.RECORDS})
    out = tools.get_series(
        REG,
        eng,
        condition="COVID-19 deaths",
        measure="percent",
        source_id=nchs.DS,
        age_group=asked,
        fmt="json",
    )
    got = _rows(out)
    assert got and all(
        r["condition"].startswith(f"COVID-19 deaths as a percent of all deaths, ages {label}") for r in got
    )
    assert {r["value"] for r in got} == {2.0}


def test_abcs_age_matches_cdcs_years_old_label_in_every_spelling(tmp_path: Path) -> None:
    eng = _engine(tmp_path, {gas.DS: gas.RECORDS})
    for asked in ("65+", "65 and older", "65 years old and older", "≥65 years old"):
        out = tools.get_series(
            REG, eng, condition=gas.BUG, measure="rate", source_id=gas.DS, age_group=asked, fmt="json"
        )
        assert [(r["year"], r["value"]) for r in _rows(out)] == [(2022, 20.0)], asked


@pytest.mark.parametrize(("asked", "sex"), [("women", "Female"), ("men", "Male")])
def test_nchs_age_series_collapse_to_one_all_ages_row_by_sex(tmp_path: Path, asked: str, sex: str) -> None:
    """NCHS has no sex-by-age rows, so the three age series of one cause read the same Female or Male rows once
    bound (#446): one is kept, and its label says all ages, never the age of whichever series came first."""
    ds = REG.get(nchs.DS)
    by_age = [s for s in ds.semantic.series if s.condition == "COVID-19 deaths"]
    assert [s.filters["group"] for s in by_age] == ["0-17 years", "18-64 years", "65+ years"]
    females_and_males = [
        {**nchs.RECORDS[0], "demographic_type": "Sex", "demographic_values": v} for v in ("Female", "Male")
    ]
    eng = _engine(tmp_path, {nchs.DS: [*nchs.RECORDS, *females_and_males]})
    got, _, _ = tools.with_breakdowns(REG, eng, [(ds, s) for s in by_age], {"sex": asked})
    assert [(s.label, s.filters) for _, s in got] == [
        (
            f"COVID-19 deaths as a percent of all deaths, {sex}, all ages (NCHS, national, weekly, provisional)",
            {"cause": "COVID-19", "group_kind": "Sex", "group": sex},
        )
    ]
