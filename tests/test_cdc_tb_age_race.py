"""cdc_tb_age_group and cdc_tb_race_ethnicity: CDC's TB tables by age group and by race and ethnicity, read end to
end from the synthetic loads (the dbt fixtures' raw records) built into a lake the way a refresh builds them.

Each printed year becomes one row per column group, every value as printed: '--' kept as CDC's code, never zero, and
no rate where CDC prints no rate column. get_series reads the age groups through the age_group breakdown and the race
and ethnicity groups through the race_ethnicity breakdown, each from CDC's own printed 'Total cases' and group cells.
CDC prints no all-groups rate in either table, so each group's rate is its own series, reached by a question that
names age or race, and never by a plain TB question.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.fixture_lake_helpers import fixture_records
from tests.source_census_state_pop_age_helpers import _load as load_census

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
    # The percentage is read from inside CDC's parentheses; the rate is CDC's own.
    assert [(r["cases"], r["percent_of_cases"], r["incidence_rate"]) for r in old] == [(298, 27.1, 5.0)]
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
    assert (by_year[2002]["percent_of_cases"], by_year[2002]["percent_flag"]) == (None, "--")
    assert by_year[2024]["percent_flag"] is None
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
    cases = [r for r in got if r["measure"] == "cases"]
    assert sorted((r["year"], r["value"]) for r in cases) == [(2023, 250), (2024, 298)]
    # Named for the age group asked, never also "all ages".
    assert all(r["condition"].endswith(", age group ≥65") for r in cases)
    # CDC's own printed rate for the age group asked sits beside its count, never held back (hard rule 2).
    assert sorted((r["year"], r["value"]) for r in got if r["measure"] == "rate") == [
        (2023, 4.2),
        (2024, 5.0),
    ]
    assert not any("all ages" in r["condition"] for r in got)
    young = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[], age_group="0-4",
                                    source_id=AGE, fmt="json"))  # fmt: skip
    assert sorted((r["year"], r["value"]) for r in young if r["measure"] == "cases") == [
        (2023, 9),
        (2024, 10),
    ]


def test_a_plain_tb_question_gets_the_all_ages_count_and_no_group_rows(
    loaded: tuple[Registry, Engine],
) -> None:
    # Each table's own printed 'Total cases' (the race table's total is now its ungated all-groups series), never
    # a group's row and never a total re-added from the groups.
    reg, eng = loaded
    got = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[], fmt="json"))
    ours = [r for r in got if r["source_id"] in (AGE, RACE)]
    assert {(r["source_id"], r["year"], r["value"]) for r in ours} == {
        (AGE, 2023, 1000),
        (AGE, 2024, 1100),
        (RACE, 2002, 1500),
        (RACE, 2024, 1000),
    }
    race = {r["condition"] for r in ours if r["source_id"] == RACE}
    assert race == {
        "Tuberculosis disease, all races and ethnicities (verified cases, CDC national surveillance, United "
        "States, 1993-2024)"
    }
    assert {r["measure"] for r in ours} == {"cases"}


def test_a_question_by_race_gets_every_group_named_in_plain_words(loaded: tuple[Registry, Engine]) -> None:
    reg, eng = loaded
    got = _named(tools.get_series(reg, eng, condition="tuberculosis by race", locations=[], year_start=2024,
                                  year_end=2024, fmt="json"))  # fmt: skip
    ours = [r for r in got if r["source_id"] == RACE]
    rates = {r["condition"]: r["value"] for r in ours if r["measure"] == "rate"}
    # The group counts are read through the race_ethnicity breakdown (test below), one group at a time.
    cases = {}
    for label in reg.get(RACE).semantic.breakdowns[0].value_labels.values():
        out = tools.get_series(reg, eng, condition="tuberculosis", locations=[], race_ethnicity=label,
                               year_start=2024, year_end=2024, source_id=RACE, fmt="json")  # fmt: skip
        cases |= {r["condition"]: r["value"] for r in _named(out) if r["measure"] == "cases"}
    assert len(cases) == 9 and len(rates) == 7
    assert cases["Tuberculosis disease, non-Hispanic Black or African American (verified cases, CDC national "
                 "surveillance, United States)"] == 200  # fmt: skip
    # CDC's footnote 2 is said in words, never shown as a digit on the group's name ('Asian2').
    assert rates["Tuberculosis disease incidence rate, non-Hispanic Asian (Pacific Islander persons included "
                 "1993-2002) (CDC national surveillance, United States)"] == 12.0  # fmt: skip
    assert not any(
        " | " in c or c.count("Asian2") or "Islander3" in c or "race4" in c for c in [*cases, *rates]
    )
    assert not any("Other race" in c or "Unknown" in c or "Total" in c for c in rates)


def test_get_series_reads_cdcs_race_groups_through_the_breakdown(loaded: tuple[Registry, Engine]) -> None:
    reg, eng = loaded
    for asked in ("non-Hispanic Black", "Black, NH", "non-Hispanic Black or African American"):
        got = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[], race_ethnicity=asked,
                                      source_id=RACE, fmt="json"))  # fmt: skip
        assert sorted((r["year"], r["value"]) for r in got if r["measure"] == "cases") == [
            (2002, 400),
            (2024, 200),
        ], asked
        # CDC's own printed rate for the same group sits beside its count, never held back (hard rule 2).
        rates = [r for r in got if r["measure"] == "rate"]
        assert rates and {r["condition"] for r in rates} == {
            "Tuberculosis disease incidence rate, non-Hispanic Black or African American (CDC national "
            "surveillance, United States)"
        }, asked
        assert {r["condition"] for r in got if r["measure"] == "cases"} == {
            "Tuberculosis disease, non-Hispanic Black or African American (verified cases, CDC national "
            "surveillance, United States)"
        }
    # CDC's footnote 2 in words on the group's name, read from CDC's label 'Non-Hispanic | Asian2' as printed.
    asian = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[],
                                    race_ethnicity="non-Hispanic Asian", source_id=RACE, fmt="json"))  # fmt: skip
    assert sorted((r["year"], r["value"]) for r in asian if r["measure"] == "cases") == [
        (2002, 300),
        (2024, 250),
    ]
    assert {r["condition"] for r in asian if r["measure"] == "cases"} == {
        "Tuberculosis disease, non-Hispanic Asian (Pacific Islander persons included 1993-2002) (verified "
        "cases, CDC national surveillance, United States)"
    }
    # '--' (not available before 2003) is kept as CDC's code: no value, never zero.
    nhpi = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[],
                                   race_ethnicity="NH/OPI, NH", source_id=RACE, fmt="json"))  # fmt: skip
    by_year = {r["year"]: r for r in nhpi if r["measure"] == "cases"}
    assert by_year[2024]["value"] == 20 and by_year[2002]["value"] is None
    assert "--" in str(by_year[2002]), by_year[2002]
    # A label with no declared group is read by CDC's label or its words, as written.
    other = _named(tools.get_series(reg, eng, condition="tuberculosis", locations=[],
                                    race_ethnicity="non-Hispanic other race (reported separately from 2023)",
                                    source_id=RACE, fmt="json"))  # fmt: skip
    assert sorted((r["year"], r["value"]) for r in other if r["value"] is not None) == [(2024, 8)]
    assert {r["measure"] for r in other} == {"cases"}  # CDC prints no rate for this group


def test_a_wider_race_group_lists_cdcs_groups_in_words(loaded: tuple[Registry, Engine]) -> None:
    # "Black" counts Hispanic Black people too; CDC's group is non-Hispanic, so it is never matched.
    reg, eng = loaded
    out = tools.get_series(reg, eng, condition="tuberculosis", locations=[], race_ethnicity="Black",
                           source_id=RACE, fmt="json")  # fmt: skip
    # Everyone's figures, said to be everyone's, with CDC's own groups named.
    assert isinstance(out, dict) and "for everyone, not for the group asked" in out["notes"][0], out
    said = next(n for n in out["notes"] if n.startswith("What is held") and "None of them names" in n)
    assert "'non-Hispanic Asian (Pacific Islander persons included 1993-2002)'" in said
    assert "Asian2" not in said and "Islander3" not in said and " | " not in said
    # The per-group rate series are CDC's figures for one group each: never said not to be published by race.
    assert "isn't published by race and ethnicity" not in said
    assert "also publishes series of its own for other groups by race and ethnicity" in said
    # The all-groups row is never listed as a group, and asking for it binds no group.
    assert "Total cases" not in said


def test_the_all_groups_label_is_never_read_as_one_group(loaded: tuple[Registry, Engine]) -> None:
    reg, eng = loaded
    out = tools.get_series(reg, eng, condition="tuberculosis", locations=[], race_ethnicity="Total cases",
                           source_id=RACE, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and "for everyone, not for the group asked" in out["notes"][0], out
    listed = [n for n in out["notes"] if n.startswith("What is held")][-1]
    assert "Total cases" not in listed and "non-Hispanic White" in listed


def test_an_age_groups_own_rate_is_kept_and_the_note_reads_plainly(loaded: tuple[Registry, Engine]) -> None:
    reg, eng = loaded
    out = tools.get_series(reg, eng, condition="tuberculosis by age", locations=[], age_group="65+",
                           source_id=AGE, fmt="json")  # fmt: skip
    # The age group's own rate series is kept; the other age groups' are left out, with a note in plain words.
    rates = [r for r in _named(out) if r["measure"] == "rate"]
    assert sorted((r["year"], r["value"]) for r in rates) == [(2023, 4.2), (2024, 5.0)]
    counts = [r for r in _named(out) if r["measure"] == "cases"]
    assert sorted((r["year"], r["value"]) for r in counts) == [(2023, 250), (2024, 298)]
    said = json.dumps(out)
    assert "also publishes series of its own for other groups by age group" in said
    assert "age group group" not in said


def test_an_all_groups_series_outside_the_breakdown_is_said_not_to_be_split() -> None:
    # A series pinned to the all-groups label (not one group's own figure) is never said to be one group's series.
    reg = load_registry()
    ds = reg.get(RACE)
    b = ds.semantic.breakdowns[0]
    total = next(s for s in ds.semantic.series if s.metric == "tb_cases_all_groups")
    assert tools._all_groups_labels(ds, b) == {"Total cases"}
    assert tools._own_group(ds, total.model_copy(update={"metric": "tb_rate"}), "race_ethnicity") is None
    rate = next(s for s in ds.semantic.series if s.metric == "tb_incidence_rate_by_group")
    assert tools._own_group(ds, rate, "race_ethnicity") == (b, rate.filters["race_ethnicity"])


def test_a_breakdown_names_a_label_in_its_declared_words() -> None:
    reg = load_registry()
    b = reg.get(RACE).semantic.breakdowns[0]
    total = next(s for s in reg.get(RACE).semantic.series if s.metric == "tb_cases_all_groups")
    bound = b.bind(total, "Non-Hispanic | Asian2")
    assert bound.filters == {"race_ethnicity": "Non-Hispanic | Asian2"}
    assert bound.metric == "tb_cases_by_group"
    assert bound.label == (
        "Tuberculosis disease, non-Hispanic Asian (Pacific Islander persons included 1993-2002) (verified cases, "
        "CDC national surveillance, United States)"
    )
    assert b.said("Unknown or missing") == "race and ethnicity unknown or missing"
    assert b.said("Total cases") == "Total cases"
    keys = tools._label_keys(reg, "race_ethnicity", b, "Non-Hispanic | Other race4")
    assert (
        tools._value_key(reg, "race_ethnicity", "non-Hispanic other race (reported separately from 2023)")
        in keys
    )
    assert tools._value_key(reg, "race_ethnicity", "Non-Hispanic | Other race4") in keys
    blank = b.model_dump() | {"value_labels": {"Non-Hispanic | White": " - "}}
    with pytest.raises(ValueError, match="gives 'Non-Hispanic | White' no words"):
        type(b).model_validate(blank)


def test_suggest_datasets_offers_the_race_table_for_tb_by_race(loaded: tuple[Registry, Engine]) -> None:
    reg, _eng = loaded
    got = _named(tools.suggest_datasets(reg, question="TB by race in the US", fmt="json"))
    race = next(r for r in got if r["source_id"] == RACE)
    assert race["can_answer"] != "no", race["why"]
    # It declares the breakdown, so it is never said to hold race only as separate series.
    assert "can't pick one yet" not in race["why"] and "can't split" not in race["why"], race["why"]
    assert got.index(race) < next(i for i, r in enumerate(got) if r["can_answer"] == "no")


def test_two_groups_are_compared_once_on_cdcs_rates(loaded: tuple[Registry, Engine]) -> None:
    # CDC prints no all-groups rate, so each group's rate is its own series: the two groups asked are compared once,
    # never once per series each named for a third group, and the result is named for the grouping.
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


def test_the_breakdowns_labels_are_cdcs_declared_column_groups() -> None:
    # Every group the race breakdown names in words or matches by a declared group is one of the column groups the
    # catalog reads from CDC's header (the live check pins that header), so no label is worded or matched that CDC
    # doesn't print; 'Total cases' is the all-groups series, never a group of the breakdown.
    from health_data_registry.adapters.extensions import resolved

    reg = load_registry()
    ds = reg.get(RACE)
    ((_ext, args),) = resolved(ds.entry.source.extensions, "staging")
    b = ds.semantic.breakdowns[0]
    assert set(b.value_labels) == set(args.groups) - {"Total cases"}
    assert set(b.label_groups) <= set(b.value_labels)


def test_a_grouped_label_must_be_one_the_breakdown_words(tmp_path: Path) -> None:
    # A breakdown that words its labels words every label it groups, so a typo or a renamed label in either list
    # fails validate instead of falling back to the label as printed.
    import shutil

    from health_data_registry.registry import RegistryError

    root = tmp_path / "repo"
    here = Path(__file__).parent.parent
    for d in ("catalog", "contracts", "semantic", "control_plane"):
        shutil.copytree(here / d, root / d)
    p = root / "semantic" / f"{RACE}.yaml"
    text = p.read_text()
    worded = '      "Non-Hispanic | White": "non-Hispanic White"\n'
    assert worded in text
    p.write_text(text.replace(worded, ""))
    with pytest.raises(RegistryError, match=re.escape("label group for 'Non-Hispanic | White', which its")):
        load_registry(root)


# ------------------------------------------------------------------ #882, #824: the count tools on plain TB


@pytest.fixture
def with_census(loaded: tuple[Registry, Engine], tmp_path: Path) -> tuple[Registry, Engine]:
    """Both TB tables, then the synthetic Census file of source_census_state_pop_age_helpers (a U.S. population)
    and the dbt fixtures' county populations in the same lake: every population source a rate reads is loaded."""
    lake = tmp_path / "lake"
    reg = load_census(Path(__file__).resolve().parents[1], lake)
    records = fixture_records("census_county_pop")
    f = tmp_path / "county.ndjson"
    write_ndjson(f, records)
    county = reg.get("census_county_pop")
    build_snapshot(lake, county, [raw_fetch(county.entry.source.api_url, records)], [f])
    return reg, Engine(registry=reg, lake=lake)


