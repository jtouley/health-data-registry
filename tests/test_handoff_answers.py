"""The worked hand-off cases of #1302 that need no connector, on synthetic rows (hard rule 5).

What an answer suggests asking another connector, on which row, and how much it repeats. No IHME, PubMed or
OpenAlex call is made, and no GBD figure is stored (hard rule 7).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import next_steps, tools
from health_data_registry.registry import load_registry
from tests.toy_lake_helpers import toy_lake


def _series(tmp_path: Path, place: str) -> str:
    reg, eng = toy_lake(tmp_path)
    out: Any = tools.get_series(reg, eng, condition="syphilis", locations=[place])
    assert isinstance(out, str)
    return out


def test_a_plain_count_suggests_no_other_connector(tmp_path: Path) -> None:
    text = _series(tmp_path, "Michigan")
    assert "get_cause" not in text and "get_multi_location_trend" not in text
    assert "PubMed" not in text and "OpenAlex" not in text


def test_provenance_is_given_only_for_a_source_with_rows(tmp_path: Path) -> None:
    assert "Provenance for toy_cases" in _series(tmp_path / "a", "Michigan")
    empty = _series(tmp_path / "b", "Alaska")
    assert "Provenance for toy_cases" not in empty and "Name the source" not in empty
    assert "toy_cases" in empty  # the searched source keeps its short line


def test_a_measure_is_never_named_as_both_matching_and_not() -> None:
    reg = load_registry()
    matches = tools.series_for(reg, "chlamydia")
    for note in tools._unmatched_measures_said(reg, matches):
        matching, without = note.split("rows whose measure is ")[1:]
        assert not set(matching.split(";")[0].split(" or ")) & set(without.split(" have ")[0].split(" or "))


STUDY = (
    "I want to study Legionnaires' disease trends in Michigan. What data, background and prior work is there?"
)


def test_a_planning_question_gets_one_ordered_plan_ahead_of_the_table() -> None:
    out: Any = tools.suggest_datasets(load_registry(), STUDY)
    assert out.startswith("# Plan, in the order to run it:")
    plan = out.split("\nSource,", 1)[0]
    calls = ["get_series(", "get_trend(", "find_prior_work(", "search_articles(", "search_works("]
    assert [plan.index(c) for c in calls] == sorted(plan.index(c) for c in calls)
    assert "query='Legionellosis AND Michigan'" in plan  # the condition and place, never the sentence asked
    # GBD's figure covers more than was asked: background, never a step of the plan.
    assert "get_etiology(" not in plan and "get_multi_location_trend(" not in out
    assert "IHME GBD connector: get_etiology(pathogen_name='Legionella spp'" in out


@pytest.mark.parametrize(
    "question",
    ["How many legionellosis cases did Michigan report in 2022?", "What is Michigan's legionellosis rate?"],
)
def test_a_plain_count_or_rate_gets_no_plan(question: str) -> None:
    out: Any = tools.suggest_datasets(load_registry(), question, fmt="json")
    assert "plan" not in out and "gbd_context" not in out
    assert not any("PubMed" in str(n) or "OpenAlex" in str(n) for n in out["notes"])


def test_a_county_gbd_call_is_for_the_state_and_only_background(tmp_path: Path) -> None:
    reg, eng = toy_lake(tmp_path)
    out: Any = tools.get_aligned_with_gbd(
        reg, eng, condition="syphilis", locations=["Wayne County, Michigan"], fmt="json"
    )
    (line,) = out["gbd_context"]
    assert "locations=['Michigan']" in line and not line.startswith("1.")
    assert any("go no lower than the state" in n for n in out["notes"])


def test_a_call_given_for_two_reasons_is_listed_once() -> None:
    step = next_steps.pubmed_search("Legionellosis AND Michigan")
    lines = next_steps.plan([step.because("First."), step.because("Second."), step.because("First.")])
    assert lines == [
        "1. PubMed connector: search_articles(query='Legionellosis AND Michigan'). Why: First. Second."
    ]


def test_sources_that_cannot_answer_are_grouped_by_reason_and_all_named() -> None:
    reg = load_registry()
    out: Any = tools.suggest_datasets(reg, "What are the DALYs from tuberculosis in Michigan?")
    assert len(out) < 12_000, len(out)  # short enough to read before helping (#1302)
    assert f"# {tools.GROUPED_NO_ROWS}" in out
    assert {r["source_id"] for r in tools.csv_records(out)} == {ds.id for ds in reg}
    (dalys_only,) = [x for x in out.splitlines() if x.startswith("#   DALYs is") and "holds: " in x]
    assert "arbonet" not in dalys_only and "syphilis" not in dalys_only
    table = out.split("\n\n", 1)[0]
    assert "michigan.gov's terms" not in table  # no licence repeated for a source that can't answer


@pytest.mark.parametrize(
    "question",
    [
        "What has been published about legionellosis in Michigan? It's for a research project.",
        "Has anyone presented abstracts on Candida auris? I have a research question about it.",
    ],
)
def test_why_someone_asks_does_not_turn_a_literature_question_into_a_study_plan(question: str) -> None:
    out: Any = tools.suggest_datasets(load_registry(), question, fmt="json")
    assert "plan" not in out and out["hand_off_to"]


def test_a_plan_keeps_every_place_and_the_years_and_names_its_source() -> None:
    question = "I want to study legionellosis in Michigan and Ohio from 2019 to 2022."
    out: Any = tools.suggest_datasets(load_registry(), question, fmt="json")
    plan = "\n".join(out["plan"])
    assert "locations=['Michigan', 'Ohio'], year_start=2019, year_end=2022, source_id=" in plan
    assert "location='Michigan'" in plan and "location='Ohio'" in plan
    assert "AND (Michigan OR Ohio)'" in plan
    assert "other sources aren't in this call" in plan
    assert "If nothing is found: Try the condition alone" in plan


def test_a_search_uses_the_disease_name_and_offers_no_retry_without_a_place() -> None:
    out: Any = tools.suggest_datasets(load_registry(), "Help me plan a study of syphilis.", fmt="json")
    searches = [line for line in out["plan"] if "search_" in line]
    assert searches and all("(query='syphilis')" in line.lower() for line in searches)
    assert not any("Try the condition alone" in line for line in searches)
