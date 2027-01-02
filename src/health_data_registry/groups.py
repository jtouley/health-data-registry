"""Groups a publisher splits its own figures by, read from its own rows (#1272): compare_rates, get_series and
get_trend with group_by and group.

A table that repeats each figure at an "all" label of every split (the semantic model's all_value) holds one group's
figure at that group, with every other split at its "all" label. Where the publisher prints a split only inside
another (a hospital unit only within one infection type), each such setting is read on its own and named; nothing
is added or averaged across them. Sex, age group and race and ethnicity breakdowns are read as get_series reads
them (tools.with_breakdowns)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import duckdb

from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Dataset, Dimension, Registry, Series
from health_data_registry.tools import BREAKDOWN_KIND, failure_note, with_breakdowns


def words(d: Dimension) -> str:
    return d.words or d.name.replace("_", " ")


def dimension_named(ds: Dataset, s: Series, group_by: str) -> Dimension | None:
    """The categorical dimension group_by names, never the series' place or period."""
    taken = (s.location_dimension, s.time_dimension, s.week_dimension, s.age_dimension)
    return next(
        (
            d
            for d in ds.semantic.dimensions
            if d.name == group_by and d.type == "categorical" and d.name not in taken
        ),
        None,
    )


def split_at_all(ds: Dataset, s: Series, group_by: str) -> Dimension | None:
    """The dimension whose groups are read through the series' group_metric, the others at their "all" labels."""
    d = dimension_named(ds, s, group_by)
    if d is None or d.all_value is None or s.group_metric is None or d.name in s.filters:
        return None
    return d


def held(engine: Engine, ds: Dataset, metric: str, d: Dimension, filters: dict[str, Any]) -> list[str]:
    """The groups of dimension d the metric's rows hold under these filters (a filter's list: any of its values),
    the "all" label left out."""
    wheres: list[dict[str, str]] = [{}]
    for k, v in filters.items():
        if k != d.name:
            column = ds.semantic.dimension(k).column
            options = v if isinstance(v, list) else [v]
            wheres = [{**w, column: str(o)} for w in wheres for o in options]
    values = dict.fromkeys(
        str(v) for w in wheres for v in engine.distinct_values(ds.id, d.column, w, metric=metric)
    )
    return [v for v in values if v != d.all_value]


def comparable(engine: Engine, ds: Dataset, s: Series, d: Dimension) -> bool:
    """Whether the series' own read holds two groups of d to set side by side."""
    return len(held(engine, ds, s.group_metric or s.metric, d, dict(s.filters))) > 1


def not_available(ds: Dataset, s: Series, group_by: str) -> str:
    return (
        f"'{s.label}', {s.measure} ({ds.id}): {group_by.replace('_', ' ')} isn't available as a group through "
        "this tool. What to do next: describe_dataset lists the source's groups, and query_sql reads the table's "
        "own rows."
    )


@dataclass(frozen=True)
class Setting:
    """The series for each group asked, all read under one setting; within names it ('' for the table as a whole)."""

    series: list[Series]
    within: str


@dataclass(frozen=True)
class _Reader:
    """Reads the groups asked of d from the series' group_metric, every other split at its "all" label (base)."""

    engine: Engine
    ds: Dataset
    s: Series
    d: Dimension
    asked: Sequence[str]
    base: dict[str, Any]
    seen: dict[str, None]  # every group of d read, in the order met

    def setting(self, pinned: dict[str, str], within: str) -> Setting | None:
        """The series for the groups asked under one setting, or None when it doesn't print them all."""
        filters = {**self.base, **pinned}
        here = held(self.engine, self.ds, str(self.s.group_metric), self.d, filters)
        self.seen.update(dict.fromkeys(here))
        by_words = {v.casefold(): v for v in here}
        found = [by_words.get(g.strip().casefold()) for g in self.asked]
        if not all(found):
            return None
        return Setting([_group(self.s, self.d, filters, str(v), within) for v in found], within)

    def inside(self, margins: dict[str, str]) -> list[Setting]:
        """One other split set to each of its groups in turn: every setting that prints the groups asked."""
        out = []
        for other in self.ds.semantic.dimensions:
            if other.name not in margins:
                continue
            rest = {k: v for k, v in self.base.items() if k != other.name}
            for value in held(self.engine, self.ds, str(self.s.group_metric), other, rest):
                if got := self.setting({other.name: value}, f"within {words(other)} {value}"):
                    out.append(got)
        return out


def bind(
    engine: Engine, ds: Dataset, s: Series, d: Dimension, asked: Sequence[str]
) -> tuple[list[Setting], str]:
    """The groups asked of d, under every setting in which the publisher prints all of them: ([settings], "") or
    ([], why not). The table as a whole comes first; where it doesn't print them, one other split is set to each
    of its groups in turn."""
    margins = {
        x.name: x.all_value
        for x in ds.semantic.dimensions
        if x.all_value is not None and x.name != d.name and x.name not in s.filters
    }
    reader = _Reader(engine, ds, s, d, asked, {**s.filters, **margins}, {})
    whole = reader.setting({}, "")
    found = [whole] if whole else reader.inside(margins)
    if found:
        return found, ""
    return [], _why_not(ds, s, d, asked, reader.seen)


