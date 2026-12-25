"""The analysis tools end to end on a synthetic registry and lake (no public data).

Three toy sources: weekly notifiable-disease counts with a running year-to-date total (the NNDSS shape), a
Census-like population by state and year, and age-specific counts with age-specific populations. Expected
numbers are worked out here from the generated records, independently of the tools' SQL.
"""

from __future__ import annotations

import dataclasses
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, stats, tools
from health_data_registry.period_status import PART_YEAR
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import LOGICAL_TYPES, Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

YEARS = range(2015, 2025)  # 2024 is provisional: no 2025 table has restated it yet
WEEKS = range(1, 53)
AREAS = ["MICHIGAN", "OHIO", "NEW YORK", "WYOMING", "VERMONT", "MAINE", "US RESIDENTS"]
POP = {
    "Michigan": 10_000_000,
    "Ohio": 11_800_000,
    "New York": 19_500_000,
    "Wyoming": 580_000,
    "Vermont": 640_000,
    "Maine": 1_390_000,
}
SUPPRESSED = ("OHIO", 2022, 30)


def catalog(ds: str, *, geography: str = "[nation, state]") -> str:
    return f"""\
id: {ds}
title: Toy {ds}
agency: CDC
publisher: Toy publisher
level: federal
country: US
research_areas: [infectious_disease]
years: {{start: 2015, end: 2024}}
geography: {geography}
shape: surveillance_series
grain: toy rows
refresh: weekly
licence: {{id: public-domain-us-federal, redistribution: true, terms_url: "https://www.usa.gov/government-works"}}
citation: "Toy {ds}."
source:
  portal: socrata
  host: data.cdc.gov
  dataset: toy0-{ds[:4]}
  landing_url: https://data.cdc.gov/d/{ds}
  api_url: https://data.cdc.gov/resource/{ds}.json
codebook_url: https://data.cdc.gov/d/{ds}
caveats: [Toy caveat.]
contract: contracts/{ds}.odcs.yaml
semantic_model: semantic/{ds}.yaml
status: draft
"""


def prop(name: str, typ: str, role: str, desc: str = "toy column", required: bool = False) -> str:
    return (
        f"      - {{name: {name}, physicalType: {typ}, logicalType: {sorted(LOGICAL_TYPES[typ])[0]}, required: {str(required).lower()}, "
        f"description: {desc}, customProperties: [{{property: role, value: {role}}}]}}\n"
    )


NONE_RULE = '  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}\n'

CASES_RULES = """\
customProperties:
  - property: unreliableRule
    value: {kind: min_count, threshold: 20, description: "rates from fewer than 20 cases are unreliable (toy rule)"}
  - property: caseDefinitions
    value:
      - {condition: legionellosis, effectiveYear: 2020, definition: "toy 2020 definition"}
"""

CASES_CONTRACT = (
    """\
apiVersion: v3.2.0
kind: DataContract
id: toy_weekly
version: 0.1.0
status: draft
RULES_HERE
schema:
  - name: toy_weekly
    customProperties:
      - {property: totalRows, value: "upper(area) = 'US RESIDENTS'"}
    properties:
      - {name: area, physicalType: VARCHAR, logicalType: string, required: true, description: toy column,
         customProperties: [{property: role, value: dimension},
                            {property: partialPlaces, value: {"NEW YORK": "excludes New York City"}}]}
"""
    + prop("year", "INTEGER", "dimension", required=True)
    + prop("week", "INTEGER", "dimension", required=True)
    + prop("wk", "BIGINT", "measure")
    + prop("ytd", "BIGINT", "measure")
    + prop("prior_ytd", "BIGINT", "measure")
)

CASES_SEMANTIC = """\
dataset: toy_weekly
version: 0.1.0
dimensions:
  - {name: state, column: area, type: categorical, non_additive: false}
  - {name: year, column: year, type: time, non_additive: false}
  - {name: week, column: week, type: time, non_additive: true, non_additive_reason: late reports reach only the running total}
measures:
  - {name: wk, column: wk, kind: count}
  - {name: ytd, column: ytd, kind: running_count}
  - {name: prior_ytd, column: prior_ytd, kind: running_count}
metrics:
  - {name: annual, description: Annual cases, measure: ytd, aggregation: cumulative_latest, order_by: week,
     restated_by: {measure: prior_ytd, resolution_policy: require_domain_review}}
  - {name: us_annual, description: US annual, measure: ytd, aggregation: cumulative_latest, order_by: week,
     restated_by: {measure: prior_ytd, resolution_policy: require_domain_review}, exclude_total_rows: false,
     filters: ["upper(area) = 'US RESIDENTS'"]}
  - {name: weekly, description: Weekly cases, measure: wk, aggregation: sum}
series:
  - {condition: legionellosis, label: Legionellosis, metric: annual, measure: cases, location_dimension: state,
     time_dimension: year}
  - {condition: legionellosis, label: Legionellosis, metric: us_annual, measure: cases, location_dimension: state,
     time_dimension: year}
  - {condition: legionellosis, label: Legionellosis, metric: weekly, measure: cases, location_dimension: state,
     time_dimension: year, week_dimension: week}
"""

POP_CONTRACT = (
    """\
apiVersion: v3.2.0
kind: DataContract
id: toy_pop
version: 0.1.0
status: draft
customProperties:
  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}
schema:
  - name: toy_pop
    customProperties: [{property: totalRows, value: none}]
    properties:
"""
    + prop("state", "VARCHAR", "dimension", required=True)
    + prop("year", "INTEGER", "dimension", required=True)
    + prop("population", "BIGINT", "measure", required=True)
)

POP_SEMANTIC = """\
dataset: toy_pop
version: 0.1.0
dimensions:
  - {name: state, column: state, type: categorical, non_additive: false}
  - {name: year, column: year, type: time, non_additive: false}
measures:
  - {name: population, column: population, kind: count}
metrics:
  - {name: pop, description: Population, measure: population, aggregation: sum}
series:
  - {condition: population, label: Population, metric: pop, measure: population, location_dimension: state,
     time_dimension: year}
  - {condition: population, label: Population, metric: pop, measure: population, time_dimension: year}
"""

AGE_CONTRACT = (
    """\
apiVersion: v3.2.0
kind: DataContract
id: toy_age
version: 0.1.0
status: draft
customProperties:
  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}
schema:
  - name: toy_age
    customProperties: [{property: totalRows, value: none}]
    properties:
"""
    + prop("state", "VARCHAR", "dimension", required=True)
    + prop("year", "INTEGER", "dimension", required=True)
    + prop("age_group", "VARCHAR", "dimension", required=True)
    + prop("cases", "BIGINT", "measure")
    + prop("population", "BIGINT", "measure")
)

AGE_SEMANTIC = """\
dataset: toy_age
version: 0.1.0
dimensions:
  - {name: state, column: state, type: categorical, non_additive: false}
  - {name: year, column: year, type: time, non_additive: false}
  - {name: age, column: age_group, type: categorical, non_additive: false}
measures:
  - {name: cases, column: cases, kind: count}
  - {name: population, column: population, kind: count}
metrics:
  - {name: cases, description: Cases, measure: cases, aggregation: sum}
  - {name: pop, description: Population, measure: population, aggregation: sum}
series:
  - {condition: salmonellosis, label: Salmonellosis, metric: cases, measure: cases, location_dimension: state,
     time_dimension: year, age_dimension: age}
  - {condition: population, label: Population by age, metric: pop, measure: population, location_dimension: state,
     time_dimension: year, age_dimension: age}
"""

AGE_LABELS = ["Under 1 year", "1-4 years", "5-14 years", "15-24 years", "25-34 years", "35-44 years",
              "45-54 years", "55-64 years", "65-74 years", "75-84 years", "85 years and over"]  # fmt: skip
AGE_CASES = [2, 1, 3, 10, 14, 20, 25, 30, 40, 52, 30]
AGE_POPS = [9_000, 38_000, 101_000, 99_000, 95_000, 120_000, 110_000, 70_000, 52_000, 33_000, 11_000]


def weekly_count(area: str, year: int, week: int) -> int | None:
    if (area, year, week) == SUPPRESSED:
        return None
    if area == "US RESIDENTS":
        return 50
    if area == "MAINE":
        return 1 if year == 2023 and week <= 5 else 0  # exactly 5 cases in 2023: large-sample methods apply
    if area == "VERMONT":
        return 1 if year == 2023 and week in (10, 30) else 0  # 2 cases in 2023, none in other years
    if area == "WYOMING":
        return 1 if week % 4 == 0 else 0  # 13 a year: below the toy unreliable-rate rule of 20
    base = {"MICHIGAN": 3, "OHIO": 5, "NEW YORK": 4}[area]
    v = base + week % 3 + (year - 2015) // 3
    if area == "MICHIGAN" and year == 2024 and 17 <= week <= 20:
        v += 30  # an outbreak-sized jump
    return v


def annual(area: str, year: int) -> int:
    return sum(weekly_count(area, year, w) or 0 for w in WEEKS)


