"""Live sources: restricted-licence data (e.g. WHO GHO, under WHO's dataset terms) served per request, never stored.

Share-alike terms would attach to anything derived from these sources, so nothing derived from them is ever
written to disk: no lake snapshot, no Parquet, no DuckDB file, no cache of the normalised table. The server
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
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC
from importlib import resources
from typing import Any, Final

import duckdb

from health_data_registry.registry import Dataset, load_yaml
from health_data_registry.staging import Staged, check_rules, raw_fields, stage_checked, stage_entry
from health_data_registry.store import Manifest, RawFetch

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


def is_live(ds: Dataset) -> bool:
    """A source whose terms forbid redistribution is served live, unless it is kept in its own private store
    (``private_store: true``, read through private.read_rows)."""
    return ds.entry.tier == "live"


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
            with asking(places):
                return fn(*args, **kwargs)

        inner.__dict__["asks_places"] = params  # read by the test that every tool taking a place records it
        return inner

    return wrap


def page_scope(ds: Dataset, places: Iterable[str] | None, key: Any) -> Scope | None:
    """The pages a live read needs for `places`: the declared place set's values whose place matches one asked
    (compared with `key`, the answer's own place matching), plus the set's `always` places. None reads every page:
    the source declares no places, or the question names none. A question naming none of its places scopes to the
    comparison places alone (the answer then says which places it has)."""
    from health_data_registry.source_config import HtmlTableConfig

    cfg = ds.entry.source.config()
    tpl = cfg.pages if isinstance(cfg, HtmlTableConfig) else None
    pset = tpl.place_set() if tpl is not None else None
    asked = list(places or ())
    if pset is None or pset.places is None or not asked:
        return None
    wanted = {key(p) for p in asked}
    rows = [
        row
        for row, place in zip(pset.values, pset.places, strict=True)
        if key(place) in wanted or place in pset.always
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


def scope_note(ds: Dataset, scope: Scope | None) -> list[str]:
    """What a scoped read's manifest says of itself, so no answer over it reads as the whole source."""
    held = scope_places(ds, scope)
    if not held:
        return []
    return [
        f"{SCOPE_NOTE}{', '.join(held)}: the places the question asked about and "
        f"those always read beside them for comparison. {ds.entry.title} has other places, each read when a "
        "question names it."
    ]


def covers(held: Scope | None, wanted: Scope | None) -> bool:
    """Does a read of `held` pages hold every page of `wanted`? (None is every page.)"""
    if held is None:
        return True
    if wanted is None:
        return False
    return all(wanted.get(f, frozenset()) <= held.get(f, frozenset()) for f in set(held) | set(wanted))


@dataclass(frozen=True)
class LiveTable:
    records: list[dict[str, Any]]
    manifest: Manifest
    fetched: float  # time.monotonic() when fetched
    dashboard: bool = False  # read with the browser: kept for DASHBOARD_TTL_S rather than LIVE_TTL_S
    scope: Scope | None = None  # the pages this read holds (page_scope); None: every page

    def fresh(self, now: float | None = None) -> bool:
        ttl = DASHBOARD_TTL_S if self.dashboard else LIVE_TTL_S
        return ((now if now is not None else time.monotonic()) - self.fetched) < ttl


def fetch_live(ds: Dataset, get: Any, scope: Scope | None = None) -> LiveTable:
    """Page through the publisher in memory and describe the result; nothing touches the disk. With `scope`, only
    those of the source's declared pages (html_table pages)."""
    from health_data_registry.adapters import method_digest, pages
    from health_data_registry.crawl import override_notes

    fields = sorted({c.source_field for c in ds.contract.columns})
    records: list[dict[str, Any]] = []
    fetches: list[RawFetch] = []
    layouts: dict[str, str] = {}
    provenance: dict[str, str] = {}
    for page in pages(ds.entry, get, fields=fields, live=True, scope=scope):
        fetches.append(page.fetch)
        layouts.update(page.layout)
        provenance.update(
            page.provenance
        )  # as crawl._refresh keeps it (e.g. resolved_from, an archive member)
        records += [{k: (None if v is None else str(v)) for k, v in r.items()} for r in page.records]
    if not fetches:
        raise ValueError(f"{ds.id}: the publisher returned nothing")
    retrieved = max(f.retrieved_at for f in fetches).astimezone(UTC)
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
            kept_note(ds, retrieved.isoformat()),
            *scope_note(ds, scope),
            *override_notes(get),
        ],
        layouts=layouts,
        method={"type": ds.entry.source.kind, "digest": method_digest(ds.entry), **provenance},
    )
    return LiveTable(
        records=records, manifest=m, fetched=time.monotonic(), dashboard=ds.entry.source.browser, scope=scope
    )


