"""What each source covers: places, conditions and years, read only from what is declared about it.

One function, ``declared_coverage``, answers it for every tool, so routing never guesses coverage from words. A
source whose coverage isn't declared covers "unknown", and an unknown never counts as a fit.

Where it reads today, in order:

- places: the contract's coverage block (#223: which places, whole or some counties, over which years, on which
  publisher basis) and its schema's ``conformedDimensions`` place keys, both parsed and checked by the registry
  against dim_place (contracts/models/dim_place.odcs.yaml, the one list of place keys). Nothing else, and never the
  catalog's ``level`` or ``country``: those say who publishes a source, not where its rows are (a federal network
  can cover a few counties in some states, and an international abstract list covers no country). A source with no
  declared places covers "unknown".
- conditions: the catalog's condition labels and aliases, the semantic model's condition synonyms, its GBD crosswalk, and the semantic model's series.
- years: the catalog's ``years``.

The same coverage blocks feed the dbt models (``make contracts`` writes them into ``coverage_declarations``; then
``dim_dataset_coverage``, an SCD2 dimension, and ``fct_dataset_place_year_coverage``, one row per place and year).
``holds`` applies the rule that fact applies: the most specific declaration of a place in force in the years asked
decides, a place inside a declared one counts only at a level the source reports (its catalog ``geography``), and a
city counts only when declared itself. The dimension replaces places only; conditions and years still come from the catalog and the
semantic model. The stdio server has no dbt build to read, so this module reads the contracts the marts are built
from; its callers don't change.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

from health_data_registry import geo
from health_data_registry.registry import Dataset, load_yaml

VOCABULARY_FILE = "routing_vocabulary.yaml"


class VocabularyError(ValueError):
    """routing_vocabulary.yaml is missing or malformed: no question is read with a guessed vocabulary."""


@dataclass(frozen=True)
class Vocabulary:
    """The declared routing vocabulary (routing_vocabulary.yaml): the words a plain question is read with. Words
    about questions only; which places and conditions a source covers come from its catalog entry and contract."""

    version: int
    generic_words: frozenset[str]
    abbreviations: Mapping[str, str]
    word_forms: tuple[tuple[str, ...], ...]
    gbd_measures: tuple[str, ...]
    planning_phrases: tuple[str, ...]
    data_phrases: tuple[str, ...]
    literature_phrases: tuple[str, ...]
    outlook_verbs: tuple[str, ...]
    outlook_outcomes: tuple[str, ...]
    literature_words: frozenset[str]
    search_filler: frozenset[str]
    search_names: tuple[tuple[tuple[str, ...], str, str], ...]  # (names searched together, relation, source)
    spread_names: Mapping[str, int]  # a name whose words are also found this many words apart (words_between)
    general_words: tuple[tuple[tuple[str, ...], tuple[str, ...], str], ...]  # (names, condition tags, kinds)
    literature_connectors: tuple[tuple[str, str], ...]  # (id, name)
    not_a_meeting: frozenset[str]
    place_lead: frozenset[str]
    question_words: frozenset[str]
    population_words: tuple[str, ...]
    condition_heads: frozenset[str]


def _words_of(raw: Mapping[str, Any], key: str) -> tuple[str, ...]:
    got = raw.get(key)
    if not isinstance(got, list) or not got or not all(isinstance(w, str) and w.strip() for w in got):
        raise VocabularyError(f"{VOCABULARY_FILE}: '{key}' must be a non-empty list of words")
    return tuple(w.strip().lower() for w in got)


def _word_forms(raw: Mapping[str, Any]) -> tuple[tuple[str, ...], ...]:
    """The declared groups of forms of one word; each word in one group only."""
    groups = raw.get("word_forms")
    if not isinstance(groups, list) or not groups:
        raise VocabularyError(
            f"{VOCABULARY_FILE}: 'word_forms' must be a list of groups of forms of one word"
        )
    got = tuple(_words_of({"word_forms": g}, "word_forms") for g in groups)
    every = [w for g in got for w in g]
    if (
        any(len(g) < 2 for g in got)
        or len(set(every)) != len(every)
        or any(len(w.split()) > 1 for w in every)
    ):
        raise VocabularyError(
            f"{VOCABULARY_FILE}: each 'word_forms' group needs two or more single words, each in one group only"
        )
    return got


def _name_groups(raw: Mapping[str, Any]) -> tuple[tuple[tuple[str, ...], str, str], ...]:
    groups = raw.get("search_names")
    if (
        not isinstance(groups, list)
        or not groups
        or not all(
            isinstance(g, Mapping)
            and all(isinstance(g.get(k), str) and g[k] for k in ("relation", "source"))
            and len(g.get("names") or []) > 1
            for g in groups
        )
    ):
        raise VocabularyError(
            f"{VOCABULARY_FILE}: 'search_names' must list each group's names (two or more), relation and source"
        )
    for g in groups:
        _words_of(g, "names")  # refuses a name that isn't text
    # As written in the file, so an answer says "S. bovis" and "TAVR", not the lower-cased form.
    return tuple((tuple(g["names"]), g["relation"], g["source"]) for g in groups)


def _spread_names(raw: Mapping[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for g in raw["search_names"]:  # checked by _name_groups
        if (between := g.get("words_between")) is None:
            continue
        if type(between) is not int or not 0 < between <= 3:
            raise VocabularyError(f"{VOCABULARY_FILE}: 'words_between' must be a number from 1 to 3")
        out.update({n.casefold(): between for n in g["names"] if " " in n})
    return out


def _general_words(raw: Mapping[str, Any]) -> tuple[tuple[tuple[str, ...], tuple[str, ...], str], ...]:
    groups = raw.get("general_words")
    if (
        not isinstance(groups, list)
        or not groups
        or not all(isinstance(g, Mapping) and isinstance(g.get("kinds"), str) and g["kinds"] for g in groups)
    ):
        raise VocabularyError(
            f"{VOCABULARY_FILE}: 'general_words' must list each group's names, tags and kinds"
        )
    return tuple((_words_of(g, "names"), _words_of(g, "tags"), g["kinds"]) for g in groups)


def parse_vocabulary(raw: Any) -> Vocabulary:
    """Check a loaded routing vocabulary and type it; refuses anything missing or malformed (fail closed)."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("version"), int):
        raise VocabularyError(f"{VOCABULARY_FILE}: a mapping with an integer 'version' is required")
    abbreviations = raw.get("abbreviations")
    if not isinstance(abbreviations, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        for k, v in abbreviations.items()
    ):
        raise VocabularyError(f"{VOCABULARY_FILE}: 'abbreviations' must map each short form to its words")
    outlook = raw.get("outlook")
    if not isinstance(outlook, Mapping):
        raise VocabularyError(f"{VOCABULARY_FILE}: 'outlook' must give 'verbs' and 'outcomes'")
    connectors = raw.get("literature_connectors")
    if (
        not isinstance(connectors, list)
        or not connectors
        or not all(
            isinstance(c, Mapping) and isinstance(c.get("id"), str) and isinstance(c.get("name"), str)
            for c in connectors
        )
    ):
        raise VocabularyError(
            f"{VOCABULARY_FILE}: 'literature_connectors' must list each connector's id and name"
        )
    return Vocabulary(
        version=raw["version"],
        generic_words=frozenset(_words_of(raw, "generic_words")),
        abbreviations={k.strip().lower(): v.strip().lower() for k, v in abbreviations.items()},
        word_forms=_word_forms(raw),
        gbd_measures=_words_of(raw, "gbd_measures"),
        planning_phrases=_words_of(raw, "planning_phrases"),
        data_phrases=_words_of(raw, "data_phrases"),
        literature_phrases=_words_of(raw, "literature_phrases"),
        outlook_verbs=_words_of(outlook, "verbs"),
        outlook_outcomes=_words_of(outlook, "outcomes"),
        literature_words=frozenset(_words_of(raw, "literature_words")),
        search_filler=frozenset(_words_of(raw, "search_filler")),
        search_names=_name_groups(raw),
        spread_names=_spread_names(raw),
        general_words=_general_words(raw),
        literature_connectors=tuple((c["id"], c["name"]) for c in connectors),
        not_a_meeting=frozenset(_words_of(raw, "not_a_meeting")),
        place_lead=frozenset(_words_of(raw, "place_lead")),
        question_words=frozenset(_words_of(raw, "question_words")),
        population_words=_words_of(raw, "population_words"),
        condition_heads=frozenset(_words_of(raw, "condition_heads")),
    )