def case_records() -> list[dict[str, Any]]:
    out = []
    for area in AREAS:
        for year in YEARS:
            ytd = 0
            for week in WEEKS:
                ytd += weekly_count(area, year, week) or 0  # late reports still reach the running total
                prior = None
                if year > YEARS[0]:
                    prior = sum(weekly_count(area, year - 1, w) or 0 for w in range(1, week + 1))
                out.append({"area": area, "year": year, "week": week, "wk": weekly_count(area, year, week),
                            "ytd": ytd, "prior_ytd": prior})  # fmt: skip
    return out


def pop_records() -> list[dict[str, Any]]:
    # Populations for 2015-2023 only, so 2024 has no denominator.
    return [
        {"state": s, "year": y, "population": p + 10_000 * (y - 2015)}
        for s, p in POP.items()
        for y in range(2015, 2024)
    ]


def age_records() -> list[dict[str, Any]]:
    rows = [
        {"state": "Michigan", "year": 2023, "age_group": g, "cases": c, "population": n}
        for g, c, n in zip(AGE_LABELS, AGE_CASES, AGE_POPS, strict=True)
    ]
    rows += [  # 2022: one group's count suppressed
        {"state": "Michigan", "year": 2022, "age_group": g, "cases": None if i == 3 else c, "population": n}
        for i, (g, c, n) in enumerate(zip(AGE_LABELS, AGE_CASES, AGE_POPS, strict=True))
    ]
    rows += [  # Ohio 2023: groups that are not the standard's
        {"state": "Ohio", "year": 2023, "age_group": g, "cases": 5, "population": 1000}
        for g in ["0-17 years", "18-64 years", "65 years and over"]
    ]
    return rows


def built_toys(tmp: Path, files: dict[str, tuple[str, str, list[dict[str, Any]]]]) -> tuple[Registry, Engine]:
    """A registry and lake of toy sources: {id: (contract, semantic model, records)}."""
    root = tmp / "reg"
    for d in ("catalog", "contracts", "semantic"):
        (root / d).mkdir(parents=True, exist_ok=True)
    for ds, (contract, semantic, _) in files.items():
        (root / "catalog" / f"{ds}.yaml").write_text(catalog(ds))
        (root / "contracts" / f"{ds}.odcs.yaml").write_text(textwrap.dedent(contract))
        (root / "semantic" / f"{ds}.yaml").write_text(textwrap.dedent(semantic))
    reg = load_registry(root)
    lake = tmp / "lake"
    lake.mkdir()
    for ds, (_, _, records) in files.items():
        f = tmp / f"{ds}.ndjson"
        write_ndjson(f, records)
        build_snapshot(
            lake, reg.get(ds), [raw_fetch(f"https://data.cdc.gov/resource/{ds}.json", records)], [f]
        )
    return reg, Engine(registry=reg, lake=lake)


def build(
    tmp: Path, *, rules: str = CASES_RULES, with_pop: bool = True, with_age: bool = True
) -> tuple[Registry, Engine]:
    files = {"toy_weekly": (CASES_CONTRACT.replace("RULES_HERE\n", rules), CASES_SEMANTIC, case_records())}
    if with_pop:
        files["toy_pop"] = (POP_CONTRACT, POP_SEMANTIC, pop_records())
    if with_age:
        files["toy_age"] = (AGE_CONTRACT, AGE_SEMANTIC, age_records())
    return built_toys(tmp, files)


@pytest.fixture
def env(tmp_path: Path) -> tuple[Registry, Engine]:
    return build(tmp_path)


def fits(out: dict[str, Any]) -> list[dict[str, Any]]:
    """A trend's fitted rows of the year's own figure (year_end_ytd); a year in progress is a row of its own."""
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    return [r for r in rows if r["observation_type"] == "year_end_ytd" and r["points_used"]]


def rows_by(out: dict[str, Any], key: str) -> dict[Any, dict[str, Any]]:
    """Rows by `key`, the year's own figure only: next year's restatement of a running total is a row of its own
    (observation_type subsequent_year_restatement), tested in test_analysis_sources.py."""
    cols = out["columns"]
    rows = [dict(zip(cols, r, strict=True)) for r in out["rows"]]
    return {r[key]: r for r in rows if r.get("observation_type") != "subsequent_year_restatement"}


# ---------------------------------------------------------------------------------- get_rate


def test_rate_matches_hand_computation_and_garwood(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json")
    rows = rows_by(out, "location")
    mi = rows["Michigan"]
    cases, pop = annual("MICHIGAN", 2023), POP["Michigan"] + 80_000
    assert (mi["cases"], mi["population"]) == (cases, pop)
    lo, hi = stats.poisson_exact_ci(cases)
    assert mi["rate_per_100k"] == pytest.approx(cases / pop * 1e5, rel=1e-3)
    assert mi["lower_95"] == pytest.approx(lo / pop * 1e5, rel=1e-3)
    assert mi["upper_95"] == pytest.approx(hi / pop * 1e5, rel=1e-3)
    # The year's own running total at year end: provisional, never swapped for next year's restatement.
    assert mi["period_status"].startswith("provisional: as published at year end")
    assert mi["flags"] == "provisional: may change"
    assert any("year_end_ytd" in n and "never merged" in n for n in out["notes"])
    # The national rate uses the US RESIDENTS row and the sum of the state populations.
    us = rows["United States"]
    assert us["cases"] == annual("US RESIDENTS", 2023)
    assert us["population"] == sum(POP.values()) + len(POP) * 80_000
    assert any("Garwood" in n for n in out["notes"]) and any(
        "not age-standardised" in n for n in out["notes"]
    )
    assert any("toy_weekly: unreliable rates are flagged by the source's own rule" in n for n in out["notes"])
    assert any(n.startswith("Provenance for toy_pop: ") and "raw file sha256 " in n for n in out["notes"])


def test_rate_flags_unreliable_partial_and_suppressed_never_zero(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    rows = rows_by(analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"), "location")
    assert "unreliable by the source's own rule" in rows["Wyoming"]["flags"]
    assert rows["Wyoming"]["rate_per_100k"] is not None
    ny = rows["New York"]
    # A count that covers part of the place: worked out, labelled, citing the contract (ADR 0018; was no rate).
    assert ny["rate_per_100k"] is not None and "excludes New York City" in ny["flags"]
    assert "catchment area only" in ny["flags"] and "partialPlaces" in ny["flags"]
    assert "unreliable" not in rows["Michigan"]["flags"]


def test_rate_for_a_suppressed_count_is_empty_not_zero(tmp_path: Path) -> None:
    # A whole year suppressed for one place: the annual total is NULL, so no rate.
    reg, eng = build(tmp_path)
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2024, locations=["Michigan"], fmt="json"
    )
    mi = rows_by(out, "location")["Michigan"]
    assert mi["rate_per_100k"] is None and "no Census population estimate for 2024" in mi["flags"]
    assert "provisional" in mi["flags"]


def test_rate_without_a_rule_says_so_and_never_hard_codes_one(tmp_path: Path) -> None:
    reg, eng = build(tmp_path, rules="customProperties:\n" + NONE_RULE)
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json")
    assert "unreliable" not in rows_by(out, "location")["Wyoming"]["flags"]
    assert any("records no unreliable-rate rule" in n for n in out["notes"])


def test_relative_width_rule_and_bad_rule(tmp_path: Path) -> None:
    rule = CASES_RULES.replace(
        "{kind: min_count, threshold: 20,", "{kind: max_relative_ci_width, threshold: 1.6,"
    )
    reg, eng = build(tmp_path / "a", rules=rule)
    rows = rows_by(analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"), "location")
    wy = rows["Wyoming"]  # 13 cases: (upper - lower) / rate = 1.10, under 1.6
    assert (wy["upper_95"] - wy["lower_95"]) / wy["rate_per_100k"] < 1.6 and "unreliable" not in wy["flags"]
    reg2, eng2 = build(tmp_path / "b", rules=rule.replace("threshold: 1.6", "threshold: 1.0"))
    rows2 = rows_by(
        analysis.get_rate(reg2, eng2, condition="legionellosis", year=2023, fmt="json"), "location"
    )
    assert "unreliable" in rows2["Wyoming"]["flags"] and "unreliable" not in rows2["Michigan"]["flags"]
    from health_data_registry.registry import RegistryError

    for bad in (
        CASES_RULES.replace("kind: min_count", "kind: guess"),
        CASES_RULES.replace("threshold: 20,", "threshold: -1,"),
        CASES_RULES.replace("kind: min_count, threshold: 20,", "kind: none, threshold: 20,"),
        'customProperties:\n  - {property: unreliableRule, value: "fewer than 20 cases"}\n',
        "",
    ):
        with pytest.raises(RegistryError, match="unreliableRule"):
            build(tmp_path / str(abs(hash(bad))), rules=bad)


def test_rate_refusals_are_plain(tmp_path: Path, env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    assert "as counts of cases, deaths or hospitalized patients" in str(
        analysis.get_rate(reg, eng, condition="mumps", year=2023)
    )
    reg2, eng2 = build(tmp_path / "nopop", with_pop=False, with_age=False)
    assert "aren't loaded yet" in str(analysis.get_rate(reg2, eng2, condition="legionellosis", year=2023))
    # tools.get_rate is the same tool
    assert tools.get_rate(reg, eng, condition="legionellosis", year=2023) == analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023
    )
    nothing = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Texas"], fmt="json"
    )
    assert nothing["rows"] == [] and any("No rows for: Texas" in n for n in nothing["notes"])


# ---------------------------------------------------------------------------------- compare_rates


def test_compare_two_places_two_ways(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Ohio", year=2023, other_location="Michigan", fmt="json"
    )
    by = {r[0].split(" (")[0]: r for r in out["rows"]}
    a, pa = annual("OHIO", 2023), POP["Ohio"] + 80_000
    b, pb = annual("MICHIGAN", 2023), POP["Michigan"] + 80_000
    rr, rd = stats.rate_ratio(a, pa, b, pb), stats.rate_difference(a, pa, b, pb)
    assert by["rate ratio"][1:4] == [pytest.approx(rr.value, rel=1e-3), pytest.approx(rr.lower, rel=1e-3),
                                     pytest.approx(rr.upper, rel=1e-3)]  # fmt: skip
    assert by["rate difference per 100,000"][1] == pytest.approx((a / pa - b / pb) * 1e5, rel=1e-3)
    assert by["rate difference per 100,000"][2] == pytest.approx(rd.lower, rel=1e-3)
    assert any("log method" in n for n in out["notes"])


def test_compare_two_years_notes_definition_change(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Michigan", year=2021, other_year=2018, fmt="json"
    )
    assert out["notes"][0].startswith("The case definition changed in 2020")
    same_side = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Michigan", year=2022, other_year=2021, fmt="json"
    )
    assert not any("definition changed" in n for n in same_side["notes"])


def test_compare_refusals(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    same = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                  other_location="MI")  # fmt: skip
    assert "Say what to compare with" in str(same)
    ny = analysis.compare_rates(reg, eng, condition="legionellosis", location="New York", year=2023,
                                other_location="Ohio")  # fmt: skip
    assert "catchment area only" in str(ny) and "New York City" in str(ny)  # compared, with the note
    later = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Ohio", year=2023, other_year=2024
    )
    assert "Ohio in 2024" in str(later) and "no Census population estimate for 2024" in str(later)
    assert "as counts of cases, deaths or hospitalized patients" in str(analysis.compare_rates(reg, eng, condition="mumps", location="Ohio", year=2023,
                                                          other_year=2022))  # fmt: skip


