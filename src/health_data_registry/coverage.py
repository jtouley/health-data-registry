"""What each source covers: places, conditions and years, read only from what is declared about it.

One function, ``declared_coverage``, answers it for every tool, so routing never guesses coverage from words. A
source whose coverage isn't declared covers "unknown", and an unknown never counts as a fit.

Where it reads today, in order:

- places: the contract's ``conformedDimensions`` (conformed place keys as geo defines them: USA, US-<state FIPS>,
  US-<state FIPS><county FIPS>, or a declared part of one, e.g. US-26163/detroit). Nothing else, and never the
  catalog's ``level`` or ``country``: those say who publishes a source, not where its rows are (a federal network
  can cover a few counties in some states, and an international abstract list covers no country). A source with no
  conformed places covers "unknown" until its coverage is declared (#223).
- conditions: the catalog's condition labels and aliases, the semantic model's condition synonyms, its GBD crosswalk, and the semantic model's series.
- years: the catalog's ``years``.

The seam: once the transform's ``dim_dataset_coverage`` mart carries each source's place, condition and time keys,
``declared_coverage`` reads them from the mart instead; its callers don't change.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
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
    gbd_measures: tuple[str, ...]
    literature_phrases: tuple[str, ...]
    outlook_verbs: tuple[str, ...]
    outlook_outcomes: tuple[str, ...]
    literature_words: frozenset[str]
    literature_connectors: tuple[tuple[str, str], ...]  # (id, name)
    not_a_meeting: frozenset[str]
    place_lead: frozenset[str]
    question_words: frozenset[str]
    population_words: tuple[str, ...]


def _words_of(raw: Mapping[str, Any], key: str) -> tuple[str, ...]:
    got = raw.get(key)
    if not isinstance(got, list) or not got or not all(isinstance(w, str) and w.strip() for w in got):
        raise VocabularyError(f"{VOCABULARY_FILE}: '{key}' must be a non-empty list of words")
    return tuple(w.strip().lower() for w in got)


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
        gbd_measures=_words_of(raw, "gbd_measures"),
        literature_phrases=_words_of(raw, "literature_phrases"),
        outlook_verbs=_words_of(outlook, "verbs"),
        outlook_outcomes=_words_of(outlook, "outcomes"),
        literature_words=frozenset(_words_of(raw, "literature_words")),
        literature_connectors=tuple((c["id"], c["name"]) for c in connectors),
        not_a_meeting=frozenset(_words_of(raw, "not_a_meeting")),
        place_lead=frozenset(_words_of(raw, "place_lead")),
        question_words=frozenset(_words_of(raw, "question_words")),
        population_words=_words_of(raw, "population_words"),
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


@dataclass(frozen=True)
class Coverage:
    """A source's declared coverage. `place_keys` is None when no place coverage is declared (unknown)."""

    place_keys: frozenset[str] | None
    place_words: str  # the declared places in plain words, for answers
    condition_words: frozenset[str]  # the specific words of the conditions it declares; empty means unknown
    year_start: int
    year_end: int | None
    # Every word of the same declared labels, generic words ("weekly", "hospitalizations") kept: routing ranks by
    # these among sources that fit as well, and never decides a fit on them.
    label_words: frozenset[str] = frozenset()

    def holds(self, key: str) -> bool | None:
        """Does the declared coverage contain the place `key`? None when nothing is declared.

        A city a publisher reports apart from its state (Detroit, New York City) is held only when the city itself
        is declared: a country or state declaration says which states a source reports, never which cities it
        reports apart from them, so a nationwide source is "unknown" for a city, never a fit (#111)."""
        if self.place_keys is None:
            return None
        if not any(geo.within(outer, key) for outer in self.place_keys):
            return False
        if geo.is_city(key) and not any(geo.is_city(o) and geo.within(o, key) for o in self.place_keys):
            return None
        return True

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


def _conformed_places(ds: Dataset) -> list[str]:
    """The place keys the contract's conformedDimensions declares: a fixed place, or the keys its labels are."""
    schema = (ds.contract.raw.get("schema") or [{}])[0]
    for cp in schema.get("customProperties") or []:
        if not isinstance(cp, Mapping) or cp.get("property") != "conformedDimensions":
            continue
        place: Mapping[str, Any] = (cp.get("value") or {}).get("place") or {}
        decl = [place.get("fixed") or {}, *(place.get("places") or {}).values()]
        return [str(d["key"]) for d in decl if isinstance(d, Mapping) and d.get("key")]
    return []


def _place_name(key: str) -> str:
    if key == geo.NATION_KEY:
        return "the United States"
    for c in geo.CITIES:
        if c.key == key:
            return c.name
    for p in geo.PLACES:
        if geo.key_of(p) == key:
            return p.name
    return key


def declared_coverage(ds: Dataset) -> Coverage:
    """The source's declared coverage (see the module docstring for where each part is read)."""
    e = ds.entry
    keys = set(_conformed_places(ds))
    place_words = " and ".join(sorted(_place_name(k) for k in keys)) if keys else "no places declared yet"
    parts = [*e.conditions.labels, *(x.synonym for x in ds.semantic.condition_synonyms)]
    parts += [a.alias for a in e.conditions.aliases]
    parts += [f"{c.cause} {c.pathogen or ''}" for c in e.gbd.causes]
    parts += [s.label for s in ds.semantic.series]
    if "infectious_disease" not in e.research_areas:
        parts = []  # a source outside infectious disease (a population denominator) declares no condition
    # The agency's and places' own names sit in labels ("... (Detroit Health Department)"): never a condition. The
    # publisher's full name is not dropped: it can name the conditions it covers ("RSV-NET", "respiratory").
    not_conditions = words(f"{e.agency} {place_words}") | GENERIC_WORDS
    return Coverage(
        place_keys=frozenset(keys) if keys else None,
        place_words=place_words,
        condition_words=frozenset(w for w in words(" ".join(parts)) - not_conditions if not w.isdigit()),
        year_start=e.years.start,
        year_end=e.years.end,
        label_words=frozenset(w for w in words(" ".join(parts)) - words(f"{e.agency} {place_words}")),
    )
