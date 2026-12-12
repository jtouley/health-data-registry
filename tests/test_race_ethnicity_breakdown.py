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
ROWS = [
    {**_NH, "classification": "Total", "group": "Total", "subgroup": "20-49 years",
     "estimate": "48.1", "estimate_lci": "45.0", "estimate_uci": "51.2"},
    {**_NH, "group": "Sex", "subgroup": "Female", "estimate": "50.2", "estimate_lci": "47.0", "estimate_uci": "53.4"},
    {**_NH, "group": "Race and Hispanic origin", "subgroup": "Hispanic",
     "estimate": "61.0", "estimate_lci": "57.0", "estimate_uci": "65.0"},
    {**_NH, "group": "Race and Hispanic origin", "subgroup": "Black only, non-Hispanic",
     "estimate": "55.0", "estimate_lci": "51.0", "estimate_uci": "59.0"},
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


@pytest.mark.parametrize("asked", ["Hispanic", "hispanic or latino", "Latino"])
def test_a_race_question_reads_the_publishers_own_row_under_its_own_label(
    reg: Registry, eng: Engine, asked: str
) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity=asked, fmt="json")
    got = [(r["value"], r["lower"], r["upper"], r["condition"]) for r in _rows(out)]
    assert got == [
        (61.0, 57.0, 65.0, "HSV-1 antibody seroprevalence, adults 20-49 (NHANES, percent), Hispanic")
    ]


def test_a_wider_group_never_matches_a_narrower_label(reg: Registry, eng: Engine) -> None:
    # "Black" counts Hispanic Black people too; NCHS's "Black only, non-Hispanic" doesn't, and is one race alone.
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity="Black", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "no_breakdown"
    assert "race and ethnicity 'Black'" in out["message"]
    said = " ".join(out["nearest_served"])
    assert "'Black only, non-Hispanic'" in said and "'Hispanic'" in said and "ask again" in said
    # Only the race and Hispanic origin labels are listed, never the source's sex or age labels.
    assert "Female" not in said and "Female" not in str(out["available"])


def test_the_publishers_exact_label_is_always_matched(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity="Black only, non-Hispanic", fmt="json")
    assert [r["value"] for r in _rows(out)] == [55.0]


def test_all_races_asks_for_no_subgroup(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(reg, eng, condition="HSV-1", race_ethnicity="all races", fmt="json")
    assert [r["value"] for r in _rows(out)] == [48.1]


def test_race_and_sex_together_need_a_row_for_both(reg: Registry, eng: Engine) -> None:
    # NCHS publishes no race-by-sex row: nothing is worked out from the two margins.
    out = tools.get_series(reg, eng, condition="HSV-1", sex="Female", race_ethnicity="Hispanic", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "no_breakdown"


def test_a_source_with_no_race_breakdown_says_so(reg: Registry, eng: Engine) -> None:
    out = tools.get_series(
        reg, eng, condition="HSV-2", race_ethnicity="Hispanic", source_id="toy", fmt="json"
    )
    assert isinstance(out, dict)  # any refusal, never rows from a source that declares no race breakdown
    assert "rows" not in out or not out["rows"]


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


def test_sex_and_age_in_one_column_are_never_read_as_both_together(reg: Registry, eng: Engine) -> None:
    # Before: the age row (all sexes) came back labelled "Female, ages 20-29".
    out = tools.get_series(reg, eng, condition="HSV-1", sex="Female", age_group="20-29", fmt="json")
    assert isinstance(out, dict) and out["refused"] == "no_breakdown"
    assert any("by sex and by age group separately" in n for n in out["nearest_served"])
