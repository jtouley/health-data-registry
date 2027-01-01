"""The label_columns staging extension: columns that say what a printed label stands for, beside the label.

Synthetic labels only (hard rule 5).
"""

from __future__ import annotations

from typing import Any

import duckdb
import pytest
from pydantic import ValidationError

from health_data_registry.adapters.extensions import ExtensionLayoutRefused
from health_data_registry.adapters.extensions.label_columns import Args, explain_input, input_fields, staging

COLUMNS: dict[str, Any] = {
    "place": [
        {
            "when": {"section": "Counties", "label": r"([A-Z][a-z' ]+) Co\."},
            "from": "label",
            "then": r"\1 County",
        },
        {"when": {"section": "", "label": "Toyland[0-9]?"}, "then": "Toyland"},
    ],
    "sex": [{"when": {"label": "(Male|Female)"}, "from": "label", "then": r"\1"}, {"then": "All"}],
}


def _run(
    rows: list[tuple[str | None, str | None]], columns: dict[str, Any] = COLUMNS
) -> list[tuple[Any, ...]]:
    con = duckdb.connect()
    con.execute("CREATE TABLE raw (section VARCHAR, label VARCHAR)")
    con.executemany("INSERT INTO raw VALUES (?, ?)", rows)
    step = staging(Args.model_validate({"columns": columns}), "raw", ["section", "label"])
    assert step.rows_per_row == 1 and step.fields == ("section", "label", *columns)
    return con.execute(f"SELECT * FROM {step.sql} AS t").fetchall()


def test_columns_are_added_and_every_printed_label_is_kept() -> None:
    got = _run([("Counties", "King's Co."), (None, "Toyland1"), ("Sex", "Male")])
    assert got == [
        ("Counties", "King's Co.", "King's County", "All"),
        (None, "Toyland1", "Toyland", "All"),
        ("Sex", "Male", None, "Male"),  # no rule names its place: empty, never a guess
    ]


def test_a_pattern_matches_the_whole_field_only() -> None:
    assert _run([("Counties", "North King Co. area"), ("", "Toyland12")]) == [
        ("Counties", "North King Co. area", None, "All"),
        ("", "Toyland12", None, "All"),
    ]


def test_an_alternation_is_matched_whole_and_the_first_rule_wins() -> None:
    columns = {
        "kind": [{"when": {"label": "a|ab"}, "then": "first"}, {"when": {"label": ".*b"}, "then": "second"}]
    }
    assert [r[-1] for r in _run([("", "ab"), ("", "xb"), ("", "abc")], columns)] == ["first", "second", None]


def test_a_missing_or_clashing_field_is_refused() -> None:
    args = Args.model_validate({"columns": COLUMNS})
    assert input_fields(args) == ["label", "section"]
    assert explain_input(args, "section") == (
        "place",
        "read for what the row's labels stand for, and kept as sent",
    )
    assert explain_input(args, "other") is None
    with pytest.raises(ExtensionLayoutRefused, match="no longer has the fields section"):
        staging(args, "raw", ["label"])
    with pytest.raises(ExtensionLayoutRefused, match="already has a field named sex"):
        staging(args, "raw", ["label", "section", "sex"])


@pytest.mark.parametrize(
    "rules",
    [
        [],
        [{"then": "All"}, {"when": {"label": "x"}, "then": "X"}],  # a catch-all hides the rules after it
        [{"when": {"label": "x"}, "then": r"\1"}],  # a group with no field to take it from
        [{"when": {"label": "x"}, "from": "label", "then": "X"}],
        [{"when": {"label": "x"}, "from": "label", "then": r"\1"}],  # the pattern has no group
        [{"when": {"label": "(x)"}, "from": "section", "then": r"\1"}],
        [{"when": {"label": "(x)"}, "from": "label", "then": r"\0"}],
        [{"when": {"label": "("}, "then": "X"}],
        [{"when": {"made": "x"}, "then": "X"}],  # reads the column it makes
        [{"then": "All"}],  # reads nothing
    ],
)
def test_rules_that_cant_be_followed_are_refused_when_the_catalog_loads(rules: list[dict[str, Any]]) -> None:
    with pytest.raises(ValidationError):
        Args.model_validate({"columns": {"made": rules}})


def test_percent_of_adds_the_percent_beside_a_share_and_keeps_the_share() -> None:
    columns = {"percent": [{"percent_of": "label"}]}
    got = _run([(None, "0.0042"), (None, "1"), (None, ""), (None, "%null%")], columns)
    assert got == [
        (None, "0.0042", "0.42"),
        (None, "1", "100.0"),
        (None, "", None),
        (None, "%null%", None),
    ]
    args = Args.model_validate({"columns": columns})
    assert input_fields(args) == ["label"]
    assert explain_input(args, "label") is not None


@pytest.mark.parametrize(
    "rule",
    [
        {},
        {"then": "a", "percent_of": "label"},
        {"percent_of": "label", "from": "label", "when": {"label": "(.*)"}},
    ],
)
def test_a_rule_gives_then_or_percent_of_alone(rule: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Args.model_validate({"columns": {"x": [rule]}})
