"""CDC's AtlasPlus Historical Data Extract (cdc_atlasplus_hiv_historic): national HIV indicators by gender identity,
age, race/ethnicity and transmission category, 2014-2024, through the real catalog.

Synthetic records only (hard rule 5): the counts and rates below are made up; the field names and labels are CDC's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_atlasplus_hiv_historic"
URL = "https://www.cdc.gov/nchhstp/media/files/2025/05/AtlasPlus_historic-data-extract_20250430_1.csv"
A, R, G, T = (
    "Ages 13 years and older",
    "All races/ethnicities",
    "All gender identities",
    "All transmission categories",
)
DNA = "Data not available"


def _row(ind: str, year: str, age: str, race: str, sex: str, cases: str, rate: str, pop: str = "NULL",
         lci: str = "NULL", uci: str = "NULL") -> dict[str, str]:  # fmt: skip
    return {"Indicator": ind, "Year": year, "Geography": "US", "Age Group": age, "Race/Ethnicity": race, "Sex": sex,
            "Transmission Category": T, "Cases": cases, "Rate per 100000": rate, "Rate LCI": lci, "Rate UCI": uci,
            "Population": pop, "document_url": URL, "document_sha256": "1" * 64,
            "document_retrieved_at": "2026-12-12T00:00:00+00:00"}  # fmt: skip


RECORDS = [
    _row("HIV diagnoses", "2021", A, R, G, "1000", "10.0", "10000000"),
    _row("HIV diagnoses", "2022", A, R, G, "1100", "11.0", "10000000"),
    _row("HIV diagnoses", "2024", A, R, G, "1200", DNA),
    _row("HIV diagnoses", "2022", A, R, "Woman", "200", DNA),
    _row("HIV diagnoses", "2022", A, R, "Man", "800", DNA),
    _row("HIV diagnoses", "2022", A, R, "Transgender woman", "30", DNA),
    _row("HIV diagnoses", "2022", A, R, "Additional gender identity (AGI)", DNA, DNA),
    _row("HIV diagnoses", "2022", "13-24", R, G, "300", "8.0", "3750000"),
    _row("HIV diagnoses", "2022", "13–19", R, G, "90", "4.0", "2250000"),
    _row("HIV diagnoses", "2022", A, "Black/African American", G, "450", "35.0", "1285714"),
    _row("HIV diagnoses", "2022", A, "White", G, "250", "4.0", "6250000"),
    _row("HIV diagnoses", "2022", A, "Hispanic/Latino", G, "300", "15.0", "2000000"),
    _row("HIV diagnoses", "2022", A, "American Indian/Alaska Native", G, "10", "5.0", "200000"),
    _row("HIV deaths", "2022", A, R, G, "500", "5.0", "10000000"),
    _row("Linkage to HIV care", "2022", A, R, G, "880", "80.0", "1100"),
    _row("Unstable Housing or Homelessness", "2022", A, R, "Man", DNA, "17.0", lci="15.0", uci="19.0"),
    _row(
        "Unstable Housing or Homelessness", "2022", A, R, "Transgender", DNA, "40.0", lci="30.0", uci="50.0"
    ),
    _row("HIV Stigma", "2022", A, R, "Transgender", DNA, "30.5", lci="25.0", uci="36.0"),
]


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "a.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(URL, RECORDS)], [f])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_the_catalog_says_the_file_is_discontinued_and_pinned() -> None:
    ds = load_registry(ROOT).get(DS)
    assert ds.entry.discontinued is not None
    assert "no longer being updated" in ds.entry.discontinued.statement
    assert ds.entry.source.config().expected_sha256 is not None
    assert ds.contract.total_rows is None or ds.contract.total_rows == "none"


def test_every_series_pins_every_group_to_cdcs_all_groups_category() -> None:
    """A plain series reads CDC's all-groups row of every grouping column, so nothing is ever added across groups."""
    for s in load_registry(ROOT).get(DS).semantic.series:
        assert s.filters == {"age": A, "race": R, "gender": G, "transmission": T}, s.label


