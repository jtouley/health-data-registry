"""The routing vocabulary is declared in routing_vocabulary.yaml, never written into code, and checked on load."""

from __future__ import annotations

from typing import Any

import pytest

from health_data_registry import coverage, research_tags, tools


def _raw() -> dict[str, Any]:
    v = coverage.vocabulary()
    return {
        "version": v.version,
        "generic_words": sorted(v.generic_words),
        "abbreviations": dict(v.abbreviations),
        "gbd_measures": list(v.gbd_measures),
        "literature_phrases": list(v.literature_phrases),
        "outlook": {"verbs": list(v.outlook_verbs), "outcomes": list(v.outlook_outcomes)},
        "literature_words": sorted(v.literature_words),
        "search_filler": sorted(v.search_filler),
        "search_names": [
            {"names": list(n), "relation": r, "source": s}
            | next(
                (
                    {"words_between": v.spread_names[x.casefold()]}
                    for x in n
                    if x.casefold() in v.spread_names
                ),
                {},
            )
            for n, r, s in v.search_names
        ],
        "general_words": [{"names": list(n), "tags": list(t), "kinds": k} for n, t, k in v.general_words],
        "literature_connectors": [{"id": i, "name": n} for i, n in v.literature_connectors],
        "not_a_meeting": sorted(v.not_a_meeting),
        "place_lead": sorted(v.place_lead),
        "question_words": sorted(v.question_words),
        "population_words": list(v.population_words),
        "condition_heads": sorted(v.condition_heads),
    }


def test_the_shipped_vocabulary_loads_and_round_trips() -> None:
    assert coverage.parse_vocabulary(_raw()) == coverage.vocabulary()


def test_the_routing_constants_are_read_from_the_vocabulary() -> None:
    v = coverage.vocabulary()
    assert v.generic_words == coverage.GENERIC_WORDS
    assert v.abbreviations == coverage.ABBREVIATIONS
    assert tuple(i for i, _ in v.literature_connectors) == tools.LITERATURE_CONNECTORS
    for _, name in v.literature_connectors:
        assert name in tools.SEARCH_PUBMED


@pytest.mark.parametrize(
    "key",
    [
        "generic_words",
        "gbd_measures",
        "literature_phrases",
        "place_lead",
        "question_words",
        "condition_heads",
        "search_filler",
    ],
)
def test_a_missing_or_empty_word_list_is_refused(key: str) -> None:
    raw = _raw()
    raw[key] = []
    with pytest.raises(coverage.VocabularyError, match=key):
        coverage.parse_vocabulary(raw)
    del raw[key]
    with pytest.raises(coverage.VocabularyError, match=key):
        coverage.parse_vocabulary(raw)


@pytest.mark.parametrize(
    "bad",
    [None, [], [{"names": ["one"], "relation": "r", "source": "x"}], [{"names": ["a", "b"], "source": "x"}]],
)
def test_a_name_group_needs_two_names_and_a_source(bad: Any) -> None:
    raw = _raw()
    raw["search_names"] = bad
    with pytest.raises(coverage.VocabularyError, match="search_names"):
        coverage.parse_vocabulary(raw)


@pytest.mark.parametrize("bad", [[True], [1], [""], "a word"])
def test_a_word_that_is_not_text_is_refused(bad: Any) -> None:
    raw = _raw()
    raw["population_words"] = bad
    with pytest.raises(coverage.VocabularyError, match="population_words"):
        coverage.parse_vocabulary(raw)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("version", "1"),
        ("abbreviations", {"tb": 3}),
        ("abbreviations", ["tb"]),
        ("outlook", ["became"]),
        ("literature_connectors", [{"id": "pubmed"}]),
        ("literature_connectors", []),
    ],
)
def test_a_malformed_section_is_refused(key: str, bad: Any) -> None:
    raw = _raw()
    raw[key] = bad
    with pytest.raises(coverage.VocabularyError):
        coverage.parse_vocabulary(raw)


def test_a_phrase_pattern_matches_whole_words_only_and_the_longest_first() -> None:
    pat = coverage.phrase_pattern(["daly", "dalys", "years of life lost"])
    assert (m := pat.search("How many DALYs in Ohio?")) and m.group(0) == "DALYs"
    assert pat.search("Years of life lost to TB")
    assert pat.search("dalyses") is None


def test_every_general_word_names_condition_tags_that_exist() -> None:
    known = {
        tag
        for column, rules in research_tags.tables()["RULE_SETS"]
        if column == "condition_tags"
        for tag in rules
    }
    for names, tags, _ in coverage.vocabulary().general_words:
        assert set(tags) <= known, names