@functools.cache
def vocabulary() -> Vocabulary:
    """The routing vocabulary this package ships (routing_vocabulary.yaml), loaded and checked once."""
    text = resources.files("health_data_registry").joinpath(VOCABULARY_FILE).read_text("utf-8")
    return parse_vocabulary(load_yaml(text))


def phrase_pattern(phrases: Iterable[str]) -> re.Pattern[str]:
    """One case-insensitive pattern matching any of the phrases as whole words, the longest first."""
    alts = "|".join(re.escape(p) for p in sorted(set(phrases), key=len, reverse=True))
    return re.compile(rf"\b(?:{alts})\b", re.IGNORECASE)


# Words that appear in condition labels but never name a condition on their own: a fit needs a word that does.
GENERIC_WORDS = vocabulary().generic_words
# Clinical abbreviations a question may use for a condition, read as the condition's own words. Routing only: an
# abbreviation never changes which rows are returned or any number.
ABBREVIATIONS: Mapping[str, str] = vocabulary().abbreviations


WORD_FORMS: Mapping[str, tuple[str, ...]] = {w: g for g in vocabulary().word_forms for w in g}


def with_forms(got: Iterable[str]) -> set[str]:
    """The words, each with every declared form of it (routing_vocabulary.yaml word_forms)."""
    return {x for w in got for x in WORD_FORMS.get(w, (w,))}