def test_a_plain_hiv_question_reads_diagnoses_and_cdcs_rate(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS,
                                   measure="cases", fmt="json"))  # fmt: skip
    # A pinned source reads its gated series too (deaths, prevalence, AIDS), each under its own label.
    diag = [r for r in rows if r["condition"].startswith("HIV diagnoses,")]
    assert sorted((r["year"], r["value"]) for r in diag) == [(2021, 1000.0), (2022, 1100.0), (2024, 1200.0)]
    rates = _table(tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS,
                                    measure="rate", fmt="json"))  # fmt: skip
    # CDC's own rates, never recomputed; 2024 has CDC's text in place of a rate, shown, never a zero.
    got = {r["year"]: r["value"] for r in rates if r["condition"].startswith("HIV diagnosis rate")}
    assert got[2021] == 10.0 and got[2022] == 11.0
    assert got.get(2024) in (None, "")


def test_women_reads_cdcs_gender_identity_row_and_says_so(real: tuple[Registry, Engine]) -> None:
    """'in women' reads CDC's 'Woman' gender identity row, and the answer says the figures are by gender identity,
    the category CDC's column 'Sex' holds in this file."""
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS,
                                   measure="cases", sex="women", fmt="json"))  # fmt: skip
    assert [(r["year"], r["value"]) for r in rows if r["condition"].startswith("HIV diagnoses,")] == [
        (2022, 200.0)
    ]
    assert rows and all("gender identity: Woman" in r["condition"] for r in rows), rows


def test_transgender_women_reads_cdcs_own_category(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS,
                                   measure="cases", sex="transgender women", fmt="json"))  # fmt: skip
    assert [(r["year"], r["value"]) for r in rows if r["condition"].startswith("HIV diagnoses,")] == [
        (2022, 30.0)
    ]
    assert all("gender identity: Transgender woman" in r["condition"] for r in rows), rows


def test_an_age_group_reads_cdcs_own_row_never_a_sum(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS,
                                   measure="cases", age_group="13-24", fmt="json"))  # fmt: skip
    assert [(r["year"], r["value"]) for r in rows if r["condition"].startswith("HIV diagnoses,")] == [
        (2022, 300.0)
    ]


def test_deaths_and_care_answer_only_when_asked() -> None:
    """Asked across sources, a plain HIV question reads diagnoses; a source pinned by id reads its gated series too."""
    reg = load_registry(ROOT)
    plain = {s.metric for d, s in tools.series_for(reg, "HIV", None, None) if d.id == DS}
    assert "hiv_deaths" not in plain and "linkage_to_care" not in plain
    assert "hiv_diagnoses" in plain
    deaths = {s.metric for d, s in tools.series_for(reg, "HIV deaths", None, None) if d.id == DS}
    assert "hiv_deaths" in deaths


_COLS = {"indicator": "VARCHAR", "year": "BIGINT", "geography": "VARCHAR", "age_group": "VARCHAR",
         "race_ethnicity": "VARCHAR", "sex": "VARCHAR", "transmission_category": "VARCHAR", "cases": "BIGINT",
         "cases_flag": "VARCHAR", "rate": "DOUBLE", "rate_flag": "VARCHAR", "rate_lci": "DOUBLE",
         "rate_uci": "DOUBLE"}  # fmt: skip


def _status(rows: list[dict[str, Any]], rule_id: str) -> str:
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(DS).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for r in rows:
        full = {"indicator": "HIV diagnoses", "year": 2022, "geography": "US", "age_group": A, "race_ethnicity": R,
                "sex": G, "transmission_category": T, "cases": 1, "cases_flag": None, "rate": 1.0,
                "rate_flag": None, "rate_lci": None, "rate_uci": None, **r}  # fmt: skip
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' * len(_COLS))})", [full[c] for c in _COLS])
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


