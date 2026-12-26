"""#1272, over every source: a split compare_rates can't compare is said to be unavailable, and "No published
figures" is never said of two groups the series' own read holds for one place and period. Read from each source's
synthetic fixture load (NHSN's
antimicrobial resistance table from the fuller synthetic rows, which hold its splits)."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry, Series
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.fixture_lake_helpers import fixture_records, registry
from tests.nhsn_ar_helpers import DS as NHSN_AR
from tests.nhsn_ar_helpers import ROWS as NHSN_AR_ROWS

REG = registry()
SOURCES = [
    ds.id
    for ds in REG
    if any(s.measure in published.PUBLISHED for s in ds.semantic.series) and fixture_records(ds.id)
]


def _asks(eng: Engine, ds: Dataset, s: Series, dim: str) -> tuple[str, int, str, str] | None:
    """A place, year and two groups of dim to ask about (None: the series has no rows to ask about). Where the series' own read holds two groups of dim, two it
    holds together for one place and period (None if it never does). Where it holds one at most (a split it pins,
    or one the fixture doesn't fill), the group the table holds and a second, which must be answered or said to be
    unavailable, never called unpublished."""
    by = [d for d in (s.location_dimension, s.time_dimension) if d]
    out = eng.query_metric(ds.id, _reader(ds, s, dim), filters=dict(s.filters), group_by=[*by, dim])
    # The "all" row is everyone together, never one of the groups to compare.
    groups: dict[tuple[Any, ...], set[str]] = defaultdict(set)
    for row in out["rows"]:
        groups[tuple(row[: len(by)])] |= _not_all([row[len(by)]])
    read = set().union(*groups.values())
    table = sorted(_not_all(eng.distinct_values(ds.id, ds.semantic.dimension(dim).column)) | {"Second group"})
    # A series with no rows has nothing published to ask about.
    for key, found in sorted(groups.items(), key=str):
        year = _year(ds, s, key[-1])
        # A week dated in January that counts in the MMWR year before is read by neither year asked
        # (compare_rates filters the date's year, then keeps the MMWR year), so another period is asked.
        if year is None or str(year) not in str(key[-1]):
            continue
        pair = sorted(found)[:2] if len(read) > 1 else [*(found or table)][:1] + ["Second group"]
        if len(pair) == 2 and pair[0] != pair[1]:
            place = str(key[0]) if s.location_dimension else _area(ds, s)
            return place, year, pair[0], pair[1]
    return None


def _reader(ds: Dataset, s: Series, dim: str) -> str:
    """The metric compare_rates reads these groups with: a breakdown's own, else the series' for its groups."""
    split = next((b for b in ds.semantic.breakdowns if b.dimension == dim and b.applies_to(s)), None)
    return split.metrics.get(s.metric, s.metric) if split else s.group_metric or s.metric


def _area(ds: Dataset, s: Series) -> str:
    """What to ask for a series with one figure for its whole area: that area, or words that name no other place."""
    return s.place_is or ("United States" if list(ds.entry.geography) == ["nation"] else "all sites")


def _year(ds: Dataset, s: Series, value: Any) -> int | None:
    """The year compare_rates files a period under (a week's is its MMWR year), if it reads as one."""
    dim = ds.semantic.dimension(s.time_dimension)
    return published.period(value, dim.grain, dim.week_ends).calendar_year


_PIN = re.compile(r"(?:lower\()?(\w+)\)? = '([^']*)'")


_TEMPLATES = 3  # rows copied for each distinct read: enough for a few places and periods, and quick to load


def _filled(ds: Dataset, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows, and a few copied to hold what each published series reads (its own and its metric's equality
    filters), so a fixture that leaves a series empty still has something to ask it about."""
    reads: dict[tuple[tuple[str, str], ...], None] = {}
    for s in ds.semantic.series:
        if s.measure not in published.PUBLISHED:
            continue
        pins = dict(m.groups() for f in ds.semantic.metric(s.metric).filters if (m := _PIN.fullmatch(f)))
        for dim, value in s.filters.items():
            pins[ds.semantic.dimension(dim).column] = str(value[0] if isinstance(value, list) else value)
        reads[tuple(sorted((ds.contract.column(c).source_field, v) for c, v in pins.items()))] = None
    copies = [{**row, **{k: v for k, v in pins if k in row}} for pins in reads for row in rows[:_TEMPLATES]]
    return rows + copies


def _with_second_groups(ds: Dataset, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows, and beside each a copy under a second label of every split, so the table holds two groups of each
    wherever the fixture holds one. A column a series reads its place or period from is never relabelled."""
    keyed = {d for s in ds.semantic.series for d in (s.location_dimension, s.time_dimension) if d}
    taken = {ds.semantic.dimension(d).column for d in keyed}
    columns = {d.column for d in ds.semantic.dimensions if d.type == "categorical" and d.column not in taken}
    fields = [ds.contract.column(c).source_field for c in sorted(columns)]
    # A label no word matcher reads as the first one.
    return rows + [{**row, field: "Second group"} for field in fields for row in rows if row.get(field)]


def _past_the_year_end(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows dated 3 January moved a week on: MMWR counts that date in the year before (see _asks)."""
    later = {"2026-01-03": "2026-01-10", "1/3/2026": "1/10/2026", "01/03/2026": "01/10/2026"}

    def moved(value: Any) -> Any:
        if isinstance(value, str):
            for early, week_on in later.items():
                if value.startswith(early):
                    return week_on + value[len(early) :]
        return value

    return [{k: moved(v) for k, v in row.items()} for row in rows]


def _held_copy(tmp_path: Path, source_id: str, rows: list[dict[str, Any]]) -> tuple[Engine, Registry]:
    """An engine over a lake holding these rows, the source read as one held here whatever its tier: what a split
    offers doesn't depend on where the rows are kept."""
    ds = REG.get(source_id)
    licence = ds.entry.licence.model_copy(update={"redistribution": True})
    entry = ds.entry.model_copy(update={"tier": "public", "licence": licence, "private_store": False})
    held = replace(ds, entry=entry)
    reg = replace(REG, datasets={**REG.datasets, source_id: held})
    part = tmp_path / f"{source_id}.ndjson"
    write_ndjson(part, rows)
    fetched = raw_fetch(f"https://data.cdc.gov/resource/{source_id}.json", rows)
    build_snapshot(tmp_path / "held", held, [fetched], [part])
    return Engine(registry=reg, lake=tmp_path / "held", hub=None, fetch_at_run_time=False), reg


def _dimensions(ds: Dataset, s: Series) -> list[str]:
    taken = (s.location_dimension, s.time_dimension, *s.filters)
    return [d.name for d in ds.semantic.dimensions if d.type == "categorical" and d.name not in taken]


def _unpublished(
    reg: Registry, eng: Engine, ds: Dataset, s: Series, dim: str, location: str, year: int, a: str, b: str
) -> bool:
    out = analysis.compare_rates(
        reg, eng, condition=s.condition, location=location, year=year, group_by=dim, group=a, other_group=b,
        source_id=ds.id, fmt="json",
    )  # fmt: skip
    return "No published figures" in str(out)


def _not_all(values: list[Any]) -> set[str]:
    return {str(v) for v in values if v is not None and not str(v).casefold().startswith("all")}


@pytest.mark.parametrize("source_id", SOURCES)
def test_two_groups_the_table_holds_are_never_called_unpublished(tmp_path: Path, source_id: str) -> None:
    ds = REG.get(source_id)
    rows = NHSN_AR_ROWS if source_id == NHSN_AR else fixture_records(source_id)
    eng, reg = _held_copy(tmp_path, source_id, _with_second_groups(ds, _filled(ds, _past_the_year_end(rows))))
    series = [s for s in ds.semantic.series if s.measure in published.PUBLISHED and not s.limit_of]
    splits = [(s, dim) for s in series for dim in _dimensions(ds, s)]
    asked = [(s, dim, *found) for s, dim in splits if (found := _asks(eng, ds, s, dim)) is not None]
    assert asked or not splits, "this source has splits and none was asked about"
    assert not [(s.label, dim, *ask) for s, dim, *ask in asked if _unpublished(reg, eng, ds, s, dim, *ask)]
