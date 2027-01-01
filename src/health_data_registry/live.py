"""Live sources: restricted-licence data (e.g. WHO GHO, under WHO's dataset terms) served per request.

No raw response, raw record or staging row of these sources is ever written to disk, and the server writes nothing:
no lake snapshot, no Parquet, no DuckDB file, no cache of the normalised table. Their intermediate and mart tables,
which are the registry's own, are saved privately by the scheduled job (kept_live.py; ADR 0009's note of 25 Dec
2026) and never published. The server
fetches the publisher's response over HTTPS when a question needs it, keeps the parsed records in memory for at
most LIVE_TTL_S seconds (a short-lived in-memory cache, so one question's several reads hit the publisher
once), and runs the source's own dbt models over them in an in-memory DuckDB: staging, then intermediate, then
the mart (the maintainer's decision of 2 Dec 2026; ADR 0009's note). Answers come from the mart, with each flag,
its meaning and each row's provenance as a stored source's models give them. The models' SQL was compiled once by
`make contracts` (live_models.yml, beside this file), never by dbt at request time, and it is the dbt models' own
SQL with only the relation names changed (tests/test_live_models.py). Every answer that uses them carries the
publisher's attribution, the licence and its terms URL.

A dashboard read with the browser (``source.browser``) costs far more: one page load per catalogued view, at
least 10 s apart (crawl.Robots), so a six-view dashboard takes a few minutes to read. Its parsed records are kept
in memory for DASHBOARD_TTL_S instead, still never on disk, and every answer says so in its provenance notes, with
the time of the read. Only the first question in that time waits for the dashboard.
"""

from __future__ import annotations

import functools
import hashlib
import math
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from importlib import resources
from typing import Any, Final

import duckdb

from health_data_registry import geo, history
from health_data_registry.quality import (
    GUARD_TABLE,
    SAME_KEY_TWICE,
    Rule,
    duplicate_rows_sql,
    object_sql,
    run_rules,
)
from health_data_registry.registry import Dataset, load_yaml
from health_data_registry.sql_guard import SqlRefused, guard_sql
from health_data_registry.sql_quoting import quote_ident as _q
from health_data_registry.staging import (
    Staged,
    check_rules,
    raw_fields,
    stage_checked,
    stage_compiled,
    staging_steps_sha256,
)
from health_data_registry.store import Manifest, RawFetch, method_record, refuse_method_keys

LIVE_TTL_S = 600.0  # how long parsed publisher records stay in memory; never written to disk
# How long a browser-read dashboard's records stay in memory (never on disk): its read takes minutes, its data
# change daily at most (weekly, annual or archived for the four Michigan dashboards).
DASHBOARD_TTL_S = 3600.0


def ttl_s(ds: Dataset) -> float:
    """How long this source's live records are kept in memory."""
    return DASHBOARD_TTL_S if ds.entry.source.browser else LIVE_TTL_S


def kept_note(ds: Dataset, retrieved_at: str) -> str:
    """The provenance note that says how long a live read is reused, in plain words."""
    minutes = round(ttl_s(ds) / 60)
    why = (
        "a dashboard takes a few minutes to read, so "
        if ds.entry.source.browser
        else "so one question's several lookups read the publisher once, "
    )
    return (
        f"Read live from the publisher at {retrieved_at[:16].replace('T', ' ')} UTC; {why}this read is kept in this "
        f"server's memory (never on disk) for up to {minutes} minutes and reused by answers in that time."
    )


def attribution(ds: Dataset) -> str:
    e = ds.entry
    return (
        f"Data from {e.publisher}, used under {e.licence.plain_name} ({e.licence.terms_url}); fetched live "
        f"from the publisher for this answer and not stored. Cite as: {e.citation}"
    )


Scope = Mapping[str, frozenset[str]]

# The places the current question asks about (a tool call sets it with `asking`): a source whose pages are one place
# each (html_table pages with declared places) is read only for them, plus its declared comparison places.
_ASKED: ContextVar[tuple[str, ...] | None] = ContextVar("hdr_asked_places", default=None)


@contextmanager
def asking(places: Iterable[str | None]) -> Iterator[None]:
    """Run the body as one question about `places` (empty: no place named, so no page scope)."""
    token = _ASKED.set(tuple(p for p in places if p and p.strip()) or None)
    try:
        yield
    finally:
        _ASKED.reset(token)


def asked_places() -> tuple[str, ...] | None:
    return _ASKED.get()


# The first and last year the current question asks about, where it gives them (year_start, year_end): a source that
# declares socrata.ask_by asks its publisher for those years only.
_YEARS: ContextVar[tuple[int, int] | None] = ContextVar("hdr_asked_years", default=None)


@contextmanager
def asking_years(start: Any, end: Any) -> Iterator[None]:
    """Run the body as one question about the years `start` to `end` (an open end runs to this year; no first year:
    every year)."""
    first = start if isinstance(start, int) and 1000 <= start <= 9999 else None
    last = end if isinstance(end, int) and 1000 <= end <= 9999 else datetime.now(UTC).year
    token = _YEARS.set(None if first is None or last < first else (first, last))
    try:
        yield
    finally:
        _YEARS.reset(token)


