"""A series with asked_with words (vaccination coverage, a percent of deaths) answers only a question that uses one.

Such a figure carries a disease's name but is not a measure of the disease itself, so a plain disease question
never gets it unasked. Synthetic registry only (tests/conftest.py).
"""

from __future__ import annotations

import csv
import functools
import io
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.registry import (
    GenericSeries,
    Registry,
    RegistryError,
    Series,
    load_registry,
    parse_contract,
)
from health_data_registry.tools import (
    condition_names_by_source,
    list_caveats,
    list_sources,
    meaning_notes,
    read_question,
    series_for,
)
from tests.conftest import CATALOG, SEMANTIC, write_registry

GATED = "Legionellosis vaccination coverage (toy)"
COVERAGE = f"""\
  - condition: legionellosis
    label: {GATED}
    metric: case_rate
    measure: percent
    filters: {{condition: Legionellosis}}
    location_dimension: state
    time_dimension: year
    asked_with: ["vaccination", "coverage", "up to date"]
"""


@pytest.fixture
def reg(tmp_path: Path) -> Registry:
    sem = SEMANTIC.replace("series:\n", "series:\n" + COVERAGE, 1)
    return load_registry(write_registry(tmp_path, semantic=sem))


def _labels(found: list[tuple[Any, Series]]) -> set[str]:
    return {s.label for _, s in found}


def test_a_plain_disease_question_never_gets_the_gated_series(reg: Registry) -> None:
    assert _labels(series_for(reg, "legionellosis")) == {"Legionellosis"}
    assert _labels(series_for(reg, "Legionellosis", measure="percent")) == set()


@pytest.mark.parametrize("question", ["legionellosis vaccination", "Legionellosis vaccination coverage"])
def test_a_question_using_one_of_its_words_gets_it(reg: Registry, question: str) -> None:
    assert _labels(series_for(reg, question)) == {GATED}


def test_generic_series_carry_the_words_when_bound() -> None:
    g = GenericSeries(metric="m", measure="percent", time_dimension="year", asked_with=["coverage"])
    bound = g.bind("MMR", "vaccine")
    assert isinstance(bound, Series)
    assert bound.asked_with == ["coverage"]


# Adult vaccination coverage as the wave-2 coverage sources declare it: each series gated by the words a coverage
# question uses, beside a plain disease series that must keep answering plain questions.
VAX_WORDS = '["vaccination", "vaccine", "vaccinated", "coverage", "immunization", "up to date"]'
VAX = "".join(
    f"""\
  - condition: {condition}
    label: {label}
    metric: case_rate
    measure: percent
    filters: {{condition: Legionellosis}}
    location_dimension: state
    time_dimension: year
    asked_with: {VAX_WORDS}
"""
    for condition, label in (
        ("Shingles vaccination coverage", "Shingles vaccination coverage, adults 50 and older (toy)"),
        ("COVID-19 vaccination coverage", "COVID-19 vaccination coverage, adults (toy)"),
        ("RSV vaccination coverage", "RSV vaccination coverage, adults 60 and older (toy)"),
    )
)


@pytest.fixture
def vax(tmp_path: Path) -> Registry:
    sem = SEMANTIC.replace("series:\n", "series:\n" + VAX, 1)
    return load_registry(write_registry(tmp_path, semantic=sem))


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Shingles vaccination coverage", {"Shingles vaccination coverage, adults 50 and older (toy)"}),
        ("COVID-19 vaccine", {"COVID-19 vaccination coverage, adults (toy)"}),
        ("RSV immunization", {"RSV vaccination coverage, adults 60 and older (toy)"}),
        ("vaccination coverage for RSV", {"RSV vaccination coverage, adults 60 and older (toy)"}),
        ("COVID-19 up to date", {"COVID-19 vaccination coverage, adults (toy)"}),
    ],
)
def test_a_coverage_question_gets_its_own_vaccine_only(
    vax: Registry, question: str, expected: set[str]
) -> None:
    """The disease words and the gate words may come in any order and any of the declared words; the whole
    question still has to name the series, so "COVID-19 vaccine" never also gets RSV or shingles coverage."""
    assert _labels(series_for(vax, question)) == expected