def _compare(reg: Registry, eng: Engine, loc: str, year: int, other: str) -> dict[str, list[Any]]:
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location=loc, year=year, other_location=other,
                                 fmt="json")  # fmt: skip
    return {r[0].split(" (")[0]: r for r in out["rows"]}


def test_compare_sparse_counts_use_exact_ratio_and_no_difference_interval(
    env: tuple[Registry, Engine],
) -> None:
    reg, eng = env
    pv, po = POP["Vermont"] + 80_000, POP["Ohio"] + 80_000
    two = _compare(reg, eng, "Vermont", 2023, "Ohio")  # 2 cases against Ohio's hundreds
    exact = stats.rate_ratio_exact(2, pv, annual("OHIO", 2023), po)
    assert two["rate ratio"][1:4] == [pytest.approx(exact.value, rel=1e-3), pytest.approx(exact.lower, rel=1e-3),
                                      pytest.approx(exact.upper, rel=1e-3)]  # fmt: skip
    assert "exact conditional" in two["rate ratio"][7]
    assert two["rate difference per 100,000"][2:4] == [None, None]
    assert "not trustworthy" in two["rate difference per 100,000"][7]
    zero = _compare(reg, eng, "Vermont", 2022, "Ohio")  # no cases: ratio 0 with a finite exact upper limit
    assert zero["rate ratio"][1] == 0 and zero["rate ratio"][2] == 0 and zero["rate ratio"][3] > 0
    reverse = _compare(reg, eng, "Ohio", 2022, "Vermont")  # no cases in the comparison group: no ratio
    assert reverse["rate ratio"][1] is None and "no upper limit" in reverse["rate ratio"][7]
    big = _compare(reg, eng, "Ohio", 2023, "Michigan")
    assert big["rate ratio"][7] == "" and big["rate difference per 100,000"][2] is not None


# ---------------------------------------------------------------------------------- get_trend


def test_trend_splits_at_definition_change_and_leaves_out_provisional(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json")
    rows = {r["case_definition_from"]: r for r in fits(out)}
    assert set(rows) == {"", 2020}
    before, after = rows[""], rows[2020]
    assert before["years"] == "2015-2019" and before["points_used"] == 5
    assert after["years"] == "2020-2023" and "2024 still in progress" in after["left_out"]
    years = list(range(2020, 2024))
    fit = stats.poisson_trend(
        years,
        [annual("MICHIGAN", y) for y in years],
        [POP["Michigan"] + 10_000 * (y - 2015) for y in years],
    )
    assert after["annual_percent_change"] == pytest.approx(fit.apc, rel=1e-3)
    assert after["lower_95"] == pytest.approx(fit.lower, rel=1e-3)
    assert after["fit_on"].startswith("rates")
    assert any("split there" in n for n in out["notes"])


def test_trend_never_falls_back_from_rates_to_counts(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    # New York's counts cover part of the state: the trend in rates is fitted on rates, never on counts in its
    # place, and says the population overstates the denominator (partialPlaces, ADR 0018).
    on_rates = analysis.get_trend(reg, eng, condition="legionellosis", location="New York", fmt="json")
    assert fits(on_rates) and all(r["fit_on"].startswith("rates") for r in fits(on_rates))
    assert any("catchment area only" in n and "partialPlaces" in n for n in on_rates["notes"])
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2020,
                             include_provisional=True, fit_on="counts", fmt="json")  # fmt: skip
    (row,) = fits(out)
    assert row["years"] == "2020-2023" and row["fit_on"].startswith("counts")  # 2024 is still in progress
    years = list(range(2020, 2024))
    fit = stats.poisson_trend(years, [annual("MICHIGAN", y) for y in years])
    assert row["annual_percent_change"] == pytest.approx(fit.apc, rel=1e-3)
    assert any("population growth or decline is not taken into account" in n for n in out["notes"])
    assert "rates" in str(analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio",
                                             fit_on="odds"))  # type: ignore[arg-type]  # fmt: skip
    ny = analysis.get_trend(
        reg, eng, condition="legionellosis", location="New York", fit_on="counts", fmt="json"
    )
    assert ny["rows"] and any("cover only part" in n for n in ny["notes"])


def test_trend_without_definition_changes_says_it_assumes_none(tmp_path: Path) -> None:
    reg, eng = build(tmp_path, rules="customProperties:\n" + NONE_RULE)
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json")
    fitted = fits(out)  # 2024, still in progress, is a row of its own
    assert len(fitted) == 1 and fitted[0]["years"] == "2015-2023"
    assert any("assumes the definition stayed the same" in n for n in out["notes"])


def test_trend_refuses_too_few_points(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    text = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2022)
    assert "at least 3 usable years" in str(text) and "A year still in progress is never fitted" in str(text)
    ny = analysis.get_trend(reg, eng, condition="legionellosis", location="New York")
    assert "catchment area only" in str(ny) and "partialPlaces" in str(ny)  # fitted, with the note
    assert "as counts of cases, deaths or hospitalized patients" in str(
        analysis.get_trend(reg, eng, condition="mumps", location="Ohio")
    )


# ---------------------------------------------------------------------------------- age_adjust