def test_each_count_tool_answers_plain_tb_once_per_source(with_census: tuple[Registry, Engine]) -> None:
    """#882: both tables print CDC's U.S. total, and each series declares it is the United States' own figure
    (place_is). Asked of no place or of the United States, get_rate gives one row per table and year, never merged
    or doubled."""
    reg, eng = with_census
    cases = {AGE: 1100.0, RACE: 1000.0}
    for source in (AGE, RACE):
        for places in ({}, {"locations": ["United States"]}):
            rate = _named(
                analysis.get_rate(
                    reg,
                    eng,
                    condition="tuberculosis",
                    year=2024,
                    **places,
                    source_id=source,
                    fmt="json",
                )
            )
            assert [(r["case_source"], r["year"], r["cases"], r["location"]) for r in rate] == [
                (source, 2024, cases[source], "United States")
            ]


def test_the_asian_groups_definition_break_is_said_across_2002_and_2003(
    loaded: tuple[Registry, Engine],
) -> None:
    """#824: CDC's footnotes 2 and 3 date the change in who the Asian group counts at 2003, so a comparison of 2002
    with 2024 says the two years fall on both sides of it."""
    reg, eng = loaded
    label = next(s.label for s in reg.get(RACE).semantic.series if s.group_changes)
    out = analysis.compare_rates(reg, eng, condition=label, location="United States", year=2024, other_year=2002,
                                 source_id=RACE, fmt="json")  # fmt: skip
    assert _named(out), out
    said = [
        n for n in out["notes"] if "from 2003, the group no longer includes Pacific Islander persons" in n
    ]
    assert said and "fall on both sides of that change" in said[0] and "race-ethnicity.html" in said[0]


