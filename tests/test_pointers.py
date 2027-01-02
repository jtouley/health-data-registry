"""Every "ask for '...'" pointer to a series left out for its words, over every declared series and word."""

from __future__ import annotations

import functools
from collections.abc import Callable

from health_data_registry import tools
from health_data_registry.registry import Dataset, Registry, Series
from tests.fixture_lake_helpers import registry

_Reached = Callable[[str, bool], frozenset[tuple[str, str]]]


def _reached(reg: Registry, words: str, by_age: bool) -> frozenset[tuple[str, str]]:
    """What the tool a pointer names would read for its words: age_adjust for figures by age, else get_series."""
    found = (
        tools.series_for(reg, words, kind="age")
        if by_age
        else tools._series_asked(reg, words, {}, None, None)[0]
    )
    return frozenset((d.id, x.label) for d, x in found)


def _lost(ds: Dataset, s: Series, word: str, ask: str | None, reached: _Reached) -> bool:
    """A pointer that reads back as something else. Read for the series' own first word only: about 0.1 s a
    wording."""
    if ask is None or word != s.asked_with[0]:
        return False
    return (ds.id, s.label) not in reached(ask, bool(s.age_dimension))


def test_every_pointer_reads_its_series_in_plain_words_said_once() -> None:
    reg = registry().served()

    reached = functools.cache(functools.partial(_reached, reg))
    bad: list[tuple[str, str, str, str | None]] = []
    for ds in reg:
        for s in ds.semantic.series:
            if not s.asked_with:
                continue
            words = {w for phrase in s.asked_with for w in (phrase, *phrase.split())}
            for word in sorted(words | set(tools.norm_label(s.label).split())):
                ask = tools._pointer(reg, ds, s, word, None, None)
                twice = tools._says_twice(ask or "", s.condition, ds.matching.connectors)
                lost = _lost(ds, s, word, ask, reached)
                if ask is None or "_" in ask or ds.id in ask or twice or lost:
                    bad.append((ds.id, s.label, word, ask))
    assert not bad, f"{len(bad)}: {bad[:20]}"