def test_age_adjust_two_ways(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    row = dict(zip(out["columns"], out["rows"][0], strict=True))
    std = [w for *_, w in stats.US2000_STD_11]
    by_hand = sum(d / n * w / 1e6 for d, n, w in zip(AGE_CASES, AGE_POPS, std, strict=True)) * 1e5
    assert row["age_adjusted_rate_per_100k"] == pytest.approx(by_hand, rel=1e-3)
    est = stats.direct_standardize(AGE_CASES, AGE_POPS, std)
    assert (row["lower_95"], row["upper_95"]) == (
        pytest.approx(est.lower, rel=1e-3),
        pytest.approx(est.upper, rel=1e-3),
    )
    assert row["crude_rate_per_100k"] == pytest.approx(sum(AGE_CASES) / sum(AGE_POPS) * 1e5, rel=1e-3)
    assert "11 age groups" in row["standard"]
    assert any("Never compare this with GBD" in n for n in out["notes"])


def test_age_adjust_says_a_part_year_is_part_of_a_year(
    env: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts for only part of a year (a contract's periodThrough) set against the whole year's population: the rate
    is still worked out, and the answer says it is not comparable with a whole year's (ADR 0018)."""
    reg, eng = env
    real = analysis.read_series

    def part_year(engine: Engine, ds: Any, s: Any, *args: Any, **kwargs: Any) -> Any:
        rows, missing = real(engine, ds, s, *args, **kwargs)
        if s.measure == "population":
            return rows, missing
        through = f"{PART_YEAR} 2023-09-23, not the whole year"
        return [dataclasses.replace(o, status=through) for o in rows], missing

    monkeypatch.setattr(analysis, "read_series", part_year)
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    assert isinstance(out, dict) and out.get("rows"), out
    assert any("covers only part of the year" in n and "2023-09-23" in n for n in out["notes"]), out["notes"]


def test_age_adjust_refuses_plainly(tmp_path: Path, env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    assert "suppressed or missing" in str(analysis.age_adjust(reg, eng, condition="salmonellosis",
                                                             location="Michigan", year=2022))  # fmt: skip
    assert "don't match the 2000 US standard population's" in str(
        analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023)
    )
    assert "No age-specific case counts" in str(
        analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2019)
    )
    no_age = analysis.age_adjust(reg, eng, condition="legionellosis", location="Michigan", year=2023)
    assert "case counts by age group" in str(no_age) and "get_rate" in str(no_age)
    reg2, eng2 = build(tmp_path / "noage", with_age=False)
    assert "by age group" in str(analysis.age_adjust(reg2, eng2, condition="salmonellosis", location="Ohio",
                                                    year=2023))  # fmt: skip


@pytest.mark.parametrize(
    "label,expected",
    [("<1", (0, 0)), ("Under 1 year", (0, 0)), ("00 years", (0, 0)), ("01-04 years", (1, 4)),
     ("1–4 years", (1, 4)), ("85+", (85, None)), ("85 years and over", (85, None)), ("85+ years", (85, None)),
     ("65 and older", (65, None)), ("unknown", None), ("1, 4", None)],
)  # fmt: skip
def test_parse_age_group(label: str, expected: tuple[int, int | None] | None) -> None:
    assert analysis.parse_age_group(label) == expected


# ---------------------------------------------------------------------------------- check_signal


def test_signal_flags_the_outbreak_by_hand(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    row = dict(zip(out["columns"], out["rows"][0], strict=True))
    current = sum(weekly_count("MICHIGAN", 2024, w) or 0 for w in range(17, 21))
    hist = [
        float(sum(weekly_count("MICHIGAN", y, w) or 0 for w in range(first, first + 4)))
        for y in range(2019, 2024)
        for first in (13, 17, 21)
    ]
    sig = stats.historical_limits(current, hist)
    assert row["current_4_week_total"] == current and row["weeks"] == "17-20"
    assert row["ratio"] == pytest.approx(sig.ratio, rel=1e-3)
    assert row["signal"] == "above historical limits"
    assert any("Stroup" in n for n in out["notes"]) and any("not an outbreak" in n for n in out["notes"])
    calm = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2023, week=20,
                                 fmt="json")  # fmt: skip
    assert calm["rows"][0][calm["columns"].index("signal")] == "within limits"


def test_signal_refusals(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    gap = analysis.check_signal(reg, eng, condition="legionellosis", location="Ohio", year=2024, week=30)
    assert "never counted as 0" in str(gap) and "2022 weeks" in str(gap)
    short = analysis.check_signal(
        reg, eng, condition="legionellosis", location="Michigan", year=2015, week=20
    )
    assert "no year before 2015 is in the data" in str(short)
    assert "turn of the year" in str(analysis.check_signal(reg, eng, condition="legionellosis",
                                                           location="Michigan", year=2024, week=3))  # fmt: skip
    assert "turn of the year" in str(analysis.check_signal(reg, eng, condition="legionellosis",
                                                           location="Michigan", year=2024, week=50))  # fmt: skip
    assert "weekly counts" in str(analysis.check_signal(reg, eng, condition="mumps", location="Ohio", year=2024,
                                                        week=20))  # fmt: skip


def test_weekly_series_never_reach_get_series(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], year_start=2023,
                           year_end=2023, fmt="json")  # fmt: skip
    # One annual value per observation type, not weekly sums: the year's own total and next year's restatement.
    cols = out["columns"]
    by_type = {r[cols.index("observation_type")]: r[cols.index("value")] for r in out["rows"]}
    assert by_type == {
        "year_end_ytd": annual("MICHIGAN", 2023),
        "subsequent_year_restatement": annual("MICHIGAN", 2023),
    }
    assert len(tools.series_for(reg, "legionellosis", kind="weekly")) == 1


def test_no_snapshot_is_a_plain_refusal(tmp_path: Path) -> None:
    reg, _ = build(tmp_path)
    empty = Engine(registry=reg, lake=tmp_path / "empty")
    for text in (
        analysis.get_rate(reg, empty, condition="legionellosis", year=2023),
        analysis.get_trend(reg, empty, condition="legionellosis", location="Ohio"),
        analysis.compare_rates(
            reg, empty, condition="legionellosis", location="Ohio", year=2023, other_year=2022
        ),
        analysis.check_signal(reg, empty, condition="legionellosis", location="Ohio", year=2023, week=20),
        analysis.age_adjust(reg, empty, condition="salmonellosis", location="Michigan", year=2023),
    ):
        assert "has reading data turned off" in str(text)


def test_cli_and_mcp_give_identical_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    from health_data_registry import cli
    from health_data_registry.server import build_server

    reg, eng = build(tmp_path)
    monkeypatch.setenv("HDR_REGISTRY", str(reg.root))
    monkeypatch.setenv("HDR_LAKE", str(eng.lake))
    calls = [
        (["get-rate", "legionellosis", "--year", "2023", "--location", "Ohio"],
         "get_rate", {"condition": "legionellosis", "year": 2023, "locations": ["Ohio"]}),
        (["check-signal", "legionellosis", "--location", "Michigan", "--year", "2024", "--week", "20"],
         "check_signal", {"condition": "legionellosis", "location": "Michigan", "year": 2024, "week": 20}),
        (["age-adjust", "legionellosis", "--location", "Michigan", "--year", "2023"],
         "age_adjust", {"condition": "legionellosis", "location": "Michigan", "year": 2023}),
    ]  # fmt: skip
    server = build_server(reg, eng)
    for argv, tool, args in calls:
        assert cli.main(argv) == 0
        printed = capsys.readouterr().out
        mcp = asyncio.run(server.call_tool(tool, args)).content[0].text  # type: ignore[union-attr]
        assert printed == mcp
    assert cli.main(["get-trend", "legionellosis", "--location", "Ohio", "--json"]) == 0
    assert '"annual_percent_change"' in capsys.readouterr().out


def test_exactly_five_cases_uses_the_large_sample_methods(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    five = _compare(reg, eng, "Maine", 2023, "Ohio")
    assert five["rate ratio"][7] == "" and five["rate difference per 100,000"][2] is not None


def test_definition_change_note_at_the_boundary_years(env: tuple[Registry, Engine]) -> None:
    reg, eng = env

    def notes(y1: int, y2: int) -> list[str]:
        out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=y1, other_year=y2,
                                     fmt="json")  # fmt: skip
        return [n for n in out["notes"] if "definition changed" in n]

    assert notes(2020, 2019) and notes(2019, 2020)  # the 2020 change lies between them
    assert not notes(2020, 2022) and not notes(2022, 2020)  # both years under the 2020 definition


REFUSALS = [
    (lambda r, e: analysis.get_rate(r, e, condition="mumps", year=2023, fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.compare_rates(r, e, condition="legionellosis", location="Ohio", year=2023,
                                         fmt="json"), "nothing_to_compare"),
    (lambda r, e: analysis.compare_rates(r, e, condition="mumps", location="Ohio", year=2023, other_year=2022,
                                         fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.compare_rates(r, e, condition="mumps", location="Ohio", year=2023,
                                         other_location="Michigan", fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.get_trend(r, e, condition="mumps", location="Ohio", fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.get_trend(r, e, condition="legionellosis", location="Michigan", year_start=2022,
                                     fmt="json"), "too_few_points"),
    # New York's counts cover part of the state: its trend on rates is fitted with a note now (ADR 0018), so this
    # case asks a comparison with nothing to compare instead.
    (lambda r, e: analysis.compare_rates(r, e, condition="legionellosis", location="New York", year=2023,
                                         fmt="json"), "nothing_to_compare"),
    (lambda r, e: analysis.get_trend(r, e, condition="legionellosis", location="Ohio", fit_on="x",
                                     fmt="json"), "bad_fit_on"),
    (lambda r, e: analysis.age_adjust(r, e, condition="legionellosis", location="Ohio", year=2023, fmt="json"),
     "no_age_groups"),
    (lambda r, e: analysis.age_adjust(r, e, condition="salmonellosis", location="Michigan", year=2022,
                                      fmt="json"), "suppressed_age_group"),
    (lambda r, e: analysis.age_adjust(r, e, condition="salmonellosis", location="Michigan", year=2019,
                                      fmt="json"), "no_rows"),
    (lambda r, e: analysis.check_signal(r, e, condition="mumps", location="Ohio", year=2024, week=20,
                                        fmt="json"), "no_weekly_series"),
    (lambda r, e: analysis.check_signal(r, e, condition="legionellosis", location="Ohio", year=2024, week=7,
                                        fmt="json"), "week_out_of_range"),
    (lambda r, e: analysis.check_signal(r, e, condition="legionellosis", location="Ohio", year=2024, week=49,
                                        fmt="json"), "week_out_of_range"),
]  # fmt: skip


def test_age_groups_off_the_standard_get_the_counts_and_the_crude_rate(env: tuple[Registry, Engine]) -> None:
    """Age groups that don't match the 2000 US standard's are no longer refused (ADR 0018): the answer says why
    there is no age-adjusted rate and shows each group's count as published beside the crude all-ages rate."""
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023, fmt="json")
    assert isinstance(out, dict) and "refused" not in out, out
    assert any("don't match the 2000 US standard population's" in n for n in out["notes"])
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert {r["age_group"] for r in rows} >= {"0-17 years", "18-64 years", "65 years and over"}
    assert all(r["rate_per_100k"] is None for r in rows if r["age_group"] != "all ages")


@pytest.mark.parametrize("n", range(len(REFUSALS)))
def test_refusals_in_json_carry_their_code(env: tuple[Registry, Engine], n: int) -> None:
    reg, eng = env
    call, code = REFUSALS[n]
    out = call(reg, eng)
    assert isinstance(out, dict) and out["refused"] == code and out["message"]


def test_refusal_without_population_in_json(tmp_path: Path) -> None:
    reg, eng = build(tmp_path, with_pop=False, with_age=False)
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json")
    assert out["refused"] == "no_denominator"
    out2 = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023, other_year=2022,
                                  fmt="json")  # fmt: skip
    assert out2["refused"] == "no_denominator"


def test_rate_for_the_nation_reads_a_population_without_places(env: tuple[Registry, Engine]) -> None:
    """Regression: the national population series has no place breakdown, and must not be place-matched."""
    reg, eng = env
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["United States"], fmt="json"
    )
    rows = rows_by(out, "location")
    us = rows["United States"]
    assert us["cases"] == annual("US RESIDENTS", 2023)
    assert us["population"] == sum(POP.values()) + len(POP) * 80_000
    pop = next(
        s for d in reg for s in d.semantic.series if s.measure == "population" and not s.location_dimension
    )
    got, unmatched = analysis.read_series(eng, reg.get("toy_pop"), pop, ["Michigan"], 2023, 2023)
    assert (got, unmatched) == ([], ["Michigan"])  # a combined figure is never one place's


def test_a_running_total_that_stops_early_is_never_a_year_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Michigan 2022's running total has no number after week 40: not the year's total, so never counted."""
    original = case_records()

    def stopped() -> list[dict[str, Any]]:
        return [
            {**r, "ytd": None} if (r["area"], r["year"]) == ("MICHIGAN", 2022) and r["week"] > 40 else r
            for r in original
        ]

    monkeypatch.setattr(sys.modules[__name__], "case_records", stopped)
    reg, eng = build(tmp_path)
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2022, locations=["Michigan"], fmt="json"
    )
    mi = rows_by(out, "location")["Michigan"]
    assert mi["rate_per_100k"] is None and mi["lower_95"] is None
    assert mi["period_status"].startswith("incomplete: running total last published at week 40 of 52")
    assert mi["flags"].endswith("; no rate")
    trend = analysis.get_trend(
        reg, eng, condition="legionellosis", location="Michigan", fit_on="counts", fmt="json"
    )
    after = {r["case_definition_from"]: r for r in fits(trend)}[2020]
    assert after["years"] == "2020-2023" and after["points_used"] == 3
    assert "2022 not the year's total (incomplete" in after["left_out"]


def test_compare_refuses_a_condition_that_matches_two_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both sides must come from one series: never one kind of count against another."""
    extra = (
        "  - {condition: legionellosis_travel, label: 'Legionellosis, travel-associated', metric: annual, "
        "measure: cases,\n     location_dimension: state, time_dimension: year}\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "CASES_SEMANTIC", CASES_SEMANTIC + extra)
    reg, eng = build(tmp_path)
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                 other_location="Michigan", fmt="json")  # fmt: skip
    assert out["refused"] == "ambiguous_condition"
    assert "Legionellosis from toy_weekly" in out["message"]
    assert "Legionellosis, travel-associated from toy_weekly" in out["message"]
    one = analysis.compare_rates(reg, eng, condition="travel-associated", location="Ohio", year=2023,
                                 other_location="Michigan", fmt="json")  # fmt: skip
    assert "rows" in one and len(one["rows"]) == 8  # each kind of figure (year end, restatement) on its own


def test_a_zero_population_leaves_that_year_out_of_a_rate_trend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = pop_records()
    zero = [{**r, "population": 0} if (r["state"], r["year"]) == ("Michigan", 2016) else r for r in original]
    monkeypatch.setattr(sys.modules[__name__], "pop_records", lambda: zero)
    reg, eng = build(tmp_path)
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json")
    assert "rows" in out, out  # not a StatsError refusal for the whole answer
    assert any("Michigan in 2016" in n for n in out["notes"])


def test_an_empty_population_never_hides_a_real_one(
    env: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, eng = env
    ds = reg.get("toy_pop")
    s = ds.semantic.series[0]
    answers = [None, 5000.0]

    def fake(*a: Any, **k: Any) -> tuple[list[analysis.Obs], list[str]]:
        return [analysis.Obs("Michigan", "MICHIGAN", 2023, answers.pop(0), "")], []

    monkeypatch.setattr(analysis, "read_series", fake)
    found, years = analysis.populations(eng, [(ds, s), (ds, s)], ["Michigan"], 2023, 2023)
    assert found[("Michigan", 2023)][0] == 5000.0 and years == {2023}


def test_a_schema_level_partial_areas_is_refused() -> None:
    import yaml

    from health_data_registry.registry import RegistryError, parse_contract

    bad = CASES_CONTRACT.replace(
        "      - {property: totalRows, value: \"upper(area) = 'US RESIDENTS'\"}\n",
        "      - {property: totalRows, value: \"upper(area) = 'US RESIDENTS'\"}\n"
        '      - {property: partialAreas, value: {"NEW YORK": "excludes New York City"}}\n',
    )
    assert bad != CASES_CONTRACT
    with pytest.raises(RegistryError, match="once, as partialPlaces"):
        parse_contract(yaml.safe_load(bad.replace("RULES_HERE\n", "")), expected_id="toy_weekly")


def test_a_negative_count_is_never_turned_into_a_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = case_records()
    bad = [{**r, "ytd": -5} if (r["area"], r["year"]) == ("OHIO", 2023) else r for r in original]
    monkeypatch.setattr(sys.modules[__name__], "case_records", lambda: bad)
    reg, eng = build(tmp_path)
    oh = rows_by(analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"), "location")[
        "Ohio"
    ]
    assert oh["rate_per_100k"] is None and "not a whole, non-negative number of cases" in oh["flags"]
    with pytest.raises(QueryRefused, match="not a whole, non-negative"):
        analysis._count(2.5, "a case count")
    assert analysis._count(3.0, "a case count") == 3 and not analysis.is_count(None)


def test_a_malformed_case_definition_is_a_plain_refusal(tmp_path: Path) -> None:
    """Since #919 a malformed caseDefinitions entry is refused when the contract loads (validate and CI), in plain
    words naming the field, so it never reaches an answer at all."""
    from health_data_registry.registry import RegistryError

    rules = CASES_RULES.replace("effectiveYear: 2020", "effectiveYear: soon")
    with pytest.raises(RegistryError, match="effectiveYear is a whole year"):
        build(tmp_path, rules=rules)


def test_nhsn_declares_the_publishers_suppression_rule() -> None:
    reg = load_registry(Path(__file__).resolve().parents[1])
    spec = reg.get("cdc_nhsn_ar_hai").contract.unreliable
    assert (spec.kind, spec.threshold) == ("publisher_suppressed", 20.0)
    assert "at least 20 isolates" in spec.description
    assert (
        analysis.unreliable_rule(reg.get("cdc_nhsn_ar_hai")) is None
    )  # the publisher blanks the cells itself
    assert all(ds.contract.unreliable.kind in ("none", "publisher_suppressed") for ds in reg)


# ---------------------------------------------------------------------------------- several labels (review round)

TOTAL_SERIES = (
    "  - {condition: legionellosis_total, label: 'Legionellosis, Total', metric: annual, measure: cases,\n"
    "     location_dimension: state, time_dimension: year}\n"
    "  - {condition: legionellosis_total, label: 'Legionellosis, Total', metric: weekly, measure: cases,\n"
    "     location_dimension: state, time_dimension: year, week_dimension: week}\n"
)


@pytest.fixture
def two_labels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Registry, Engine]:
    """A total label beside its part (both read the same toy counts, so a sum would show as double)."""
    monkeypatch.setattr(sys.modules[__name__], "CASES_SEMANTIC", CASES_SEMANTIC + TOTAL_SERIES)
    return build(tmp_path)


def test_check_signal_refuses_several_labels_and_names_them(two_labels: tuple[Registry, Engine]) -> None:
    reg, eng = two_labels
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert out["refused"] == "ambiguous_condition"
    assert out["did_you_mean"] == ["Legionellosis (toy_weekly)", "Legionellosis, Total (toy_weekly)"]
    one = analysis.check_signal(reg, eng, condition="Legionellosis, Total", location="Michigan", year=2024,
                                week=20, fmt="json")  # fmt: skip
    assert "rows" in one


def test_total_label_never_added_to_its_part_in_rates_or_trends(two_labels: tuple[Registry, Engine]) -> None:
    reg, eng = two_labels
    rate = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    cols = rate["columns"]
    year_end = [r for r in rate["rows"] if r[cols.index("observation_type")] == "year_end_ytd"]
    got = sorted((r[cols.index("condition")], r[cols.index("cases")]) for r in year_end)
    assert got == [
        ("Legionellosis", annual("MICHIGAN", 2023)),
        ("Legionellosis, Total", annual("MICHIGAN", 2023)),
    ]
    trend = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fit_on="counts",
                               fmt="json")  # fmt: skip
    labels = [r[trend["columns"].index("condition")] for r in trend["rows"]]
    assert sorted(set(labels)) == ["Legionellosis", "Legionellosis, Total"]
    one = analysis.get_trend(reg, eng, condition="Legionellosis, Total", location="Michigan", fit_on="counts",
                             fmt="json")  # fmt: skip
    apc = trend["columns"].index("annual_percent_change")
    both = {r[apc] for r in trend["rows"] if r[1] == "Legionellosis, Total"}
    assert both == {r[apc] for r in one["rows"]}  # fitted on its own counts, not on the two added


def _animal(monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry.registry import Dataset

    monkeypatch.setattr(
        Dataset,
        "not_a_human_case_count",
        lambda self, label: "rabid animals, not people" if label == "Legionellosis, Total" else None,
    )


def test_rates_refuse_counts_that_are_not_people(
    two_labels: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts that are not cases in people get a rate when asked (ADR 0018), labelled as not a rate of disease in
    people and citing the catalog's declaration; a human count beside them is unchanged."""
    reg, eng = two_labels
    _animal(monkeypatch)
    rate = analysis.get_rate(reg, eng, condition="Legionellosis, Total", year=2023, fmt="json")
    cols = rate["columns"]
    (row,) = [
        r
        for r in rate["rows"]
        if r[cols.index("location")] == "Michigan" and r[cols.index("observation_type")] == "year_end_ytd"
    ]
    assert row[cols.index("rate_per_100k")] is not None
    flags = row[cols.index("flags")]
    assert flags.startswith(
        "not a rate of disease in people: 'Legionellosis, Total' counts rabid animals, not people"
    )
    assert "the catalog's not_a_human_case_count" in flags
    compare = analysis.compare_rates(reg, eng, condition="Legionellosis, Total", location="Ohio", year=2023,
                                     other_location="Michigan", fmt="json")  # fmt: skip
    assert "rows" in compare and any("not a rate of disease in people" in n for n in compare["notes"])
    trend = analysis.get_trend(reg, eng, condition="Legionellosis, Total", location="Michigan", fmt="json")
    assert "rows" in trend and any("not a rate of disease in people" in n for n in trend["notes"])
    counts = analysis.get_trend(reg, eng, condition="Legionellosis, Total", location="Michigan", fit_on="counts",
                                fmt="json")  # fmt: skip
    assert "rows" in counts
    # Mixed with a human count: both rows get a rate, and only the animal one carries the note.
    mixed = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    cols = mixed["columns"]
    by = {
        r[cols.index("condition")]: r
        for r in mixed["rows"]
        if r[cols.index("observation_type")] == "year_end_ytd"
    }
    animal = by["Legionellosis, Total"]
    assert animal[cols.index("rate_per_100k")] is not None and animal[cols.index("cases")] == annual(
        "MICHIGAN", 2023
    )
    assert "not a rate of disease in people" in animal[cols.index("flags")]
    assert by["Legionellosis"][cols.index("rate_per_100k")] is not None
    assert "not a rate of disease" not in by["Legionellosis"][cols.index("flags")]
    trend = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json")
    assert {r[1] for r in trend["rows"]} == {"Legionellosis", "Legionellosis, Total"}


# ---------------------------------------------------------------------------------- not a case rate (#753)


def _counting(reg: Registry, measure: str) -> None:
    """The fixture's case series, re-declared as counting deaths or hospitalized patients (same rows, same SQL)."""
    for ds in reg:
        for i, s in enumerate(ds.semantic.series):
            if s.measure == "cases":
                ds.semantic.series[i] = s.model_copy(update={"measure": measure})


@pytest.mark.parametrize(
    ("measure", "said"),
    [
        ("deaths", "'Salmonellosis' counts deaths, not cases, so both its rates, age-adjusted and crude, are death rates"),
        ("hospitalized", "'Salmonellosis' counts only the patients who were hospitalized, so both its rates, "
                         "age-adjusted and crude, are rates of hospitalized patients"),
    ],
)  # fmt: skip
def test_age_adjust_says_a_death_or_hospitalized_rate_is_not_a_case_rate(
    env: tuple[Registry, Engine], measure: str, said: str
) -> None:
    reg, eng = env
    _counting(reg, measure)
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    assert out.get("rows"), out
    [note] = [n for n in out["notes"] if n.startswith(said)]
    assert "not case rates" in note


@pytest.mark.parametrize(
    ("measure", "said"),
    [
        ("deaths", "'Legionellosis' counts deaths, not cases, so the reports a flag is about are deaths: more "
                   "(or fewer) deaths than usual"),
        ("hospitalized", "'Legionellosis' counts only the patients who were hospitalized, so the reports a flag is "
                         "about are hospitalized patients: more (or fewer) hospitalized patients than usual"),
    ],
)  # fmt: skip
def test_check_signal_says_what_a_death_or_hospitalized_flag_means(
    env: tuple[Registry, Engine], measure: str, said: str
) -> None:
    reg, eng = env
    _counting(reg, measure)
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert out.get("rows"), out
    assert any(n.startswith(said) and "not more (or fewer) cases" in n for n in out["notes"]), out["notes"]
    # check_signal compares counts and computes no rate, so it never calls its figure a rate.
    assert not any("rate" in n for n in out["notes"] if n.startswith("'Legionellosis'"))


def test_a_case_series_gets_no_not_a_case_note(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    sig = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert not any("not cases" in n or "were hospitalized" in n for n in out["notes"] + sig["notes"])


def test_check_signal_reads_the_measure_of_every_series_under_its_label(env: tuple[Registry, Engine]) -> None:
    # A source can keep some rows in a second series of the same label (NNDSS's US Residents rows beside the
    # states); when that series counts deaths, the answer says so even though the first series counts cases.
    reg, eng = env
    for ds in reg:
        for s in list(ds.semantic.series):
            if s.label == "Legionellosis" and s.measure == "cases":
                ds.semantic.series.append(s.model_copy(update={"measure": "deaths"}))
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert out.get("rows"), out
    assert any(n.startswith("'Legionellosis' counts deaths, not cases") for n in out["notes"]), out["notes"]


# ---------------------------------------------------------------------------------- age_adjust names the count (#759)


@pytest.mark.parametrize(
    ("measure", "counts"),
    [("deaths", "counts of deaths"), ("hospitalized", "counts of hospitalized patients")],
)
def test_age_adjust_names_what_a_series_counts(
    env: tuple[Registry, Engine], measure: str, counts: str
) -> None:
    """A deaths or hospitalized series is never called case counts: the refusals name what it counts, and the
    `measure` column says what `cases` holds."""
    reg, eng = env
    _counting(reg, measure)
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert rows and {r["measure"] for r in rows} == {measure}
    method = next(n for n in out["notes"] if n.startswith("Method:"))
    assert "its count over its population" in method and "its cases" not in method
    none = str(analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2019))
    assert f"No age-specific {counts}" in none and "case counts" not in none
    mismatch = str(analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023))
    # Groups that don't match the standard: the counts by age are shown instead (ADR 0018: a qualified answer, not a
    # refusal), and its `measure` column and notes name what they count, never "case counts".
    shown = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023, fmt="json")
    assert {r[shown["columns"].index("measure")] for r in shown["rows"]} == {measure}
    assert "case counts" not in mismatch
    no_age = str(analysis.age_adjust(reg, eng, condition="legionellosis", location="Michigan", year=2023))
    assert f"needs {counts} and population" in no_age and f"has {counts} by age group" in no_age
    assert "case counts" not in no_age


def test_age_adjust_says_case_counts_and_measure_cases_for_a_case_series(
    env: tuple[Registry, Engine],
) -> None:
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    assert {r[out["columns"].index("measure")] for r in out["rows"]} == {"cases"}
    no_age = str(analysis.age_adjust(reg, eng, condition="legionellosis", location="Michigan", year=2023))
    assert "needs case counts and population" in no_age


def test_counts_of_names_one_measure_or_all_three() -> None:
    assert analysis._counts_of(["deaths", "deaths"]) == "counts of deaths"
    assert analysis._counts_of(["cases"]) == "case counts"
    assert analysis._counts_of(["cases", "deaths"]) == "counts of cases, deaths or hospitalized patients"
    assert analysis._counts_of([]) == "counts of cases, deaths or hospitalized patients"


# ---------------------------------------------------------------------------------- not a human case count (#645)


@pytest.fixture(scope="module")
def smoke_registry() -> Registry:
    from tests.smoke.fixtures import ROOT

    return load_registry(ROOT)


def test_not_a_human_count_is_read_by_the_series_condition_as_well_as_its_label(
    smoke_registry: Registry,
) -> None:
    """The catalog keys not_a_human_case_count by the publisher's condition label, and a series' label is often a
    longer description: the declaration applies through the series' condition too, as notIncidence does (#645)."""
    ds = smoke_registry.get("cdc_arln_cauris")
    declared = ds.not_a_human_case_count("Candida auris")
    assert declared and "isolates" in declared
    s = ds.semantic.series[0]
    assert s.condition == "Candida auris" and s.label != s.condition  # the label alone never matched
    assert analysis.not_a_human_count(ds, s) == declared
    # A label that is itself the declared condition label still matches, whatever the condition says.
    by_label = s.model_copy(update={"condition": "something else", "label": "Candida auris"})
    assert analysis.not_a_human_count(ds, by_label) == declared
    # Neither declared: no reason, never a guess from the label's words.
    other = s.model_copy(
        update={"condition": "Candida auris, clinical", "label": "C. auris isolates, not cases"}
    )
    assert analysis.not_a_human_count(ds, other) is None
    note = analysis.not_incidence_note(ds, s)
    assert note and note.startswith("not a rate of disease in people:") and declared in note


def test_not_a_human_count_reads_the_pinned_label_and_a_limit_by_its_figure(smoke_registry: Registry) -> None:
    """CMS's series condition adds ' SIR' to the publisher's label, so the label its filter pins is the catalog's
    key; a pin may be a list of labels; and a confidence-limit series (limit_of) carries its SIR's reason (#645)."""
    cms = smoke_registry.get("cms_hai_state")
    dim = cms.entry.conditions.dimension
    assert dim is not None
    mrsa = [x for x in cms.semantic.series if x.condition.startswith("MRSA")]
    (sir,) = [x for x in mrsa if x.metric == "sir"]
    assert cms.not_a_human_case_count(sir.condition) is None and cms.not_a_human_case_count(sir.label) is None
    reason = analysis.not_a_human_count(cms, sir)
    assert reason and "standardized infection ratio" in reason
    pinned = sir.filters[dim]
    as_list = sir.model_copy(update={"filters": {dim: ["not a label", pinned]}})
    assert analysis.not_a_human_count(cms, as_list) == reason
    limits = [x for x in mrsa if x.limit_of == "sir"]
    assert len(limits) == 2 and all(cms.not_a_human_case_count(str(x.filters[dim])) is None for x in limits)
    assert all(analysis.not_a_human_count(cms, x) == reason for x in limits)


def test_a_series_with_both_declarations_gets_both_notes(
    smoke_registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """not_a_human_case_count and notIncidence on one label: the answer carries both notes, never only the first."""
    from health_data_registry.registry import Dataset

    ds = smoke_registry.get("cdc_arln_cauris")
    s = ds.semantic.series[0]
    monkeypatch.setattr(
        Dataset, "not_incidence", lambda self, label: "screening finds" if label == s.condition else None
    )
    monkeypatch.setattr(Dataset, "not_incidence_label", lambda self, label: "colonisation, not infection")
    note = analysis.not_incidence_note(ds, s)
    assert note and note.startswith("not a rate of disease in people:")
    assert "colonisation, not infection" in note and "notIncidence" in note
    notes = analysis._qualified_notes([(ds, s)])
    assert len(notes) == 2 and "not_a_human_case_count" in notes[0] and "notIncidence" in notes[1]


def test_rates_carry_the_not_a_human_note_for_a_series_matched_by_condition_only(
    two_labels: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: a declaration keyed by the series' condition (not its label) reaches get_rate's flags and
    compare_rates' notes (#645)."""
    from health_data_registry.registry import Dataset

    reg, eng = two_labels
    monkeypatch.setattr(
        Dataset,
        "not_a_human_case_count",
        lambda self, label: "rabid animals, not people" if label == "legionellosis_total" else None,
    )
    rate = analysis.get_rate(reg, eng, condition="Legionellosis, Total", year=2023, fmt="json")
    cols = rate["columns"]
    (row,) = [
        r
        for r in rate["rows"]
        if r[cols.index("location")] == "Michigan" and r[cols.index("observation_type")] == "year_end_ytd"
    ]
    assert row[cols.index("flags")].startswith("not a rate of disease in people: 'Legionellosis, Total'")
    compare = analysis.compare_rates(reg, eng, condition="Legionellosis, Total", location="Ohio", year=2023,
                                     other_location="Michigan", fmt="json")  # fmt: skip
    assert any("not a rate of disease in people" in n for n in compare["notes"])


def test_the_analysis_tools_carry_the_open_questions_note(tmp_path: Path) -> None:
    """#289: a source's open questions reach every analysis answer, as one plain note (registry.unconfirmed_notes)."""
    asked = (
        CASES_RULES
        + '  - {property: openQuestions, value: ["Did CDC change the case definition in 2020?"]}\n'
    )
    reg, eng = build(tmp_path, rules=asked)
    one = "One question about how this source's figures read is not yet confirmed with the publisher"
    answers = {
        "get_rate": analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Michigan"],
                                      fmt="json"),
        "compare_rates": analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                                other_location="Michigan", fmt="json"),
        "get_trend": analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json"),
    }  # fmt: skip
    for tool, out in answers.items():
        assert isinstance(out, dict), out
        assert any(n.startswith(f"toy_weekly: {one}") for n in out["notes"]), (tool, out["notes"])


# ------------------------------------------------------------------ the analysis backlog (#308, #543, #548, #824, #882,
# #927): what the tools say and keep apart, on a toy yearly source beside the toy population above

SOURCE = "https://data.cdc.gov/d/toy_yearly"


def yearly_contract(custom: str = "") -> str:
    return (
        f"""\
apiVersion: v3.2.0
kind: DataContract
id: toy_yearly
version: 0.1.0
status: draft
customProperties:
  - {{property: unreliableRule, value: {{kind: none, description: "None stated (toy)."}}}}
{custom}schema:
  - name: toy_yearly
    customProperties: [{{property: totalRows, value: none}}]
    properties:
"""
        + prop("state", "VARCHAR", "dimension", required=True)
        + prop("year", "INTEGER", "dimension", required=True)
        + prop("grp", "VARCHAR", "dimension", required=True)
        + prop("cases", "BIGINT", "measure")
        + prop("rate", "DOUBLE", "measure")
    )


def yearly_semantic(series: str = "") -> str:
    return """\
dataset: toy_yearly
version: 0.1.0
dimensions:
  - {name: state, column: state, type: categorical, non_additive: false}
  - {name: year, column: year, type: time, grain: year, non_additive: false}
  - {name: grp, column: grp, type: categorical, non_additive: true, non_additive_reason: two views of one count}
measures:
  - {name: cases, column: cases, kind: count}
  - {name: rate, column: rate, kind: rate, unit: per 100000}
metrics:
  - {name: cases, description: Cases, measure: cases, aggregation: sum, filters: ["grp = 'All'"]}
  - {name: rate, description: Rate, measure: rate, aggregation: none, uncertainty: none,
     uncertainty_reason: none published (toy)}
  - {name: cases_each, description: Cases as published, measure: cases, aggregation: none, uncertainty: none,
     uncertainty_reason: none published (toy)}
series:
""" + (
        series
        or """\
  - {condition: shigellosis, label: Shigellosis, metric: cases, measure: cases, location_dimension: state,
     time_dimension: year}
"""
    )


def yearly_records(years: range = range(2015, 2024)) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for y in years:
        n = 100 + 10 * (y - 2015)
        rows.append({"state": "Michigan", "year": y, "grp": "All", "cases": n, "rate": n / 100.0})
        rows.append({"state": "Ohio", "year": y, "grp": "All", "cases": n + 20, "rate": (n + 20) / 118.0})
    return rows


def serve(
    tmp: Path,
    contract: str,
    semantic: str,
    records: list[dict[str, Any]],
    *,
    extra: dict[str, Any] | None = None,
) -> tuple[Registry, Engine]:
    """The toy yearly source (and any `extra` sources) beside the toy population."""
    files = {
        "toy_yearly": (contract, semantic, records),
        "toy_pop": (POP_CONTRACT, POP_SEMANTIC, pop_records()),
    }
    return built_toys(tmp, files | (extra or {}))


def table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


# ------------------------------------------------------------------ #308, #927: check_signal


def test_a_partial_current_period_still_gets_the_complete_history_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#308: Ohio 2024 week 20 has no number, and so has a historical week (2021 week 14): the row on the historical
    totals with every week is shown too, both qualified by the current period's own gap."""

    base = weekly_count

    def gaps(area: str, year: int, week: int) -> int | None:
        return (
            None if (area, year, week) in {("OHIO", 2024, 20), ("OHIO", 2021, 14)} else base(area, year, week)
        )

    monkeypatch.setattr(sys.modules[__name__], "weekly_count", gaps)
    reg, eng = build(tmp_path)
    out = analysis.check_signal(
        reg, eng, condition="legionellosis", location="Ohio", year=2024, week=20, fmt="json"
    )
    rows = table(out)
    assert len(rows) == 2, rows
    assert all("on a current total that adds the reported weeks only" in r["signal"] for r in rows)
    assert rows[1]["periods_used"] == "the 14 historical 4-week totals with a number for every week"
    assert any("neither row is free of gaps" in n for n in out["notes"])


def test_a_baseline_across_a_dated_case_definition_says_so(tmp_path: Path) -> None:
    """#927: the toy contract dates a new legionellosis definition in 2020, so a 2022 signal's baseline 2017-2019 was
    counted under the earlier one; a 2024 signal's baseline (2019-2023) spans it too."""

    reg, eng = build(tmp_path)
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2022, week=20,
                                fmt="json")  # fmt: skip
    said = [n for n in out["notes"] if "case definition changed in 2020" in n]
    assert said and "2017, 2018, 2019 counts were made under the earlier definition" in said[0]
    assert "caseDefinitions" in said[0] and "toy 2020 definition" in said[0]
    late = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                 fmt="json")  # fmt: skip
    assert any("case definition changed in 2020" in n for n in late["notes"])


