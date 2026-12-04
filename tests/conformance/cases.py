"""The conformance cases, generated from the declarations, and the check each one makes.

Every case is one thing a contract, semantic model or catalog entry declares, asked of the real tool functions
the MCP server registers. Nothing here names a source: a new source gets its cases from its own declarations.

Case kinds (the id is ``<kind>[<dataset>:<detail>]``):

dimension    every categorical dimension can filter get_series: get_series(..., filters={dimension: value})
             returns the row that holds that value.
metric       every metric is returnable by get_series: get_series(..., metric=<name>) returns its rows.
measure      every series measure kind is returnable: get_series(..., measure=<kind>) returns rows.
analysis     each analysis tool on each series: computes where its method applies to the series' kind (a count
             with places and years: get_rate, compare_rates, get_trend), and otherwise answers with a plain
             reason and a next step that is true of this source: never "no loaded source reports" a declared
             label, never a "did you mean" that repeats it, never a refusal about another source.
flag         every declared flag code comes through on its row, with the row's number empty and the code's
             declared meaning in the answer.
footnote     every footnote symbol (the table's footnoteKey) comes through on its row.
provisional  the contract's provisional column marks the rows it marks: period_status says provisional.
national     a series' national or all-areas label resolves from "United States"; a national-only source answers
             "United States"; get_rate works on the national row of a count series.
alias        every declared alias of a condition label reaches that label's rows.
place_level  each geography level the catalog declares resolves from a place of that level: rows when the source
             holds that place, else a decline that names the nearest place served.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from health_data_registry import analysis, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Dataset, Registry, Series, norm_label
from tests.conformance import synth

ANALYSIS_TOOLS = ("get_rate", "compare_rates", "get_trend", "age_adjust", "check_signal")
# Methods that apply to a count of cases with places and years: these must compute, not only answer.
COUNT_METHODS = ("get_rate", "compare_rates", "get_trend")


@dataclass(frozen=True)
class Case:
    kind: str
    dataset: str
    detail: str
    run: Callable[[World], None]

    def __repr__(self) -> str:
        return self.id

    @property
    def id(self) -> str:
        return f"{self.kind}[{self.dataset}:{self.detail}]"


@dataclass
class World:
    """The real registry (with relaxed checks where the synthetic rows break one), an engine on the synthetic
    lake and live tables, and each dataset's fixture."""

    registry: Registry
    engine: Engine
    fixtures: Mapping[str, synth.Fixture]
    call: Callable[..., Any]  # (tool name, **arguments) -> the tool's JSON answer

    def __repr__(self) -> str:  # a failure report shows the case, never the whole registry
        return f"World({len(self.fixtures)} synthetic sources)"


class Miss(AssertionError):
    """A declared thing the tools don't reach."""


# ------------------------------------------------------------------------------------------- reading answers


def is_table(out: Any) -> bool:
    return isinstance(out, Mapping) and "columns" in out and "rows" in out


def rows_of(out: Any) -> list[dict[str, Any]]:
    if not is_table(out):
        return []
    return [dict(zip(out["columns"], r, strict=False)) for r in out["rows"]]


def text_of(out: Any) -> str:
    if isinstance(out, Mapping):
        parts = [str(out.get("message", ""))]
        parts += [str(n) for n in out.get("notes", [])]
        for k, v in out.items():
            if k not in ("message", "notes", "rows", "columns"):
                parts.append(f"{k}: {v}")
        parts += [" ".join("" if c is None else str(c) for c in r) for r in out.get("rows", [])]
        return "\n".join(parts)
    return str(out)


def shows(out: Any, row: synth.Row) -> bool:
    """Whether the answer holds this synthetic row's own number in its value column."""
    return any(row.shows_in(r.get("value")) for r in rows_of(out))


def brief(out: Any) -> str:
    t = text_of(out)
    return t[:600] + (" ..." if len(t) > 600 else "")


