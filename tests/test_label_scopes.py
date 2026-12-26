"""#1288: a loaded condition label that names an age, an infant or a birth declares whom its count is limited to,
so no rate tool divides it by everyone."""

from __future__ import annotations

import re

from health_data_registry import analysis
from health_data_registry.registry import Dataset, Series, load_registry

NAMES_AGES_OR_BIRTHS = re.compile(
    r"\bage[ds]?\b|years? (of age|old)\b|<\s*\d|\d+\s*(-|to)\s*\d+ years|infant|newborn|neonat|perinatal|congenital"
    r"|birth|child|p(a)?ediatric|adult",
    re.IGNORECASE,
)


def _counts(ds: Dataset) -> list[tuple[str, Series]]:
    """(the words that name whom it counts, series) for every count series: each catalogued label bound to the
    templates, and each named series (whose own "all ages" already says it is everyone)."""
    out = []
    if ds.entry.conditions.dimension is not None:
        out += [(label, s) for label in ds.condition_labels for s in ds.condition_series(label)]
    for s in ds.semantic.series:
        said = re.sub(r"\ball ages\b", "", s.label, flags=re.IGNORECASE)
        out.append((f"{s.condition} {said}", s))
    return [(words, s) for words, s in out if analysis._is_count(ds, s)]


def test_every_count_of_some_ages_or_of_births_declares_it() -> None:
    undeclared = sorted(
        {
            f"{ds.id}: {words}"
            for ds in load_registry()
            for words, s in _counts(ds)
            if NAMES_AGES_OR_BIRTHS.search(words)
            and not (s.ages or s.per_live_births or s.age_dimension or s.count_of_group)
            and not ((scope := ds.semantic.label_scopes.get(s.condition)) and scope.everyone)
        }
    )
    assert undeclared == []