@pytest.mark.parametrize("question", ["vaccination", "vaccine coverage", "immunization", "up to date"])
def test_a_bare_vaccination_question_gets_no_coverage_series(vax: Registry, question: str) -> None:
    """Only gate words name no vaccine, so no adult coverage series answers them."""
    assert _labels(series_for(vax, question)) == set()


def test_a_plain_disease_question_beside_coverage_still_gets_the_disease(vax: Registry) -> None:
    assert _labels(series_for(vax, "legionellosis")) == {"Legionellosis"}
    assert _labels(series_for(vax, "COVID-19")) == set()


def test_a_gated_match_that_isnt_asked_for_leaves_the_catalog_labels_to_answer(tmp_path: Path) -> None:
    """A plain "Legionellosis" question whose only named match is a gated series falls through to the catalog's
    labels (the generic series), instead of being refused because a gated series was named."""
    sem = SEMANTIC[: SEMANTIC.index("series:\n")] + "series:\n" + COVERAGE
    sem += """\
generic_series:
  - metric: case_count
    measure: cases
    location_dimension: state
    time_dimension: year
"""
    vocab = 'conditions: {dimension: condition, source: "toy codebook (synthetic)", labels: [Legionellosis, Syphilis]}\n'
    catalog = CATALOG.replace("contract: contracts/", vocab + "contract: contracts/")
    reg = load_registry(write_registry(tmp_path, catalog=catalog, semantic=sem))
    found = series_for(reg, "Legionellosis")
    assert {s.condition for _, s in found} == {"Legionellosis"}


@pytest.mark.parametrize("words", [["deaths", ""], ["-"], ["  "]])
def test_an_asked_with_entry_with_no_word_is_refused(words: list[str]) -> None:
    """An entry that normalises to nothing would be part of every question and so switch the gate off."""
    with pytest.raises(ValidationError, match="hold no word"):
        GenericSeries(metric="m", measure="percent", time_dimension="year", asked_with=words)
    with pytest.raises(ValidationError, match="hold no word"):
        Series(
            condition="c", label="c", metric="m", measure="percent", time_dimension="year", asked_with=words
        )


# The maintainer's decision of 9 Dec 2026: a question pinned to a source (source_id) gets its gated series for a
# bare disease name, and the answer says what the figure is and what it is not, from the contract's measureMeaning
# on the column the series reads, with a next step to the sources that count the condition's cases.
ROOT = Path(__file__).resolve().parents[1]


@functools.cache
def _catalog() -> Registry:
    return load_registry(ROOT)


def test_every_gated_series_says_what_its_figure_is_and_is_not() -> None:
    """Driven by the contracts: a gated series a pinned bare name can reach must have the words to label it."""
    gated = [
        (ds, s)
        for ds in _catalog()
        for s in [*ds.semantic.series, *ds.semantic.generic_series]
        if s.asked_with
    ]
    assert gated
    missing = sorted({ds.id for ds, s in gated if ds.meaning(s) is None})
    assert missing == [], f"gated series whose measure column declares no measureMeaning: {missing}"


def test_a_vaccine_named_like_a_disease_pinned_to_coverage_says_it_is_not_the_disease() -> None:
    reg = _catalog()
    # A gated source that lists a vaccine named like the disease (SchoolVaxView's Hepatitis B), not just the first
    # gated source: another (variant shares) has gated generic series too, and no hepatitis B label.
    sid = next(
        ds.id
        for ds in reg
        if ds.semantic.generic_series
        and ds.semantic.generic_series[0].asked_with
        and "Hepatitis B" in ds.entry.conditions.labels
    )
    pinned = series_for(reg, "hepatitis B", source_id=sid)
    assert pinned and all(s.asked_with for _, s in pinned)
    assert all(ds.id != sid for ds, _ in series_for(reg, "hepatitis B"))  # unpinned: never the coverage
    notes = meaning_notes(reg, "hepatitis B", pinned)
    is_, is_not = reg.get(sid).meaning(pinned[0][1]) or ("", "")
    assert notes[:2] == [f"{sid}: what this figure is: {is_}", f"{sid}: what it is not: {is_not}"]
    assert "Not a count or rate of the disease" in is_not
    counted = {ds.id for ds, s in series_for(reg, "hepatitis B") if s.measure == "cases"}
    assert counted and notes[2].startswith("Next step:")
    assert all(f"({c})" in notes[2] for c in counted), notes[2]