def other_spellings(text: str) -> list[str]:
    """The normalised words written with the other declared forms: one text per form, never every combination, so
    a long question stays cheap."""
    said = text.split()
    most = max((len(WORD_FORMS[w]) for w in said if w in WORD_FORMS), default=0)
    texts = [
        " ".join(WORD_FORMS[w][i % len(WORD_FORMS[w])] if w in WORD_FORMS else w for w in said)
        for i in range(most)
    ]
    return [t for t in dict.fromkeys(texts) if t != text]


Span = tuple[int, int | None, str, tuple[str, ...] | None]  # valid_from, valid_to, part, counties


@dataclass(frozen=True)
class Coverage:
    """A source's declared coverage. `place_keys` is None when no place coverage is declared (unknown)."""

    place_keys: frozenset[str] | None
    place_words: str  # the declared places in plain words, for answers
    condition_words: frozenset[str]  # the specific words of the conditions it declares; empty means unknown
    year_start: int
    year_end: int | None
    # Places declared as only some of their counties, over all their intervals: key -> the counties (None when the
    # publisher doesn't list them, or when the intervals list different ones)
    partial: Mapping[str, tuple[str, ...] | None] = field(default_factory=dict)
    # The levels the source's rows report (catalog geography); empty: any.
    levels: frozenset[str] = frozenset()
    # What this source's own national row includes (coverage.nationalScope); None when not declared.
    national_scope: str | None = None
    # Each place's declared intervals (the coverage block): key -> (valid_from, valid_to, part, counties). A key
    # with none (a conformedDimensions label) is declared for every year of the source.
    spans: Mapping[str, tuple[Span, ...]] = field(default_factory=dict)

    def _in_force(self, key: str, start: int | None, end: int | None) -> tuple[Span, ...] | None:
        """The intervals of `key` that overlap the years asked (all of them when no year is asked); None when the
        key has no intervals (declared for every year)."""
        spans = self.spans.get(key)
        if spans is None:
            return None
        return tuple(
            sp
            for sp in spans
            if not (
                (start is not None and sp[1] is not None and start > sp[1])
                or (end is not None and end < sp[0])
            )
        )

    # Every word of the same declared labels, generic words ("weekly", "hospitalizations") kept: routing ranks by
    # these among sources that fit as well, and never decides a fit on them.
    label_words: frozenset[str] = frozenset()

    def _declared_for(self, key: str, start: int | None = None, end: int | None = None) -> str | None:
        """The most specific declared place that is `key` or contains it, in force in the years asked."""
        k: str | None = key
        while k is not None:
            if k in (self.place_keys or ()) and self._in_force(k, start, end) != ():
                return k
            k = geo.parent_key(k)
        return None

    def _counties(self, key: str, start: int | None, end: int | None) -> tuple[bool, tuple[str, ...] | None]:
        """Whether `key` is declared as only some of its counties in the years asked, and which (None: not
        listed, or listed differently by the intervals in force)."""
        if start is None and end is None:
            return key in self.partial, self.partial.get(key)
        spans = self._in_force(key, start, end) or ()
        some = [sp for sp in spans if sp[2] == "counties"]
        if not some:
            return False, None
        lists = {sp[3] for sp in some}
        return True, (lists.pop() if len(lists) == 1 and len(some) == len(spans) else None)

    def holds(self, key: str, start: int | None = None, end: int | None = None) -> bool | None:
        """Does the declared coverage contain the place `key` (in the years asked, when given)? None when nothing
        is declared, or when it can't say.

        The most specific declaration in force decides. A place inside a declared one is held only at a level the
        source reports (a state-level source doesn't report a county), and inside a place declared as some of its
        counties only when that county is listed (unknown when the counties aren't). A city a publisher reports
        apart from its state (Detroit, New York City) is held only when the city itself is declared: a country or
        state declaration says which states a source reports, never which cities it reports apart from them (#111).
        A declaration counts only for the years its interval holds, as in fct_dataset_place_year_coverage."""
        if self.place_keys is None:
            return None
        outer = self._declared_for(key, start, end)
        if outer is None:
            return False
        if geo.is_city(key) and outer != key:
            return None
        if outer == key:
            return True
        if self.levels and geo.level_of(key) not in self.levels:
            return None
        some, counties = self._counties(outer, start, end)
        if some:
            if counties is None:
                return None
            return any(geo.within(c, key) for c in counties)
        return True

    def scope_note(self, key: str, start: int | None = None, end: int | None = None) -> str | None:
        """For the United States: what this source's national figure includes, in its own terms (the nation as
        this publisher reports it, never redefined here); None for any other place, or when not declared."""
        if key != geo.NATION_KEY or self.national_scope is None or self.holds(key, start, end) is not True:
            return None
        return f"for the United States, {self.national_scope}"

    def partial_note(self, key: str, start: int | None = None, end: int | None = None) -> str | None:
        """Plain words for a held place this source covers only part of, or None for a whole place."""
        outer = self._declared_for(key, start, end) if self.place_keys is not None else None
        some, counties = self._counties(key, start, end) if outer == key else (False, None)
        if not some:
            return None
        n = f"{len(counties)} of its counties" if counties else "some of its counties, not listed"
        return f"its {geo.name_of(key)} rows cover only part of {geo.name_of(key)} ({n}), not all of it"

    def holds_years(self, start: int | None, end: int | None) -> bool:
        """Do the declared years overlap the years asked for (either end may be open)?"""
        last = self.year_end if self.year_end is not None else 9999
        return not ((start is not None and start > last) or (end is not None and end < self.year_start))

    def years_outside(self, start: int | None, end: int | None) -> list[str]:
        """The asked years the declared years don't hold, as spans in words ("2014 to 2021", "2024"), when they
        overlap only in part; [] when they hold all of them. An open start or end asked is not a gap."""
        gaps: list[tuple[int, int]] = []
        if start is not None and start < self.year_start:
            gaps.append((start, min(self.year_start - 1, end if end is not None else self.year_start - 1)))
        if end is not None and self.year_end is not None and end > self.year_end:
            gaps.append((max(self.year_end + 1, start if start is not None else self.year_end + 1), end))
        return [f"{a}" if a == b else f"{a} to {b}" for a, b in gaps if a <= b]

    @property
    def held_words(self) -> str:
        """The declared years in the words the question's years are read in: "2023", "2022 onward", "2018 to 2022"."""
        if self.year_end == self.year_start:
            return str(self.year_start)
        return (
            f"{self.year_start} onward" if self.year_end is None else f"{self.year_start} to {self.year_end}"
        )

    @property
    def nationwide(self) -> bool:
        """Declares a whole country or more, so a question that names no place still fits it."""
        return geo.NATION_KEY in (self.place_keys or ())


