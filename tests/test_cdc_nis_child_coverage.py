"""NIS-Child vaccination coverage (cdc_nis_child_coverage): the real contract and semantic model on hand-written rows.

Synthetic rows only, laid out like data.cdc.gov fhky-rtsk. They pin hard rule 2 (coverage percentages are read as
published, never added up across places, ages, doses or birth cohorts) and hard rule 15 (CDC's interval text,
'92.2 to 96.1', is kept as sent: staging also reads its two ends, #172).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import quality, tools
from health_data_registry.query import Engine, compile_metric
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_nis_child_coverage"
MMR = "≥1 Dose MMR"


def row(
    place: str,
    year: str,
    estimate: str,
    ci: str | None,
    *,
    vaccine: str = MMR,
    dose: str = "",
    age: str = "24 Months",
) -> dict[str, Any]:
    r = {"vaccine": vaccine, "dose": dose, "geography_type": "States/Local Areas", "geography": place,
         "year_season": year, "dimension_type": "Age", "dimension": age, "coverage_estimate": estimate,
         "population_sample_size": None if estimate == "NA" else "300"}  # fmt: skip
    if ci is not None:  # the API leaves the field out when CDC gives no interval
        r["_95_ci"] = ci
    return r


ROWS = [
    row("Michigan", "2021", "91.2", "85.6 to 95.2"),
    row("Michigan", "2022", "93.4", "87.9 to 97.0"),
    row("Michigan", "2021-2022", "92.4", "88.6 to 95.3"),  # a two-year cohort beside its single years
    row("Michigan", "2022", "95.0", "91.0 to 97.5", age="35 Months"),  # includes coverage by 24 months
    row("Ohio", "2022", "90.1", "86.0 to 93.4"),
    row("Michigan", "2022", "80.5", "74.9 to 85.2", vaccine="DTaP", dose="≥4 Doses"),
    row("Michigan", "2022", "93.9", "89.1 to 96.8", vaccine="DTaP", dose="≥3 Doses"),
    row("Michigan", "2020", "NA", None),
]


@pytest.fixture
def built(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "rows.ndjson"
    write_ndjson(f, ROWS)
    build_snapshot(lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/fhky-rtsk.json", ROWS)], [f])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _answer_rows(out: Any) -> list[dict[str, Any]]:
    names = out["columns"]
    return [dict(zip(names, line, strict=True)) for line in out["rows"]]


@pytest.mark.parametrize("dataset", [DS, "cdc_nis_teen_coverage"])
def test_interval_is_kept_as_published_text(dataset: str) -> None:
    col = load_registry(ROOT).get(dataset).contract.column("ci_95")
    assert (col.physical_type, col.source_field, col.role) == ("VARCHAR", "_95_ci", "attribute")


def test_coverage_is_read_as_published_never_summed() -> None:
    ds = load_registry(ROOT).get(DS)
    metric = ds.semantic.metric("vaccination_coverage")
    assert metric.aggregation == "none"
    # CDC's interval, its two ends read in staging (#172)
    u = metric.uncertainty
    assert u is not None and u != "none" and (u.lower, u.upper) == ("coverage_lower", "coverage_upper")
    assert ds.semantic.dimension("birth_year").non_additive  # cohorts include their single years
    cm = compile_metric(ds, "vaccination_coverage", group_by=["place", "birth_year"])
    assert "sum(" not in cm.sql and "not summed" in cm.method


def test_get_series_reads_one_dose_by_24_months(built: tuple[Registry, Engine]) -> None:
    reg, eng = built
    out = tools.get_series(reg, eng, condition=MMR, locations=["Michigan"], fmt="json")
    got = {str(r["year"]): r["value"] for r in _answer_rows(out)}
    # By 35 months (95.0) is never read for the 24-month series; the 2021-2022 cohort overlaps its single years,
    # so the series reads single birth years only; NA is no value.
    assert got == {"2020": None, "2021": 91.2, "2022": 93.4}
    dtap = tools.get_series(reg, eng, condition="DTaP vaccination", locations=["Michigan"], fmt="json")
    assert [(r["year"], r["value"]) for r in _answer_rows(dtap)] == [
        ("2022", 80.5)
    ]  # four doses, never three added


def test_the_interval_comes_back_as_sent(built: tuple[Registry, Engine]) -> None:
    _reg, eng = built
    out = tools.query_sql(
        eng,
        f"SELECT year_season, coverage_estimate, ci_95 FROM {DS} WHERE geography = 'Michigan' "
        "AND vaccine = '≥1 Dose MMR' AND dimension = '24 Months' ORDER BY year_season",
        fmt="json",
    )
    got = [(r["year_season"], r["coverage_estimate"], r["ci_95"]) for r in _answer_rows(out)]
    assert got == [
        ("2020", None, None),
        ("2021", 91.2, "85.6 to 95.2"),
        ("2021-2022", 92.4, "88.6 to 95.3"),
        ("2022", 93.4, "87.9 to 97.0"),
    ]


def test_a_year_range_never_returns_a_cohort_that_reaches_outside_it(built: tuple[Registry, Engine]) -> None:
    reg, eng = built
    # As text, '2021-2022' sorts inside a 2021-to-2021 period; the series must not return it (2022 births).
    out = tools.get_series(
        reg, eng, condition=MMR, locations=["Michigan"], year_start=2021, year_end=2021, fmt="json"
    )
    assert [(str(r["year"]), r["value"]) for r in _answer_rows(out)] == [("2021", 91.2)]


def test_places_are_never_added(built: tuple[Registry, Engine]) -> None:
    _reg, eng = built
    # Every other dimension pinned to one value, so only the place varies (Michigan and Ohio, 2022).
    pinned = {"birth_year": "2022", "vaccine": MMR, "dose": "", "place_type": "States/Local Areas",
              "group_type": "Age", "group": "24 Months"}  # fmt: skip
    # ADR 0018: each place's published percent comes back on its own row with its place beside it, never added.
    both = eng.query_metric(DS, "vaccination_coverage", filters=pinned)
    assert both["columns"][-1] == "breakdown_place" and "sum(" not in both["sql"].lower()
    assert sorted((r[-1], r[0]) for r in both["rows"]) == [("Michigan", 93.4), ("Ohio", 90.1)]
    assert "never added up or averaged" in both["method"]
    one = eng.query_metric(DS, "vaccination_coverage", filters={**pinned, "place": "Michigan"})
    assert [r[0] for r in one["rows"]] == [93.4]


def test_the_generic_series_shows_each_dose_of_a_vaccine_apart(built: tuple[Registry, Engine]) -> None:
    reg, eng = built
    ds = reg.get(DS)
    (generic,) = ds.condition_series("DTaP")  # doses not pinned: DTaP has three and four doses by 24 months
    # ADR 0018: each dose's published percent is its own row, told apart by its dose, never added or averaged.
    rows, _, method = tools.series_rows(eng, ds, generic, ["Michigan"], 2022, 2022)
    assert sorted((r.value, r.status.split("dose: ")[1].split(",")[0]) for r in rows) == [
        (80.5, "≥4 Doses"),
        (93.9, "≥3 Doses"),
    ]
    assert "never added up or averaged" in method


def test_a_disease_question_gets_coverage_only_when_it_asks_about_vaccination(
    built: tuple[Registry, Engine],
) -> None:
    # Every series is gated (asked_with): a plain "influenza" question never gets coverage unasked, and a
    # vaccination question gets it labelled as vaccine coverage, in percent; measure="cases" leaves it out.
    reg, _eng = built
    assert not [ds for ds, _s in tools.series_for(reg, "influenza") if ds.id == DS]
    found = [(ds.id, s) for ds, s in tools.series_for(reg, "influenza vaccination") if ds.id == DS]
    assert [(s.measure, s.label) for _id, s in found] == [
        ("percent", "Influenza vaccine coverage (dose as CDC defines it) by 24 months")
    ]
    assert not [
        ds for ds, _s in tools.series_for(reg, "influenza vaccination", measure="cases") if ds.id == DS
    ]


def test_vaccine_label_rule_lists_the_catalog_labels() -> None:
    # The warning rule and the catalog (which builds flag_unmapped_labels) must name the same vaccines.
    ds = load_registry(ROOT).get(DS)
    (rule,) = [r for r in ds.contract.quality if r.id == "vaccine_labels"]
    assert sorted(rule.valid_values) == sorted(ds.entry.conditions.labels)


def _report(rows: list[dict[str, Any]]) -> dict[str, str]:
    ds = load_registry(ROOT).get(DS)
    con = duckdb.connect()
    cols = {c.name: c.physical_type for c in ds.contract.columns}
    con.execute(f"CREATE TABLE t ({', '.join(f'{n} {t}' for n, t in cols.items())})")
    for r in rows:
        full = {n: r.get(n) for n in cols}
        con.execute(f"INSERT INTO t VALUES ({', '.join('?' for _ in cols)})", list(full.values()))
    return {x["test"]: x["status"] for x in quality.run_rules(con, "t", ds.contract.quality).results}


GOOD = {"vaccine": MMR, "dose": None, "geography_type": "States/Local Areas", "geography": "Michigan",
        "year_season": "2022", "dimension_type": "Age", "dimension": "24 Months", "coverage_estimate": 93.4,
        "ci_95": "87.9 to 97.0", "population_sample_size": 300}  # fmt: skip


def test_quality_rules_pass_on_a_well_formed_row() -> None:
    assert set(_report([GOOD]).values()) == {"pass"}


@pytest.mark.parametrize(
    ("rule", "bad"),
    [
        ("coverage_is_a_percent", {"coverage_estimate": 101.0}),
        ("vaccine_labels", {"vaccine": "≥2 Dose MMR"}),
        ("geography_type_labels", {"geography_type": "Counties"}),
        ("dimension_type_labels", {"dimension_type": "Sex"}),
        ("interval_text_form", {"ci_95": "92.2-96.1"}),
        ("interval_text_form", {"ci_95": "92.2 – 96.1"}),
        # regexp_full_match doesn't trim: a padded interval is a change in form to review too.
        ("interval_text_form", {"ci_95": " 92.2 to 96.1"}),
        ("interval_ends_in_order", {"coverage_estimate": None, "ci_95_lower": 96.1, "ci_95_upper": 92.2}),
    ],
)
def test_a_quality_rule_fires_on_a_bad_row(rule: str, bad: dict[str, Any]) -> None:
    status = _report([GOOD, {**GOOD, "geography": "Ohio", **bad}])
    assert status[rule] in ("fail", "warn")
    assert {k for k, v in status.items() if v != "pass"} == {rule}


def test_estimate_inside_interval_warns_above_the_three_known_rows() -> None:
    outside = {"coverage_estimate": 97.0, "ci_95_lower": 92.2, "ci_95_upper": 96.1}
    rows = [{**GOOD, "geography": f"Place {i}", **outside} for i in range(4)]
    assert _report([GOOD, *rows[:3]])["estimate_inside_interval"] == "pass"
    assert _report([GOOD, *rows])["estimate_inside_interval"] == "warn"


def test_a_repeated_cell_fires_the_grain_check_with_no_dose_and_an_empty_dose_alike() -> None:
    status = _report([GOOD, {**GOOD, "dose": "", "coverage_estimate": 90.0}])
    assert status["grain_is_unique"] == "warn"


def test_an_estimate_without_an_interval_is_counted_beyond_the_known_25() -> None:
    gaps = [{**GOOD, "geography": f"Place {i}", "ci_95": "" if i % 2 else None} for i in range(26)]
    assert _report(gaps)["interval_filled_where_estimate"] == "warn"
    assert _report(gaps[:25])["interval_filled_where_estimate"] == "pass"
    assert (
        _report([{**GOOD, "coverage_estimate": None, "ci_95": None}])["interval_filled_where_estimate"]
        == "pass"
    )


def test_a_coverage_question_is_routed_here(built: tuple[Registry, Engine]) -> None:
    reg, eng = built
    question = "MMR vaccination coverage among young children in Michigan"
    out = tools.suggest_datasets(reg, question, engine=eng, fmt="json")
    # The vaccine matches; whether it covers Michigan stays unknown until the contract declares its places (#223),
    # as for every source on main without a declaration. It is never a "no".
    (row,) = [r for r in _answer_rows(out) if r["source_id"] == DS]
    assert row["can_answer"] == "unknown" and "doesn't declare which places it covers" in row["why"]


def test_get_series_gives_cdc_s_interval_beside_each_estimate(built: tuple[Registry, Engine]) -> None:
    """#172: the two ends of CDC's '85.6 to 95.2', read in staging; the text stays as sent in ci_95."""
    reg, eng = built
    out = tools.get_series(reg, eng, condition=MMR, locations=["Michigan"], fmt="json")
    got = {str(r["year"]): (r["value"], r["lower"], r["upper"]) for r in _answer_rows(out)}
    assert got == {"2020": (None, None, None), "2021": (91.2, 85.6, 95.2), "2022": (93.4, 87.9, 97.0)}


def test_a_childs_coverage_at_one_age_is_never_said_to_be_everyones(built: tuple[Registry, Engine]) -> None:
    reg, eng = built
    out = tools.get_series(reg, eng, condition="MMR vaccination", age_group="5 years", fmt="json")
    said = " ".join(out["notes"])
    assert "no series for age group '5 years'" in said and "'24 Months'" in said
    assert "everyone" not in said