# ------------------------------------------------------------------ #824, #882: series declarations

GROUPED = f"""\
  - {{condition: shigellosis, label: Shigellosis rate in the group, metric: rate, measure: rate,
     location_dimension: state, time_dimension: year, filters: {{grp: All}},
     group_changes: [{{year: 2019, change: "the group no longer includes the islands", source: "{SOURCE}"}}]}}
"""


def test_a_dated_group_change_splits_a_trend_and_is_said_across_two_years(tmp_path: Path) -> None:
    """#824: the group's definition changes in 2019 (the publisher's footnote): a trend over 2015-2023 is fitted in
    two parts never joined, and a comparison of 2017 with 2021 says the two years fall on both sides."""
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(GROUPED), yearly_records())
    trend = analysis.get_trend(reg, eng, condition="shigellosis", location="Michigan", year_start=2015,
                               year_end=2023, fmt="json")  # fmt: skip
    periods = sorted(r["period"] for r in table(trend))
    assert periods == ["2015 to 2018", "2019 to 2023"], periods
    assert any("from 2019, the group no longer includes the islands" in n and "split there" in n
               for n in trend["notes"])  # fmt: skip
    out = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2017, other_year=2021,
                                 fmt="json")  # fmt: skip
    assert table(out)
    assert any("fall on both sides of that change" in n for n in out["notes"])
    same = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2020, other_year=2022,
                                  fmt="json")  # fmt: skip
    assert not any("islands" in n for n in same["notes"])


