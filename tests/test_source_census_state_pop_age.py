"""census_state_pop_age (Census Vintage 2025 SC-EST2025-ALLDATA6, state population by single year of age).

A denominator (hard rule 11): population by the 2000 US standard's age groups, which age_adjust divides age-group
counts by. Synthetic rows only (hard rule 5): the values are made up; the column names, codes and layout are the
publisher's (file layout SC-EST2025-ALLDATA6.pdf).
"""

from __future__ import annotations

import csv
import hashlib
import io
import shutil
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest
import yaml

from health_data_registry import analysis, quality, stats
from health_data_registry.adapters import https_csv, with_document
from health_data_registry.adapters.row_guard import check_grain
from health_data_registry.query import NOT_IN_A_BAND, Engine, QueryRefused
from health_data_registry.registry import Registry, RegistryError, load_registry, parse_contract
from health_data_registry.store import RawFetch, build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.test_analysis import AGE_CASES, AGE_CONTRACT, AGE_LABELS, catalog

ROOT = Path(__file__).resolve().parents[1]
DS = "census_state_pop_age"
URL = "https://www2.census.gov/programs-surveys/popest/datasets/2020-2025/state/asrh/sc-est2025-alldata6.csv"
HEADER = ["SUMLEV", "REGION", "DIVISION", "STATE", "NAME", "SEX", "ORIGIN", "RACE", "AGE", "ESTIMATESBASE2020",
          *(f"POPESTIMATE{y}" for y in range(2020, 2026))]  # fmt: skip
STATES = {"26": ("2", "3", "Michigan"), "39": ("2", "3", "Ohio")}
RACES = ("1", "2", "3", "4", "5", "6")


def pop(state: str, sex: int, origin: int, race: str, age: int, year: int) -> int:
    """A made-up estimate for one cell; totals (sex 0, origin 0) are the sums of their parts, as in the file."""
    if sex == 0:
        return sum(pop(state, s, origin, race, age, year) for s in (1, 2))
    if origin == 0:
        return sum(pop(state, sex, o, race, age, year) for o in (1, 2))
    base = 100 if state == "26" else 150
    return base + 7 * int(race) + 3 * sex + 5 * origin + (age % 13) + (year - 2020)


def _csv_bytes() -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(HEADER)
    for st, (region, division, name) in STATES.items():
        for sex in (0, 1, 2):
            for origin in (0, 1, 2):
                for race in RACES:
                    for age in range(86):
                        est = [pop(st, sex, origin, race, age, y) for y in range(2020, 2026)]
                        w.writerow(["040", region, division, st, name, sex, origin, race, age, est[0], *est])
    return buf.getvalue().encode("latin-1")


def expected(state: str, year: int, low: int, high: int | None) -> int:
    """Both sexes, every origin and race, over the single years of one age group."""
    ages = range(low, (85 if high is None else high) + 1)
    return sum(pop(state, 0, 0, race, age, year) for race in RACES for age in ages)


def _load(root: Path, lake: Path) -> Registry:
    reg = load_registry(root)
    ds = reg.get(DS)
    body = _csv_bytes()
    fetch = RawFetch(URL, body, hashlib.sha256(body).hexdigest(), datetime(2026, 12, 11, 12, 0, tzinfo=UTC))
    records = with_document(https_csv.records(ds.entry, body), fetch)
    f = lake.parent / f"{DS}.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, ds, [fetch], [f])
    return reg


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    lake = tmp_path / "lake"
    lake.mkdir()
    reg = _load(ROOT, lake)
    return reg, Engine(registry=reg, lake=lake)


def _bands() -> tuple[tuple[str, int, int | None], ...]:
    return load_registry(ROOT).get(DS).contract.column("age").value_bands


# ------------------------------------------------------------------------------------------ declarations


def test_the_catalog_entry_is_a_denominator_with_no_conditions() -> None:
    ds = load_registry(ROOT).get(DS)
    assert ds.entry.research_areas == ["denominator"]
    assert not ds.entry.conditions.labels and not ds.entry.gbd.causes
    assert ds.entry.source.host == "www2.census.gov" and ds.entry.source.api_url.startswith(
        "https://www2.census.gov/"
    )
    assert {s.condition for s in ds.semantic.series} == {"population"}
    # Every series is split by age group, except the population aged 13 and over (#817), one figure per place.
    by_age = [s for s in ds.semantic.series if s.age_dimension]
    banded = [s for s in ds.semantic.series if not s.age_dimension]
    assert all(s.age_dimension == "age" for s in by_age) and len(by_age) == 2
    assert [(s.ages.min, s.ages.max) for s in banded if s.ages] == [(13, None), (13, None)] and len(
        banded
    ) == 2


