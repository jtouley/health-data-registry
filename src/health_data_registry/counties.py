"""Counties, read from the county list a source's contract declares, never from a table written here.

A source whose place column holds five-digit county FIPS codes (CDC's Lyme disease county table) declares, on that
column, the source that names its counties (customProperty countyReference: {dataset: census_county_pop}); that
source's contract declares how a county row is keyed and named (its own countyReference: the rows that are
counties, the state and county code columns that make the five-digit code, and the county and state name
columns). The join is on the exact code only: a code with no county row there (a CDC marker such as 'Suppressed',
or a county that no longer exists) has no name and no population, never a guessed one.

A county a clinician names ("Wayne County, Michigan", "Wayne County, MI", "26163") is read the same way: its state
from the place reference contract (geo.containing_state), then the county among that state's rows by the Census
name, with or without the word the Census writes after it ("County", "Parish", "Borough").
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from health_data_registry import geo
from health_data_registry.registry import Dataset, Registry

PROPERTY = "countyReference"
_FIPS5 = re.compile(r"\d{5}")


@dataclass(frozen=True)
class Reference:
    """How the county source keys and names its county rows (its contract's countyReference)."""

    dataset: Dataset
    rows: str  # the predicate that picks the county rows, e.g. sumlev = '050'
    state_code: str
    county_code: str
    county_name: str
    state_name: str


@dataclass(frozen=True)
class County:
    fips: str  # five digits: state and county
    name: str  # "Wayne County, Michigan", as the county source names it
    population: Mapping[int, float | None] = field(default_factory=dict)  # year -> July 1 estimate


def _prop(items: Any, name: str) -> Any:
    for cp in items or []:
        if isinstance(cp, Mapping) and cp.get("property") == name:
            return cp.get("value")
    return None


def _column_props(ds: Dataset, column: str) -> Any:
    for table in ds.contract.raw.get("schema") or []:
        for p in table.get("properties") or []:
            if p.get("name") == column:
                return p.get("customProperties")
    return None


def reference(registry: Registry, ds: Dataset, column: str) -> Reference | None:
    """The county source a FIPS column declares it joins to, with that source's own declaration of its county
    rows; None when the column declares none. Both declarations must be there: one side alone is refused by
    validate (registry.check_county_references)."""
    decl = _prop(_column_props(ds, column), PROPERTY)
    if not isinstance(decl, Mapping) or decl.get("dataset") not in registry.datasets:
        return None
    ref = registry.get(str(decl["dataset"]))
    own = _prop(ref.contract.raw.get("customProperties"), PROPERTY)
    if not isinstance(own, Mapping):
        return None
    code, name = own.get("code") or [], own.get("name") or []
    return Reference(ref, str(own.get("rows") or ""), str(code[0]), str(code[1]), str(name[0]), str(name[1]))


def population_reference(registry: Registry) -> Reference | None:
    """The county source the population series read (the first population source that declares county rows)."""
    for ds in registry:
        own = _prop(ds.contract.raw.get("customProperties"), PROPERTY)
        if isinstance(own, Mapping) and any(s.measure == "population" for s in ds.semantic.series):
            code, name = own.get("code") or [], own.get("name") or []
            return Reference(
                ds, str(own.get("rows") or ""), str(code[0]), str(code[1]), str(name[0]), str(name[1])
            )
    return None


def _metric(ref: Reference) -> str:
    """The county source's own metric for its county rows: the one whose filter is the declared county rows."""
    want = " ".join(ref.rows.split())
    for m in ref.dataset.semantic.metrics:
        if [" ".join(str(f).split()) for f in (m.filters or [])] == [want]:
            return m.name
    raise LookupError(f"{ref.dataset.id} has no metric for its county rows ({ref.rows})")


def _dim(ref: Reference, column: str) -> str:
    return next(d.name for d in ref.dataset.semantic.dimensions if d.column == column)


def _short(name: str) -> str:
    """A county name without the word the Census writes after it: 'Wayne County' -> 'wayne'."""
    words = name.lower().replace(".", "").split()
    return (
        " ".join(words[:-1])
        if len(words) > 1 and words[-1] in {"county", "parish", "borough", "census"}
        else " ".join(words)
    )


def _read(engine: Any, ref: Reference, filters: Mapping[str, Any]) -> list[County]:
    out = engine.query_metric(
        ref.dataset.id,
        _metric(ref),
        filters=filters,
        group_by=[_dim(ref, c) for c in (ref.state_code, ref.county_code, ref.county_name, ref.state_name)]
        + [next(d.name for d in ref.dataset.semantic.dimensions if d.type == "time")],
    )
    by: dict[str, tuple[str, dict[int, float | None]]] = {}
    for st, co, cname, sname, year, value, *_ in out["rows"]:
        fips = f"{str(st).zfill(2)}{str(co).zfill(3)}"
        by.setdefault(fips, (f"{cname}, {sname}", {}))[1][int(year)] = None if value is None else float(value)
    return [County(f, n, p) for f, (n, p) in sorted(by.items())]


def _county_words(text: str, state: geo.Place) -> str:
    """The county part of a place written with its state ("Wayne County, Michigan", "Wayne County MI")."""
    parts = [p.strip() for p in str(text).split(",") if p.strip()]
    if len(parts) > 1:
        return " ".join(parts[:-1])
    words = str(text).split()
    for n in (3, 2, 1):
        if len(words) > n and geo.place(" ".join(words[-n:])) == state:
            return " ".join(words[:-n])
    return str(text)


def resolve(engine: Any, ref: Reference, asked: Sequence[str]) -> dict[str, County]:
    """The counties among the places asked, by the county source's own rows: asked text -> County. A place that
    names no county of a state (a state, a city, a county the source has no row for, one name that matches two
    counties) is left out, for the other place rules to answer."""
    found: dict[str, County] = {}
    by_state: dict[geo.Place, list[str]] = {}
    for text in asked:
        code = str(text).strip()
        if _FIPS5.fullmatch(code):
            st = next((p for p in geo.places() if p.fips == code[:2]), None)
        else:
            st = geo.containing_state(text)
        if st is not None:
            by_state.setdefault(st, []).append(text)
    for state, texts in by_state.items():
        rows = _read(engine, ref, {_dim(ref, ref.state_name): state.name})
        for text in texts:
            code = str(text).strip()
            if _FIPS5.fullmatch(code):
                hit = [c for c in rows if c.fips == code]
            else:
                key = " ".join(_county_words(text, state).lower().replace(".", "").split())
                hit = [c for c in rows if c.name.split(",")[0].lower().replace(".", "") == key]
                hit = hit or [c for c in rows if _short(c.name.split(",")[0]) == _short(key)]
            if len(hit) == 1:
                found[text] = hit[0]
    return found