def require(cond: bool, what: str, out: Any) -> None:
    if not cond:
        raise Miss(f"{what}\n--- the tool answered:\n{brief(out)}")


def call(world: World, tool: str, **args: Any) -> Any:
    try:
        return world.call(tool, **args)
    except TypeError as e:  # the tool doesn't take an argument the declarations need
        raise Miss(f"{tool} can't be asked this: {e}") from e


# ------------------------------------------------------------------------------------------- the declarations


def located(ds: Dataset) -> list[Series]:
    return [s for s in synth.Declared(ds).all_series() if s.location_dimension]


def checked_series(ds: Dataset) -> list[Series]:
    """The named series, and each generic template bound to the first catalog label (synth.Declared.all_series)."""
    return synth.Declared(ds).all_series()


def lead(ds: Dataset) -> Series | None:
    s = synth.Declared(ds).all_series()
    return s[0] if s else None


def place_of(fx: synth.Fixture, s: Series, row: synth.Row) -> list[str]:
    if not s.location_dimension:
        return []
    col = fx.ds.semantic.dimension(s.location_dimension).column
    return [str(row.cols[col])]


def is_weekly(ds: Dataset, s: Series) -> bool:
    """A series published by week, by its declarations: a week dimension, or a period column typed as a date or
    documented with dates."""
    if s.week_dimension:
        return True
    col = ds.contract.column(ds.semantic.dimension(s.time_dimension).column)
    if col.physical_type.upper().startswith(("DATE", "TIMESTAMP")):
        return True
    return any(re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", str(v)) for v in synth.Declared(ds).values(col.name))


def year_of(fx: synth.Fixture, s: Series, row: synth.Row) -> int:
    col = fx.ds.semantic.dimension(s.time_dimension).column
    m = re.search(r"(\d{4})", str(row.cols[col]))
    assert m, f"no year in {row.cols[col]!r}"
    return int(m.group(1)) if not re.fullmatch(r"\d{4}-\d{2,4}", str(row.cols[col])) else int(m.group(1)) + 1


def served(world: World, ds: Dataset) -> bool:
    return ds.id in world.fixtures and bool(world.fixtures[ds.id].rows)


# ------------------------------------------------------------------------------------------- case makers


def dimension_cases(ds: Dataset) -> Iterator[Case]:
    cond = ds.entry.conditions.dimension
    places = {s.location_dimension for s in synth.Declared(ds).all_series()}
    s0 = lead(ds)
    if s0 is None:
        return
    for dim in ds.semantic.dimensions:
        if dim.type != "categorical" or dim.name == cond or dim.name in places:
            continue

        def run(world: World, dim: str = dim.name) -> None:
            fx = world.fixtures[ds.id]
            got = [(v, r) for (d, v), r in fx.variant_of.items() if d == dim]
            assert got, f"the fixture has no row for {dim}"
            start = fx.base_rows(s0.metric)[0]
            col = ds.semantic.dimension(dim).column
            other = [(v, r) for v, r in got if str(v) != str(start.cols.get(col))]
            if not other:
                raise Miss(f"the declarations document no value of {dim} besides the one every series reads")
            value, row = other[-1]  # the last documented value: rarely the one a series pins
            out = call(world, "get_series", condition=s0.label, source_id=ds.id, filters={dim: value},
                       locations=place_of(fx, s0, row), fmt="json")  # fmt: skip
            require(shows(out, row), f"get_series filtered on {dim} = {value!r} doesn't return that row", out)
            require(
                not shows(out, start),
                f"get_series filtered on {dim} = {value!r} also returns other rows",
                out,
            )

        yield Case("dimension", ds.id, dim.name, run)


def metric_cases(ds: Dataset) -> Iterator[Case]:
    bounds = {m.name for m in ds.semantic.measures if m.kind in ("lower_bound", "upper_bound")}
    by_metric: dict[str, Series] = {}
    for s in synth.Declared(ds).all_series():
        by_metric.setdefault(s.metric, s)
    s0 = lead(ds)
    for m in ds.semantic.metrics:
        if m.measure in bounds:
            continue

        def run(world: World, name: str = m.name) -> None:
            fx = world.fixtures[ds.id]
            want = fx.base_rows(name)
            assert want, f"the fixture has no row for metric {name}"
            s = by_metric.get(name, s0)
            args: dict[str, Any] = {"source_id": ds.id, "metric": name, "fmt": "json"}
            if s is not None:
                args |= {"condition": s.label, "locations": place_of(fx, s, want[0])}
            out = call(world, "get_series", **args)
            require(any(shows(out, r) for r in want), f"get_series doesn't return metric {name}", out)
            others = [r for r in fx.base_rows() if name not in r.metrics]
            require(
                not any(shows(out, r) for r in others),
                f"get_series(metric={name!r}) returns other metrics' rows",
                out,
            )

        yield Case("metric", ds.id, m.name, run)


def measure_cases(ds: Dataset) -> Iterator[Case]:
    seen: dict[str, Series] = {}
    for s in checked_series(ds):
        seen.setdefault(s.measure, s)
    for kind, s in seen.items():

        def run(world: World, kind: str = kind, s: Series = s) -> None:
            fx = world.fixtures[ds.id]
            out = call(world, "get_series", condition=s.label, source_id=ds.id, measure=kind, fmt="json")
            require(any(shows(out, r) for r in fx.base_rows(s.metric)),
                    f"get_series(measure={kind!r}) doesn't return {s.label!r}", out)  # fmt: skip

        yield Case("measure", ds.id, kind, run)


def _refusal_problems(ds: Dataset, s: Series, tool: str, out: Any, registry: Registry) -> list[str]:
    """What is untrue in a refusal about a declared series: never 'no source', never the label offered back as a
    spelling, never weekly data denied for a weekly series, never a refusal about another source."""
    msg = str(out.get("message", "")) if isinstance(out, Mapping) else str(out)
    problems = []
    if isinstance(out, Mapping) and out.get("refused") == "unknown_condition":
        problems.append("it says no loaded source reports a label the semantic model declares")
    elif re.search(r"\bno loaded source (reports|has)\b", msg, re.I) and (
        (tool == "check_signal" and is_weekly(ds, s))
        or (tool == "age_adjust" and any(x.age_dimension for x in ds.semantic.series))
        or tool not in ("check_signal", "age_adjust")
    ):
        problems.append(f"it says no loaded source has it, though {ds.id} declares it")
    asked = norm_label(s.label)
    if isinstance(out, Mapping) and any(norm_label(x) == asked for x in out.get("did_you_mean", [])):
        problems.append("its 'did you mean' offers back the label that was asked")
    others = [d for d in registry if d.id != ds.id and (d.id in msg or d.entry.title in msg)]
    if others and ds.id not in msg and ds.entry.title not in msg:
        problems.append(f"it is about another source ({', '.join(d.id for d in others)}), not {ds.id}")
    return problems


def analysis_args(fx: synth.Fixture, s: Series, tool: str) -> dict[str, Any]:
    rows = [r for r in fx.base_rows(s.metric) if not s.location_dimension or r.cols[
        fx.ds.semantic.dimension(s.location_dimension).column] == synth.Declared(fx.ds).state_label(
        fx.ds.semantic.dimension(s.location_dimension).column)]  # fmt: skip
    years = sorted({year_of(fx, s, r) for r in rows}) or list(fx.base_years)
    place = (place_of(fx, s, rows[0]) or ["United States"])[0] if rows else "United States"
    last = years[-1]
    return {
        "get_rate": {"year": last, "locations": [place]},
        "compare_rates": {"location": place, "year": last, "other_year": years[0]},
        "get_trend": {"location": place, "year_start": years[0], "year_end": last, "fit_on": "counts"},
        "age_adjust": {"location": place, "year": last},
        "check_signal": {"location": place, "year": last, "week": synth.LAST_WEEK},
    }[tool]


def analysis_cases(ds: Dataset) -> Iterator[Case]:
    """One series per metric (the first that reads it): the series of one metric differ only in the label
    pinned, and the method a tool applies depends on the metric's measure, period and places."""
    first: dict[str, Series] = {}
    for s in checked_series(ds):
        first.setdefault(s.metric, s)
    for s in first.values():
        for tool in ANALYSIS_TOOLS:

            def run(world: World, s: Series = s, tool: str = tool) -> None:
                fx = world.fixtures[ds.id]
                out = call(world, tool, condition=s.label, fmt="json", **analysis_args(fx, s, tool))
                if is_table(out) and out["rows"]:
                    return
                must = (
                    s.measure == "cases"
                    and s.location_dimension
                    and tool in COUNT_METHODS
                    and not is_weekly(ds, s)
                )
                require(not must, f"{tool} doesn't compute on {s.label!r}, a count by place and year", out)
                problems = _refusal_problems(ds, s, tool, out, world.registry)
                require(not problems, f"{tool} on {s.label!r} ({s.measure}): " + "; ".join(problems), out)

            yield Case("analysis", ds.id, f"{tool}:{s.label}:{s.metric}", run)


def flag_cases(ds: Dataset) -> Iterator[Case]:
    b = synth.Builder(ds)
    for flag in ds.contract.columns:
        if not flag.flag_for:
            continue
        s, metric = b.reader(flag.flag_for)
        codes = [c for c, _ in flag.flag_codes] or [None]
        meanings = dict(flag.flag_codes)
        for code in codes:

            def run(
                world: World,
                flag: str = flag.name,
                code: Any = code,
                meanings: dict[str, str] = meanings,
                s: Series | None = s,
                metric: str | None = metric,
            ) -> None:
                fx = world.fixtures[ds.id]
                (key, row), *_ = [
                    (k, r) for k, r in fx.flag_rows.items() if k[0] == flag and code in (None, k[1])
                ]
                ask = s or lead(ds)
                args: dict[str, Any] = {"source_id": ds.id, "fmt": "json"}
                if ask is not None:
                    args |= {"condition": ask.label, "locations": place_of(fx, ask, row)}
                if s is None:
                    args["metric"] = metric  # no series reads the flagged number: only its metric can
                out = call(world, "get_series", **args)
                tcol = ds.semantic.dimension((ask or s).time_dimension).column if ask else None
                year = row.cols.get(tcol) if tcol else None
                # Its own figure for the period, not a later table's restatement of it (a row of its own).
                own = [r for r in rows_of(out) if r.get("observation_type") != "subsequent_year_restatement"]
                hit = [r for r in own if re.search(r"\d{4}", str(year)) and
                       str(r.get("year")).startswith(re.search(r"\d{4}", str(year)).group(0))]  # fmt: skip
                require(bool(hit), f"the row flagged {key[1]!r} in {flag} isn't returned", out)
                require(any(str(r.get("flag")) == str(key[1]) for r in hit),
                        f"the row's flag {key[1]!r} ({flag}) isn't in its flag column", out)  # fmt: skip
                require(all(r.get("value") in (None, "") for r in hit), "the flagged row shows a number", out)
                meaning = meanings.get(key[1])
                require(not meaning or meaning in text_of(out),
                        f"the meaning {flag} declares for {key[1]!r} ({meaning!r}) isn't given", out)  # fmt: skip

            yield Case("flag", ds.id, f"{flag.name}:{code if code is not None else '(no code list)'}", run)


def footnote_cases(ds: Dataset) -> Iterator[Case]:
    s0 = lead(ds)
    for col in synth.footnote_columns(ds):
        if s0 is None:
            continue

        def run(world: World, col: str = col) -> None:
            fx = world.fixtures[ds.id]
            for (c, symbol), row in fx.footnote_rows.items():
                if c != col:
                    continue
                out = call(world, "get_series", condition=s0.label, source_id=ds.id,
                           locations=place_of(fx, s0, row), fmt="json")  # fmt: skip
                hit = [r for r in rows_of(out) if row.shows_in(r.get("value"))]
                require(bool(hit), f"the row with footnote {symbol!r} isn't returned", out)
                require(any(symbol in map(str, r.values()) for r in hit),
                        f"footnote {symbol!r} ({col}) isn't on its row", out)  # fmt: skip

        yield Case("footnote", ds.id, col, run)


def provisional_cases(ds: Dataset) -> Iterator[Case]:
    col = synth.provisional_column(ds)
    s0 = lead(ds)
    if col is None or s0 is None:
        return

    def run(world: World) -> None:
        fx = world.fixtures[ds.id]
        marked = [r for r in fx.base_rows(s0.metric) if r.cols.get(col)]
        assert marked, "the fixture marks no row provisional"
        out = call(world, "get_series", condition=s0.label, source_id=ds.id, fmt="json")
        hit = [r for r in rows_of(out) if any(m.shows_in(r.get("value")) for m in marked)]
        require(bool(hit), "the rows the publisher marks provisional aren't returned", out)
        bad = [r for r in hit if "provisional" not in str(r.get("period_status", "")).lower()
               or "no provisional" in str(r.get("period_status", "")).lower()]  # fmt: skip
        require(not bad, f"rows {ds.id} marks provisional ({col}) don't say so in period_status", out)

    yield Case("provisional", ds.id, col, run)


def national_cases(ds: Dataset) -> Iterator[Case]:
    d = synth.Declared(ds)
    done: set[tuple[str, str]] = set()
    for s in checked_series(ds):
        if s.location_dimension:
            col = ds.semantic.dimension(s.location_dimension).column
            if not d.national_labels(col) or (col, s.measure) in done:
                continue
            done.add((col, s.measure))

            def run(world: World, s: Series = s, col: str = col) -> None:
                fx = world.fixtures[ds.id]
                labels = set(map(str, synth.Declared(ds).national_labels(col)))
                want = [r for r in fx.base_rows(s.metric) if str(r.cols[col]) in labels]
                out = call(world, "get_series", condition=s.label, source_id=ds.id, locations=["United States"],
                           fmt="json")  # fmt: skip
                require(any(shows(out, r) for r in want),
                        f"'United States' doesn't reach {s.label!r}'s national row ({', '.join(sorted(labels))})", out)  # fmt: skip

            yield Case("national", ds.id, f"get_series:{s.label}:{s.measure}", run)
            if s.measure == "cases" and not is_weekly(ds, s):

                def run_rate(world: World, s: Series = s) -> None:
                    out = call(world, "get_rate", condition=s.label, year=max(world.fixtures[ds.id].base_years),
                               locations=["United States"], fmt="json")  # fmt: skip
                    require(is_table(out) and any(r.get("location") or r.get("place") for r in rows_of(out)),
                            f"get_rate gives no national rate for {s.label!r}", out)  # fmt: skip

                yield Case("national", ds.id, f"get_rate:{s.label}", run_rate)
        elif "nation" in ds.entry.geography and (None, s.measure) not in done:
            done.add((None, s.measure))

            def run_whole(world: World, s: Series = s) -> None:
                fx = world.fixtures[ds.id]
                out = call(world, "get_series", condition=s.label, source_id=ds.id, locations=["United States"],
                           fmt="json")  # fmt: skip
                require(any(shows(out, r) for r in fx.base_rows(s.metric)),
                        f"{s.label!r} is one national figure, but 'United States' gets nothing", out)  # fmt: skip

            yield Case("national", ds.id, f"get_series:{s.label}:{s.measure}", run_whole)


def _head(place: str) -> str:
    head = place.split(",")[0].strip()
    return re.sub(r"\s+(county|city|parish|borough)$", "", head, flags=re.I)


def place_level_cases(ds: Dataset) -> Iterator[Case]:
    series = located(ds) or checked_series(ds)
    if not series:
        return
    s0 = series[0]
    for level in ds.entry.geography:
        place = synth.QUESTION_PLACES.get(level)
        if place is None:
            continue  # test_every_level_has_a_question_place fails instead

        def run(world: World, level: str = level, place: str = place) -> None:
            fx = world.fixtures[ds.id]
            d = synth.Declared(ds)
            head = norm_label(_head(place))
            held = [
                r
                for r in fx.rows
                if r.kind in ("base", "variant")
                and any(
                    norm_label(str(v)) == head or norm_label(str(v)).startswith(head + " ")
                    for c, v in r.cols.items()
                    if c in d.dim_col.values()
                )  # fmt: skip
            ]
            out = call(
                world, "get_series", condition=s0.label, source_id=ds.id, locations=[place], fmt="json"
            )
            if held:
                require(any(shows(out, r) for r in held),
                        f"{ds.id} holds rows for {place!r} ({level}), but asking for it doesn't return them", out)  # fmt: skip
                return
            ok = (is_table(out) and bool(out["rows"])) or (
                isinstance(out, Mapping) and bool(out.get("nearest_served") or out.get("available"))
            )
            require(
                ok,
                f"asking {ds.id} for {place!r} ({level}) gets neither rows nor a decline naming what is served",
                out,
            )

        yield Case("place_level", ds.id, level, run)


def alias_cases(ds: Dataset) -> Iterator[Case]:
    """Every declared alias of a condition label (catalog conditions.aliases) reaches that label's rows."""
    dim = ds.entry.conditions.dimension
    for a in ds.entry.conditions.aliases:
        bound = (
            [g.bind(a.label, dim) for g in ds.semantic.generic_series] if dim else list(ds.semantic.series)
        )
        if not bound:
            continue

        def run(world: World, alias: str = a.alias, label: str = a.label, s: Series = bound[0]) -> None:
            fx = world.fixtures[ds.id]
            out = call(world, "get_series", condition=alias, source_id=ds.id, fmt="json")
            want = [r for r in fx.base_rows(s.metric) if label in map(str, r.cols.values())]
            require(
                any(shows(out, r) for r in want),
                f"the declared alias {alias!r} doesn't reach {s.label!r}",
                out,
            )

        yield Case("alias", ds.id, a.alias, run)


MAKERS = (
    alias_cases,
    dimension_cases,
    metric_cases,
    measure_cases,
    analysis_cases,
    flag_cases,
    footnote_cases,
    provisional_cases,
    national_cases,
    place_level_cases,
)


def all_cases(registry: Registry) -> list[Case]:
    """Every case the declarations make, for every dataset the server can answer from (not the private tier)."""
    out: list[Case] = []
    for ds in registry:
        if ds.entry.tier == "private":
            continue
        for make in MAKERS:
            out += list(make(ds))
    return out


def tool_caller(registry: Registry, engine: Engine) -> Callable[..., Any]:
    """The real tool functions, by the names the MCP server registers them under."""
    fns: dict[str, Callable[..., Any]] = {
        "get_series": tools.get_series,
        "get_rate": analysis.get_rate,
        "compare_rates": analysis.compare_rates,
        "get_trend": analysis.get_trend,
        "age_adjust": analysis.age_adjust,
        "check_signal": analysis.check_signal,
    }

    def run(tool: str, **args: Any) -> Any:
        return fns[tool](registry, engine, **args)

    return run


def unique_ids(cases: Sequence[Case]) -> None:
    ids = [c.id for c in cases]
    dup = {i for i in ids if ids.count(i) > 1}
    assert not dup, f"duplicate case ids: {sorted(dup)}"