def test_the_age_groups_are_the_2000_us_standards_eleven() -> None:
    # The contract's valueBands, read as the age tools read a label, are exactly the standard's groups.
    bands = _bands()
    assert [analysis.parse_age_group(label) for label, _, _ in bands] == [
        (lo, hi) for lo, hi, _ in stats.US2000_STD_11
    ]
    assert [(lo, hi) for _, lo, hi in bands] == [(lo, hi) for lo, hi, _ in stats.US2000_STD_11]


def test_every_series_reads_every_age_group_once() -> None:
    labels = [label for label, _, _ in _bands()]
    for s in load_registry(ROOT).get(DS).semantic.series:
        if s.age_dimension:
            assert list(s.filters["age"]) == labels


def test_the_marts_age_group_cases_match_the_contracts_value_bands() -> None:
    doc = yaml.safe_load((ROOT / "contracts/models/dim_census_state_pop_age.odcs.yaml").read_text())
    (prop,) = [p for p in doc["schema"][0]["properties"] if p["name"] == "age_group"]
    (derived,) = [c["value"] for c in prop["customProperties"] if c["property"] == "derivedBy"]
    bands = _bands()
    first, *middle, last = derived["cases"]
    # Below the first group's lowest age is in no group, as the server labels it.
    assert first == {"when": {"column": "age", "below": bands[0][1]}, "then": NOT_IN_A_BAND}
    # Each group is every single year below the next group's lowest age.
    cases = [(c["then"], c["when"]["below"]) for c in middle]
    assert cases == [(label, nxt[1]) for (label, _, _), nxt in zip(bands, bands[1:], strict=False)]
    # The open last group is every filled age from its lowest up; no age is in no group, as on the server.
    assert last == {"when": {"column": "age", "filled": True}, "then": bands[-1][0]} and bands[-1][2] is None
    assert derived["otherwise"] == NOT_IN_A_BAND


def test_the_census_file_is_not_mistaken_for_one_row_per_person() -> None:
    reg = load_registry(ROOT)
    records = https_csv.records(reg.get(DS).entry, _csv_bytes())
    check_grain(DS, list(records[0]), records[:500])


# ------------------------------------------------------------------------------------------ value bands


@pytest.mark.parametrize(
    "bands",
    [
        [{"label": "a", "low": 0, "high": 4}, {"label": "b", "low": 4, "high": 9}],  # overlap
        [{"label": "a", "low": 0, "high": 4}, {"label": "b", "low": 6, "high": 9}],  # a gap (5 in no group)
        [{"label": "a", "low": 5, "high": 9}, {"label": "b", "low": 0, "high": 4}],  # out of order
        [{"label": "a", "low": 0}, {"label": "b", "low": 5, "high": 9}],  # open group not last
        [{"label": "a", "low": 0, "high": 4}, {"label": "a", "low": 5}],  # repeated label
        [{"label": "a", "low": 9, "high": 4}],  # high below low
        [{"label": "", "low": 0}],  # no label
        [{"label": "a", "low": True}],  # a bool is not a number
        [{"label": "a", "low": 0, "upper": 4}],  # unknown key
        [],
        "0-4",
    ],
)
def test_value_bands_refuse_a_group_that_could_count_a_value_twice_or_not_at_all(bands: object) -> None:
    doc = yaml.safe_load((ROOT / "contracts" / f"{DS}.odcs.yaml").read_text())
    (age,) = [p for p in doc["schema"][0]["properties"] if p["name"] == "age"]
    for cp in age["customProperties"]:
        if cp["property"] == "valueBands":
            cp["value"] = bands
    with pytest.raises(RegistryError, match="valueBands"):
        parse_contract(doc, expected_id=DS)


def test_value_bands_belong_on_a_whole_number_dimension() -> None:
    doc = yaml.safe_load((ROOT / "contracts" / f"{DS}.odcs.yaml").read_text())
    (name,) = [p for p in doc["schema"][0]["properties"] if p["name"] == "state_name"]
    name["customProperties"].append({"property": "valueBands", "value": [{"label": "a", "low": 0}]})
    with pytest.raises(RegistryError, match="whole-number dimension"):
        parse_contract(doc, expected_id=DS)


# ------------------------------------------------------------------------------------------ the read path


