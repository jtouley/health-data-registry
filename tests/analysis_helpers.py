"""Shared by tests/test_analysis.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

from health_data_registry.query import Engine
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
  api_url: https://data.cdc.gov/resource/toy0-toy0.json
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


def rows_by(out: dict[str, Any], key: str) -> dict[Any, dict[str, Any]]:
    """Rows by `key`, the year's own figure only: next year's restatement of a running total is a row of its own
    (observation_type subsequent_year_restatement), tested in test_analysis_sources.py."""
    cols = out["columns"]
    rows = [dict(zip(cols, r, strict=True)) for r in out["rows"]]
    return {r[key]: r for r in rows if r.get("observation_type") != "subsequent_year_restatement"}
