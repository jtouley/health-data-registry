"""suggest_datasets on a percent-positive question (#904 follow-up, an outside review's finding).

A screening or test positivity is positives over the people tested. A source that holds counts of cases or
screening detections and not the number tested can't give that percent, so it is never the answer's lead: the
summary names the missing denominator, in plain words, and points to the counts it does hold. A source that
publishes its own percent of tests positive still answers. On the real catalog, contracts and semantic models.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.registry import Registry, load_registry

ROOT = Path(__file__).resolve().parents[1]

NO_DENOMINATOR = [
    "What is the screening positivity for C. auris in Michigan in 2024?",
    "What percent of chlamydia screening tests were positive in Michigan in 2023?",
]


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


def _ask(reg: Registry, question: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    out = tools.suggest_datasets(reg, question, fmt="json")
    assert isinstance(out, dict)
    return {p["part"]: p for p in out["feasibility"]}, out["notes"]


@pytest.mark.parametrize("question", NO_DENOMINATOR)
def test_counts_without_the_number_tested_do_not_answer_a_positivity(reg: Registry, question: str) -> None:
    parts, notes = _ask(reg, question)
    assert parts["condition"]["status"] != "answerable", parts["condition"]
    assert parts["measure"]["status"] == "no_match" and "tested" in parts["measure"]["detail"]
    said = [n for n in notes if "percent positive" in n]
    assert len(said) == 1 and "how many" in said[0] and "tested" in said[0], notes
    assert "get_series gives the counts" in said[0]
    assert not any(n.endswith("get_series gives the numbers.") for n in notes), notes
    for code in tools.FEASIBILITY:
        assert all(f" {code} " not in f" {n} " for n in notes), code


def test_a_source_that_publishes_its_own_percent_positive_still_answers(reg: Registry) -> None:
    parts, notes = _ask(reg, "What percent of RSV tests were positive in the United States in 2024?")
    assert "cdc_nrevss_positivity" not in parts.get("measure", {}).get("detail", "")  # its own percent
    lead = next(n for n in notes if "get_series" in n)
    assert "percent of tests positive" in lead, notes  # the lead is the source that publishes it
    assert not any("worked out" in n for n in notes), notes  # the counts' gap isn't stacked on that answer


def test_people_who_tested_positive_are_a_count(reg: Registry) -> None:
    parts, _ = _ask(reg, "How many people tested positive for chlamydia in Michigan in 2023?")
    assert parts["condition"]["status"] == "answerable"
    assert "measure" not in parts


def test_a_percent_of_visits_is_not_a_test_positivity(reg: Registry) -> None:
    question = "What is the influenza test positivity in Michigan in 2024?"
    out = tools.suggest_datasets(reg, question, fmt="json")
    assert isinstance(out, dict)
    role = out["columns"].index("role")
    direct = {r[0] for r in out["rows"] if r[role] == "direct"}
    detail = next(p["detail"] for p in out["feasibility"] if p["part"] == "measure")
    for sid in ("cdc_nssp_ed_trajectories", "cdc_fluview_ilinet", "cdc_fluvaxview_coverage"):
        assert sid not in direct
    why = out["columns"].index("why")
    ed = next(r for r in out["rows"] if r[0] == "cdc_nssp_ed_trajectories")
    assert tools.NOT_TESTED in ed[why]  # a percent of ED visits, not of tests
    assert tools.NOT_TESTED in detail
    lead = next(n for n in out["notes"] if "get_series" in n)
    assert "percent of tests positive" in lead, out["notes"]  # the source that publishes one leads


def test_how_many_tests_were_positive_is_a_count(reg: Registry) -> None:
    parts, notes = _ask(reg, "How many chlamydia tests were positive in Michigan in 2023?")
    assert parts["condition"]["status"] == "answerable" and "measure" not in parts
    assert not any("worked out" in n for n in notes), notes


def test_cases_and_positivity_together_keep_the_counts(reg: Registry) -> None:
    parts, _ = _ask(reg, "How many chlamydia cases and what was the test positivity in Michigan in 2023?")
    assert parts["condition"]["status"] == "answerable"
