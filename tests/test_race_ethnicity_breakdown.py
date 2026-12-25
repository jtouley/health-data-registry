"""Race and ethnicity as a breakdown kind (the maintainer's priority of 12 Dec 2026: "Doctors need gender and race
break downs").

get_series' race_ethnicity argument reads a publisher's own race and Hispanic origin rows, the way sex and age_group
do, on the real catalog, contracts and semantic models and hand-written rows (hard rule 5). What each pins:
- a group asked is matched to the publisher's label only when it is the same words or a declared other spelling of
  the same group (_question_words.yaml), never a wider or narrower one (hard rule 1): "Black" is not "Black, NH";
- a source whose labels hold none of the words asked says which labels it has, so its rows never vanish unsaid;
- answers name the publisher's own label.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import (
    BREAKDOWN_KINDS,
    BREAKDOWN_RACE_ETHNICITY,
    QuestionWords,
    Registry,
    breakdown_words,
    load_registry,
)
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
NHANES = "cdc_nhanes_id_prevalence"
_NH = {"taxonomy": "Infectious diseases", "estimate_type": "Percent of population, crude", "footnote_id_list": "FN",
       "nesting_label": "", "topic": "Herpes simplex virus type 1", "classification": "Demographic Characteristic",
       "time_period": "2015-2016", "standard_error": "1.0"}  # fmt: skip
# Labels copied from NCHS's table (data.cdc.gov v7tk-n6v3, read 12 Dec 2026), values made up.
ROWS = [
    {**_NH, "classification": "Total", "group": "Total", "subgroup": "20-49 years",
     "estimate": "48.1", "estimate_lci": "45.0", "estimate_uci": "51.2"},
    {**_NH, "group": "Sex", "subgroup": "Female", "estimate": "50.2", "estimate_lci": "47.0", "estimate_uci": "53.4"},
    {**_NH, "group": "Age group", "subgroup": "20-29 years",
     "estimate": "40.0", "estimate_lci": "36.0", "estimate_uci": "44.0"},
    {**_NH, "group": "Sex and age group", "subgroup": "Female: 20-29 years",
     "estimate": "42.0", "estimate_lci": "38.0", "estimate_uci": "46.0"},
    {**_NH, "group": "Race and Hispanic origin", "subgroup": "All races, Hispanic",
     "estimate": "61.0", "estimate_lci": "57.0", "estimate_uci": "65.0"},
    {**_NH, "group": "Race and Hispanic origin", "subgroup": "All races, Hispanic, Mexican",
     "estimate": "63.0", "estimate_lci": "58.0", "estimate_uci": "68.0"},
    {**_NH, "group": "Race and Hispanic origin", "subgroup": "Black only, non-Hispanic",
     "estimate": "55.0", "estimate_lci": "51.0", "estimate_uci": "59.0"},
    {**_NH, "group": "Race and Hispanic origin", "subgroup": "White only, non-Hispanic",
     "estimate": "44.0", "estimate_lci": "41.0", "estimate_uci": "47.0"},
    {**_NH, "group": "Race and Hispanic origin", "subgroup": "Asian only, non-Hispanic",
     "estimate": "52.0", "estimate_lci": "47.0", "estimate_uci": "57.0"},
    # A label only HSV-2 has: never listed or matched for an HSV-1 question.
    {**_NH, "topic": "Herpes simplex virus type 2", "group": "Race and Hispanic origin", "subgroup": "Other",
     "estimate": "10.0", "estimate_lci": "8.0", "estimate_uci": "12.0"},
]  # fmt: skip


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


@pytest.fixture
def eng(reg: Registry, tmp_path: Path) -> Engine:
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "rows.ndjson"
    write_ndjson(f, ROWS)
    build_snapshot(
        lake, reg.get(NHANES), [raw_fetch("https://data.cdc.gov/resource/v7tk-n6v3.json", ROWS)], [f]
    )
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_race_and_ethnicity_is_a_breakdown_kind_said_in_plain_words() -> None:
    assert BREAKDOWN_RACE_ETHNICITY in BREAKDOWN_KINDS
    assert breakdown_words(BREAKDOWN_RACE_ETHNICITY) == "race and ethnicity"
    assert breakdown_words("age_group") == "age group"


@pytest.mark.parametrize(
    "asked", ["Hispanic", "hispanic or latino", "Latino", "Latina", "All races, Hispanic"]
)
def test_a_race_question_reads_the_publishers_own_row_under_its_own_label(
    reg: Registry, eng: Engine, asked: str
) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity=asked, fmt="json")
    got = [(r["value"], r["lower"], r["upper"], r["condition"]) for r in _rows(out)]
    assert got == [
        (
            61.0,
            57.0,
            65.0,
            "HSV-1 antibody seroprevalence, adults 20-49 (NHANES, percent), All races, Hispanic",
        )
    ]


def test_a_wider_group_never_matches_a_narrower_label(reg: Registry, eng: Engine) -> None:
    # "Black" counts Hispanic Black people too; NCHS's "Black only, non-Hispanic" doesn't, and is one race alone.
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity="Black", fmt="json")
    assert isinstance(out, dict) and [r["value"] for r in _rows(out)] == [48.1]  # everyone's, and said to be
    assert "for everyone, not for the group asked" in out["notes"][0]
    assert "the race and ethnicity group 'Black'" in out["notes"][0]
    said = " ".join(n for n in out["notes"] if n.startswith("What is held"))
    assert "'Black only, non-Hispanic'" in said and "'All races, Hispanic'" in said and "ask again" in said
    assert "None of them names the same group as 'Black'" in said
    # Only this series' race and Hispanic origin labels are listed: never its sex or age labels, nor HSV-2's.
    assert "Female" not in said and "Other" not in said


def test_the_publishers_exact_label_is_always_matched(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity="Black only, non-Hispanic", fmt="json")
    assert [r["value"] for r in _rows(out)] == [55.0]


@pytest.mark.parametrize("asked", ["all races", "All races and ethnicities", "all ethnicities"])
def test_all_races_asks_for_no_subgroup(reg: Registry, eng: Engine, asked: str) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity=asked, fmt="json")
    assert [r["value"] for r in _rows(out)] == [48.1]


def test_all_races_is_no_subgroup_for_race_only(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", sex="all races", fmt="json")
    assert isinstance(out, dict) and "for everyone, not for the group asked" in out["notes"][0]


def test_two_breakdowns_on_one_column_are_never_read_as_both_together(reg: Registry, eng: Engine) -> None:
    # Before: the age row (all sexes) came back labelled "Female, ages 20-29". Sex and age together are read from
    # NCHS's own "Female: 20-29 years" row (#807); sex and race have no grouping read, so the note speaks of
    # get_series, never of what NCHS has.
    out = tools.get_series(reg, eng, condition="HSV-1", sex="Female", age_group="20-29", fmt="json")
    assert [r["value"] for r in _rows(out)] == [42.0]
    assert _rows(out)[0]["condition"].endswith(", Female: 20-29 years")
    out = tools.get_series(reg, eng, condition="HSV-1", sex="Female", race_ethnicity="Hispanic", fmt="json")
    assert isinstance(out, dict) and [r["value"] for r in _rows(out)] == [48.1], out
    said = next(n for n in out["notes"] if n.startswith("What is held"))
    assert "get_series can't read" in said and "together yet" in said and "never" not in said


def test_a_source_with_no_race_breakdown_says_so_with_a_next_step(reg: Registry, eng: Engine) -> None:
    ds = reg.get("cdc_respnet")
    s = ds.semantic.series[0]
    got, notes, _ = tools.with_breakdowns(reg, eng, [(ds, s)], {BREAKDOWN_RACE_ETHNICITY: "Hispanic"})
    assert got == []
    assert notes == [
        f"cdc_respnet: get_series can't read {s.label} by race and ethnicity, so it isn't shown. What to do next: "
        "Ask again without race_ethnicity to see its figures; each label says whom they cover."
    ]


def test_a_long_label_list_says_how_many_more_there_are() -> None:
    assert tools._listed_labels([str(i) for i in range(5)], cap=3) == "'0', '1', '2', and 2 more"
    assert tools._listed_labels(["Black, NH"], cap=3) == "'Black, NH'"


def test_two_breakdowns_on_one_column_need_their_own_filters(reg: Registry) -> None:
    sem = reg.get(NHANES).semantic.model_dump()
    sem["breakdowns"][1]["filters"] = dict(sem["breakdowns"][0]["filters"])
    with pytest.raises(ValueError, match="both read subgroup with the same filters"):
        type(reg.get(NHANES).semantic).model_validate(sem)


@pytest.mark.parametrize(
    ("asked", "label", "matches"),
    [
        ("Black, NH", "Non-Hispanic Black", True),
        ("non-hispanic black", "Black, Non-Hispanic", True),
        ("Black", "Black or African American", True),
        ("Black", "Black, NH", False),
        ("Black", "Non-black", False),
        ("White", "White, NH", False),
        ("White", "Non-white", False),
        ("Hispanic", "Hispanic or Latino", True),
        ("Black, NH", "Black only, non-Hispanic", False),
        ("Asian", "Asian, NH", False),
        ("Hispanic", "All races, Hispanic", True),
        ("Hispanic", "All races, Hispanic, Mexican", False),
        ("Latina", "Hispanic or Latino", True),
    ],
)
def test_declared_spellings_join_one_group_only(reg: Registry, asked: str, label: str, matches: bool) -> None:
    keys = tools._subgroup_keys(reg, BREAKDOWN_RACE_ETHNICITY, asked)
    assert (tools._value_key(reg, BREAKDOWN_RACE_ETHNICITY, label) in keys) is matches


def test_each_declared_race_spelling_belongs_to_one_group_only(reg: Registry) -> None:
    groups = reg.words.subgroup_words[BREAKDOWN_RACE_ETHNICITY]
    seen: dict[str, str] = {}
    for value, words in groups.items():
        for w in [value, *words]:
            key = tools._value_key(reg, BREAKDOWN_RACE_ETHNICITY, w)
            assert seen.setdefault(key, value) == value, f"{w!r} is declared for {seen[key]!r} and {value!r}"


def test_an_unknown_breakdown_kind_in_the_words_is_refused() -> None:
    with pytest.raises(ValueError, match="not a breakdown kind"):
        QuestionWords.model_validate({"version": "0", "subgroup_words": {"gender": {"female": ["women"]}}})


def test_suggest_datasets_reads_a_race_question(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, "HSV-1 seroprevalence by race and ethnicity", fmt="json")
    assert isinstance(out, dict)
    at = {c: i for i, c in enumerate(out["columns"])}
    verdicts = {r[at["source_id"]]: (r[at["can_answer"]], r[at["why"]]) for r in out["rows"]}
    # NHANES declares the breakdown, so it is never ruled out for it; a source that holds race only as a column
    # no breakdown declares says what get_series can't do yet.
    assert verdicts[NHANES][0] != "no" and "race and ethnicity" not in verdicts[NHANES][1], verdicts[NHANES]
    out = tools.suggest_datasets(reg, "influenza hospitalization rates by race", fmt="json")
    assert isinstance(out, dict)
    why = {r[at["source_id"]]: r[at["why"]] for r in out["rows"]}
    assert "get_series can't split them by race and ethnicity yet" in why["cdc_respnet"]
