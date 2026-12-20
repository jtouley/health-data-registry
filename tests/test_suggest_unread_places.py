"""suggest_datasets (#904, third slice): a place a question names that this server can't look up never sinks the
places it can, and a rate question worded without "rate" still names the denominator (#925).

On the real catalog, contracts and semantic models (no rows are read). The parent's conditions for this slice:
a bare "X County" is read as the named state's county only when exactly one state is named and the place resolver
itself lists that county (it lists none yet, so it is never read as one: the clinician is shown the exact spelling
to use); with two or more states named it is ambiguous and the clinician is shown each spelling, never a state
picked. The rate phrasings are their own key in _question_words.yaml, so no source's ranking moves.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import geo, tools
from health_data_registry import registry as registry_module
from health_data_registry.registry import Registry, load_registry

ROOT = Path(__file__).resolve().parents[1]
README_PROMPT = "How many clinical C. auris cases did Michigan and Ohio report each year from 2022 to 2025?"
WAYNE = (
    "What was the rate of clinical Candida auris per 100,000 people in Michigan in 2024, and in Wayne County?"
)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


def _ask(
    reg: Registry, question: str
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    out = tools.suggest_datasets(reg, question, fmt="json")
    assert isinstance(out, dict)
    rows = {r[0]: dict(zip(out["columns"], r, strict=True)) for r in out["rows"]}
    return {p["part"]: p for p in out.get("feasibility", [])}, rows, out["notes"]


def test_a_county_the_server_cannot_look_up_keeps_the_states_answer(reg: Registry) -> None:
    parts, rows, notes = _ask(reg, WAYNE)
    assert rows["cdc_nndss_weekly"]["can_answer"] == "yes" and rows["cdc_nndss_weekly"]["role"] == "direct"
    assert parts["condition"]["status"] == "answerable" and parts["place: Michigan"]["status"] == "answerable"
    wayne = parts["place: Wayne County"]
    assert wayne["status"] == "unknown"
    assert "isn't a place this server can look up" in wayne["detail"]
    assert "'Wayne County, Michigan'" in wayne["detail"]  # the exact spelling to use
    text = " ".join(notes)
    assert "'Wayne County, Michigan'" in text and "Michigan" in notes[1]


def test_with_two_states_named_a_bare_county_is_ambiguous_and_no_state_is_picked(reg: Registry) -> None:
    parts, rows, notes = _ask(
        reg, "Clinical C. auris cases in Michigan and Ohio in 2024, and in Wayne County"
    )
    wayne = parts["place: Wayne County"]
    assert wayne["status"] == "unknown"
    assert "'Wayne County, Michigan'" in wayne["detail"] and "'Wayne County, Ohio'" in wayne["detail"]
    assert "doesn't choose" in wayne["detail"]
    assert rows["cdc_nndss_weekly"]["can_answer"] == "yes"
    assert parts["place: Michigan"]["status"] == parts["place: Ohio"]["status"] == "answerable"


def test_the_resolver_lists_no_county_so_none_is_ever_read_as_one() -> None:
    assert not [p for p in geo.places() if p.level == "county"]


def test_a_place_outside_the_us_beside_a_us_state_keeps_the_states_answer(reg: Registry) -> None:
    parts, rows, _ = _ask(reg, "Clinical C. auris cases in Michigan and in Lagos in 2024")
    assert rows["cdc_nndss_weekly"]["can_answer"] == "yes"
    assert parts["place: Lagos"]["status"] == "unknown"
    assert "isn't a place this server can look up" in parts["place: Lagos"]["detail"]


def test_a_question_with_no_place_read_is_unchanged(reg: Registry) -> None:
    _parts, rows, notes = _ask(reg, "Clinical C. auris cases in Lagos in 2024")
    assert rows["cdc_nndss_weekly"]["can_answer"] != "yes"
    assert any(n.startswith("Next step: 'Lagos' isn't a place") for n in notes)


def test_county_qualified_by_its_state_is_unchanged(reg: Registry) -> None:
    parts, rows, _ = _ask(
        reg, "How many clinical C. auris cases were reported in Wayne County, Michigan in 2024?"
    )
    assert parts["level: county"]["status"] == "no_match" and "place: Wayne County" not in parts
    assert rows["cdc_nndss_weekly"]["role"] == "context"


@pytest.mark.parametrize(
    "question",
    [
        "How common were clinical C. auris cases per 100,000 people in Michigan in 2024?",
        "Clinical C. auris incidence rate in Michigan in 2024",
        "How common is clinical Candida auris in Michigan, per 100 000 residents, in 2024?",
    ],
)
def test_a_rate_question_without_the_word_rate_names_the_denominator(reg: Registry, question: str) -> None:
    _parts, rows, _ = _ask(reg, question)
    census = [sid for sid, r in rows.items() if sid.startswith("census_") and r["role"] == "supporting"]
    assert census, {sid: r["role"] for sid, r in rows.items() if sid.startswith("census_")}
    assert rows["cdc_nndss_weekly"]["role"] == "direct"


def test_the_rate_phrasings_are_their_own_key_and_move_no_ranking(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert reg.words.measures["rate"] == ["rate", "rates"]
    assert "per 100,000" in reg.words.rate_phrases
    questions = [
        "How common were clinical C. auris cases per 100,000 people in Michigan in 2024?",
        "Syphilis incidence rate in Ohio, 2023",
        "How frequent is legionellosis in Michigan per 100,000?",
    ]
    with_key = [list(_ask(reg, q)[1]) for q in questions]
    read = registry_module.load_question_words
    monkeypatch.setattr(
        registry_module,
        "load_question_words",
        lambda root: read(root).model_copy(update={"rate_phrases": []}),
    )
    assert reg.words.rate_phrases == []
    without = [list(_ask(reg, q)[1]) for q in questions]
    assert with_key == without  # the same sources, in the same order: the phrasings only name the denominator


def test_the_readme_prompt_is_unchanged(reg: Registry) -> None:
    out = tools.suggest_datasets(reg, README_PROMPT, fmt="json")
    assert isinstance(out, dict)
    assert not [
        p for p in out["feasibility"] if p["part"].startswith("place: ") and p["status"] != "answerable"
    ]
    assert out["notes"][1] == (
        "CDC NNDSS Weekly Data has C. auris (clinical cases) for Michigan and Ohio; get_series gives the numbers."
    )


@pytest.mark.parametrize(
    "question",
    [WAYNE, "Clinical C. auris cases in Michigan and Ohio in 2024, and in Wayne County"],
)
def test_no_status_code_or_source_id_reaches_the_text(reg: Registry, question: str) -> None:
    csv = tools.suggest_datasets(reg, question)
    notes = str(csv).split("\n\n", 1)[-1]
    for code in [*tools.FEASIBILITY, "cdc_nndss_weekly"]:
        assert f" {code} " not in f" {notes} ".replace(",", " ") or code in ("unknown",)
