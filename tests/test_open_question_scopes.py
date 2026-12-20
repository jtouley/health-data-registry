"""Open questions travel with the figures they are about (#289, ADR 0018): a question the contract declares as about
some columns or years is quoted beside every numeric answer that reads them; the rest are counted in one line.

Synthetic only: the questions below are made up; the dataset is the real catalog's, with its contract's questions
replaced.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from health_data_registry.registry import (
    Dataset,
    OpenQuestion,
    RegistryError,
    _open_questions,
    load_registry,
    open_question_notes,
)

ROOT = Path(__file__).resolve().parents[1]
COLUMNS = ("rate", "year", "site")


def _with(*questions: OpenQuestion) -> Dataset:
    ds = load_registry(ROOT).get("cdc_foodnet_annual")
    return replace(ds, contract=replace(ds.contract, open_question_scopes=questions))


def test_parse_keeps_strings_and_reads_scopes() -> None:
    got = _open_questions(
        [
            "a whole-source question",
            {"question": "did the sites change?", "columns": ["rate"], "years": [2016], "id": "sites_2016"},
            {"question": "which definition?", "about": "caseDefinitions"},
        ],
        "toy",
        COLUMNS,
    )
    assert got == [
        OpenQuestion("a whole-source question"),
        OpenQuestion("did the sites change?", "", ("rate",), (2016,), "sites_2016"),
        OpenQuestion("which definition?", "caseDefinitions"),
    ]


@pytest.mark.parametrize(
    "item",
    [
        {"question": "q", "columns": ["not_a_column"]},
        {"question": "q", "years": ["2016"]},
        {"question": "q", "about": "somethingElse"},
        {"question": "q", "where": "x"},
        {"about": "caseDefinitions"},
    ],
)
def test_parse_refuses_a_scope_it_cannot_read(item: dict[str, object]) -> None:
    with pytest.raises(RegistryError):
        _open_questions([item], "toy", COLUMNS)


def test_a_scoped_question_is_quoted_only_beside_the_figures_it_is_about() -> None:
    ds = _with(
        OpenQuestion("Did the sites change in 2016?", columns=("rate",), years=(2016,)),
        OpenQuestion("Is the 2020 count complete?", years=(2020,)),
        OpenQuestion("Who is in the denominator?"),
    )
    notes = open_question_notes(ds, {"rate", "year"}, {2015, 2016})
    assert any('"Did the sites change in 2016?"' in n for n in notes)
    assert not any("2020 count" in n for n in notes)
    # The question about the source as a whole is counted, never dropped and never quoted at length.
    assert notes[-1].endswith(
        "2 other questions about this source are not yet confirmed with the publisher; describe_dataset lists them."
    )
    # Another column: the 2016 question is about the rate, not this one.
    assert not any("sites change" in n for n in open_question_notes(ds, {"cases"}, {2016}))


def test_an_answer_that_does_not_say_what_it_read_quotes_every_scoped_question() -> None:
    ds = _with(OpenQuestion("Did the sites change in 2016?", columns=("rate",), years=(2016,)))
    assert open_question_notes(ds) == [
        f'{ds.id}: not yet confirmed with the publisher, and about these figures: "Did the sites change in 2016?"'
    ]