TWIN_CONTRACT = yearly_contract().replace("toy_yearly", "toy_twin")
TWIN_SEMANTIC = (
    yearly_semantic("SERIES\n")
    .replace("toy_yearly", "toy_twin")
    .replace(
        "SERIES\n",
        """\
  - {condition: shigellosis, label: Shigellosis (twin table), metric: cases, measure: cases, location_dimension: state,
     time_dimension: year, same_figure_as: [{dataset: toy_yearly, series: Shigellosis, source: "both print the total"}]}
""",
    )
)


def test_two_tables_that_print_one_figure_are_said_once_and_compared_once(tmp_path: Path) -> None:
    """#882: two sources print the same national total. get_rate and get_trend show each as published and say they
    are one figure; compare_rates compares it once instead of refusing two series."""
    recs = yearly_records()
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(), recs,
                     extra={"toy_twin": (TWIN_CONTRACT, TWIN_SEMANTIC, recs)})  # fmt: skip
    rate = analysis.get_rate(reg, eng, condition="shigellosis", year=2020, locations=["Michigan"], fmt="json")
    assert {r["case_source"] for r in table(rate)} == {"toy_yearly", "toy_twin"}
    assert any("are one figure printed in two tables" in n for n in rate["notes"])
    trend = analysis.get_trend(reg, eng, condition="shigellosis", location="Michigan", year_start=2015,
                               year_end=2022, fmt="json")  # fmt: skip
    fitted = table(trend)
    assert len(fitted) == 2 and fitted[0]["annual_percent_change"] == fitted[1]["annual_percent_change"]
    out = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2020,
                                 other_year=2018, fmt="json")  # fmt: skip
    assert "rows" in out and not out.get("refused"), out
    assert any("the comparison is made once" in n for n in out["notes"])


