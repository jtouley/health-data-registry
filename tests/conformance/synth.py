"""Synthetic publisher records for every dataset, built only from its contract, semantic model and catalog entry.

Nothing here names a source. Every value a row holds comes from a declaration: the contract's documented values
(enum, examples), the literals in the semantic model's series and metric filters and the contract's totalRows,
the catalog's condition labels and geography levels, a staging extension's own config. Where nothing documents a
value, a made-up value that says so (``"<column> (synthetic)"``) is used. The numbers are made up (hard rule 5).

The layout of the fixture:

- base rows: for every series (named, and generic bound to each catalog label) and every metric no series reads,
  one row per base place and base period, with the series' and metric's pins applied. Base places are a US state
  and every national or all-areas label the declarations name; base periods are three consecutive periods.
- variant rows: for every categorical dimension and every value it is documented to take, a copy of the first
  base row with that one value changed, at a period of its own, so it never shares an answer row with another
  row (an "as published" figure read twice would be refused, rightly).
- flag rows: for every flag column, one row per declared code (or one row with a documented value when no code
  list is declared), with the flagged number left empty, each at a period of its own.

Every number is unique in the fixture (``Row.value``), so a test can tell exactly which published row came back.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from datetime import date, timedelta
from typing import Any

import duckdb

from health_data_registry import geo
from health_data_registry.registry import Column, Dataset, Registry, Series

SYNTHETIC = "(synthetic)"
NUMERIC = ("INT", "BIGINT", "INTEGER", "SMALLINT", "DOUBLE", "FLOAT", "DECIMAL", "REAL", "NUMERIC", "HUGEINT")
# Inside the population file's years, so a crude rate can be worked out; three complete years before the latest.
BASE_YEARS = (2021, 2022, 2023, 2024)
LAST_WEEK = 52  # a week number inside a year, for a second time column

# One way of writing a place of each catalog geography level, as a clinician asks for it. A level the catalog adds
# later and this map lacks fails the conformance test that lists the levels (test_every_level_has_a_question_place).
QUESTION_PLACES: Mapping[str, str] = {
    "nation": "United States",
    "state": "Michigan",
    "county": "Wayne County, Michigan",
    "city": "Detroit",
    "region": "East North Central",
    "country": "Brazil",
    "who_region": "Americas",
    "world": "World",
}


def is_numeric(col: Column) -> bool:
    return col.physical_type.upper().startswith(NUMERIC)


def _literals(text: str) -> list[str]:
    return re.findall(r"'((?:[^']|'')*)'", text)


@dataclass(frozen=True)
class Pin:
    """What one metric or series filter asks of a column: one of `values`, anything but `not_values`, or empty."""

    column: str
    values: tuple[Any, ...] = ()
    not_values: tuple[Any, ...] = ()
    is_null: bool = False


_EQ = re.compile(r"^\s*(?:(lower|upper)\()?\s*(\w+)\s*\)?\s*(=|<>|!=)\s*'((?:[^']|'')*)'\s*$", re.I)
_IN = re.compile(r"^\s*(?:(lower|upper)\()?\s*(\w+)\s*\)?\s+(NOT\s+)?IN\s*\((.*)\)\s*$", re.I)
_NULL = re.compile(r"^\s*(\w+)\s+IS\s+(NOT\s+)?NULL\s*$", re.I)


def parse_filter(sql: str) -> list[Pin]:
    """The pins a metric filter (one SQL predicate from the semantic model) puts on columns. A predicate this can't
    read (NOT (...), OR) pins nothing: the rows are built from the other filters, and a test that then finds no
    row says so."""
    if m := _EQ.match(sql):
        fn, col, op, val = m.groups()
        val = val.replace("''", "'")
        return (
            [
                Pin(
                    col,
                    values=(val,),
                )
            ]
            if op == "="
            else [Pin(col, not_values=(val,))]
        )
    if m := _IN.match(sql):
        fn, col, neg, body = m.groups()
        vals = tuple(v.replace("''", "'") for v in _literals(body))
        return [Pin(col, not_values=vals)] if neg else [Pin(col, values=vals)]
    if m := _NULL.match(sql):
        col, neg = m.groups()
        return [] if neg else [Pin(col, is_null=True)]
    return []


def _case_fold(pin_sql: str, column: str) -> str | None:
    m = re.match(rf"^\s*(lower|upper)\(\s*{re.escape(column)}\s*\)", pin_sql, re.I)
    return m.group(1).lower() if m else None


class Declared:
    """What one dataset's declarations say each column holds."""

    def __init__(self, ds: Dataset) -> None:
        self.ds = ds
        self.cols = {c.name: c for c in ds.contract.columns}
        self.dim_col = {d.name: d.column for d in ds.semantic.dimensions}
        self._values: dict[str, list[Any]] = {}
        for p in (ds.contract.raw.get("schema") or [{}])[0].get("properties") or []:
            vals = [x.get("value") if isinstance(x, Mapping) else x for x in p.get("enum") or []]
            vals += list(p.get("examples") or [])
            self._values[p["name"]] = [v for v in vals if v not in (None, "")]
        for s in self.all_series():
            for dim, v in s.filters.items():
                for x in v if isinstance(v, list) else [v]:
                    self._add(self.dim_col.get(dim, dim), x)
        for m in ds.semantic.metrics:
            for f in m.filters:
                for pin in parse_filter(f):
                    for v in (*pin.values, *pin.not_values):
                        self._add(pin.column, self._as_published(pin.column, v, f))
        if ds.contract.total_rows:
            for pin in self.total_pins():
                for v in pin.values:
                    self._add(pin.column, v)
        cond = ds.entry.conditions.dimension
        if cond:
            for label in ds.condition_labels:
                self._add(self.dim_col[cond], label)

    def _as_published(self, column: str, value: Any, sql: str) -> Any:
        """A filter written on lower(col) or upper(col) matches the documented spelling, when one is documented."""
        fold = _case_fold(sql, column)
        if fold is None:
            return value
        for v in self._values.get(column, []):
            if str(v).lower() == str(value).lower():
                return v
        return value

    def _add(self, column: str, value: Any) -> None:
        vals = self._values.setdefault(column, [])
        if value not in vals and value not in (None, ""):
            vals.append(value)

    def all_series(self) -> list[Series]:
        """The named series, and each generic template bound to the first catalog label and to each label a declared
        alias names: the bound copies of one template differ only in the label pinned, so these stand for all."""
        out = list(self.ds.semantic.series)
        dim = self.ds.entry.conditions.dimension
        if dim and self.ds.condition_labels:
            labels = dict.fromkeys(
                [self.ds.condition_labels[0], *(a.label for a in self.ds.entry.conditions.aliases)]
            )
            out += [g.bind(label, dim) for label in labels for g in self.ds.semantic.generic_series]
        return out

    def total_pins(self) -> list[Pin]:
        """The column = value parts of the contract's totalRows predicate (each OR or AND part read alone)."""
        text = self.ds.contract.total_rows or ""
        pins: list[Pin] = []
        for part in re.split(r"\bOR\b|\bAND\b", text, flags=re.I):
            pins += [p for p in parse_filter(part.strip().strip("()")) if p.values]
        return pins

    def values(self, column: str) -> list[Any]:
        """Every value the declarations document for this column (as published)."""
        return list(self._values.get(column, []))

    def total_values(self, column: str) -> set[Any]:
        return {v for p in self.total_pins() if p.column == column for v in p.values}

    def national_labels(self, column: str) -> list[Any]:
        """Labels of this location column that name the whole area: a value that is the nation in plain words, a
        value of the totalRows predicate, or a value a metric filter pins the column to (NNDSS's US RESIDENTS)."""
        out: list[Any] = []
        pinned = {
            v
            for m in self.ds.semantic.metrics
            for f in m.filters
            for p in parse_filter(f)
            if p.column == column
            for v in p.values
        }
        for v in self.values(column):
            p = geo.place(str(v))
            if (p is not None and p.level == "nation") or v in self.total_values(column) or v in pinned:
                out.append(v)
        return out

    def state_label(self, column: str) -> Any:
        """The documented label of a US state in this column (as written there), else the state's plain name."""
        for v in self.values(column):
            p = geo.place(str(v))
            if p is not None and p.level == "state":
                return v
        return QUESTION_PLACES["state"]