def words(text: str) -> set[str]:
    """Lower-case words, hyphenated ones also split ("influenza-associated" gives "influenza" too). A single
    letter is kept with the word next to it ("Q fever" gives "q fever", "C. auris" gives "c auris", "Hepatitis B,
    acute" gives "hepatitis b")."""
    low = text.lower().replace(".", " ").replace("'", "")
    pairs = re.findall(r"(?<![a-z0-9])([b-hj-z])\s+([a-z][a-z\-]*)", low)  # "q fever"
    # Starts only where a run of letters and hyphens starts: the same matches (one starting inside a run fails
    # wherever the run's first letter does), and linear, since no long word is rescanned from each letter.
    pairs += re.findall(r"(?<![a-z\-])-*([a-z][a-z\-]*)\s+([b-hj-z])(?![a-z0-9\-])", low)  # "hepatitis b"
    out: set[str] = {f"{a} {b}" for a, b in pairs if a not in GENERIC_WORDS and b not in GENERIC_WORDS}
    for w in re.findall(r"[a-z0-9][a-z0-9\-]*", low):
        out.add(w)
        out.update(p for p in w.split("-") if p)
    return {w for w in out if len(w) > 1}


def question_words(text: str) -> set[str]:
    """A question's words (words), with each clinical abbreviation it uses also read as the condition's words."""
    got = words(text)
    for short, full in ABBREVIATIONS.items():
        if short in got:
            got |= words(full)
    return got