# ------------------------------------------------------------------ #548: two figures that differ by a breakdown

TWO_VIEWS = """\
  - {condition: shigellosis, label: Shigellosis rate, metric: rate, measure: rate, location_dimension: state,
     time_dimension: year}
  - {condition: shigellosis, label: Shigellosis cases as published, metric: cases_each, measure: cases,
     location_dimension: state, time_dimension: year}
"""


def two_view_records() -> list[dict[str, Any]]:
    """Each place and year printed in two views (the HAICViz shape): the same label, different figures."""
    rows = yearly_records()
    rows += [
        {**r, "grp": "Race view", "cases": int(r["cases"]) * 2, "rate": float(r["rate"]) * 2}
        for r in list(rows)
    ]
    return rows


def test_counts_that_differ_by_a_breakdown_are_each_worked_out_never_the_first(tmp_path: Path) -> None:
    """Counts read as published (the publisher's own rates are published.py's, tested with its tools)."""
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(TWO_VIEWS), two_view_records())
    # Counts read as published: each view's count gets its own rate ratio and its own trend.
    counts = table(analysis.compare_rates(reg, eng, condition="shigellosis cases as published", location="Michigan",
                                          year=2020, other_location="Ohio", fmt="json"))  # fmt: skip
    rr = [r for r in counts if r["what"].startswith("rate ratio")]
    assert len(rr) == 2 and {("grp: All" in r["what"]) for r in rr} == {True, False}
    fits = table(analysis.get_trend(reg, eng, condition="shigellosis cases as published", location="Michigan",
                                    year_start=2015, year_end=2022, fmt="json"))  # fmt: skip
    assert sorted(r["location"] for r in fits if r["points_used"]) == [
        "Michigan (grp: All)",
        "Michigan (grp: Race view)",
    ]