def test_state_and_nation_by_age_group_add_races_and_single_years_never_totals(
    real: tuple[Registry, Engine],
) -> None:
    reg, eng = real
    ds = reg.get(DS)
    state, nation = [s for s in ds.semantic.series if s.age_dimension]
    rows, unmatched = analysis.read_series(eng, ds, state, ["Michigan"], 2023, 2023, ["age"])
    assert not unmatched
    got = {o.extra[0]: o.value for o in rows}
    assert got == {label: expected("26", 2023, lo, hi) for label, lo, hi in _bands()}
    us, _ = analysis.read_series(eng, ds, nation, ["United States"], 2021, 2021, ["age"])
    assert {o.extra[0]: o.value for o in us} == {
        label: expected("26", 2021, lo, hi) + expected("39", 2021, lo, hi) for label, lo, hi in _bands()
    }


def test_the_contract_rules_pass_on_totals_that_add_up_and_warn_on_ones_that_dont(tmp_path: Path) -> None:
    lake = tmp_path / "lake"
    lake.mkdir()
    reg = _load(ROOT, lake)
    (parquet,) = (lake / "datasets" / DS).rglob("data.parquet")
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t AS SELECT * FROM read_parquet('{parquet}')")
    rules = quality.rules_for(reg.get(DS).contract)
    good = quality.run_rules(con, "t", rules)
    assert not good.rule_errors and {r["status"] for r in good.results} == {"pass"}, good.results
    con.execute("UPDATE t SET population = population + 1 WHERE sex = '1' AND origin = '1' AND age = 40")
    status = {r["test"]: r["status"] for r in quality.run_rules(con, "t", rules).results}
    assert status["sexes_add_to_total"] == "warn" and status["origins_add_to_total"] == "warn"


def test_get_rate_still_divides_by_the_whole_population_not_an_age_group() -> None:
    assert all(d.id != DS for d, _ in analysis._population_series(load_registry(ROOT)))


# ------------------------------------------------------------------------------------------ age_adjust

AGE_ONLY_CASES = """\
dataset: toy_age
version: 0.1.0
dimensions:
  - {name: state, column: state, type: categorical, non_additive: false}
  - {name: year, column: year, type: time, non_additive: false}
  - {name: age, column: age_group, type: categorical, non_additive: false}
measures:
  - {name: cases, column: cases, kind: count}
metrics:
  - {name: cases, description: Cases, measure: cases, aggregation: sum}
series:
  - {condition: salmonellosis, label: Salmonellosis, metric: cases, measure: cases, location_dimension: state,
     time_dimension: year, age_dimension: age}
"""


@pytest.fixture
def with_cases(tmp_path: Path) -> tuple[Registry, Engine]:
    """The real census_state_pop_age beside a toy source of salmonellosis cases by the standard's age groups."""
    root = tmp_path / "reg"
    for d in ("catalog", "contracts", "semantic"):
        (root / d).mkdir(parents=True)
    for rel in (f"catalog/{DS}.yaml", f"contracts/{DS}.odcs.yaml", f"semantic/{DS}.yaml"):
        shutil.copy(ROOT / rel, root / rel)
    (root / "catalog/toy_age.yaml").write_text(catalog("toy_age"))
    (root / "contracts/toy_age.odcs.yaml").write_text(textwrap.dedent(AGE_CONTRACT))
    (root / "semantic/toy_age.yaml").write_text(AGE_ONLY_CASES)
    lake = tmp_path / "lake"
    lake.mkdir()
    reg = _load(root, lake)
    cases = [
        {"state": st, "year": 2023, "age_group": g, "cases": c, "population": None}
        for st in ("Michigan", "United States", "Texas")
        for g, c in zip(AGE_LABELS, AGE_CASES, strict=True)
    ]
    f = tmp_path / "toy_age.ndjson"
    write_ndjson(f, cases)
    build_snapshot(
        lake, reg.get("toy_age"), [raw_fetch("https://data.cdc.gov/resource/toy_age.json", cases)], [f]
    )
    return reg, Engine(registry=reg, lake=lake)


def test_age_adjust_divides_each_age_groups_cases_by_the_census_population(
    with_cases: tuple[Registry, Engine],
) -> None:
    reg, eng = with_cases
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    assert isinstance(out, dict), out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    pops = [expected("26", 2023, lo, hi) for _, lo, hi in _bands()]
    std = [w for *_, w in stats.US2000_STD_11]
    est = stats.direct_standardize(AGE_CASES, pops, std)
    first = rows[0]
    assert first["age_group"] == "All ages" and first["population_source"] == DS
    assert first["age_adjusted_rate_per_100k"] == pytest.approx(est.value, rel=1e-3)
    assert first["population"] == sum(pops)
    # Then each age group's own crude rate, with its exact Poisson interval.
    assert [r["age_group"] for r in rows[1:]] == AGE_LABELS
    for r, c, n in zip(rows[1:], AGE_CASES, pops, strict=True):
        band = stats.crude_rate(c, n)
        assert (r["cases"], r["population"]) == (c, n)
        assert r["crude_rate_per_100k"] == pytest.approx(band.value, rel=1e-3)
        assert (r["crude_lower_95"], r["crude_upper_95"]) == (
            pytest.approx(band.lower, rel=1e-3),
            pytest.approx(band.upper, rel=1e-3),
        )
        assert r["age_adjusted_rate_per_100k"] is None


