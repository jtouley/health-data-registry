"""No answer says "openQuestions", a contract field's name (#1064). Real declarations; no rows are read."""

from __future__ import annotations

import pytest

from health_data_registry import tools
from health_data_registry.registry import load_registry, plain_words


def test_no_answer_over_the_whole_registry_names_the_field() -> None:
    registry = load_registry()
    answers: dict[str, object] = {}
    for fmt in ("csv", "json"):
        answers[f"sources {fmt}"] = tools.list_sources(registry, fmt=fmt)
        answers[f"caveats {fmt}"] = tools.list_caveats(registry, None, fmt=fmt)
        for ds in registry:
            answers[f"describe {ds.id} {fmt}"] = tools.describe_dataset(registry, ds.id, fmt=fmt)
            answers[f"caveats {ds.id} {fmt}"] = tools.list_caveats(registry, None, source_id=ds.id, fmt=fmt)
    assert not [name for name, said in answers.items() if "openQuestions" in str(said)]


def test_a_table_and_a_decline_are_cleaned_too() -> None:
    said = "The week is not stated (see openQuestions)."
    assert "openQuestions" not in str(tools.Result(["note"], [[said]], [said]).render("json"))
    assert str(tools.message(said)) == "The week is not stated."


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("Not stored yet (see openQuestions); a warning.", "Not stored yet; a warning."),
        ("Published from 0 to 1 (a share; see openQuestions).", "Published from 0 to 1 (a share)."),
        ("Not in the data (see openQuestions; https://cdc.gov).", "Not in the data (https://cdc.gov)."),
        ("Two tested (see the source contract's openQuestions).", "Two tested."),
        (
            "It is listed in openQuestions.",
            "It is listed in the points not yet confirmed with the publisher.",
        ),
        ("A title that is an open question for science", "A title that is an open question for science"),
    ],
)
def test_a_pointer_is_dropped_and_a_mention_is_said_in_plain_words(written: str, read: str) -> None:
    assert plain_words(written) == read