def test_a_question_that_uses_the_gate_word_gets_no_case_pointer() -> None:
    reg = _catalog()
    asked = [(ds, s) for ds, s in series_for(reg, "SARS-CoV-2 wastewater") if s.asked_with]
    assert asked
    notes = meaning_notes(reg, "SARS-CoV-2 wastewater", asked)
    assert notes and not any(n.startswith("Next step:") for n in notes)


def test_listing_sources_for_a_bare_disease_leaves_out_gated_sources() -> None:
    """list_sources and list_caveats pin no source: a coverage or wastewater source is listed only for a question
    using its words."""
    reg = _catalog()
    gated_only = {ds.id for ds in reg if ds.semantic.series and all(s.asked_with for s in ds.semantic.series)}
    listed = {r[0] for r in _csv(list_sources(reg, condition="COVID-19"))}
    assert gated_only and not (listed & gated_only), listed & gated_only
    caveats = {r[0] for r in _csv(list_caveats(reg, condition="COVID-19"))}
    assert caveats and not (caveats & gated_only), caveats & gated_only


def _csv(out: Any) -> list[list[str]]:
    text = out if isinstance(out, str) else out.render("csv")
    rows = list(csv.reader(line for line in io.StringIO(text) if line.strip() and not line.startswith("#")))
    return rows[1:]


def _measure_contract(props: list[dict[str, Any]], role: str = "measure") -> Any:
    doc = {
        "apiVersion": "v3.2.0",
        "kind": "DataContract",
        "id": "toy",
        "version": "0.1.0",
        "schema": [{"name": "toy", "customProperties": [{"property": "totalRows", "value": "none"}],
                    "properties": [{"name": "level", "physicalType": "DOUBLE", "logicalType": "number",
                                    "description": "A level.",
                                    "customProperties": [{"property": "role", "value": role}, *props]}]}],
        "customProperties": [{"property": "unreliableRule", "value": {"kind": "none", "description": "None."}}],
    }  # fmt: skip
    return parse_contract(doc, expected_id="toy")


def test_measure_meaning_is_read_from_the_contract() -> None:
    c = _measure_contract(
        [{"property": "measureMeaning", "value": {"is": "A level.", "isNot": "Not cases."}}]
    )
    assert c.column("level").meaning == ("A level.", "Not cases.")
    assert _measure_contract([]).column("level").meaning is None


@pytest.mark.parametrize(
    ("value", "role", "match"),
    [
        ({"is": "A level.", "isNot": "Not cases."}, "attribute", "belongs on a measure column"),
        ({"is": "A level."}, "measure", "exactly 'is' and 'isNot'"),
        ({"is": "A level.", "isNot": "  "}, "measure", "each need plain words"),
        ("A level.", "measure", "exactly 'is' and 'isNot'"),
    ],
)
def test_a_measure_meaning_that_cant_label_the_figure_is_refused(value: Any, role: str, match: str) -> None:
    with pytest.raises(RegistryError, match=match):
        _measure_contract([{"property": "measureMeaning", "value": value}], role)


def test_condition_names_by_source_reads_a_name_named_whole(reg: Registry) -> None:
    """A question that names a declared condition whole names it, and only it."""
    named = condition_names_by_source(reg, read_question(reg, "syphilis in Michigan"))
    assert named == {"toy_cases": ["syphilis", "Syphilis"]}


def test_condition_names_by_source_falls_back_to_the_words_a_name_holds(reg: Registry) -> None:
    """No name named whole: "legionella" names the pathogen "Legionella spp" by the one word it holds."""
    named = condition_names_by_source(reg, read_question(reg, "legionella"))
    assert named == {"toy_cases": ["Legionella spp"]}


@pytest.mark.parametrize("question", ["vaccination", "C", "flu"])
def test_condition_names_by_source_names_nothing_from_a_gate_word_or_an_unknown_word(
    reg: Registry, question: str
) -> None:
    """A word that only gates a series, a single letter, or a word no source's names use names no condition,
    rather than every condition (an empty set of words is a subset of every name)."""
    assert condition_names_by_source(reg, read_question(reg, question)) == {"toy_cases": []}
