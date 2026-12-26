"""Groups a publisher splits its own figures by, read from its own rows (#1272): compare_rates, get_series and
get_trend with group_by and group.

A table that repeats each figure at an "all" label of every split (the semantic model's all_value) holds one group's
figure at that group, with every other split at its "all" label. Where the publisher prints a split only inside
another (a hospital unit only within one infection type), each such setting is read on its own and named; nothing
is added or averaged across them. Sex, age group and race and ethnicity breakdowns are read as get_series reads
them (tools.with_breakdowns)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Dimension, Registry, Series
from health_data_registry.tools import BREAKDOWN_KIND, with_breakdowns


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
    """The groups of dimension d the metric's rows hold under these filters, the "all" label left out."""
    where = {
        ds.semantic.dimension(k).column: str(v)
        for k, v in filters.items()
        if k != d.name and not isinstance(v, list)
    }
    values = engine.distinct_values(ds.id, d.column, where, metric=metric)
    return [str(v) for v in values if str(v) != d.all_value]


def comparable(engine: Engine, ds: Dataset, s: Series, d: Dimension) -> bool:
    """Whether the series' own read holds two groups of d to set side by side."""
    return len(held(engine, ds, s.group_metric or s.metric, d, dict(s.filters))) > 1


def not_available(ds: Dataset, s: Series, group_by: str) -> str:
    return (
        f"'{s.label}' ({ds.id}): {group_by.replace('_', ' ')} isn't available as a group through this tool. What to "
        "do next: describe_dataset lists the source's groups, and query_sql reads the table's own rows."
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
    seen = reader.seen
    named = " and ".join(f"'{g}'" for g in asked)
    listed = ", ".join(f"'{v}'" for v in seen) or "none"
    return [], (
        f"'{s.label}' ({ds.id}): {named} {'are' if len(asked) > 1 else 'is'} not among the publisher's groups by "
        f"{words(d)} that this tool can read together. The ones it holds: {listed}."
    )


def _group(s: Series, d: Dimension, filters: dict[str, Any], value: str, within: str) -> Series:
    label = f"{s.label}, {words(d)}: {value}" + (f", {within}" if within else "")
    return s.model_copy(
        update={
            "metric": s.group_metric,
            "filters": {**filters, d.name: value},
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
    """The matched series read for one group, with the notes on those left out (get_series, get_trend)."""
    out: list[tuple[Dataset, Series]] = []
    notes: list[str] = []
    for ds, s in matches:
        if kind := _breakdown_kind(ds, s, group_by):
            bound, said, _ = with_breakdowns(registry, engine, [(ds, s)], {kind: group}, tool)
            out += bound
            notes += said
        elif d := split_at_all(ds, s, group_by):
            settings, why = bind(engine, ds, s, d, [group])
            out += [(ds, x.series[0]) for x in settings]
            notes += [*within_note(ds, d, settings), *([why] if why else [])]
        elif (plain := _plain(engine, ds, s, group_by, group)) is not None:
            out.append((ds, plain))
        else:
            notes.append(not_available(ds, s, group_by))
    return out, notes


def _plain(engine: Engine, ds: Dataset, s: Series, group_by: str, group: str) -> Series | None:
    """A split the series' own metric leaves open: its rows for the group asked, as the publisher labels it."""
    d = dimension_named(ds, s, group_by)
    if d is None or d.name in s.filters:
        return None
    values = {v.casefold(): v for v in held(engine, ds, s.metric, d, dict(s.filters))}
    value = values.get(group.strip().casefold())
    if value is None:
        return None
    return s.model_copy(
        update={"filters": {**s.filters, d.name: value}, "label": f"{s.label}, {words(d)}: {value}"}
    )