# ------------------------------------------------------------------ #543: a sum over suppressed values is a minimum


def test_a_sum_over_values_the_publisher_suppresses_says_at_least(tmp_path: Path) -> None:
    rule = '{kind: none, description: "None stated (toy)."}'
    suppressed = '{kind: publisher_suppressed, threshold: 16, description: "Shown as <16 (toy)."}'
    recs = [*yearly_records(), {"state": "Michigan", "year": 2020, "grp": "All", "cases": None, "rate": None}]
    reg, eng = serve(tmp_path, yearly_contract().replace(rule, suppressed), yearly_semantic(), recs)
    rows = table(
        analysis.get_rate(reg, eng, condition="shigellosis", year=2020, locations=["Michigan"], fmt="json")
    )
    flags = rows[0]["flags"]
    assert "at least 150: 1 value the publisher shows as suppressed (below 16) is not in it" in flags
    assert "unreliableRule, publisher_suppressed" in flags
    out = eng.query_metric("toy_yearly", "cases", group_by=["state", "year"])
    assert "has at least the sum shown" in out["method"]


def test_a_twin_whose_counts_differ_is_never_set_aside(tmp_path: Path) -> None:
    """#882: the declaration holds only while the loaded figures agree; a copy that differs is still two series."""
    recs = yearly_records()
    other = [{**r, "cases": int(r["cases"]) + 1} for r in recs]
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(), recs,
                     extra={"toy_twin": (TWIN_CONTRACT, TWIN_SEMANTIC, other)})  # fmt: skip
    out = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2020,
                                 other_year=2018, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "ambiguous_condition", out


def test_a_baseline_across_a_change_in_what_a_label_counts_says_so() -> None:
    """#927: the contract's caseStatusByCondition, on the real NNDSS declarations."""
    ds = load_registry().get("cdc_nndss_weekly")
    s = next(s for s in ds.semantic.series if s.condition == "Candida auris, clinical")
    notes = analysis._baseline_definition_notes(ds, s, [], [2023, 2022, 2021], 2026)
    said = [n for n in notes if "caseStatusByCondition" in n]
    assert (
        said and "2021: confirmed and probable cases" in said[0] and "2026: confirmed cases only" in said[0]
    )
    same = analysis._baseline_definition_notes(ds, s, [], [2025, 2024, 2023], 2026)
    assert not any("caseStatusByCondition" in n for n in same)