def test_each_rule_fires_on_the_case_it_names() -> None:
    assert _status([{}], "sex_is_a_gender_identity_category") == "pass"
    assert _status([{"sex": "Female"}], "sex_is_a_gender_identity_category") == "fail"
    assert _status([{}], "geography_is_the_united_states") == "pass"
    assert _status([{"geography": "MI"}], "geography_is_the_united_states") == "fail"
    assert _status([{"indicator": "HIV diagnosis"}], "indicator_is_a_published_indicator") == "fail"
    assert _status([{}, {}], "one_row_per_cell") == "warn"
    assert _status([{"cases": None, "cases_flag": DNA}], "a_count_or_cdc_text") == "pass"
    assert _status([{"cases": None}], "a_count_or_cdc_text") == "warn"
    assert _status([{"rate": None, "rate_flag": None}], "a_rate_or_cdc_text") == "warn"
    ok = {"indicator": "Unstable Housing or Homelessness", "rate": 17.0, "rate_lci": 15.0, "rate_uci": 19.0}
    assert _status([ok], "interval_around_the_estimate") == "pass"
    assert _status([{**ok, "rate": 20.0}], "interval_around_the_estimate") == "warn"
    assert (
        _status([{**ok, "rate": 101.0, "rate_uci": 102.0}], "care_and_mmp_percents_between_0_and_100")
        == "warn"
    )


def test_deaths_aids_and_prevalence_suggest_no_gbd_measure() -> None:
    """All-cause deaths among persons with HIV, AIDS classifications and prevalence are not what GBD's HIV/AIDS
    deaths or incidence count, so get_aligned_with_gbd names the cause but suggests no call for them."""
    by_metric = {s.metric: s for s in load_registry(ROOT).get(DS).semantic.series}
    for m in ("hiv_deaths", "aids_deaths", "aids_classifications", "hiv_prevalence", "aids_prevalence"):
        assert by_metric[m].no_gbd_measure, m
    assert by_metric["hiv_diagnoses"].no_gbd_measure is None


def test_the_caveats_say_a_computed_rate_would_understate() -> None:
    caveats = " ".join(load_registry(ROOT).get(DS).entry.caveats)
    assert "aged 13 and older" in caveats and "understate" in caveats


def test_a_race_group_reads_cdcs_own_row_under_cdcs_label(real: tuple[Registry, Engine]) -> None:
    """CDC's 'Black/African American' row, read as CDC writes it, with CDC's note that each race group is
    non-Hispanic beside it; never a figure worked out here."""
    reg, eng = real
    rows = _table(tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS,
                                   measure="cases", race_ethnicity="Black/African American", fmt="json"))  # fmt: skip
    diag = [r for r in rows if r["condition"].startswith("HIV diagnoses,")]
    assert [(r["year"], r["value"]) for r in diag] == [(2022, 450.0)]
    assert all("race/ethnicity: Black/African American" in r["condition"] for r in rows), rows
    assert all("non-Hispanic" in r["condition"] for r in rows), rows


def _diag(reg: Registry, eng: Engine, race: str | None) -> Any:
    return tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS, measure="cases",
                            race_ethnicity=race, fmt="json")  # fmt: skip


def _diag_values(out: Any) -> list[tuple[int, float]]:
    rows = out.get("rows") or [] if isinstance(out, dict) else []
    at = {c: i for i, c in enumerate(out.get("columns") or [])} if isinstance(out, dict) else {}
    return [
        (r[at["year"]], r[at["value"]]) for r in rows if str(r[at["condition"]]).startswith("HIV diagnoses,")
    ]


@pytest.mark.parametrize("race", ["Black", "White", "Asian", "American Indian or Alaska Native", "AI/AN"])
def test_a_group_of_any_origin_is_not_read_as_cdcs_non_hispanic_group(real: tuple[Registry, Engine],
                                                                       race: str) -> None:  # fmt: skip
    """CDC's race groups are non-Hispanic (AtlasPlus technical notes), so a group of any Hispanic origin reads none
    of them; the answer names CDC's own groups instead (hard rule 1; the semantic model's label_groups)."""
    reg, eng = real
    out = _diag(reg, eng, race)
    assert "for everyone, not for the group asked" in out["notes"][0], out
    assert _diag_values(out) == _diag_values(_diag(reg, eng, None)), out  # everyone's figures, no group's
    assert "Black/African American" in str(out), out