def condition_hits(asked: set[str], declared: frozenset[str]) -> set[str]:
    """The condition words a question shares with a source. A word the question qualifies with a letter
    ("hepatitis c") is no hit on a source that declares it only with other letters ("hepatitis b")."""
    hits = asked & declared
    for w in list(hits):
        letters = {x for x in asked if x.startswith(f"{w} ") and len(x) == len(w) + 2}
        theirs = {x for x in declared if x.startswith(f"{w} ") and len(x) == len(w) + 2}
        if letters and theirs and not letters & theirs:
            hits.discard(w)
    return hits


def _place_name(key: str) -> str:
    return "the United States" if key == geo.NATION_KEY else geo.name_of(key)


def declared_coverage(ds: Dataset) -> Coverage:
    """The source's declared coverage (see the module docstring for where each part is read)."""
    e = ds.entry
    decl = ds.contract.coverage
    keys = {p.key for p in ds.contract.conformed_places if p.key} | {
        p.place_key for p in (decl.places if decl else ())
    }
    spans: dict[str, tuple[Span, ...]] = {}
    for p in decl.places if decl else ():
        spans[p.place_key] = (*spans.get(p.place_key, ()), (p.valid_from, p.valid_to, p.part, p.counties))
    # A place declared as some of its counties in any interval: its counties when every interval lists the same
    # ones, else None (not listed, or listed differently), so no county is guessed covered.
    partial: dict[str, tuple[str, ...] | None] = {}
    for k, sps in spans.items():
        some = [sp for sp in sps if sp[2] == "counties"]
        if some:
            lists = {sp[3] for sp in some}
            partial[k] = lists.pop() if len(lists) == 1 and len(some) == len(sps) else None
    names = [
        _place_name(k) + (" (part of it)" if k in partial else "") for k in sorted(keys, key=_place_name)
    ]
    place_words = (
        (", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0])
        if names
        else ("no places declared yet")
    )
    parts = [*e.conditions.labels, *(x.synonym for x in ds.semantic.condition_synonyms)]
    parts += [a.alias for a in e.conditions.aliases]
    parts += [f"{c.cause} {c.pathogen or ''}" for c in e.gbd.causes]
    parts += [s.label for s in ds.semantic.series]
    if "infectious_disease" not in e.research_areas:
        parts = []  # a source outside infectious disease (a population denominator) declares no condition
    # The agency's and places' own names sit in labels ("... (Detroit Health Department)"): never a condition. The
    # publisher's full name is not dropped: it can name the conditions it covers ("RSV-NET", "respiratory").
    not_conditions = with_forms(words(f"{e.agency} {place_words}") | GENERIC_WORDS)
    return Coverage(
        place_keys=frozenset(keys) if keys else None,
        place_words=place_words,
        # Each label read on its own, so a letter never pairs with the next label's word ("tuberculosis c").
        condition_words=frozenset(
            w for w in with_forms(set().union(*map(words, parts))) - not_conditions if not w.isdigit()
        ),
        year_start=e.years.start,
        year_end=e.years.end,
        partial=partial,
        levels=frozenset(e.geography),
        national_scope=decl.national_scope.includes if decl and decl.national_scope else None,
        spans=spans,
        label_words=frozenset(with_forms(words(" ".join(parts))) - words(f"{e.agency} {place_words}")),
    )