def _why_not(ds: Dataset, s: Series, d: Dimension, asked: Sequence[str], seen: Iterable[str]) -> str:
    """Why no setting prints every group asked, naming only the ones the publisher's rows don't hold."""
    held_words = {v.casefold() for v in seen}
    missing = [g for g in asked if g.strip().casefold() not in held_words]
    listed = ", ".join(f"'{v}'" for v in seen) or "none"
    lead = f"'{s.label}' ({ds.id}):"
    if d.all_value is not None and any(g.strip().casefold() == d.all_value.casefold() for g in missing):
        return f"{lead} '{d.all_value}' is every group together, not one group. The groups by {words(d)}: {listed}."
    if not missing:
        named = " and ".join(f"'{g}'" for g in asked)
        return f"{lead} the publisher never prints {named} under the same setting, so they aren't compared."
    named = " and ".join(f"'{g}'" for g in missing)
    return (
        f"{lead} {named} {'are' if len(missing) > 1 else 'is'} not among the publisher's groups by {words(d)}. "
        f"The ones it holds: {listed}."
    )


def _group(s: Series, d: Dimension, filters: dict[str, Any], value: str, within: str) -> Series:
    label = f"{s.label}, {words(d)}: {value}" + (f", {within}" if within else "")
    return _one_group(s, str(s.group_metric), {**filters, d.name: value}, label)


def _one_group(s: Series, metric: str, filters: dict[str, Any], label: str) -> Series:
    """Series s narrowed to one group: its figure is no longer the all-groups one another table also prints, or
    the one the publisher age-adjusts."""
    return s.model_copy(
        update={
            "metric": metric,
            "filters": filters,
            "label": label,
            "group_metric": None,
            "publisher_age_adjusted": None,
            "same_figure_as": [],
        }
    )


def within_note(ds: Dataset, d: Dimension, settings: Sequence[Setting]) -> list[str]:
    """Said when a split is printed only inside another: each setting is its own figure."""
    inside = [x.within.removeprefix("within ") for x in settings if x.within]
    if not inside:
        return []
    return [
        f"{ds.id}: {ds.entry.agency} gives figures by {words(d)} only within another split, so each is shown "
        f"on its own ({'; '.join(inside)}). None of them is a figure for all of these together."
    ]


def _breakdown_kind(ds: Dataset, s: Series, group_by: str) -> str | None:
    """The breakdown kind group_by names, by its kind or by the dimension it alone splits."""
    kinds = [b.by for b in ds.semantic.breakdowns if group_by in (b.by, b.dimension) and b.applies_to(s)]
    if group_by in BREAKDOWN_KIND.values():
        return group_by if group_by in kinds else None
    return kinds[0] if len(kinds) == 1 else None


def of_group(
    registry: Registry,
    engine: Engine,
    matches: Sequence[tuple[Dataset, Series]],
    group_by: str,
    group: str,
    tool: str,
) -> tuple[list[tuple[Dataset, Series]], list[str]]:
    """The matched series read for one group, with the notes on those left out (get_series, get_trend). A source
    that can't be read just now is noted and the others still answer."""
    out: dict[tuple[str, str, str], tuple[Dataset, Series]] = {}
    notes: list[str] = []
    other_pins: list[
        str
    ] = []  # series that are each another group's own figure, said only if nothing matched
    for ds, s in matches:
        try:
            bound, said = _read_group(registry, engine, ds, s, group_by, group, tool)
        except (QueryRefused, duckdb.Error, OSError) as e:
            notes.append(failure_note(ds, e))
            continue
        d = dimension_named(ds, s, group_by)
        if not bound and d is not None and d.name in s.filters:
            other_pins += said
        else:
            notes += said
        for x in bound:
            out.setdefault((ds.id, x.metric, repr(sorted(x.filters.items()))), (ds, x))
    return list(out.values()), list(dict.fromkeys(notes if out else [*notes, *other_pins]))


def _read_group(
    registry: Registry, engine: Engine, ds: Dataset, s: Series, group_by: str, group: str, tool: str
) -> tuple[list[Series], list[str]]:
    """One series read for one group: (the series to read, the notes)."""
    if kind := _breakdown_kind(ds, s, group_by):
        bound, said, _ = with_breakdowns(registry, engine, [(ds, s)], {kind: group}, tool)
        return [x for _, x in bound], said
    if d := split_at_all(ds, s, group_by):
        settings, why = bind(engine, ds, s, d, [group])
        return [x.series[0] for x in settings], [*within_note(ds, d, settings), *([why] if why else [])]
    if (plain := _plain(engine, ds, s, group_by, group)) is not None:
        return [plain], []
    return [], [not_available(ds, s, group_by)]


def _plain(engine: Engine, ds: Dataset, s: Series, group_by: str, group: str) -> Series | None:
    """A split with no "all" label: the series itself when it is that group's own figure, else the rows for the
    group asked, as the publisher labels it, of the metric that reads its groups."""
    d = dimension_named(ds, s, group_by)
    if d is None:
        return None
    asked = group.strip().casefold()
    if d.name in s.filters:
        return s if str(s.filters[d.name]).casefold() == asked else None
    metric = s.group_metric or s.metric
    values = {v.casefold(): v for v in held(engine, ds, metric, d, dict(s.filters))}
    value = values.get(asked)
    if value is None:
        return None
    return _one_group(s, metric, {**s.filters, d.name: value}, f"{s.label}, {words(d)}: {value}")