# ---------------------------------------------------------------------------------------------- periods


def _period_writer(examples: Sequence[Any], col: Column) -> Any:
    """A function year -> a period value written the way the column's documented values are written."""
    ex = str(examples[0]) if examples else ""
    if re.fullmatch(r"\d{4}-\d{2}", ex):  # a school year or season: 2023-24
        return lambda y: f"{y - 1}-{y % 100:02d}"
    if re.fullmatch(r"\d{4}-\d{4}", ex):  # an NHANES cycle: 2017-2018
        return lambda y: f"{y - 1}-{y}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", ex) or col.physical_type.upper().startswith(
        ("DATE", "TIMESTAMP")
    ):
        return saturday
    if is_numeric(col) or re.fullmatch(r"\d{4}", ex):
        return lambda y: y if is_numeric(col) else str(y)
    return saturday  # text with nothing documented: an ISO date (the commonest period text)


def saturday(year: int) -> str:
    """The first Saturday of a year (MMWR and most CDC weeks end on a Saturday), as an ISO date."""
    d = date(year, 1, 1)
    return (d + timedelta(days=(5 - d.weekday()) % 7)).isoformat()


@dataclass
class Row:
    """One synthetic row: column -> value (contract names), with the value every measure column takes."""

    cols: dict[str, Any]
    value: float
    kind: str  # base | variant | flag
    note: str = ""
    metrics: set[str] = field(default_factory=set)  # the metrics whose base rows this row is
    n: int = 0  # the row's number in a count column; value (1 + n / 1000) in any other numeric measure

    def shows_in(self, cell: Any) -> bool:
        """Whether a returned value is this row's own number (in either form)."""
        try:
            x = float(cell)
        except (TypeError, ValueError):
            return False
        return abs(x - self.value) < 1e-6 or abs(x - self.n) < 1e-6


