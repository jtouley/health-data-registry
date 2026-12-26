"""#1272, over every source: a split compare_rates can't compare is said to be unavailable, and "No published
figures" is never said of two groups the series' own read holds for one place and period. Read from each source's
synthetic fixture load (NHSN's
antimicrobial resistance table from the fuller synthetic rows, which hold its splits)."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Dataset, Series
from tests.fixture_lake_helpers import built, fixture_records, registry
from tests.nhsn_ar_helpers import DS as NHSN_AR
from tests.nhsn_ar_helpers import ROWS as NHSN_AR_ROWS

REG = registry()
SOURCES = [
    ds.id
    for ds in REG
    if any(s.measure in published.PUBLISHED for s in ds.semantic.series) and fixture_records(ds.id)
]


def _asks(eng: Engine, ds: Dataset, s: Series, dim: str) -> tuple[str, int, str, str] | None:
    """A place, year and two groups of dim to ask about: two the series' own rows hold together; where its read
    holds one group at most (the split is one it pins), two of the rows the series' filters keep, at a place and year it
    has."""
    by = [d for d in (s.location_dimension, s.time_dimension) if d]
    try:
        out = eng.query_metric(
            ds.id, s.group_metric or s.metric, filters=dict(s.filters), group_by=[*by, dim]
        )
        own = {
            ds.semantic.dimension(k).column: str(v) for k, v in s.filters.items() if not isinstance(v, list)
        }
        table = eng.distinct_values(ds.id, ds.semantic.dimension(dim).column, own)
    except QueryRefused:
        return None
    # The "all" row is everyone together, never one of the groups to compare.
    groups: dict[tuple[Any, ...], set[str]] = defaultdict(set)
    for row in out["rows"]:
        groups[tuple(row[: len(by)])] |= _not_all([row[len(by)]])
    read_holds_two = len(set().union(*groups.values())) > 1
    for key, found in sorted(groups.items(), key=str):
        year = str(key[-1])[:4]
        pair = sorted(found if read_holds_two else _not_all(table))[:2]
        if len(pair) == 2 and year.isdigit() and (len(found) > 1 or not read_holds_two):
            # A series with one figure for its whole area takes words that name no other place.
            return (str(key[0]) if s.location_dimension else "all sites"), int(year), pair[0], pair[1]
    return None


def _dimensions(ds: Dataset, s: Series) -> list[str]:
    taken = (s.location_dimension, s.time_dimension, *s.filters)
    return [d.name for d in ds.semantic.dimensions if d.type == "categorical" and d.name not in taken]


def _unpublished(
    eng: Engine, ds: Dataset, s: Series, dim: str, location: str, year: int, a: str, b: str
) -> bool:
    out = analysis.compare_rates(
        REG, eng, condition=s.condition, location=location, year=year, group_by=dim, group=a, other_group=b,
        source_id=ds.id, fmt="json",
    )  # fmt: skip
    return "No published figures" in str(out)


def _not_all(values: list[Any]) -> set[str]:
    return {str(v) for v in values if not str(v).casefold().startswith("all")}


@pytest.mark.parametrize("source_id", SOURCES)
def test_two_groups_the_table_holds_are_never_called_unpublished(tmp_path: Path, source_id: str) -> None:
    eng, _ = built(tmp_path, source_id, NHSN_AR_ROWS if source_id == NHSN_AR else None)
    ds = REG.get(source_id)
    series = [s for s in ds.semantic.series if s.measure in published.PUBLISHED and not s.limit_of]
    wrong = [
        (s.label, dim, *asked)
        for s in series
        for dim in _dimensions(ds, s)
        if (asked := _asks(eng, ds, s, dim)) is not None and _unpublished(eng, ds, s, dim, *asked)
    ]
    assert not wrong