# Every span of years the current question names (year_start to year_end, year, other_year).
_SPANS: ContextVar[tuple[tuple[int, int], ...]] = ContextVar("hdr_named_years", default=())


def asked_year_spans() -> tuple[tuple[int, int], ...]:
    return _SPANS.get()


@contextmanager
def naming_years(kwargs: Mapping[str, Any]) -> Iterator[None]:
    start, end = kwargs.get("year_start"), kwargs.get("year_end")
    spans = [(y, y) for k in ("year", "other_year") if isinstance(y := kwargs.get(k), int)]
    if isinstance(start, int) or isinstance(end, int):
        spans.append((start if isinstance(start, int) else 0, end if isinstance(end, int) else 9999))
    token = _SPANS.set(tuple(spans))
    try:
        yield
    finally:
        _SPANS.reset(token)


def always_places(ds: Dataset) -> list[str]:
    """The places a source that declares a page per place reads with every question (its place set's `always`)."""
    _, pset = _place_pages(ds)
    return [] if pset is None else list(pset.always)


def ask_by(ds: Dataset) -> Any:
    """The source's socrata.ask_by declaration (SocrataAskBy), or None."""
    return getattr(ds.entry.source.config(), "ask_by", None)


def narrows_years(held: Scope | None, ds: Dataset) -> bool:
    """Whether a read holds only some years of a source that is asked by year."""
    narrow = ask_by(ds)
    return narrow is not None and held is not None and narrow.date_field in held


NAME_A_STATE = (
    "is read from the publisher for the states a question names, because the whole table is too large to read for "
    "one answer, and this question names no state, so nothing was read."
)


