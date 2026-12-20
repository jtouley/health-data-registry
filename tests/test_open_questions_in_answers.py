"""Open questions reach every numeric answer (#289, hard rule 2 / ADR 0018: qualify, don't decide).

A contract's openQuestions are what isn't yet confirmed with the publisher about how its figures read. Until #289
they reached only describe_dataset and list_caveats, so a number tool could hand a physician a figure whose meaning
an open question leaves open, with nothing saying so. Every tool that returns figures from a source now carries
each of that source's open questions, in plain words, beside the rows: no contract field name, no code.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import UNCONFIRMED, Registry, unconfirmed_notes
from tests import test_analysis

TOY_QUESTION = "Is 'N' a true zero or not notifiable?"  # tests/conftest.py's toy contract
WEEKLY_QUESTION = "Did CDC change the case definition in 2020, or only the reporting form?"


@pytest.fixture
def setup(registry: Registry, lake: Path) -> tuple[Registry, Engine]:
    return registry, Engine(registry=registry, lake=lake)


def _notes(out: Any) -> list[str]:
    assert isinstance(out, dict), out
    return list(out.get("notes") or [])


def _carries(notes: list[str], dataset: str, question: str) -> bool:
    # A one-source answer may print its notes bare; one that joins sources names each note's source.
    note = UNCONFIRMED.format(question=question)
    return any(n in (note, f"{dataset}: {note}") for n in notes)


def test_the_note_is_plain_words_with_no_field_name(setup: tuple[Registry, Engine]) -> None:
    reg, _ = setup
    notes = unconfirmed_notes(reg.get("toy_cases"))
    assert notes == [UNCONFIRMED.format(question=TOY_QUESTION)]
    assert all("openQuestions" not in n and "open_questions" not in n for n in notes)


def test_get_series_and_aligned_carry_the_sources_open_questions(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    for out in (
        tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"),
        tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"),
    ):
        assert _carries(_notes(out), "toy_cases", TOY_QUESTION), _notes(out)


def test_query_sql_carries_the_sources_open_questions(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    out = tools.query_sql(eng, sql="SELECT * FROM toy_cases LIMIT 3", fmt="json")
    assert _carries(_notes(out), "toy_cases", TOY_QUESTION), _notes(out)


@pytest.fixture
def weekly(tmp_path: Path) -> tuple[Registry, Engine]:
    asked = test_analysis.CASES_RULES + f'  - {{property: openQuestions, value: ["{WEEKLY_QUESTION}"]}}\n'
    return test_analysis.build(tmp_path, rules=asked)


def test_the_analysis_tools_carry_the_sources_open_questions(weekly: tuple[Registry, Engine]) -> None:
    reg, eng = weekly
    answers = {
        "get_rate": analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Michigan"],
                                      fmt="json"),
        "compare_rates": analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                                other_location="Michigan", fmt="json"),
        "get_trend": analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json"),
    }  # fmt: skip
    for tool, out in answers.items():
        assert _carries(_notes(out), "toy_weekly", WEEKLY_QUESTION), (tool, _notes(out))


def test_every_open_question_is_carried_not_the_first_few(setup: tuple[Registry, Engine]) -> None:
    reg, _ = setup
    ds = reg.get("toy_cases")
    many = [f"Question {i}?" for i in range(12)]
    object.__setattr__(ds.contract, "open_questions", tuple(many))
    assert unconfirmed_notes(ds) == [UNCONFIRMED.format(question=q) for q in many]


def test_published_figure_answers_carry_every_general_caveat_not_the_first_three(
    setup: tuple[Registry, Engine],
) -> None:
    import dataclasses

    from health_data_registry import published

    reg, eng = setup
    ds = reg.get("toy_cases")
    many = [f"Toy caveat {i}." for i in range(6)]
    wide = dataclasses.replace(ds, entry=ds.entry.model_copy(update={"caveats": many}))
    notes = published._source_notes(eng, [wide])
    assert [n for n in notes if n.startswith("toy_cases: Toy caveat")] == [f"toy_cases: {c}" for c in many]
    assert f"toy_cases: {UNCONFIRMED.format(question=TOY_QUESTION)}" in notes