LIVE_MODELS = "live_models.yml"
LIVE_RAW = (
    "_live_raw_{id}"  # the raw table the compiled models read (transform_gen.LIVE_RAW; a test checks both)
)


class LiveModelsUnavailable(ValueError):
    """The compiled models for a live-only source are missing or were compiled from another contract version."""


@functools.cache
def compiled_models_file() -> dict[str, Any]:
    """live_models.yml, read once per process: the raw relation's name and provenance columns, and every live-only
    source's compiled staging, intermediate and mart."""
    text = resources.files("health_data_registry").joinpath(LIVE_MODELS).read_text(encoding="utf-8")
    return dict(load_yaml(text) or {})


def compiled_models() -> dict[str, Any]:
    return dict(compiled_models_file().get("datasets") or {})


def models_for(ds: Dataset) -> list[dict[str, str]]:
    """The source's compiled models in build order (staging, intermediate, mart), only when they were compiled from
    this contract version and these raw fields; refused in plain words otherwise, so an answer never comes from
    SQL written for another contract."""
    found = compiled_models().get(ds.id)
    why = None
    if found is None:
        why = "has no compiled models"
    elif str(found.get("contract_version")) != ds.contract.version:
        why = f"has models compiled for contract version {found.get('contract_version')}, not {ds.contract.version}"
    elif list(found.get("raw_fields") or []) != raw_fields(
        ds.entry, sorted({c.source_field for c in ds.contract.columns})
    ):
        why = "has models compiled for other publisher fields than its contract reads"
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
    return models


def load_live(
    con: duckdb.DuckDBPyConnection,
    ds: Dataset,
    records: list[dict[str, Any]],
    *,
    provenance: tuple[str, str] | None = None,
) -> Staged:
    """Load records into an in-memory table named after the dataset, the table every tool reads.

    A source whose models run in memory (a live read, or a private store with models: CatalogEntry.models_in_memory)
    runs its compiled dbt models (run_models): the table is its mart. `provenance` is the read's snapshot id and its
    raw sha256s, space-separated (live_provenance), carried on every row as dbt's raw plugin carries a stored load's.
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
        return run_models(con, ds, records, provenance)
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


def live_provenance(manifest: Manifest) -> tuple[str, str]:
    """The provenance every row of a live read carries: its snapshot id and its raw sha256s, space-separated."""
    return manifest.snapshot_id, " ".join(manifest.raw_sha256)


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def run_models(
    con: duckdb.DuckDBPyConnection, ds: Dataset, records: list[dict[str, Any]], provenance: tuple[str, str]
) -> Staged:
    """Run a live-only source's compiled models over the records, in memory: raw, then staging (with the lake's
    staging checks), then intermediate (where the contract's quality rules run, as dbt runs them), then the mart,
    kept as the table named after the dataset. Every other relation is dropped, and a refusal leaves nothing.

    The mart's own dbt tests (rows against intermediate, accepted statuses, not-null columns) don't run here: only
    the fixture build (make transform) runs them, and the compiled-SQL check ties this SQL to that build's. They
    hold by construction while each mart is a projection of its intermediate."""
    stg, inter, mart = models_for(ds)
    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    if compiled_models_file().get("raw_relation") != LIVE_RAW:
        raise LiveModelsUnavailable(
            f"{ds.id}: its compiled models read another raw table than {LIVE_RAW}, so it can't be read live until "
            "they are regenerated (make contracts)"
        )
    name = LIVE_RAW.format(id=ds.id)  # this constant, never a format string from the data file
    raw = _q(name)
    con.execute("SET max_temp_directory_size = '0B'")  # never spill rows from a restricted source to disk
    columns = [*fields, *compiled_models_file()["provenance_columns"]]
    _raw_table(con, name, columns)
    try:
        _insert(con, name, columns, [[*(r.get(f) for f in fields), *provenance] for r in records])
        present = {k for r in records for k in r} or None
        report = stage_entry(
            con, ds.entry, ds.contract, raw, table=stg["name"], temp=True, present=present, query=stg["sql"]
        )
        con.execute(f"CREATE TEMP VIEW {_q(inter['name'])} AS {inter['sql']}")
        quality = check_rules(con, ds.contract, inter["name"])  # on intermediate, as dbt runs them
        con.execute(f"CREATE TEMP TABLE {_q(ds.id)} AS {mart['sql']}")
    except Exception:
        con.execute(f"DROP TABLE IF EXISTS {_q(ds.id)}")
        raise
    finally:
        con.execute(f"DROP VIEW IF EXISTS {_q(inter['name'])}")
        con.execute(f"DROP TABLE IF EXISTS {_q(stg['name'])}")
        con.execute(f"DROP TABLE IF EXISTS {raw}")
    return Staged(report, quality)