def test_the_asian_rate_trend_is_split_at_2003_and_both_tables_totals_are_said_to_be_one(
    with_census: tuple[Registry, Engine],
) -> None:
    """#824 on the publisher's own rate series, and #882 on the two tables' declared totals."""
    reg, eng = with_census
    label = next(s.label for s in reg.get(RACE).semantic.series if s.group_changes)
    trend = analysis.get_trend(
        reg, eng, condition=label, location="United States", source_id=RACE, fmt="json"
    )
    assert isinstance(trend, dict), trend
    assert any("from 2003" in n and "split there" in n for n in trend["notes"]), trend["notes"]
    assert not any("case definition changed in 2003" in n for n in trend["notes"])
    both = analysis.get_rate(reg, eng, condition="tuberculosis", year=2024, fmt="json")
    assert isinstance(both, dict)
    # The two synthetic loads hold different totals (1,100 and 1,000), so the answer says that, once, and never
    # that they are one figure; get_series says it too.
    series = tools.get_series(reg, eng, condition="tuberculosis", fmt="json")
    assert isinstance(series, dict)
    for out in (both, series):
        said = [n for n in out["notes"] if "one figure" in n]
        assert len(said) == 1 and "the copies read here differ" in said[0], out["notes"]


def test_a_comparison_between_groups_says_which_groups_definition_changed(
    loaded: tuple[Registry, Engine],
) -> None:
    """#824: comparing two race groups across 2003, the note names the group whose definition changed."""
    reg, eng = loaded
    asian = next(s for s in reg.get(RACE).semantic.series if s.group_changes)
    other = "Non-Hispanic | Black or African American"
    out = analysis.compare_rates(reg, eng, condition="tuberculosis", location="United States", year=2002,
                                 other_year=2024, group_by="race_ethnicity",
                                 group=str(asian.filters["race_ethnicity"]), other_group=other, source_id=RACE,
                                 fmt="json")  # fmt: skip
    assert isinstance(out, dict), out
    said = [n for n in out["notes"] if "from 2003" in n]
    assert said and f"in '{asian.label}', the group no longer includes" in said[0], out["notes"]


@pytest.mark.parametrize(
    ("question", "table", "groups"), [("tuberculosis by race", RACE, 9), ("tuberculosis by age", AGE, 7)]
)
def test_naming_the_grouping_gets_every_groups_count_beside_the_total(
    loaded: tuple[Registry, Engine], question: str, table: str, groups: int
) -> None:
    reg, eng = loaded
    got = _named(tools.get_series(reg, eng, condition=question, locations=[], year_start=2024, year_end=2024,
                                  source_id=table, fmt="json"))  # fmt: skip
    cases = {r["condition"]: r["value"] for r in got if r["measure"] == "cases"}
    assert len(cases) == groups + 1  # every group and CDC's printed total, never re-added
    assert sum("unknown or missing" in c.lower() for c in cases) == 1
    assert any(r["measure"] == "rate" for r in got)  # CDC's own group rates stay beside the counts