@dataclass
class Fixture:
    ds: Dataset
    rows: list[Row] = field(default_factory=list)
    base_years: tuple[int, ...] = BASE_YEARS
    variant_of: dict[tuple[str, Any], Row] = field(default_factory=dict)  # (dimension, value) -> its row
    flag_rows: dict[tuple[str, str], Row] = field(default_factory=dict)  # (flag column, code) -> its row
    footnote_rows: dict[tuple[str, str], Row] = field(default_factory=dict)  # (column, symbol) -> its row

    def base_rows(self, metric: str | None = None) -> list[Row]:
        return [r for r in self.rows if r.kind == "base" and (metric is None or metric in r.metrics)]

    def records(self) -> list[dict[str, Any]]:
        """The rows as the publisher's records: source field -> text, every declared field present."""
        out: list[dict[str, Any]] = []
        for r in self.rows:
            rec: dict[str, Any] = {}
            for c in self.ds.contract.columns:
                v = r.cols.get(c.name)
                if c.source_field in rec and rec[c.source_field] not in (None, ""):
                    continue  # a flag sharing its number's field (inline codes): the code is already there
                rec[c.source_field] = None if v is None else str(v)
            out.append(rec)
        return out


class Builder:
    def __init__(self, ds: Dataset, base_years: Sequence[int] = BASE_YEARS) -> None:
        self.ds = ds
        self.d = Declared(ds)
        self.fx = Fixture(ds, base_years=tuple(base_years))
        self._next_value = itertools.count(101)
        self._next_year = itertools.count(1901)
        self._seen: dict[tuple[tuple[str, str], ...], Row] = {}
        self.time_cols = [d.column for d in ds.semantic.dimensions if d.type == "time"]

    # -- values

    def any_value(self, col: Column) -> Any:
        """A value of the column's type when nothing documents one: true for a boolean (a set flag)."""
        if col.physical_type.upper().startswith("BOOL"):
            return True
        return 1 if is_numeric(col) else f"{col.name} {SYNTHETIC}"

    def default(self, col: Column) -> Any:
        vals = self.d.values(col.name)
        totals = self.d.total_values(col.name)
        plain = [v for v in vals if v not in totals]
        if plain or vals:
            return (plain or vals)[0]
        if is_numeric(col):
            return 1
        return f"{col.name} {SYNTHETIC}"

    def period(self, column: str, year: int) -> Any:
        col = self.d.cols[column]
        return _period_writer(self.d.values(column), col)(year)

    def measure_cols(self) -> list[Column]:
        names = {m.column for m in self.ds.semantic.measures}
        return [c for c in self.ds.contract.columns if c.name in names and c.flag_for is None]

    # -- rows

    def add(
        self,
        cols: Mapping[str, Any],
        kind: str,
        note: str = "",
        value_override: dict[str, Any] | None = None,
        metric: str | None = None,
        total: bool = False,
    ) -> Row | None:
        """A new row, or None when a row with these columns exists (it then also counts for `metric`)."""
        measure_names = {c.name for c in self.measure_cols()}
        full = dict(cols)
        for c in self.ds.contract.columns:
            if c.name not in full and c.name not in measure_names:
                full[c.name] = None if c.flag_for else self.default(c)
        if not total:
            self.not_a_total(full, set(cols))
        if value_override:
            full.update({k: v for k, v in value_override.items() if k not in measure_names})
        key = tuple(sorted((k, str(v)) for k, v in full.items() if k not in measure_names))
        if key in self._seen:
            if metric:
                self._seen[key].metrics.add(metric)
            return None
        n = next(self._next_value)
        value = round(1 + n / 1000, 3)  # unique, and inside any percent's 0-100
        bounds = {m.column: m.kind for m in self.ds.semantic.measures}
        for c in self.measure_cols():
            if c.name in full:
                continue
            mkind = bounds.get(c.name)
            v = value - 0.5 if mkind == "lower_bound" else value + 0.5 if mkind == "upper_bound" else value
            full[c.name] = n if "INT" in c.physical_type.upper() else v
        if value_override:
            full.update(value_override)
        row = Row(full, value, kind, note, metrics={metric} if metric else set(), n=n)
        self._seen[key] = row
        self.fx.rows.append(row)
        return row

    def is_total(self, cols: Mapping[str, Any]) -> bool:
        """Whether a row meets the contract's totalRows predicate (run in DuckDB on the row, every value as text)."""
        pred = self.ds.contract.total_rows
        if not pred:
            return False
        names = [c for c in cols if re.search(rf"\b{re.escape(c)}\b", pred)]
        if not names:
            return False
        select = ", ".join(f"CAST(? AS VARCHAR) AS {c}" for c in names)
        args = [None if cols[c] is None else str(cols[c]) for c in names]
        got = duckdb.execute(f"SELECT ({pred}) FROM (SELECT {select})", args).fetchone()
        return bool(got and got[0])

    def not_a_total(self, full: dict[str, Any], fixed: set[str]) -> None:
        """Change a column the row was not given (a default) until the row is not a total row, so a series that
        leaves total rows out still reads it: empty first, then each documented value."""
        pred = self.ds.contract.total_rows or ""
        for c in [c for c in full if c not in fixed and re.search(rf"\b{re.escape(c)}\b", pred)]:
            if not self.is_total(full):
                return
            for candidate in [None, *self.d.values(c)]:
                if self.d.cols[c].required and candidate is None:
                    continue
                full[c] = candidate
                if not self.is_total(full):
                    return

    def pins_for(self, s: Series) -> dict[str, Any]:
        """Column -> value: the series' own filters, then its metric's."""
        out: dict[str, Any] = {}
        metric = self.ds.semantic.metric(s.metric)
        for f in metric.filters:
            for pin in parse_filter(f):
                out[pin.column] = self._pin_value(pin, f)
        for dim, v in s.filters.items():
            out[self.d.dim_col.get(dim, dim)] = v[0] if isinstance(v, list) else v
        return out

    def _pin_value(self, pin: Pin, sql: str) -> Any:
        if pin.is_null:
            return None
        if pin.values:
            return self.d._as_published(pin.column, pin.values[0], sql)
        others = [v for v in self.d.values(pin.column) if v not in pin.not_values]
        return others[0] if others else f"{pin.column} {SYNTHETIC}"

    def places(self, s: Series) -> list[Any]:
        if s.location_dimension is None:
            return [None]
        col = self.d.dim_col[s.location_dimension]
        return [self.d.state_label(col), *self.d.national_labels(col)]

    def time_values(self, s: Series, year: int) -> dict[str, Any]:
        """The period columns of one base row: the series' own period, and any other time column (a week inside
        the year) at its last value, as a year-end row is published."""
        tcol = self.d.dim_col[s.time_dimension]
        out = {tcol: self.period(tcol, year)}
        for c in self.time_cols:
            if c != tcol:
                out[c] = LAST_WEEK if is_numeric(self.d.cols[c]) else self.period(c, year)
        return out

    def base(self) -> None:
        series = self.d.all_series()
        covered = {s.metric for s in series}
        lead = series[0] if series else None
        for m in self.ds.semantic.metrics:
            if m.name not in covered and lead is not None:
                series.append(lead.model_copy(update={"metric": m.name, "filters": {}}))
        if (
            not series and self.ds.semantic.metrics
        ):  # metrics no series reads: one row of declared defaults each
            for m in self.ds.semantic.metrics:
                pins = {p.column: self._pin_value(p, f) for f in m.filters for p in parse_filter(f)}
                cols = {**pins, **{c: self.period(c, self.fx.base_years[-1]) for c in self.time_cols}}
                self.add(cols, "base", f"(no series) / {m.name}", metric=m.name)
        for s in series:
            pins = self.pins_for(s)
            loc_col = self.d.dim_col.get(s.location_dimension or "", None)
            for place in self.places(s):
                for y in self.fx.base_years:
                    cols = {**pins, **self.time_values(s, y)}
                    if loc_col is not None:
                        cols[loc_col] = place
                    national = place is not None and place in self.d.national_labels(loc_col or "")
                    self.add(cols, "base", f"{s.label} / {s.metric}", metric=s.metric, total=national)

    def first_base(self) -> Row:
        return next(r for r in self.fx.rows if r.kind == "base")

    def own_period(self, cols: dict[str, Any]) -> dict[str, Any]:
        y = next(self._next_year)
        out = dict(cols)
        for c in self.time_cols:
            out[c] = (
                self.period(c, y) if c == self.time_cols[0] or not is_numeric(self.d.cols[c]) else LAST_WEEK
            )
        return out

    def carried(self, start: Mapping[str, Any]) -> dict[str, Any]:
        """A base row's columns but its numbers and flags: what a variant, flag or footnote row starts from."""
        measure_cols = {c.name for c in self.measure_cols()}
        return {k: v for k, v in start.items() if k not in measure_cols and not self.d.cols[k].flag_for}

    def variants(self) -> None:
        start = self.first_base().cols
        measure_cols = {c.name for c in self.measure_cols()}
        for dim in self.ds.semantic.dimensions:
            if dim.type != "categorical" or dim.name == self.ds.entry.conditions.dimension:
                continue  # each condition label is its own series, read by the series cases
            col = dim.column
            vals = self.d.values(col) or [f"{col} {SYNTHETIC}"]
            if col in measure_cols:
                continue
            for v in vals:
                cols = {
                    k: v2 for k, v2 in start.items() if k not in measure_cols and not self.d.cols[k].flag_for
                }
                cols[col] = v
                row = self.add(self.own_period(cols), "variant", f"{dim.name} = {v!r}")
                if row is not None:
                    self.fx.variant_of[(dim.name, v)] = row

    def reader(self, column: str) -> tuple[Series | None, str | None]:
        """The first series whose metric reads this measure column, else (None, a metric that does)."""

        def reads(metric: str) -> bool:
            m = self.ds.semantic.metric(metric)
            return self.ds.semantic.measure(m.measure).column == column

        for s in self.d.all_series():
            if reads(s.metric):
                return s, s.metric
        return None, next((m.name for m in self.ds.semantic.metrics if reads(m.name)), None)

    def flags(self) -> None:
        """For each flag column, a row per declared code, made from a base row of the series (or metric) that
        reads the flagged number, with that number empty."""
        for flag in self.ds.contract.columns:
            if not flag.flag_for:
                continue
            target = self.d.cols[flag.flag_for]
            _, metric = self.reader(flag.flag_for)
            start = (self.fx.base_rows(metric) or [self.first_base()])[0].cols
            codes = [c for c, _ in flag.flag_codes] or self.d.values(flag.name)[:1] or [self.any_value(flag)]
            for code in codes:
                cols = self.own_period(self.carried(start))
                over = {flag.name: code, target.name: None}
                row = self.add(cols, "flag", f"{flag.name} = {code!r}", value_override=over, metric=metric)
                if row is not None:
                    if (
                        target.source_field == flag.source_field
                    ):  # the publisher writes the code in the number's place
                        row.cols[target.name] = code
                    self.fx.flag_rows[(flag.name, code)] = row

    def footnotes(self) -> None:
        start = self.first_base().cols
        for col in footnote_columns(self.ds):
            for symbol in self.d.values(col) or [f"{col} {SYNTHETIC}"]:
                cols = self.carried(start)
                cols[col] = symbol
                row = self.add(self.own_period(cols), "footnote", f"{col} = {symbol!r}")
                if row is not None:
                    self.fx.footnote_rows[(col, symbol)] = row

    def build(self) -> Fixture:
        self.base()
        if self.fx.rows:
            self.variants()
            self.flags()
            self.footnotes()
        self.mark_provisional()
        return self.fx

    def mark_provisional(self) -> None:
        """The contract's provisional column (idDimensions.provisionalFlag) holds its documented marker on every
        row of the latest base period, as a publisher marks its newest weeks."""
        col = provisional_column(self.ds)
        if col is None:
            return
        marker = (self.d.values(col) or [f"{col} {SYNTHETIC}"])[0]
        latest = max(self.fx.base_years)
        tcol = self.time_cols[0]
        want = str(self.period(tcol, latest))
        for r in self.fx.rows:
            r.cols[col] = marker if str(r.cols.get(tcol)) == want else None


