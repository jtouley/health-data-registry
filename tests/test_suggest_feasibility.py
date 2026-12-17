"""suggest_datasets' feasibility summary (#904, second part): which parts of a question the declarations can answer.

On the real catalog, contracts and semantic models (no rows are read). Each part of the question (the condition,
each place, the years, a finer level of geography, a subgroup) gets one status, and no status is ever a zero:
- "answerable": a direct source holds it;
- "listed": the condition only: a source lists it, and another part says what keeps it from answering;
- "partial_period": a source holds some of the years asked, and nothing for the others;
- "no_match": no source that lists the condition covers this part;
- "not_indexed": no source here lists the condition at all;
- "not_served": a source that lists it isn't served by this server;
- "unknown": a source may hold it but doesn't declare enough to tell;
- "per_row": provisional or final, which the contracts don't declare per year yet (ADR 0022's finality), so
  get_series gives each row's own status.
How current a copy is is never volunteered (ADR 0022 section 4).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import geo, tools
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
    assert "nothing for" in years["detail"] and tools.NOT_ZERO in years["detail"]


def test_a_condition_no_source_lists_is_not_indexed_not_absent(reg: Registry) -> None:
    parts, _ = _feasibility(reg, "How many cases of mycetoma were reported in Michigan in 2024?")
    cond = parts["condition"]
    assert cond["status"] == "not_indexed"
    assert tools.NOT_ZERO in cond["detail"]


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
    assert parts["subgroup: race and ethnicity"]["status"] in ("no_match", "unknown")
    assert parts["condition"]["status"] == "listed"
    # The place is covered; the subgroup is what's missing, and the place part says so.
    assert parts["place: Michigan"]["status"] == "answerable"


def test_currency_is_never_volunteered(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, README_PROMPT, fmt="json")
    assert isinstance(out, dict)
    said = " ".join([*out["notes"], *(p["detail"] for p in out["feasibility"])]).lower()
    for word in ("overdue", "last fetched", "failed to", "stale", "refresh"):
        assert word not in said, word


def test_the_csv_answer_carries_the_summary_as_plain_lines(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, README_PROMPT)
    assert isinstance(out, str) and "Feasibility:" in out
    assert "# condition: answerable. C. auris (clinical cases)" in out
    assert "{" not in out.split("Feasibility:")[1] and "'part'" not in out  # never a raw dict
    assert "per_row" not in out and "per row" in out


def test_a_source_this_server_does_not_serve_is_not_served_not_absent(reg: Registry) -> None:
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
    assert cond["status"] == "not_served" and "doesn't serve it" in cond["detail"]


# Fix round (#936): each test below reproduces a posted finding with the sources' declared coverage.


def _found(**kw: Any) -> Any:
    base: dict[str, Any] = dict(
        rows=[], roles={}, hits={}, picked={}, partly={}, coarser=[], not_served=set(), subgroup_why={}
    )
    return tools.Found(**{**base, **kw})


def _asked(**kw: Any) -> Any:
    base: dict[str, Any] = dict(
        condition="C. auris", named=[], years=[], finer=[], subgroups=[], indexed=True
    )
    return tools.Asked(**{**base, **kw})


def test_a_subgroup_a_source_publishes_is_never_said_to_be_missing(reg: Registry) -> None:
    """A source ruled out for its years still publishes the subgroup it declares."""
    found = _found(
        rows=[["cdc_nndss_weekly", "no", "covers 2022 onward only", "", ()]],
        roles={"cdc_nndss_weekly": "none"},
        hits={"cdc_nndss_weekly": {"auris"}},
        subgroup_why={"cdc_nndss_weekly": {"race_ethnicity": ("", False)}},
    )
    parts = {p["part"]: p for p in tools._feasibility(reg, _asked(subgroups=["race_ethnicity"]), found)}
    sub = parts["subgroup: race and ethnicity"]
    assert sub["status"] == "answerable" and "doesn't publish" not in sub["detail"]


def test_a_listed_source_holding_some_years_is_partial_period(reg: Registry) -> None:
    found = _found(
        rows=[["cdc_nndss_weekly", "unknown", "places", "", ()]],
        roles={"cdc_nndss_weekly": "unknown"},
        hits={"cdc_nndss_weekly": {"auris"}},
        partly={"cdc_nndss_weekly": ("2022 onward", "2015 to 2021")},
    )
    parts = {p["part"]: p for p in tools._feasibility(reg, _asked(years=[2015, 2023]), found)}
    assert parts["years"]["status"] == "partial_period"


def test_a_source_at_the_level_asked_is_named_whatever_rules_it_out(reg: Registry) -> None:
    """A county-level source ruled out for its years: the level is reported, never "no source here"."""
    county = next(d for d in reg if "county" in d.entry.geography and d.entry.conditions.labels)
    found = _found(
        rows=[[county.id, "no", "covers other years only", "", ()]],
        roles={county.id: "none"},
        hits={county.id: {"x"}},
    )
    parts = {p["part"]: p for p in tools._feasibility(reg, _asked(finer=["county"]), found)}
    level = parts["level: county"]
    assert level["status"] == "answerable" and "no source here" not in level["detail"]


def test_a_place_declared_for_other_years_is_covered(reg: Registry) -> None:
    """The place part reads any year; a gap in years belongs to the years part (#290)."""
    found = _found(
        rows=[["cdc_nndss_weekly", "no", "covers other years", "", ()]],
        roles={"cdc_nndss_weekly": "none"},
        hits={"cdc_nndss_weekly": {"auris"}},
    )
    asked = _asked(named=[("Michigan", geo.key_of(geo.place("Michigan")))], years=[1990])
    parts = {p["part"]: p for p in tools._feasibility(reg, asked, found)}
    assert parts["place: Michigan"]["status"] == "answerable"
    assert parts["years"]["status"] == "no_match"


def test_a_deaths_question_names_the_measure_as_the_gap(reg: Registry) -> None:
    parts, _ = _feasibility(reg, "How many deaths from C. auris in Michigan in 2023?")
    assert parts["condition"]["status"] == "listed"
    assert parts["measure"]["status"] == "no_match" and "not deaths" in parts["measure"]["detail"]
