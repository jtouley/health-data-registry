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
from health_data_registry.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
README_PROMPT = "How many clinical C. auris cases did Michigan and Ohio report each year from 2022 to 2025?"
WAYNE = (
    "What was the rate of clinical Candida auris per 100,000 people in Michigan in 2024, and in Wayne County?"
)


def _ask(
    catalogue: Registry, question: str
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    out = tools.suggest_datasets(catalogue, question, fmt="json")
    assert isinstance(out, dict)
    rows = {r[0]: dict(zip(out["columns"], r, strict=True)) for r in out["rows"]}
    return {p["part"]: p for p in out.get("feasibility", [])}, rows, out["notes"]


def test_a_county_the_server_cannot_look_up_keeps_the_states_answer(catalogue: Registry) -> None:
    parts, rows, notes = _ask(catalogue, WAYNE)
    assert rows["cdc_nndss_weekly"]["can_answer"] == "yes" and rows["cdc_nndss_weekly"]["role"] == "direct"
    assert parts["condition"]["status"] == "answerable" and parts["place: Michigan"]["status"] == "answerable"
    wayne = parts["place: Wayne County"]
    assert wayne["status"] == "unknown"
    assert "isn't a place this server can look up" in wayne["detail"]
    assert "'Wayne County, Michigan'" in wayne["detail"]  # the exact spelling to use
    assert "if you mean the county in Michigan" in wayne["detail"]  # never assumed to be Michigan's
    assert "C. auris (clinical cases) by county" in wayne["detail"]  # the series asked, not another source's
    assert "use get_series for Michigan" in wayne["detail"]
    assert wayne["detail"].endswith("the other places are answered without it")
    text = " ".join(notes)
    assert "'Wayne County, Michigan'" in text and "Michigan" in notes[1]


def test_with_two_states_named_a_bare_county_is_ambiguous_and_no_state_is_picked(catalogue: Registry) -> None:
    parts, rows, notes = _ask(
        catalogue, "Clinical C. auris cases in Michigan and Ohio in 2024, and in Wayne County"
    )
    wayne = parts["place: Wayne County"]
    assert wayne["status"] == "unknown"
    assert "'Wayne County, Michigan'" in wayne["detail"] and "'Wayne County, Ohio'" in wayne["detail"]
    assert "doesn't choose" in wayne["detail"]
    assert rows["cdc_nndss_weekly"]["can_answer"] == "yes"
    assert parts["place: Michigan"]["status"] == parts["place: Ohio"]["status"] == "answerable"


def test_the_resolver_lists_no_county_so_none_is_ever_read_as_one() -> None:
    assert not [p for p in geo.places() if p.level == "county"]


def test_a_place_outside_the_us_beside_a_us_state_keeps_the_states_answer(catalogue: Registry) -> None:
    parts, rows, _ = _ask(catalogue, "Clinical C. auris cases in Michigan and in Lagos in 2024")
    assert rows["cdc_nndss_weekly"]["can_answer"] == "yes"
    assert parts["place: Lagos"]["status"] == "unknown"
    assert "isn't a place this server can look up" in parts["place: Lagos"]["detail"]


def test_a_question_with_no_place_read_is_unchanged(catalogue: Registry) -> None:
    _parts, rows, notes = _ask(catalogue, "Clinical C. auris cases in Lagos in 2024")
    assert rows["cdc_nndss_weekly"]["can_answer"] != "yes"
    assert any(n.startswith("'Lagos' isn't a place") for n in notes)


def test_county_qualified_by_its_state_is_unchanged(catalogue: Registry) -> None:
    parts, rows, _ = _ask(
        catalogue, "How many clinical C. auris cases were reported in Wayne County, Michigan in 2024?"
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
def test_a_rate_question_without_the_word_rate_names_the_denominator(
    catalogue: Registry, question: str
) -> None:
    _parts, rows, _ = _ask(catalogue, question)
    census = [sid for sid, r in rows.items() if sid.startswith("census_") and r["role"] == "supporting"]
    assert census, {sid: r["role"] for sid, r in rows.items() if sid.startswith("census_")}
    assert rows["cdc_nndss_weekly"]["role"] == "direct"


def test_the_rate_phrasings_are_their_own_key_and_move_no_ranking(
    catalogue: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert catalogue.words.measures["rate"] == ["rate", "rates"]
    assert "per 100,000" in catalogue.words.rate_phrases
    questions = [
        "How common were clinical C. auris cases per 100,000 people in Michigan in 2024?",
        "Syphilis incidence rate in Ohio, 2023",
        "How frequent is legionellosis in Michigan per 100,000?",
    ]

    def fitting(q: str) -> list[str]:  # the sources that fit or may fit, in their order
        return [sid for sid, r in _ask(catalogue, q)[1].items() if r["can_answer"] != "no"]

    with_key = [fitting(q) for q in questions]
    read = registry_module.load_question_words
    monkeypatch.setattr(
        registry_module,
        "load_question_words",
        lambda root: read(root).model_copy(update={"rate_phrases": []}),
    )
    assert catalogue.words.rate_phrases == []
    without = [fitting(q) for q in questions]
    assert with_key == without  # the same sources, in the same order: the phrasings only name the denominator


def test_a_rate_phrasing_is_never_read_as_a_condition(catalogue: Registry) -> None:
    """Review of #1032: "common", "frequent" and "100k" ask for a rate; with no condition named the next step asks
    for one, never "no source tracks common"."""
    parts, _rows, notes = _ask(catalogue, "How common is it in Michigan in 2024?")
    assert "condition words none" in notes[0]
    assert any("name the condition" in n.lower() for n in notes)
    assert "common" not in parts.get("condition", {}).get("detail", "")
    _parts, _rows, notes = _ask(catalogue, "How frequent is legionellosis per 100k in Michigan in 2024?")
    assert "frequent" not in notes[0] and "100k" not in notes[0]


@pytest.mark.parametrize(
    "question",
    [
        "How many clinical C. auris cases in Wayne County Michigan and Ohio in 2024?",
        "Syphilis in Wayne and Oakland counties, Michigan, 2023",
        "Syphilis in Wayne County in Michigan and Ohio, 2023",
    ],
)
def test_a_county_written_with_its_state_is_never_set_aside(catalogue: Registry, question: str) -> None:
    """Review of #1032: a county with its state, without a comma or named with another county, asks about that
    state's county (#681) and is never shown back to the clinician as a spelling to use."""
    parts, _rows, notes = _ask(catalogue, question)
    assert not [p for p in parts if p.startswith("place: ") and "County" in p]
    assert not [p for p in parts if p in ("place: Wayne", "place: Oakland")]
    assert "write 'Wayne County" not in " ".join(notes)


def test_a_county_with_its_postal_code_is_not_asked_to_be_respelled(catalogue: Registry) -> None:
    parts, _rows, notes = _ask(catalogue, "Clinical C. auris cases in Wayne County, MI and Ohio in 2024")
    assert "place: Wayne County" not in parts and "place: Wayne" not in parts
    assert "write 'Wayne County" not in " ".join(notes)


def test_two_bare_counties_are_one_sentence_and_each_its_own_part(catalogue: Registry) -> None:
    parts, rows, notes = _ask(catalogue, "Syphilis in Michigan and in Wayne and Oakland counties, 2023")
    assert parts["place: Wayne County"]["status"] == parts["place: Oakland County"]["status"] == "unknown"
    said = [n for n in notes if "isn't a place" in n or "aren't places" in n]
    assert len(said) == 1 and said[0].startswith("'Wayne County' and 'Oakland County' aren't places")
    assert said[0].count("by county") == 1
    assert "not for Wayne County and Oakland County" in rows["cdc_nndss_weekly"]["why"]


def test_the_county_sources_named_cover_the_state_asked(catalogue: Registry) -> None:
    """Review of #1032: a source that reports by county is named only where it fits or may fit for that state:
    Michigan's own county source is never offered for a county in Ohio."""
    parts, _rows, _ = _ask(catalogue, "Syphilis in Ohio and in Wayne County, 2023")
    wayne = parts["place: Wayne County"]["detail"]
    assert "Michigan Department" not in wayne
    assert (
        "CDC NNDSS Weekly Data's figure for Ohio as a whole is the closest: use get_series for Ohio" in wayne
    )
    parts, _rows, _ = _ask(catalogue, "Syphilis in Michigan and in Wayne County, 2023")
    assert "Michigan Department of Health and Human Services" in parts["place: Wayne County"]["detail"]


def test_the_states_figure_is_offered_only_where_a_source_holds_it(catalogue: Registry) -> None:
    parts, _rows, _ = _ask(catalogue, "Measles in Michigan and Wayne County in 1990")
    wayne = parts["place: Wayne County"]["detail"]
    assert "closest" not in wayne and "by county" not in wayne
    parts, _rows, notes = _ask(catalogue, "Cases in Michigan and Wayne County in 2024")  # no condition named
    assert "by county" not in " ".join([*notes, *(p["detail"] for p in parts.values())])


def test_the_county_clause_is_said_of_answers_only(catalogue: Registry) -> None:
    _parts, rows, _ = _ask(catalogue, WAYNE)
    assert "so it answers for Michigan and not for Wayne County" in rows["cdc_nndss_weekly"]["why"]
    for sid, r in rows.items():
        if r["role"] in ("supporting", "context"):
            assert "not for Wayne County" not in r["why"], sid


def test_the_readme_prompt_is_unchanged(catalogue: Registry) -> None:
    out = tools.suggest_datasets(catalogue, README_PROMPT, fmt="json")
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
def test_no_status_code_or_source_id_reaches_the_text(catalogue: Registry, question: str) -> None:
    csv = tools.suggest_datasets(catalogue, question)
    notes = str(csv).split("\n\n", 1)[-1]
    for code in [*tools.FEASIBILITY, "cdc_nndss_weekly"]:
        assert f" {code} " not in f" {notes} ".replace(",", " ") or code in ("unknown",)


@pytest.mark.parametrize(
    "question",
    [
        "Congenital syphilis per 100,000 live births in Michigan in 2023",
        "Congenital syphilis rate per 100k live births in Michigan, 2023",
    ],
)
def test_a_rate_per_live_births_is_never_offered_a_census_denominator(
    catalogue: Registry, question: str
) -> None:
    """#1067: a rate asked per a base a semantic model declares that isn't people ("per 100,000 live births",
    cdc_sti_state_rates' congenital syphilis) is never given a Census population as its denominator, says why in
    plain words, and its base words are never read as a condition's."""
    assert "people" in catalogue.words.people_words
    _parts, rows, notes = _ask(catalogue.served(), question)
    census = {sid: r for sid, r in rows.items() if sid.startswith("census_")}
    assert census and all(r["role"] != "supporting" for r in census.values())
    assert all("the rate asked is per live births" in r["why"] for r in census.values())
    assert "births" not in notes[0] and "live" not in notes[0]


def test_a_rate_per_people_still_names_the_denominator(catalogue: Registry) -> None:
    _parts, rows, _ = _ask(catalogue, "Syphilis rate per 100,000 people in Michigan in 2023")
    assert any(sid.startswith("census_") and r["role"] == "supporting" for sid, r in rows.items())