def id_dimensions(ds: Dataset) -> Mapping[str, Any]:
    for p in (ds.contract.raw.get("schema") or [{}])[0].get("customProperties") or []:
        if p.get("property") == "idDimensions":
            return p.get("value") or {}
    return {}


def provisional_column(ds: Dataset) -> str | None:
    v = id_dimensions(ds).get("provisionalFlag")
    return str(v) if v else None


def footnote_columns(ds: Dataset) -> list[str]:
    """Columns that hold the symbols of the table's footnoteKey: the contract links them only in the column's own
    description (a gap: see the conformance report), so they are read from there."""
    table = (ds.contract.raw.get("schema") or [{}])[0]
    if not any(p.get("property") == "footnoteKey" for p in table.get("customProperties") or []):
        return []
    return [
        p["name"] for p in table.get("properties") or [] if "footnoteKey" in str(p.get("description", ""))
    ]


# ---------------------------------------------------------------------------------- building a lake


def valid_years(ds: Dataset) -> tuple[int, ...] | None:
    """The years a time column may hold when a quality rule lists them (validValues): periods come only from there."""
    times = {d.column for d in ds.semantic.dimensions if d.type == "time"}
    for r in ds.contract.quality:
        if r.column in times and r.valid_values:
            return tuple(sorted(int(v) for v in r.valid_values))
    return None


def build(ds: Dataset) -> Fixture:
    allowed = valid_years(ds)
    if allowed is None:
        return Builder(ds).build()
    # Every period is declared: the base rows use them all, and there is no period left for a variant row.
    b = Builder(ds, allowed)
    b.base()
    b.mark_provisional()
    return b.fx


def relaxed(ds: Dataset) -> Dataset:
    """The dataset with every error-severity quality rule run as a warning: synthetic rows can't meet every
    cross-column rule a contract states (a percent that matches its counts), and these tests are about what the
    tools reach, not about the data checks (tests/test_quality.py and the dbt build cover those). The rules still
    run, so no check is missing and every answer still says which one failed."""
    rules = tuple(dc_replace(r, severity="warn") if r.severity == "error" else r for r in ds.contract.quality)
    return dc_replace(ds, contract=dc_replace(ds.contract, quality=rules))


def registry_with(reg: Registry, relax: Iterable[str]) -> Registry:
    names = set(relax)
    return dc_replace(reg, datasets={k: (relaxed(v) if k in names else v) for k, v in reg.datasets.items()})
