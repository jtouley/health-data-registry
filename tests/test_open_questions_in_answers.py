"""Open questions reach every numeric answer (#289, hard rule 2 / ADR 0018: qualify, don't decide).

A contract's openQuestions are what isn't yet confirmed with the publisher about how its figures read. Until #289
they reached only describe_dataset and list_caveats, so a number tool could hand a physician a figure whose meaning
an open question leaves open, with nothing saying so. Every tool that returns figures from a source with open
questions now says, in plain words, how many there are and where each is set out. The questions are written for the
maintainer in the contract's own terms (field names, tool names), so an answer never quotes them (hard rule 12).
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry, unconfirmed_notes
from tests import test_analysis

ROOT = Path(__file__).resolve().parents[1]
TOY_QUESTION = "Is 'N' a true zero or not notifiable?"  # tests/conftest.py's toy contract
WEEKLY_QUESTION = "Did CDC change the case definition in 2020, or only the reporting form?"
ONE = "One question about how this source's figures read is not yet confirmed with the publisher"


@pytest.fixture
def setup(registry: Registry, lake: Path) -> tuple[Registry, Engine]:
    return registry, Engine(registry=registry, lake=lake)


def _notes(out: Any) -> list[str]:
    assert isinstance(out, dict), out
    return list(out.get("notes") or [])


def _carries(notes: list[str], dataset: str) -> bool:
    # A one-source answer may print its notes bare; one that joins sources names each note's source.
    return any(n.startswith((ONE, f"{dataset}: {ONE}")) for n in notes)


def test_the_note_counts_the_questions_in_plain_words_and_never_quotes_them(
    setup: tuple[Registry, Engine],
) -> None:
    reg, _ = setup
    ds = reg.get("toy_cases")
    [note] = unconfirmed_notes(ds)
    assert note.startswith(ONE) and "What to do next: describe_dataset sets out each one." in note
    assert TOY_QUESTION not in note
    many = _with_questions(ds, *(["a?"] * 12))
    assert unconfirmed_notes(many)[0].startswith(
        "12 questions about how this source's figures read are not yet"
    )
    none = _with_questions(ds)
    assert unconfirmed_notes(none) == []


def test_no_real_source_puts_a_field_name_beside_its_figures() -> None:
    """The real contracts' questions name fields (caseDefinitions, totalRows) and tools; the note never does."""
    for ds in load_registry(ROOT):
        for note in unconfirmed_notes(ds):
            assert not re.search(r"\b[a-z]+[A-Z]\w*\b", note), (ds.id, note)
            assert not any(q in note for q in ds.contract.open_questions), ds.id


def test_get_series_and_aligned_carry_the_note(setup: tuple[Registry, Engine]) -> None:
    reg, eng = setup
    for out in (
        tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"),
        tools.get_aligned_with_gbd(reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"),
    ):
        assert _carries(_notes(out), "toy_cases"), _notes(out)


def test_query_sql_carries_the_note(setup: tuple[Registry, Engine]) -> None:
    _, eng = setup
    out = tools.query_sql(eng, sql="SELECT * FROM toy_cases LIMIT 3", fmt="json")
    assert _carries(_notes(out), "toy_cases"), _notes(out)


@pytest.fixture
def weekly(tmp_path: Path) -> tuple[Registry, Engine]:
    asked = test_analysis.CASES_RULES + f'  - {{property: openQuestions, value: ["{WEEKLY_QUESTION}"]}}\n'
    return test_analysis.build(tmp_path, rules=asked)


def test_the_analysis_tools_carry_the_note(weekly: tuple[Registry, Engine]) -> None:
    reg, eng = weekly
    answers = {
        "get_rate": analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Michigan"],
                                      fmt="json"),
        "compare_rates": analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                                other_location="Michigan", fmt="json"),
        "get_trend": analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json"),
    }  # fmt: skip
    for tool, out in answers.items():
        assert _carries(_notes(out), "toy_weekly"), (tool, _notes(out))


def test_published_figure_answers_carry_every_general_caveat_not_the_first_three(
    setup: tuple[Registry, Engine],
) -> None:
    reg, eng = setup
    ds = reg.get("toy_cases")
    many = [f"Toy caveat {i}." for i in range(6)]
    wide = dataclasses.replace(ds, entry=ds.entry.model_copy(update={"caveats": many}))
    notes = published._source_notes(eng, [wide])
    assert [n for n in notes if n.startswith("toy_cases: Toy caveat")] == [f"toy_cases: {c}" for c in many]
    assert _carries(notes, "toy_cases"), notes


# ------------------------------------------------------------------- #1063: a physician's wording, and what it affects

PLAIN = "whether 'N' means no cases or not reportable in that state"


def _with_questions(ds: Any, *items: Any) -> Any:
    from health_data_registry.registry import _open_questions

    return dataclasses.replace(ds, contract=dataclasses.replace(ds.contract, open_question_items=_open_questions(
        list(items), ds.id)))  # fmt: skip


def test_a_question_with_a_physicians_wording_is_quoted_and_the_rest_counted(
    setup: tuple[Registry, Engine],
) -> None:
    reg, _ = setup
    ds = _with_questions(
        reg.get("toy_cases"), {"question": TOY_QUESTION, "plain": PLAIN}, "Is totalRows right?"
    )
    assert unconfirmed_notes(ds) == [
        f"Not yet confirmed with the publisher: {PLAIN}",
        "One other question about how this source's figures read is not yet confirmed with the publisher, so a "
        "figure may not mean what it seems to. What to do next: describe_dataset sets out each one.",
    ]


def test_a_question_that_names_its_conditions_travels_only_with_them(setup: tuple[Registry, Engine]) -> None:
    reg, _ = setup
    ds = _with_questions(
        reg.get("toy_cases"),
        {"question": TOY_QUESTION, "plain": PLAIN, "affects": {"conditions": ["Syphilis"]}},
    )
    assert unconfirmed_notes(ds, ["Syphilis"]) == [f"Not yet confirmed with the publisher: {PLAIN}"]
    assert unconfirmed_notes(ds, ["Legionellosis"]) == []
    assert unconfirmed_notes(ds) == unconfirmed_notes(ds, ["Syphilis"])  # no conditions named: every question


@pytest.mark.parametrize(
    ("item", "why"),
    [
        ({"question": "q?", "plain": "whether caseDefinitions holds"}, "names no field or tool"),
        ({"question": "q?", "plain": "see get_series"}, "names no field or tool"),
        ({"question": "q?", "affects": {"conditions": []}}, "non-empty list"),
        ({"question": "q?", "affects": {"years": [2020]}}, "non-empty list"),
        ({"question": "q?", "why": "x"}, "any of about, plain and affects"),
        ({"plain": "no question"}, "any of about, plain and affects"),
    ],
)
def test_a_malformed_item_is_refused_when_the_contract_loads(item: dict[str, Any], why: str) -> None:
    from health_data_registry.registry import RegistryError, _open_questions

    with pytest.raises(RegistryError, match=why):
        _open_questions([item], "toy")


def test_validate_refuses_an_affected_condition_no_series_answers(tmp_path: Path) -> None:
    from health_data_registry.registry import RegistryError
    from tests.conftest import CONTRACT, write_registry

    old = "{property: openQuestions, value: [\"Is 'N' a true zero or not notifiable?\"]}"
    assert old in CONTRACT
    bad = CONTRACT.replace(
        old, '{property: openQuestions, value: [{question: "q?", affects: {conditions: [Mumps]}}]}'
    )
    with pytest.raises(RegistryError, match="affects names 'Mumps'"):
        load_registry(write_registry(tmp_path / "reg", contract=bad))
