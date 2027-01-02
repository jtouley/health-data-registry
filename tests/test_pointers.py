"""Every "ask for '...'" pointer to a series left out for its words, over every declared series and word."""

from __future__ import annotations

from health_data_registry import tools
from tests.fixture_lake_helpers import registry


def test_every_pointer_reads_its_series_in_plain_words_said_once() -> None:
    reg = registry().served()
    bad: list[tuple[str, str, str, str | None]] = []
    for ds in reg:
        for s in ds.semantic.series:
            if not s.asked_with:
                continue
            words = {w for phrase in s.asked_with for w in (phrase, *phrase.split())}
            for word in sorted(words | set(tools.norm_label(s.label).split())):
                ask = tools._pointer(reg, ds, s, word, None, None)
                twice = tools._says_twice(ask or "", s.condition, ds.matching.connectors)
                if ask is None or "_" in ask or twice:
                    bad.append((ds.id, s.label, word, ask))
    assert not bad, f"{len(bad)}: {bad[:20]}"