@pytest.mark.parametrize(
    ("race", "value"),
    [
        ("non-Hispanic White", 250.0),
        ("White, non-Hispanic", 250.0),
        ("non-Hispanic Black", 450.0),
        ("Black/African American", 450.0),
        ("non-Hispanic American Indian or Alaska Native", 10.0),
        ("Hispanic", 300.0),
        ("Hispanic/Latino", 300.0),
    ],
)
def test_the_non_hispanic_group_and_cdcs_own_label_read_cdcs_row(real: tuple[Registry, Engine], race: str,
                                                                  value: float) -> None:  # fmt: skip
    reg, eng = real
    assert _diag_values(_diag(reg, eng, race)) == [(2022, value)]


def test_all_races_reads_the_all_groups_row(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    assert (2022, 1100.0) in _diag_values(_diag(reg, eng, "all races"))


def test_a_label_group_must_be_one_the_question_words_declare(tmp_path: Path) -> None:
    """A breakdown's label_groups names only groups _question_words.yaml declares, so a label is never matched by
    words nobody declared."""
    import shutil

    from health_data_registry.registry import RegistryError

    root = tmp_path / "repo"
    for d in ("catalog", "contracts", "semantic", "control_plane"):
        shutil.copytree(ROOT / d, root / d)
    p = root / "semantic" / "cdc_atlasplus_hiv_historic.yaml"
    p.write_text(p.read_text().replace('"White": "non-hispanic white"', '"White": "white people, any kind"'))
    with pytest.raises(RegistryError, match="label group 'white people, any kind'"):
        load_registry(root)


def test_a_pinned_source_that_answers_with_case_counts_is_never_said_to_count_none(
    real: tuple[Registry, Engine],
) -> None:
    """#818, 1: a plain HIV question pinned to this source reads its diagnoses (cases) beside its gated series
    (deaths, prevalence); the answer never says the source counts no cases."""
    reg, eng = real
    out = tools.get_series(reg, eng, condition="HIV", locations=["United States"], source_id=DS, fmt="json")
    assert isinstance(out, dict) and "cases" in {r[8] for r in out["rows"]}, out
    assert not any("counts no cases" in n for n in out["notes"]), out["notes"]


def test_a_subgroup_only_another_series_has_is_named_as_the_subgroup_not_the_place(
    real: tuple[Registry, Engine],
) -> None:
    """#818, 2: the diagnoses rows publish 'Transgender woman', the Medical Monitoring Project housing rows don't.
    A housing question for transgender women used to be bound to that label, read no row, and be told that no row
    matches 'United States'. The labels are read from the series' own rows, so the answer says the subgroup asked
    isn't published for it and names the labels it has; it never blames the place."""
    reg, eng = real
    out = tools.get_series(reg, eng, condition="HIV housing", locations=["United States"], source_id=DS,
                           sex="transgender women", fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out.get("refused") == "no_breakdown", out
    said = json.dumps(out)
    assert "no row matches 'United States'" not in said and "transgender women" in out["message"]
    housing = next(v for k, v in out["available"].items() if k.endswith("sex values"))
    assert (
        "Transgender woman" not in housing
    )  # a label only the diagnoses rows have is never offered for housing
    assert "Transgender" in housing  # the survey's own label, named so the physician can ask with it


def test_subgroup_labels_come_from_a_named_metrics_own_rows_only(tmp_path: Path) -> None:
    """#870's reviews: Engine.distinct_values reads a column's values in one metric's own rows, its reviewed filters
    and its total-row exclusion, looked up from the semantic model by name; no caller passes SQL text, and a name
    the model doesn't declare is refused."""
    from tests import test_analysis as toy

    reg, eng = toy.build(tmp_path)
    col = reg.get("toy_weekly").semantic.dimension("state").column
    every = eng.distinct_values("toy_weekly", col)
    assert "US RESIDENTS" in every  # the publisher's total row is in the table
    assert eng.distinct_values("toy_weekly", col, metric="annual") == [
        v for v in every if v != "US RESIDENTS"
    ]
    assert eng.distinct_values("toy_weekly", col, metric="us_annual") == ["US RESIDENTS"]  # its own filter
    with pytest.raises(KeyError, match="no_such_metric"):
        eng.distinct_values("toy_weekly", col, metric="no_such_metric")


def test_every_count_series_counts_persons_aged_13_and_older() -> None:
    """#859: CDC's 'Ages 13 years and older' row is the ages each count covers, so the rate tools divide it by the
    Census population of those ages; CDC's own rates and percents declare none."""
    for s in load_registry(ROOT).get(DS).semantic.series:
        if s.measure in ("cases", "deaths"):
            assert s.ages is not None and s.ages.key == (13, None), s.label
        else:
            assert s.ages is None, s.label


def test_the_rate_tools_read_only_the_all_groups_count() -> None:
    """A subgroup (one age group, sex or race and ethnicity group) keeps the all-groups row's ages, which name that
    row's ages and not the subgroup's own population, so the rate tools never read a subgroup: each count series
    they work from reads CDC's all-ages-13-and-over, all-groups row."""
    from health_data_registry import analysis

    reg = load_registry(ROOT)
    counts = [s for _, s in analysis.count_series(reg, "HIV diagnoses", source_id=DS)]
    assert [s.metric for s in counts] == ["hiv_diagnoses"]
    assert {k: counts[0].filters[k] for k in ("age", "race", "gender")} == {"age": A, "race": R, "gender": G}


# A synthetic all-ages Census denominator (census_county_pop): one state row a year.
POP = [{"SUMLEV": "040", "REGION": "1", "DIVISION": "2", "STATE": "26", "COUNTY": "000", "STNAME": "Michigan",
        "CTYNAME": "Michigan", "YEAR": str(y), "POPESTIMATE": "1000000"} for y in range(2020, 2025)]  # fmt: skip


def test_get_rate_divides_the_national_count_by_the_real_census_population_aged_13_and_over(
    tmp_path: Path,
) -> None:
    """#859, through get_rate on the real semantic models: the national diagnoses count is divided by the Census
    population of the nation aged 13 and over (census_state_pop_age), not the whole population (census_county_pop),
    and the row says so. Where no population of those ages is loaded, the generic rule (test_analysis_sources)
    divides by the whole population and says so; both real Census files start in 2020."""
    from health_data_registry import analysis
    from tests.smoke.fixtures import CENSUS, CENSUS_URL
    from tests.source_census_state_pop_age_helpers import _load as load_census
    from tests.source_census_state_pop_age_helpers import expected

    lake = tmp_path / "lake"
    lake.mkdir()
    reg = load_census(ROOT, lake)
    f = tmp_path / "a.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(DS), [raw_fetch(URL, RECORDS)], [f])
    p = tmp_path / "pop.ndjson"
    write_ndjson(p, POP)
    build_snapshot(lake, reg.get(CENSUS), [raw_fetch(CENSUS_URL, POP)], [p])
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    out = analysis.get_rate(reg, eng, condition="HIV diagnoses", year=2021, year_end=2022,
                            locations=["United States"], source_id=DS, fmt="json")  # fmt: skip
    rows = {r["year"]: r for r in _table(out)}
    assert sorted(rows) == [2021, 2022]
    for year, cases in ((2021, 1000), (2022, 1100)):
        r = rows[year]
        band = expected("26", year, 13, None) + expected("39", year, 13, None)
        assert r["cases"] == cases and r["population"] == band
        assert r["population_source"] == "census_state_pop_age"
        assert r["rate_per_100k"] == pytest.approx(cases / band * 1e5, abs=0.05)
        assert r["flags"] == analysis._ages_matched("people aged 13 and over")
