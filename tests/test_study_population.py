"""A replay that asks about a different study population is never "same" (#905, an outside review's finding).

The population a study's figures describe is set by its protocol (the population and inclusion criteria) and by the
steps' own arguments that pick it: the places, and the sex, age group or race and ethnicity subgroup. A change to
any of these is named as a population change, in plain words a physician can read, even when the table's numbers
happen to come out the same. Synthetic data only (hard rule 5).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from health_data_registry import study_manifest as sm
from tests.study_manifest_helpers import _doc

CODES = set(sm.REPLAY_FINDINGS)


def _places(doc: dict[str, Any]) -> None:
    doc["steps"][0]["arguments"]["locations"] = ["Michigan", "Indiana"]


def _age(doc: dict[str, Any]) -> None:
    doc["steps"][0]["arguments"]["age_group"] = "65+"


def _sex(doc: dict[str, Any]) -> None:
    doc["steps"][0]["arguments"]["sex"] = "women"


def _protocol_population(doc: dict[str, Any]) -> None:
    doc["protocol"]["population"] = "Reported clinical cases, adults 65 and older"


def _inclusion(doc: dict[str, Any]) -> None:
    doc["protocol"]["inclusion"] = ["States: Michigan", "Years: 2022 to 2024"]


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (_places, "places"),
        (_age, "age group"),
        (_sex, "sex"),
        (_protocol_population, "its population"),
        (_inclusion, "its inclusion criteria"),
    ],
)
def test_a_changed_population_is_named_and_never_same(
    change: Callable[[dict[str, Any]], None], words: str
) -> None:
    replay = _doc()
    change(replay)
    report = sm.verify(_doc(), replay)  # the synthetic table is unchanged: only the population differs
    assert report["verdict"] == "same_table", report
    assert [f["code"] for f in report["findings"]] == ["population_changed"]
    text = " ".join(report["said"])
    assert "different population" in text and words in text, text
    for code in CODES:
        assert code not in text, code
    assert "_" not in text  # argument names as words


def test_a_period_change_is_still_an_analysis_change() -> None:
    replay = _doc()
    replay["steps"][0]["arguments"]["year_end"] = 2023
    assert [f["code"] for f in sm.verify(_doc(), replay)["findings"]] == ["analysis_changed"]


def test_population_and_other_step_changes_are_both_named() -> None:
    replay = _doc()
    replay["steps"][0]["arguments"]["locations"] = ["Michigan"]
    replay["steps"][0]["arguments"]["year_end"] = 2023
    codes = [f["code"] for f in sm.verify(_doc(), replay)["findings"]]
    assert codes == ["population_changed", "analysis_changed"]


def test_the_same_places_in_another_order_or_case_are_the_same_population() -> None:
    replay = _doc()
    replay["steps"][0]["arguments"]["locations"] = ["ohio", "Michigan"]
    replay["protocol"]["inclusion"] = ["Years: 2022 to 2024", "States: Michigan, Ohio"]
    assert sm.verify(_doc(), replay)["verdict"] == "same"


def _two_steps() -> dict[str, Any]:
    doc = _doc()
    first = doc["steps"][0]
    doc["steps"] = [
        {"tool": first["tool"], "arguments": dict(first["arguments"], locations=["Michigan"])},
        {"tool": first["tool"], "arguments": dict(first["arguments"], locations=["Ohio"])},
    ]
    return doc


def test_swapped_steps_are_a_change_of_steps_not_of_population() -> None:
    replay = _two_steps()
    replay["steps"].reverse()
    assert [f["code"] for f in sm.verify(_two_steps(), replay)["findings"]] == ["analysis_changed"]


def test_a_changed_place_is_named_even_when_a_step_is_added() -> None:
    replay = _doc()
    replay["steps"][0]["arguments"]["locations"] = ["Michigan", "Indiana"]
    replay["steps"].append(
        {"tool": "get_rate", "arguments": {"condition": "Candida auris, clinical", "year": 2024}}
    )
    codes = [f["code"] for f in sm.verify(_doc(), replay)["findings"]]
    assert codes == ["population_changed", "analysis_changed"]