def asks_places[**P, R](*params: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """A tool whose keyword arguments `params` name its question's places (one place, or a list): its body runs
    inside `asking` them, so a live read fetches only their pages. It goes outside `paging.paged`, so a later page's
    pin is checked inside the same question (tests/test_live_scope.py checks every tool that takes a place)."""

    def wrap(fn: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(fn)
        def inner(*args: P.args, **kwargs: P.kwargs) -> R:
            places: list[str | None] = []
            for name in params:
                v = kwargs.get(name)
                if v is None:
                    continue
                if isinstance(v, str):
                    places.append(v)
                elif isinstance(v, list | tuple) and all(x is None or isinstance(x, str) for x in v):
                    places += list(v)  # asking drops a None or blank member
                else:
                    raise TypeError(f"{name} names a place or a list of places, not {type(v).__name__}")
            years = asking_years(kwargs.get("year_start"), kwargs.get("year_end"))
            with asking(places), years, naming_years(kwargs):
                return fn(*args, **kwargs)

        inner.__dict__["asks_places"] = params  # read by the test that every tool taking a place records it
        return inner

    return wrap


def _place_pages(ds: Dataset) -> tuple[Any, Any]:
    """(the source's page template, its parameter set that names places); None for each it doesn't declare."""
    from health_data_registry.source_config import HtmlTableConfig

    cfg = ds.entry.source.config()
    tpl = cfg.pages if isinstance(cfg, HtmlTableConfig) else None
    return tpl, tpl.place_set() if tpl is not None else None


def _with_state_named(asked: str) -> str:
    """ "Wayne County, MI" as "Wayne County, Michigan", the way sources declare their county pages."""
    head, comma, tail = asked.rpartition(",")
    state = geo.place(tail) if comma else None
    return f"{head}, {state.name}" if state is not None and state.level == "state" else asked


def page_scope(ds: Dataset, places: Iterable[str] | None, key: Any) -> Scope | None:
    """The pages a live read needs for `places`: the declared place set's values whose place matches one asked
    (compared with `key`, the answer's own place matching), plus the set's `always` places. None reads every page:
    the source declares no places, or the question names none. A question naming none of its places scopes to the
    comparison places alone (the answer then says which places it has)."""
    tpl, pset = _place_pages(ds)
    asked = list(places or ())
    if (narrow := ask_by(ds)) is not None:
        if not asked:
            return None
        # A county or city written with its state ("Washtenaw County, Michigan") names that state: its rows are
        # read, and the answer says they are not for the smaller place alone.
        found = (geo.place(a) or geo.containing_state(a) for a in asked)
        states = frozenset(p.postal.lower() for p in found if p and p.level == "state")
        scope = {narrow.place_field: states}
        if (years := _YEARS.get()) is not None:
            scope[narrow.date_field] = frozenset(str(y) for y in range(years[0], years[1] + 1))
        return scope
    if pset is None or pset.places is None or not asked:
        return None
    wanted = {key(p) for p in map(_with_state_named, asked)}
    rows = [
        row
        for row, place in zip(pset.values, pset.places, strict=True)
        # A county asked without its state ("Wayne County") is read from the source's page for it.
        if key(place) in wanted or key(place.rpartition(",")[0]) in wanted or place in pset.always
    ]
    return {f: frozenset(r[i] for r in rows) for i, f in enumerate(pset.fields)}


def scope_places(ds: Dataset, scope: Scope | None) -> list[str]:
    """The declared places whose pages a read scoped to `scope` holds, in the catalog's order (none for None)."""
    from health_data_registry.source_config import HtmlTableConfig

    cfg = ds.entry.source.config()
    pset = cfg.pages.place_set() if isinstance(cfg, HtmlTableConfig) and cfg.pages is not None else None
    if scope is None or pset is None or pset.places is None:
        return []
    return [
        place
        for row, place in zip(pset.values, pset.places, strict=True)
        if all(row[i] in scope.get(f, frozenset()) for i, f in enumerate(pset.fields))
    ]


SCOPE_NOTE = "This read holds only the publisher's pages for "


def scope_note(ds: Dataset, scope: Scope | None, *, extended: bool = False) -> list[str]:
    """What a scoped read's manifest says of itself, so no answer over it reads as the whole source."""
    if (narrow := ask_by(ds)) is not None:
        if scope is None:
            return []
        states = ", ".join(sorted(v.upper() for v in scope[narrow.place_field]))
        years = sorted(scope.get(narrow.date_field, ()))
        span = f" from {years[0]} to {years[-1]}" if years else ""
        return [
            f"This read holds only the publisher's rows for {states}{span}: what the question asked about. "
            f"{ds.entry.title} has other states and years, each read when a question names it."
        ]
    held = scope_places(ds, scope)
    if not held:
        return []
    asked = (
        "places asked about in the last few minutes" if extended else "the places the question asked about"
    )
    return [
        f"{SCOPE_NOTE}{', '.join(held)}: {asked} and "
        f"those always read beside them for comparison. {ds.entry.title} has other places, each read when a "
        "question names it."
    ]


def covers(held: Scope | None, wanted: Scope | None) -> bool:
    """Does a read of `held` pages hold every page of `wanted`? (None is every page.)"""
    if held is None:
        return True
    if wanted is None:
        return False
    # A field a read isn't narrowed by holds all of it: a read narrowed there never covers one that isn't.
    return all(f in wanted and wanted[f] <= held[f] for f in held)


@dataclass(frozen=True)
class LiveTable:
    records: list[dict[str, Any]]
    manifest: Manifest
    fetched: float  # time.monotonic() when fetched (its first page's read, for a read extended since)
    dashboard: bool = False  # read with the browser: kept for DASHBOARD_TTL_S rather than LIVE_TTL_S
    scope: Scope | None = None  # the pages this read holds (page_scope); None: every page
    # What a later read of more of the source's pages needs to describe the union (extend_live): each page's fetch
    # without its bytes, the layouts and the method provenance the pages gave.
    fetches: tuple[RawFetch, ...] = ()
    layouts: Mapping[str, str] = field(default_factory=dict)
    provenance: Mapping[str, str] = field(default_factory=dict)
    overrides: tuple[str, ...] = ()  # the access policy's notes on its pages (crawl.override_notes)
    saved: Any = (
        None  # a saved copy (kept_live.SavedCopy) answering in place of a read; then records is empty
    )

    def fresh(self, now: float | None = None) -> bool:
        ttl = DASHBOARD_TTL_S if self.dashboard else LIVE_TTL_S
        return ((now if now is not None else time.monotonic()) - self.fetched) < ttl


def fetch_live(ds: Dataset, get: Any, scope: Scope | None = None) -> LiveTable:
    """Page through the publisher in memory and describe the result; nothing touches the disk. With `scope`, only
    those of the source's declared pages (html_table pages)."""
    records, fetches, layouts, provenance, left_out = _read_pages(ds, get, scope)
    return _table(
        ds, get, records, fetches, layouts, provenance, scope, fetched=time.monotonic(), left_out=left_out
    )


def extend_live(ds: Dataset, get: Any, held: LiveTable, wanted: Scope) -> LiveTable | None:
    """`held` (a fresh read of some of the source's places) with the pages of `wanted`'s places it lacks read now,
    and nothing it holds read again; None when the two together would be more pages than the catalog's
    live_max_pages, when `held` has too little time left to outlast the read, or when the new pages' columns are
    not the held pages' (one read of them all would check they are one table), so the caller reads `wanted` alone.
    The table returned holds both reads, its manifest names every place and page in it, and it is kept only as long
    as `held` was (its first page sets the time and the retrieval time it gives)."""
    from health_data_registry.adapters import merge_provenance

    tpl, pset = _place_pages(ds)
    if tpl is None or pset is None or held.scope is None or not held.fresh():
        return None
    if (
        ds.entry.history is not None
    ):  # held.records are already the served rows: never serve them a second time
        return None

    def rows(scope: Scope) -> list[tuple[str, ...]]:
        return [
            tuple(row)
            for row in pset.values
            if all(row[i] in scope.get(f, frozenset()) for i, f in enumerate(pset.fields))
        ]

    def scope_of(chosen: Iterable[tuple[str, ...]]) -> Scope:
        # Exact: one field's value alone names a place's tuple (PageParameters checks it for a set with places).
        picked = list(chosen)
        return {f: frozenset(r[i] for r in picked) for i, f in enumerate(pset.fields)}

    have = rows(held.scope)
    missing = [r for r in rows(wanted) if r not in have]
    if not missing:
        return held
    # Every other parameter set (the statistic) is read whole for each place (html_table.template_pages).
    per_place = math.prod(len(p.values) for p in tpl.parameters if p is not pset)
    if (len(have) + len(missing)) * per_place > tpl.live_max_pages:
        return None
    if _seconds_left(held) < _seconds_to_read(ds, get, tpl, len(missing) * per_place):
        return None
    union = scope_of([*have, *missing])
    records, fetches, layouts, provenance, left_out = _read_pages(ds, get, scope_of(missing))
    if {tuple(r) for r in records} - {tuple(r) for r in held.records}:
        return None
    joined = dict(held.provenance)
    merge_provenance(joined, provenance)
    return _table(
        ds,
        get,
        [*held.records, *records],
        [*held.fetches, *fetches],
        {**held.layouts, **layouts},
        joined,
        union,
        fetched=held.fetched,
        earlier=held.overrides,
        left_out=left_out,
    )


# Time an extended read leaves over for the rest of the answer before its table expires.
ANSWER_SPARE_S: Final = 60.0


def _seconds_left(held: LiveTable) -> float:
    ttl = DASHBOARD_TTL_S if held.dashboard else LIVE_TTL_S
    return ttl - (time.monotonic() - held.fetched)


def _seconds_to_read(ds: Dataset, get: Any, tpl: Any, pages: int) -> float:
    """About how long `pages` more pages and the answer take, at the getter's pace for the host."""
    pace_for = getattr(get, "pace_for", None)
    pace = float(pace_for(ds.entry.source.host)) if pace_for is not None else 0.0
    return pages * (pace + float(tpl.live_seconds_per_page)) + ANSWER_SPARE_S


def _read_pages(
    ds: Dataset, get: Any, scope: Scope | None
) -> tuple[list[dict[str, Any]], list[RawFetch], dict[str, str], dict[str, str], list[str]]:
    from health_data_registry.adapters import merge_provenance, pages
    from health_data_registry.adapters.errors import PageScopeRefused

    if (narrow := ask_by(ds)) is not None and not (scope or {}).get(narrow.place_field):
        raise PageScopeRefused(
            f"{ds.entry.title} {NAME_A_STATE}", "Ask again naming a US state or territory, such as Michigan."
        )

    fields = sorted({c.source_field for c in ds.contract.columns})
    records: list[dict[str, Any]] = []
    fetches: list[RawFetch] = []
    layouts: dict[str, str] = {}
    provenance: dict[str, str] = {}
    left_out: list[str] = []
    for page in pages(ds.entry, get, fields=fields, live=True, scope=scope, figures=ds.contract.area_figures):
        refuse_method_keys(ds.entry, page.provenance)  # at the first page that clashes, not after the last
        fetches.append(
            replace(page.fetch, content=b"")
        )  # the records are what is kept, never the bytes twice
        layouts.update(page.layout)
        merge_provenance(provenance, page.provenance)  # e.g. resolved_from, an archive member
        records += [{k: (None if v is None else str(v)) for k, v in r.items()} for r in page.records]
        left_out += page.held
    if not fetches:
        raise ValueError(f"{ds.id}: the publisher returned nothing")
    return records, fetches, layouts, provenance, left_out


LEFT_OUT = "table isn't included here"


def left_out_notes(ds: Dataset, notes: Iterable[str]) -> list[str]:
    """A read's note of the tables left out, as an answer lists it: also where none of its rows is shown."""
    return [f"{ds.id}: {n}" for n in notes if LEFT_OUT in n]


def _left_out_note(ds: Dataset, left_out: Sequence[str]) -> list[str]:
    """That some of the publisher's tables aren't in this answer, and where to read them."""
    if not left_out:
        return []
    return [
        f"{ds.entry.agency}'s {', '.join(left_out)} {LEFT_OUT}, so its figures are not shown. "
        f"Read them on the publisher's page: {ds.entry.source.landing_url}"
    ]


def _table(
    ds: Dataset,
    get: Any,
    records: list[dict[str, Any]],
    fetches: list[RawFetch],
    layouts: dict[str, str],
    provenance: dict[str, str],
    scope: Scope | None,
    *,
    fetched: float,
    earlier: tuple[str, ...] | None = None,
    left_out: Sequence[str] = (),
) -> LiveTable:
    """`earlier` is given for an extended read: the held pages' access-policy notes."""
    from health_data_registry.crawl import override_notes

    extended = earlier is not None
    first = min(f.retrieved_at for f in fetches).astimezone(UTC)  # when the reuse time started (fetched)
    # An extended read gives its oldest page's time: rows held from before are never shown as read later.
    retrieved = first if extended else max(f.retrieved_at for f in fetches).astimezone(UTC)
    overrides = tuple(dict.fromkeys([*(earlier or ()), *override_notes(get)]))
    if ds.entry.history is not None:  # one dated read, as the private store would hold it (history.py)
        read = history.Read(retrieved.date().isoformat(), records)
        records = history.serve(ds.entry.history, [read]).rows
    digest = hashlib.sha256("".join(f.sha256 for f in fetches).encode()).hexdigest()[:12]
    m = Manifest(
        dataset=ds.id,
        snapshot_id=f"live-{retrieved:%Y%m%dT%H%M%SZ}-{digest}",
        contract_version=ds.contract.version,
        semantic_version=ds.semantic.version,
        catalog_status=ds.entry.status,
        retrieved_at=retrieved.isoformat(),
        source_urls=[f.url for f in fetches],
        raw_sha256=[f.sha256 for f in fetches],
        row_count=len(records),
        licence=ds.entry.licence.id,
        redistribution=False,
        partial=False,
        origin="publisher",
        notes=[
            attribution(ds),
            kept_note(ds, first.isoformat()),
            *scope_note(ds, scope, extended=extended),
            *_left_out_note(ds, left_out),
            *overrides,
        ],
        layouts=layouts,
        method=method_record(ds.entry, provenance),
    )
    return LiveTable(
        records=records, manifest=m, fetched=fetched, dashboard=ds.entry.source.browser, scope=scope,
        fetches=tuple(fetches), layouts=dict(layouts), provenance=dict(provenance), overrides=overrides,
    )  # fmt: skip


LIVE_MODELS = "live_models.yml"
LIVE_RAW = (
    "_live_raw_{id}"  # the raw table the compiled models read (transform_gen.LIVE_RAW; a test checks both)
)


class LiveModelsUnavailable(ValueError):
    """The compiled models for a live-only source are missing, or don't fit what is installed: its contract's
    version and exact text, its mart contract's text, its staging steps or the fields it reads."""


@functools.cache
def compiled_models_file() -> dict[str, Any]:
    """live_models.yml, read once per process: the raw relation's name and provenance columns, and every live-only
    source's compiled staging, intermediate and mart."""
    text = resources.files("health_data_registry").joinpath(LIVE_MODELS).read_text(encoding="utf-8")
    return dict(load_yaml(text) or {})


def compiled_models() -> dict[str, Any]:
    return dict(compiled_models_file().get("datasets") or {})


def _why_stale(ds: Dataset, found: Mapping[str, Any]) -> str | None:
    """How the compiled models differ from what is installed, or None when they don't."""
    if str(found.get("contract_version")) != ds.contract.version:
        return f"has models compiled for contract version {found.get('contract_version')}, not {ds.contract.version}"
    if not ds.contract_sha256 or found.get("contract_sha256") != ds.contract_sha256:
        return "has models compiled from another text of its contract than the one installed"
    if not ds.mart_contract_sha256 or found.get("mart_contract_sha256") != ds.mart_contract_sha256:
        return "has models compiled from another text of its answer table's contract than the one installed"
    if found.get("staging_steps_sha256") != staging_steps_sha256(ds.entry):
        return "has models compiled with other staging steps than its catalog entry now declares"
    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    if list(found.get("raw_fields") or []) != fields:
        return "has models compiled for other publisher fields than its contract reads"
    return None


def models_for(ds: Dataset) -> list[dict[str, Any]]:
    """The source's compiled models in build order (staging, intermediate, mart), only when they were compiled from
    this contract version, the exact texts of its source and mart contracts, these staging steps and these raw
    fields; refused in plain words otherwise, so an answer never comes from SQL written for another contract."""
    found = compiled_models().get(ds.id)
    why = "has no compiled models" if found is None else _why_stale(ds, found)
    if found is None or why is not None:
        raise LiveModelsUnavailable(
            f"{ds.id} {why}, so it can't be read live until its models are regenerated (make contracts)"
        )
    models = [dict(m) for m in found["models"]]
    # The mart is the model contract whose source is this dataset (transform_gen.live_mart): fct_<id> in marts/.
    names = [(m.get("name"), m.get("dbt_model")) for m in models]
    stg, inter = f"stg_{ds.id}", f"int_{ds.id}"
    mart = f"fct_{ds.id}"
    if len(models) != 3 or names != [
        (stg, f"transform/models/staging/{stg}.sql"),
        (inter, f"transform/models/intermediate/{inter}.sql"),
        (mart, f"transform/models/marts/{mart}.sql"),
    ]:
        raise LiveModelsUnavailable(
            f"{ds.id}: its compiled models are not staging, intermediate and mart in order"
        )
    checks = models[2].get("checks")
    if not isinstance(checks, list) or not any(
        isinstance(c, dict) and c.get("test") == "rows_match" for c in checks
    ):
        # make contracts writes the row-count check on every live mart (transform_gen.mart_checks); a file without
        # it is stale or edited, and the one check that catches a dropped row would go unrun.
        raise LiveModelsUnavailable(
            f"{ds.id}: its compiled mart doesn't carry its data checks (its row count against the publisher's rows "
            "among them), so it can't be read live until its models are regenerated (make contracts)"
        )
    return models


# Each mart test's data-quality dimension (ODCS), as the contract rules name theirs.
_DIMENSIONS = {
    "rows_match": "completeness",
    "not_null": "completeness",
    "accepted_values": "conformity",
    "not_all_empty": "completeness",
    "one_row_per_key": "uniqueness",
    "one_level_per_place": "consistency",
}


_COLUMN_CHECKS = frozenset({"not_null", "accepted_values", "not_all_empty"})


def _check_rule(mart: str, inter: str, check: dict[str, Any]) -> Rule:
    """One of a mart's dbt tests (transform_gen.mart_checks) as a quality rule over the mart table, which passes
    when dbt's test would. A count of the rows that break it, which must be 0, except not_all_empty, which counts
    the rows with a value and must find one (an empty table passes, as in dbt). Its id is the dbt test's name, or
    for an enforced not-null column (a constraint in dbt, not a test) <mart>_<column>_not_null. Each query passes
    query_sql's guard here, before it runs, over the mart's own columns and the source's own intermediate only."""
    kind, sev = check.get("test"), check.get("severity")
    column = check.get("column")
    if kind in _COLUMN_CHECKS and not (isinstance(column, str) and column):
        raise LiveModelsUnavailable(f"{mart}: its {kind} check names no column")
    col = _q(str(column or ""))
    count = "SELECT count(*) FROM {object}"  # joined from parts: quoted identifiers and literals only
    comparator, bound, names = "mustBe", 0, [str(column)] if column else []
    if kind == "rows_match":
        if check.get("compare") != inter:  # only the source's own intermediate, never a relation from a file
            raise LiveModelsUnavailable(f"{mart}: its row-count check compares with {check.get('compare')!r}")
        query = " ".join(("SELECT abs((" + count + ") - (SELECT count(*) FROM", _q(inter) + "))"))
        what = "Rows the answer table has more or fewer than the publisher sent (after staging)"
    elif kind == "not_null":
        query = " ".join((count, "WHERE", col, "IS NULL"))
        what = f"Rows with no value in {column}, which every row must have"
    elif kind == "accepted_values":
        listed = ", ".join("'" + str(v).replace("'", "''") + "'" for v in check.get("values") or [])
        if not listed:
            raise LiveModelsUnavailable(f"{mart}: its accepted-values check on {column} lists none")
        query = " ".join((count, "WHERE", col, "IS NOT NULL AND", col, "NOT IN (" + listed + ")"))
        what = f"Rows with a value in {column} that the source's contract does not declare"
    elif kind == "not_all_empty":
        # dbt's not_all_empty fails only a table with rows whose column is all empty: an empty table counts as 1.
        query = " ".join(
            ("SELECT CASE WHEN count(*) = 0 THEN 1 ELSE count(" + col + ") END", "FROM {object}")
        )
        comparator, what = "mustBeGreaterThan", f"Rows with a value in {column}"
    elif kind == "one_row_per_key":
        names = [str(c) for c in check.get("columns") or []]
        if not names:
            raise LiveModelsUnavailable(f"{mart}: its one-row-per-key check names no columns")
        query, what = duplicate_rows_sql(names), SAME_KEY_TWICE
    elif kind == "one_level_per_place":
        # dbt's one_level_per_place (transform/macros/generic_tests.sql): each place that is named is read at one
        # kind of place only, an empty level counting as a kind of its own. Counts the places read at more than one.
        place, level = check.get("place"), check.get("level")
        if not (isinstance(place, str) and place and isinstance(level, str) and level):
            raise LiveModelsUnavailable(
                f"{mart}: its one-level-per-place check names no place or level column"
            )
        names = [place, level]
        query = " ".join(
            (
                "SELECT count(*) FROM (SELECT",
                _q(place),
                "FROM {object} WHERE",
                _q(place),
                "IS NOT NULL GROUP BY",
                _q(place),
                "HAVING count(DISTINCT coalesce(CAST(" + _q(level) + " AS VARCHAR), '<none>')) > 1)",
            )
        )
        what = f"Places read as more than one kind of place ({place}, by {level})"
    else:
        raise LiveModelsUnavailable(f"{mart}: the live read can't run its data check {kind!r}")
    if not check.get("id") or sev not in ("error", "warn"):
        raise LiveModelsUnavailable(f"{mart}: a data check needs a name and an error or warn severity")
    try:  # the guard contract rules pass when the contract loads: allowlisted functions, these relations only
        guard_sql(
            object_sql(query, GUARD_TABLE),
            allowed_tables={GUARD_TABLE: frozenset(names), inter: frozenset()},
            # rows_match compares two counts, each a scalar subquery: no rows are lined up between them.
            declared_joins=frozenset({frozenset({GUARD_TABLE, inter})}),
        )
    except SqlRefused as e:
        raise LiveModelsUnavailable(f"{mart}: its {kind} check is not a query the guard accepts ({e})") from e
    return Rule(
        id=str(check["id"]),
        kind="sql",
        description=what,
        dimension=_DIMENSIONS[str(kind)],
        severity=str(sev),
        comparator=comparator,
        bound=bound,
        column=column if isinstance(column, str) and column else None,
        query=query,
    )


def mart_rules(mart: dict[str, Any], inter: str) -> tuple[Rule, ...]:
    """Every dbt test of a live mart (its `checks` in live_models.yml) as quality rules, in the order dbt lists
    them. Built here from a packaged file: identifiers are quoted and values written as literals."""
    return tuple(_check_rule(str(mart["name"]), inter, dict(c)) for c in mart["checks"])


# Called with the intermediate and mart model names once both are built and checked; the mart's table is named after
# the dataset on the connection, the intermediate view after its model.
OnModels = Callable[[str, str], None]


def load_live(
    con: duckdb.DuckDBPyConnection,
    ds: Dataset,
    records: list[dict[str, Any]],
    *,
    provenance: LiveProvenance | None = None,
    on_models: OnModels | None = None,
) -> Staged:
    """Load records into an in-memory table named after the dataset, the table every tool reads.

    A source whose models run in memory (a live read, or a private store with models: CatalogEntry.models_in_memory)
    runs its compiled dbt models (run_models): the table is its mart. `provenance` is the read's snapshot id and every
    raw sha256 (live_provenance), carried on every row as dbt's raw plugin carries a stored load's.
    A private-store source without models is staged as before.

    Refuses a file-backed connection: the source's terms forbid keeping a copy (ADR 0009), so this checks the
    connection itself rather than trusting the caller. A table that can't be normalised leaves nothing behind.

    The checks are the lake's, on purpose: an empty required value (a row with no country or year) or a declared
    field that no record carries refuses the whole source for this session, as it would a stored load. Answering
    from the other rows would drop rows from totals without saying so (hard rules 1 and 2); the refusal tells the
    clinician the source is unavailable instead.
    """
    where = con.execute(
        "SELECT path FROM duckdb_databases() WHERE database_name = current_database()"
    ).fetchone()
    if where is None or where[0] is not None:
        raise ValueError(f"{ds.id} is never written to disk: load_live needs an in-memory connection")
    if ds.entry.models_in_memory:
        if provenance is None:
            raise ValueError(f"{ds.id}: a live read's rows carry its provenance, and none was given")
        return run_models(con, ds, records, provenance, on_models)
    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    raw = f"_live_raw_{ds.id}"
    con.execute("SET max_temp_directory_size = '0B'")  # never spill WHO-derived rows to disk
    _raw_table(con, raw, fields)
    try:
        _insert(con, raw, fields, [[r.get(f) for f in fields] for r in records])
        present = {k for r in records for k in r} or None
        return stage_checked(
            con, ds.contract, _q(raw), table=ds.id, temp=True, present=present, entry=ds.entry
        )
    finally:
        con.execute(f"DROP TABLE IF EXISTS {_q(raw)}")


def _raw_table(con: duckdb.DuckDBPyConnection, raw: str, columns: list[str]) -> None:
    """An empty temporary in-memory table named `raw` of text columns. The caller fills it (_insert) inside the
    `try` whose `finally` drops it, so a row DuckDB can't bind leaves none of the publisher's rows behind."""
    con.execute(f"CREATE TEMP TABLE {_q(raw)} ({', '.join(_q(f) + ' VARCHAR' for f in columns)})")


# Rows per INSERT in _insert: few statements for any table, and a bounded extra copy while each one runs.
LOAD_CHUNK: Final = 10_000


def _insert(con: duckdb.DuckDBPyConnection, raw: str, columns: list[str], rows: list[list[Any]]) -> None:
    """`rows` into the raw table, as bound values: text or NULL only, exactly as the publisher sent them.

    Each column's values go in as one bound list, and the lists are unnested side by side, row i from position i of
    each: one statement per LOAD_CHUNK rows. An executemany runs one INSERT per row, which made the first question
    on a full conference year of abstracts take over a minute (#166); the chunk caps the extra copy the lists make,
    since this connection may not spill to disk."""
    cols = ", ".join(f"unnest(${i}::VARCHAR[])" for i in range(1, len(columns) + 1))
    for start in range(0, len(rows), LOAD_CHUNK):
        chunk = rows[start : start + LOAD_CHUNK]
        values = [[r[i] for r in chunk] for i in range(len(columns))]
        # A VARCHAR list would cast any other value on the way in (2 becomes '2.0' beside a 1.5), so the raw
        # layer takes text or NULL only, exactly as the callers read it (hard rule 15).
        if any(v is not None and not isinstance(v, str) for vs in values for v in vs):
            raise ValueError(f"{raw}: load_live takes text or NULL values only, as the publisher sent them")
        con.execute(f"INSERT INTO {_q(raw)} SELECT {cols}", values)  # quoted identifiers, bound values


_SHA256 = re.compile(r"[0-9a-f]{64}")
# The provenance columns every raw row carries: dbt_raw.SNAPSHOT_COLUMN and SHA256_COLUMN, named here so the server
# never imports dbt (tests/test_live_models.py checks both).
SNAPSHOT_COLUMN: Final = "_snapshot_id"
SHA256_COLUMN: Final = "_raw_sha256"


@dataclass(frozen=True)
class LiveProvenance:
    """The provenance every row of a live read carries (hard rule 8): the read's snapshot id and the sha256 of every
    raw file its records were parsed from, in fetch order. Two named fields of different types, so the two can't be
    swapped; built from the read's manifest by live_provenance. Joined into the raw table's provenance columns in
    one place (columns), as dbt's raw plugin writes a stored load's."""

    snapshot_id: str
    raw_sha256: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.snapshot_id, str)
            or not self.snapshot_id.strip()
            or _SHA256.fullmatch(self.snapshot_id)
        ):
            raise ValueError("a live read's provenance names its snapshot id, which is not a sha256")
        if (
            not isinstance(self.raw_sha256, tuple)
            or not self.raw_sha256
            or not all(isinstance(h, str) and _SHA256.fullmatch(h) for h in self.raw_sha256)
        ):
            raise ValueError("a live read's provenance names each raw file by its sha256 (64 hex digits)")

    def columns(self) -> dict[str, str]:
        """The value of each provenance column (dbt_raw.PROVENANCE) on every raw row: the snapshot id, and the raw
        sha256s space-separated, as a stored load's rows carry them."""
        return {SNAPSHOT_COLUMN: self.snapshot_id, SHA256_COLUMN: " ".join(self.raw_sha256)}


