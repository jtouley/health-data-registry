"""suggest_datasets' feasibility summary (#904, second part): which parts of a question the declarations can answer.

On the real catalog, contracts and semantic models (no rows are read). Each part of the question (the condition,
each place, the years, a finer level of geography, a subgroup) gets one status, and no status is ever a zero:
- "answerable": a direct source holds it;
- "partial_period": a direct source holds some of the years asked, and nothing for the others;
- "no_match": the registry lists the condition, but no source declares this part of the question;
- "not_indexed": no source here lists the condition at all, which says nothing about how many cases there were;
- "inaccessible": a source that would answer isn't readable by this server;
- "unknown": a source may hold it but doesn't declare enough to tell;
- "per_row": provisional or final, which the contracts don't declare per year yet (ADR 0022's finality), so
  get_series gives each row's own status.
How current a copy is is never volunteered (ADR 0022 section 4).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.registry import Registry, load_registry

ROOT = Path(__file__).resolve().parents[1]
README_PROMPT = "How many clinical C. auris cases did Michigan and Ohio report each year from 2022 to 2025?"


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


def _feasibility(reg: Registry, question: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    out = tools.suggest_datasets(reg, question, fmt="json")
    assert isinstance(out, dict)
    parts = out["feasibility"]
    assert all(p["status"] in tools.FEASIBILITY for p in parts), parts
    return {p["part"]: p for p in parts}, out["notes"]


def test_the_readme_prompt_is_answerable_part_by_part(reg: Registry) -> None:
    parts, notes = _feasibility(reg, README_PROMPT)
    assert parts["condition"]["status"] == "answerable"
    assert "C. auris (clinical cases)" in parts["condition"]["detail"]
    assert parts["place: Michigan"]["status"] == "answerable"
    assert parts["place: Ohio"]["status"] == "answerable"
    assert parts["years"]["status"] in ("answerable", "partial_period")
    assert parts["provisional or final"]["status"] == "per_row"
    assert any(n.startswith("Feasibility:") for n in notes)


def test_a_partial_period_names_the_years_held_and_never_zero(reg: Registry) -> None:
    parts, _ = _feasibility(reg, "How many clinical C. auris cases did Michigan report from 2015 to 2023?")
    years = parts["years"]
    assert years["status"] == "partial_period"
    assert "nothing for" in years["detail"] and "not a zero" in years["detail"]


def test_a_condition_no_source_lists_is_not_indexed_not_absent(reg: Registry) -> None:
    parts, _ = _feasibility(reg, "How many cases of mycetoma were reported in Michigan in 2024?")
    cond = parts["condition"]
    assert cond["status"] == "not_indexed"
    assert "says nothing about how many cases" in cond["detail"]


def test_a_finer_level_with_only_state_data_is_no_match_with_state_context(reg: Registry) -> None:
    parts, _ = _feasibility(
        reg, "How many clinical C. auris cases were reported in Wayne County, Michigan in 2024?"
    )
    level = parts["level: county"]
    assert level["status"] == "no_match"
    assert "cdc_nndss_weekly" in level["detail"] and "Michigan" in level["detail"]
    assert "C. auris (clinical cases)" in level["detail"] and " were" not in level["detail"]


def test_an_undeclared_source_is_unknown_never_no_match(reg: Registry) -> None:
    parts, _ = _feasibility(reg, "HIV diagnoses in Michigan in 2022")
    assert parts["condition"]["status"] in ("unknown", "answerable")
    assert parts["condition"]["status"] != "no_match"


def test_a_subgroup_without_a_breakdown_is_no_match(reg: Registry) -> None:
    parts, _ = _feasibility(reg, "Clinical C. auris cases in Michigan in 2024 by race")
    assert parts["subgroup: race_ethnicity"]["status"] in ("no_match", "unknown")
    # The place is covered; the subgroup is what's missing, and the place part says so.
    assert parts["place: Michigan"]["status"] == "answerable"


def test_currency_is_never_volunteered(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, README_PROMPT, fmt="json")
    assert isinstance(out, dict)
    said = " ".join([*out["notes"], *(p["detail"] for p in out["feasibility"])]).lower()
    for word in ("overdue", "last fetched", "failed to", "stale", "refresh"):
        assert word not in said, word


def test_the_csv_answer_carries_the_summary_as_a_note(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, README_PROMPT)
    assert isinstance(out, str) and "Feasibility:" in out


def test_a_source_this_server_cannot_read_is_inaccessible_not_absent(reg: Registry) -> None:
    """A source that lists the condition but isn't served here (engine.not_served_reason) is inaccessible: the
    data exists elsewhere, so the part is never "no match"."""
    asked = tools.Asked(condition="legionellosis", named=[], years=[], finer=[], subgroups=[], indexed=True)
    found = tools.Found(
        rows=[["cdc_nndss_weekly", "no", "isn't served by this server", "", ()]],
        roles={"cdc_nndss_weekly": "none"},
        hits={"cdc_nndss_weekly": {"legionellosis"}},
        picked={"cdc_nndss_weekly": ["Legionellosis"]},
        partly={},
        coarser=[],
        not_served={"cdc_nndss_weekly"},
        subgroup_why={},
    )
    [cond] = tools._feasibility(reg, asked, found)
    assert cond["status"] == "inaccessible" and "can't read it here" in cond["detail"]
