"""cdc_tb_age_group and cdc_tb_race_ethnicity: CDC's TB tables by age group and by race and ethnicity, read end to
end from the synthetic loads (the dbt fixtures' raw records) built into a lake the way a refresh builds them.

Each printed year becomes one row per column group, every value as printed: '--' kept as CDC's code, never zero, and
no rate where CDC prints no rate column. get_series reads the age groups through the age_group breakdown; the race
and ethnicity groups (no breakdown kind yet) are each their own series, reached by a question that names race, and
never by a plain TB question.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

AGE, RACE = "cdc_tb_age_group", "cdc_tb_race_ethnicity"
FIXTURES = Path(__file__).parent / "fixtures/transform/raw_records"
SNAPSHOTS = {AGE: "20260108T000000Z-000000000085", RACE: "20260108T000000Z-000000000086"}


@pytest.fixture
def loaded(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry()
    lake = tmp_path / "lake"
    lake.mkdir()
    for ds_id, snap in SNAPSHOTS.items():
        ds = reg.get(ds_id)
        text = (FIXTURES / ds_id / f"{snap}.ndjson").read_text()
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
        f = tmp_path / f"{ds_id}.ndjson"
        write_ndjson(f, records)
        build_snapshot(lake, ds, [raw_fetch(ds.entry.source.api_url, records)], [f])
    return reg, Engine(registry=reg, lake=lake)


def _rows(eng: Engine, ds_id: str, where: str = "") -> list[dict[str, Any]]:
    cols, rows = eng.select(ds_id, " ".join(["SELECT * FROM", f'"{ds_id}"', where, "ORDER BY ALL"]))
    return [dict(zip(cols, r, strict=True)) for r in rows]


def _named(result: object) -> list[dict[str, Any]]:
    assert isinstance(result, dict), result
    return [dict(zip(result["columns"], r, strict=True)) for r in result["rows"]]


def test_each_printed_year_is_one_row_per_column_group(loaded: tuple[Registry, Engine]) -> None:
    _reg, eng = loaded
    assert len(_rows(eng, AGE)) == 2 * 8 and len(_rows(eng, RACE)) == 2 * 10
    total = _rows(eng, AGE, "WHERE age_group = 'Total cases' AND year = 2024")
    assert [(r["cases"], r["percent_of_cases"], r["incidence_rate"]) for r in total] == [(1100, None, None)]
    old = _rows(eng, AGE, "WHERE age_group = '≥65' AND year = 2024")
    # The percentage is kept as printed, parentheses included; the rate is CDC's own.
    assert [(r["cases"], r["percent_of_cases"], r["incidence_rate"]) for r in old] == [(298, "(27.1)", 5.0)]
    unknown = _rows(eng, AGE, "WHERE age_group = 'Unknown or missing'")
    assert {r["incidence_rate"] for r in unknown} == {None}


def test_not_available_is_kept_as_cdcs_code_never_zero(loaded: tuple[Registry, Engine]) -> None:
    _reg, eng = loaded
    nhpi = _rows(
        eng, RACE, "WHERE race_ethnicity = 'Non-Hispanic | Native Hawaiian or Other Pacific Islander3'"
    )
    by_year = {r["year"]: r for r in nhpi}
    assert (by_year[2002]["cases"], by_year[2002]["cases_flag"], by_year[2002]["rate_flag"]) == (
        None,
        "--",
        "--",
    )
    assert by_year[2002]["percent_of_cases"] == "--"
    assert (by_year[2024]["cases"], by_year[2024]["cases_flag"], by_year[2024]["incidence_rate"]) == (
        20,
        None,
        30.0,
    )
    other = _rows(eng, RACE, "WHERE race_ethnicity = 'Non-Hispanic | Other race4'")
    assert {(r["year"], r["cases"], r["cases_flag"], r["incidence_rate"]) for r in other} == {
        (2002, None, "--", None),
        (2024, 8, None, None),
    }


def test_get_series_reads_cdcs_age_groups_through_the_breakdown(loaded: tuple[Registry, Engine]) -> None:
    reg, eng = loaded
    got = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[], age_group="65+",
                                  source_id=AGE, fmt="json"))  # fmt: skip
    assert sorted((r["year"], r["value"]) for r in got) == [(2023, 250), (2024, 298)]
    # Named for the age group asked, never also "all ages".
    assert all(r["condition"].endswith(", age group ≥65") and r["measure"] == "cases" for r in got)
    assert not any("all ages" in r["condition"] for r in got)
    young = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[], age_group="0-4",
                                    source_id=AGE, fmt="json"))  # fmt: skip
    assert sorted((r["year"], r["value"]) for r in young) == [(2023, 9), (2024, 10)]


def test_a_plain_tb_question_gets_the_all_ages_count_and_no_group_rows(
    loaded: tuple[Registry, Engine],
) -> None:
    reg, eng = loaded
    got = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[], fmt="json"))
    ours = [r for r in got if r["source_id"] in (AGE, RACE)]
    assert {(r["source_id"], r["year"], r["value"]) for r in ours} == {(AGE, 2023, 1000), (AGE, 2024, 1100)}


def test_a_question_by_race_gets_every_group_named_in_plain_words(loaded: tuple[Registry, Engine]) -> None:
    reg, eng = loaded
    got = _named(tools.get_series(reg, eng, condition="tuberculosis by race", locations=[], year_start=2024,
                                  year_end=2024, fmt="json"))  # fmt: skip
    ours = [r for r in got if r["source_id"] == RACE]
    cases = {r["condition"]: r["value"] for r in ours if r["measure"] == "cases"}
    rates = {r["condition"]: r["value"] for r in ours if r["measure"] == "rate"}
    assert len(cases) == 10 and len(rates) == 7
    assert cases["Tuberculosis disease, non-Hispanic Black or African American (verified cases, CDC national "
                 "surveillance, United States)"] == 200  # fmt: skip
    # CDC's footnote 2 is said in words, never shown as a digit on the group's name ('Asian2').
    assert rates["Tuberculosis disease incidence rate, non-Hispanic Asian (Pacific Islander persons included "
                 "1993-2002) (CDC national surveillance, United States)"] == 12.0  # fmt: skip
    assert not any(
        " | " in c or c.count("Asian2") or "Islander3" in c or "race4" in c for c in [*cases, *rates]
    )
    assert not any("Other race" in c or "Unknown" in c or "Total" in c for c in rates)


def test_suggest_datasets_offers_the_race_table_for_tb_by_race(loaded: tuple[Registry, Engine]) -> None:
    reg, _eng = loaded
    got = _named(tools.suggest_datasets(reg, question="TB by race in the US", fmt="json"))
    race = next(r for r in got if r["source_id"] == RACE)
    assert race["can_answer"] != "no", race["why"]
    assert got.index(race) < next(i for i, r in enumerate(got) if r["can_answer"] == "no")


def test_two_groups_are_compared_once_on_cdcs_rates(loaded: tuple[Registry, Engine]) -> None:
    # One series per group (no breakdown kind yet) must not compare the two groups once per series, each named
    # for a third group: the two asked are read once, named for the grouping.
    reg, eng = loaded
    res = analysis.compare_rates(
        reg, eng, condition="tuberculosis by race", location="United States", year=2024,
        group_by="race_ethnicity", group="Non-Hispanic | Asian2", other_group="Non-Hispanic | White", fmt="json",
    )  # fmt: skip
    rows = _named(res)
    assert {r["condition"] for r in rows} == {"Tuberculosis rate by race ethnicity"}
    ratio = [r for r in rows if r["what"].startswith("ratio")]
    assert len(ratio) == 1 and ratio[0]["estimate"] == 24.0


def test_series_are_one_figure_split_by_group_only_within_one_condition() -> None:
    # Where each pinned group is a condition of its own (CDC's RESP-NET: one virus network per condition), the
    # series are never collapsed into one comparison named for a third condition.
    from health_data_registry.published import _group_key

    reg = load_registry()
    race = reg.get(RACE)
    rates = [s for s in race.semantic.series if s.metric == "tb_incidence_rate_by_group"]
    assert len({_group_key(race, s, "race_ethnicity") for s in rates}) == 1
    resp = reg.get("cdc_respnet")
    weekly = [s for s in resp.semantic.series if s.metric == "weekly_hospitalization_rate"]
    keys = {_group_key(resp, s, "virus_network") for s in weekly}
    assert len(keys) == len({s.condition for s in weekly}) > 1