def live_provenance(manifest: Manifest) -> LiveProvenance:
    """The provenance every row of a live read carries: its snapshot id and every raw sha256."""
    return LiveProvenance(manifest.snapshot_id, tuple(manifest.raw_sha256))


def run_models(
    con: duckdb.DuckDBPyConnection,
    ds: Dataset,
    records: list[dict[str, Any]],
    provenance: LiveProvenance,
    on_models: OnModels | None = None,
) -> Staged:
    """Run a live-only source's compiled models over the records, in memory: raw, then staging (with the lake's
    staging checks), then intermediate (where the contract's quality rules run, as dbt runs them), then the mart,
    kept as the table named after the dataset. Every other relation is dropped, and a refusal leaves nothing.

    The mart's own dbt tests then run on it, as the fixture build (make transform) runs them: its row count
    against intermediate, each status column's declared values, each not-null column, and its warnings
    (mart_rules). They join the contract rules' record, so a failure reaches the answer as a plain-words caveat
    and a check that could not run keeps the source from answering (quality.unchecked_message), as a contract
    rule's does: they don't rely on the mart staying a projection of intermediate."""
    stg, inter, mart = models_for(ds)
    checks = mart_rules(mart, inter["name"])
    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    if compiled_models_file().get("raw_relation") != LIVE_RAW:
        raise LiveModelsUnavailable(
            f"{ds.id}: its compiled models read another raw table than {LIVE_RAW}, so it can't be read live until "
            "they are regenerated (make contracts)"
        )
    name = LIVE_RAW.format(id=ds.id)  # this constant, never a format string from the data file
    raw = _q(name)
    con.execute("SET max_temp_directory_size = '0B'")  # never spill rows from a restricted source to disk
    carried = provenance.columns()
    named = list(compiled_models_file().get("provenance_columns") or [])
    if sorted(named) != sorted(carried):
        raise LiveModelsUnavailable(
            f"{ds.id}: its compiled models read other provenance columns than {', '.join(sorted(carried))}, so it "
            "can't be read live until they are regenerated (make contracts)"
        )
    columns = [*fields, *named]
    values = [carried[c] for c in named]  # by name, never by position
    _raw_table(con, name, columns)
    try:
        _insert(con, name, columns, [[*(r.get(f) for f in fields), *values] for r in records])
        present = {k for r in records for k in r} or None
        report = stage_compiled(
            con, ds.entry, ds.contract, raw, stg["sql"], table=stg["name"], temp=True, present=present
        )
        con.execute(f"CREATE TEMP VIEW {_q(inter['name'])} AS {inter['sql']}")
        quality = check_rules(con, ds.contract, inter["name"])  # on intermediate, as dbt runs them
        con.execute(f"CREATE TEMP TABLE {_q(ds.id)} AS {mart['sql']}")
        own = run_rules(con, ds.id, checks)  # before intermediate is dropped: the row count compares with it
        quality = quality.plus(own)
        if on_models is not None:  # while intermediate is still there (kept_live saves it with the mart)
            on_models(inter["name"], mart["name"])
    except Exception:
        con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
        raise
    finally:
        con.execute(f"DROP VIEW IF EXISTS {_q(inter['name'])}")
        con.execute(f"DROP TABLE IF EXISTS {_q(stg['name'])}")
        con.execute(f"DROP TABLE IF EXISTS {raw}")
    return Staged(report, quality)
