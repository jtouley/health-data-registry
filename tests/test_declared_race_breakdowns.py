"""Race and ethnicity breakdowns declared for strata already loaded: the maintainer's priority of 12 Dec 2026,
"Doctors need gender and race break downs".

Each test asks get_series for one group, on the real catalog, contracts and semantic models, with a few hand-written
records in the publisher's own field names and labels (hard rule 5). Each pins that the answer is the publisher's own
row, under its own label, never a figure worked out here and never another source's group.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import Breakdown, label_parts, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.source_cdc_haicviz_isa_helpers import BUG as ISA_BUG
from tests.source_cdc_haicviz_isa_helpers import DS as ISA
from tests.source_cdc_haicviz_isa_helpers import RECORDS as ISA_RECORDS
from tests.source_cdc_haicviz_isa_helpers import _row as isa_row

ROOT = Path(__file__).resolve().parents[1]
REG = load_registry(ROOT)
QUALIFIER = " (CDC's race label; the data don't say whether it counts Hispanic patients)"


def _ask(tmp_path: Path, ds: str, records: list[dict[str, Any]], **asked: Any) -> Any:
    lake = tmp_path / "lake"
    lake.mkdir(parents=True)
    f = tmp_path / f"{ds}.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, REG.get(ds), [raw_fetch(f"https://data.cdc.gov/resource/{ds}.json", records)], [f])
    eng = Engine(registry=REG, lake=lake)
    return tools.get_series(REG, eng, source_id=ds, fmt="json", **asked)


def _rows(out: Any) -> list[dict[str, Any]]:
    assert "rows" in out, out
    names = out["columns"]
    return [{n: row[i] for i, n in enumerate(names)} for row in out["rows"]]


def _abcs(bug: str, topic: str = "Case rates") -> list[dict[str, Any]]:
    """One year of CDC's ABCs table: the all-cases rate, one race group and the Race view's Overall row."""
    base = {"year": "2023", "units": "Per 100,000 population", "bacteria": bug, "topic": topic}
    return [
        {**base, "value": "9.0", "viewby": "Overall"},
        {**base, "value": "12.5", "viewby": "Race", "viewby2": "Black"},
        {**base, "value": "99.0", "viewby": "Race", "viewby2": "Overall"},
    ]


@pytest.mark.parametrize(
    ("ds", "bug", "topic", "asked"),
    [
        ("cdc_abcs_group_a_strep", "group A Streptococcus", "Case rates", "Black"),
        ("cdc_abcs_group_b_strep", "group B Streptococcus", "Case rates", "Black"),
        ("cdc_abcs_meningococcal", "Neisseria meningitidis", "Case rates", "Black"),
        ("cdc_abcs_pneumococcal", "Streptococcus pneumoniae", "Case Rates", "Black"),
        (
            "cdc_abcs_haemophilus_influenzae",
            "Haemophilus influenzae",
            "Case rates",
            "Black or African American",
        ),
    ],
)
def test_abcs_reads_cdcs_own_race_row(tmp_path: Path, ds: str, bug: str, topic: str, asked: str) -> None:
    # "Black or African American" is another spelling of the group "Black" (_question_words.yaml).
    got = _rows(_ask(tmp_path, ds, _abcs(bug, topic), condition=bug, measure="rate", race_ethnicity=asked))
    assert [(r["year"], r["value"]) for r in got] == [(2023, 12.5)]  # never the view's Overall row
    assert got[0]["condition"].endswith(f", Black{QUALIFIER}")


def test_haemophilus_race_rates_are_read_only_per_100000(tmp_path: Path) -> None:
    # #833: a Race-view row in other units (a count) is never read as the group's rate.
    records = _abcs("Haemophilus influenzae")
    records.append({**records[1], "year": "2022", "units": "Counts", "value": "40"})
    out = _ask(tmp_path, "cdc_abcs_haemophilus_influenzae", records, condition="Haemophilus influenzae",
               measure="rate", race_ethnicity="Black")  # fmt: skip
    assert [r["value"] for r in _rows(out)] == [12.5]


def test_abcs_black_is_never_read_as_non_hispanic_black(tmp_path: Path) -> None:
    out = _ask(tmp_path, "cdc_abcs_group_a_strep", _abcs("group A Streptococcus"),
               condition="group A Streptococcus", measure="rate", race_ethnicity="non-Hispanic Black")  # fmt: skip
    assert out["notes"][0].startswith("NOT EXACTLY WHAT WAS ASKED."), out["notes"]
    assert [r["value"] for r in _rows(out)] == [9.0]  # the all-cases rate, said to be everyone's
    assert any("under its own labels ('Black')" in n for n in out["notes"])


def test_isa_reads_cdcs_own_race_row(tmp_path: Path) -> None:
    records = [*ISA_RECORDS, isa_row("2020", "Case rates", "Race", "Black", "40.0")]
    out = _ask(tmp_path, ISA, records, condition=ISA_BUG, measure="rate", race_ethnicity="Black")
    assert [(r["year"], r["value"]) for r in _rows(out)] == [(2020, 40.0)]
    # CDC's table has no Race rows for 2021, and the note says so, naming no count a refresh would make wrong.
    assert any("no Race rows for 2021" in n for n in out["notes"])
    assert all("the data don't say whether it counts Hispanic patients" in r["condition"] for r in _rows(out))


def test_nchs_reads_its_race_row_by_a_declared_spelling(tmp_path: Path) -> None:
    record = {
        "end_date": "2026-01-03T00:00:00.000", "weekending_date": "2026-01-03T00:00:00.000", "mmwr_week": "53",
        "year": "2025", "state": "United States", "demographic_type": "Race/Ethnicity",
        "demographic_values": "Black, NH", "pathogen": "COVID-19", "total_deaths": "5000.0", "deaths": "150.0",
        "percent_deaths": "3.0",
    }  # fmt: skip
    out = _ask(tmp_path, "nchs_resp_deaths_pct", [record], condition="COVID-19 deaths", measure="percent",
               race_ethnicity="non-Hispanic Black")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [3.0]
    assert "Black, NH" in got[0]["condition"]


def _adult(group: str, est: str) -> dict[str, Any]:
    return {
        "vaccine": "Pneumococcal", "dose": "", "geography_type": "States/Local Areas", "geography": "Michigan",
        "fips": "26", "year_season": "2022", "dimension_type": ">=65 Years", "dimension": group,
        "coverage_estimate": est,
    }  # fmt: skip


def test_adult_vaccination_reads_cdcs_race_row_within_its_age_group(tmp_path: Path) -> None:
    records = [_adult("Overall", "68.0"), _adult("Hispanic", "55.0")]
    out = _ask(tmp_path, "cdc_adult_vax_coverage", records, condition="Pneumococcal vaccination",
               locations=["Michigan"], race_ethnicity="Hispanic")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [55.0]
    # The group sits before the series' method aside, with the age group it is within (#893).
    assert got[0]["condition"] == (
        "Pneumococcal vaccination coverage, adults 65 and older, Hispanic (BRFSS, by year)"
    )


def _flu(group_type: str, group: str, est: str) -> dict[str, Any]:
    return {
        "vaccine": "Seasonal Influenza", "geography_type": "States/Local Areas", "geography": "Michigan",
        "fips": "26", "year_season": "2024-25", "month": "5", "dimension_type": group_type, "dimension": group,
        "coverage_estimate": est,
    }  # fmt: skip


FLU = [_flu("Age", ">=18 Years", "42.0"), _flu("Race and Ethnicity", "Asian, Non-Hispanic", "22.5")]


def test_flu_race_rows_say_the_ages_cdcs_dashboard_names(tmp_path: Path) -> None:
    out = _ask(tmp_path, "cdc_fluvaxview_coverage", FLU, condition="Influenza vaccination",
               race_ethnicity="Asian, NH")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [22.5]
    assert (
        "Asian, Non-Hispanic" in got[0]["condition"]
        and "ages 6 months and older on CDC's dashboard" in got[0]["condition"]
    )


def test_flu_race_and_age_together_are_never_read_from_one_column(tmp_path: Path) -> None:
    out = _ask(tmp_path, "cdc_fluvaxview_coverage", FLU, condition="Influenza vaccination",
               race_ethnicity="Asian, NH", age_group="18+")  # fmt: skip
    notes = " ".join(out["notes"])
    assert out["notes"][0].startswith("NOT EXACTLY WHAT WAS ASKED."), out["notes"]
    assert "by age group and by race and ethnicity together yet" in notes


def test_covid_race_rows_are_for_all_adults(tmp_path: Path) -> None:
    record = {
        "vaccine": "COVID", "geographic_level": "National", "geographic_name": "National",
        "demographic_level": "Race and Ethnicity", "demographic_name": "Hispanic", "indicator_label": "Up-to-date",
        "indicator_category_label": "Yes", "week_ending": "2025-11-01T00:00:00.000", "estimate": "11.0",
        "suppression_flag": "0",
    }  # fmt: skip
    out = _ask(tmp_path, "cdc_covid_adult_coverage", [record], condition="COVID-19 vaccination",
               race_ethnicity="Hispanic")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [11.0]
    assert "all adults the survey covers" in got[0]["condition"] and "65" not in got[0]["condition"]


def _rsv(level: str, name: str, est: str) -> dict[str, Any]:
    return {
        "vaccine": "RSV", "age_group": "75+ years", "geography_level": "National", "geography_name": "National",
        "demographic_level": level, "demographic_name": name, "indicator_label": "Up-to-date",
        "indicator_category_label": "Yes", "week_ending": "2025-11-01T00:00:00.000", "estimate": est,
        "suppression_flag": "0",
    }  # fmt: skip


def test_rsv_race_rows_keep_their_age_group(tmp_path: Path) -> None:
    records = [_rsv("Overall", "75+ years", "0.41"), _rsv("Race and Ethnicity", "Hispanic", "0.35")]
    out = _ask(tmp_path, "cdc_rsv_adult_coverage", records, condition="RSV vaccination",
               race_ethnicity="Hispanic")  # fmt: skip
    got = _rows(out)
    assert [r["value"] for r in got] == [0.35]
    # The group comes before the long method aside, right after the age group it is within (#893).
    assert got[0]["condition"] == (
        "RSV vaccination coverage, adults 75 and older, Hispanic (ever vaccinated, NIS-FRVM survey, weekly "
        "cumulative; a proportion from 0 to 1 as CDC publishes it)"
    )


@pytest.mark.parametrize(
    ("label", "parts"),
    [
        ("Tetanus coverage (Td or Tdap), adults (BRFSS, by year)", ("Tetanus coverage (Td or Tdap), adults",
                                                                    "(BRFSS, by year)")),
        ("RSV coverage (ever vaccinated; a proportion (0 to 1))", ("RSV coverage",
                                                                   "(ever vaccinated; a proportion (0 to 1))")),
        ("Legionellosis cases, United States", ("Legionellosis cases, United States", "")),
    ],
)  # fmt: skip
def test_a_series_label_splits_into_its_head_and_aside(label: str, parts: tuple[str, str]) -> None:
    assert label_parts(label) == parts
    # With no aside, "{label_head}, {value} {label_aside}" leaves no trailing space.
    b = Breakdown(by="sex", dimension="sex", label="{label_head}, {value} {label_aside}", source="x")
    series = next(s for d in REG for s in d.semantic.series if not s.label.endswith(")"))
    assert b.bind(series, "Female").label == f"{series.label}, Female"


def test_an_age_groups_covered_ages_are_not_carried_to_a_race_row() -> None:
    # A race row read from an age series comes from another grouping of the table: the series' ages aren't its own.
    ds = REG.get("cdc_fluvaxview_coverage")
    b = next(b for b in ds.semantic.breakdowns if b.by == "race_ethnicity")
    series = next(s for s in ds.semantic.series if s.covers_ages is not None)
    assert b.bind(series, "Hispanic").covers_ages is None