def test_age_adjust_for_the_nation_reads_the_national_series(with_cases: tuple[Registry, Engine]) -> None:
    reg, eng = with_cases
    out = analysis.age_adjust(
        reg, eng, condition="salmonellosis", location="United States", year=2023, fmt="json"
    )
    assert isinstance(out, dict), out
    first = dict(zip(out["columns"], out["rows"][0], strict=True))
    assert first["population"] == sum(expected(st, 2023, lo, hi) for st in STATES for _, lo, hi in _bands())


@pytest.mark.parametrize("value", [42, "42", ["25-34 years", 40]])
def test_a_banded_column_is_filtered_by_its_group_labels_only(
    real: tuple[Registry, Engine], value: object
) -> None:
    _, eng = real
    with pytest.raises(QueryRefused, match="answered in groups") as e:
        eng.query_metric(DS, "state_population_by_age", filters={"age": value, "state": "Michigan"})
    assert e.value.code == "unknown_band" and "25-34 years" in str(e.value)


def test_a_banded_column_filtered_by_a_label_reads_that_group(real: tuple[Registry, Engine]) -> None:
    _, eng = real
    out = eng.query_metric(
        DS, "state_population_by_age", filters={"age": "25-34 years", "state": "Michigan", "year": 2023}
    )
    assert out["rows"], out


def test_age_adjust_says_no_population_by_age_where_none_is_loaded(
    with_cases: tuple[Registry, Engine],
) -> None:
    reg, eng = with_cases
    # Texas has cases in the standard's age groups, but the Census fixture holds no Texas: the groups match, and
    # what's missing is a population by age, so the answer says that, names what is loaded, and shows the counts
    # by age beside the crude rate instead of refusing (ADR 0018).
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Texas", year=2023, fmt="json")
    assert isinstance(out, dict) and "refused" not in out, out
    first = out["notes"][0]
    assert "no population by age group is loaded for Texas in 2023" in first and "2020-2025" in first


def test_nchs_deaths_by_age_group_are_age_adjusted_with_this_population(tmp_path: Path) -> None:
    """The pair this source was built for (#622): NCHS's deaths by the 11 standard age groups (#626), each divided
    by this source's population of the same group, place and year."""
    from tests.test_source_nchs_covid_deaths_age_state import DS as NCHS
    from tests.test_source_nchs_covid_deaths_age_state import RECORDS, STD
    from tests.test_source_nchs_covid_deaths_age_state import URL as NCHS_URL

    lake = tmp_path / "lake"
    lake.mkdir()
    reg = _load(ROOT, lake)
    f = tmp_path / "nchs.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get(NCHS), [raw_fetch(NCHS_URL, RECORDS)], [f])
    eng = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    out = analysis.age_adjust(
        reg, eng, condition="COVID-19 deaths", location="Michigan", year=2022, source_id=NCHS, fmt="json"
    )
    assert isinstance(out, dict) and "rows" in out, out
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    pops = [expected("26", 2022, lo, hi) for _, lo, hi in _bands()]
    deaths = [100] * len(STD)  # the fixture's deaths in each standard group
    est = stats.direct_standardize(deaths, pops, [w for *_, w in stats.US2000_STD_11])
    assert rows[0]["population_source"] == DS and rows[0]["case_source"] == NCHS
    assert rows[0]["age_adjusted_rate_per_100k"] == pytest.approx(est.value, rel=1e-3)
    assert [r["age_group"] for r in rows[1:]] == STD
    assert [r["population"] for r in rows[1:]] == pops


def test_the_population_aged_13_and_over_adds_single_years_13_to_85_and_over(
    real: tuple[Registry, Engine],
) -> None:
    """#817: the denominator for a count of people aged 13 and over (CDC's HIV counts), for a state and the nation."""
    reg, eng = real
    ds = reg.get(DS)
    state, nation = [s for s in ds.semantic.series if s.ages is not None]
    rows, unmatched = analysis.read_series(eng, ds, state, ["Michigan"], 2023, 2023)
    assert not unmatched and [o.value for o in rows] == [expected("26", 2023, 13, None)]
    us, _ = analysis.read_series(eng, ds, nation, ["United States"], 2021, 2021)
    assert [o.value for o in us] == [expected("26", 2021, 13, None) + expected("39", 2021, 13, None)]
