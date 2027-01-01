"""Source adapters: a closed set of generic adapter types, each turning a catalog entry into raw fetches and records.

ADR 0016 (crawler factory). Every source is read by one type in ``TYPES``; what differs between two sources of a
type is their catalog config, plus named extensions (``adapters.extensions``), never code. A type declares its
behaviour as capabilities (what it accepts, what a browser load keeps, whether it checks its own layout, which
runner builds it) rather than being tested by name anywhere else.

Adapters never change a value. They page through the publisher, keep every response's bytes for the raw store, and
hand back records keyed by the publisher's own field names; the contract does the rest. ``pages`` is the one way
in: it keeps every fetch inside the source's own scope, and runs the row-level guard (hard rule 4) on every page
and every table a page was read from, whatever the type, with no way to switch it off.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from health_data_registry import source_config
from health_data_registry.adapters.errors import LayoutError
from health_data_registry.registry import AreaFigure, CatalogEntry
from health_data_registry.source_config import Strict
from health_data_registry.store import RawFetch

if TYPE_CHECKING:
    from health_data_registry.access import RequestBudget

Fetcher = Callable[[str], RawFetch]
__all__ = ["LayoutError"]  # re-exported: every type's layout error subclasses it (adapters/errors.py)


@dataclass(frozen=True)
class GuardTable:
    """One table a page's records were read from, by its own field labels: checked by the row guard as it is."""

    name: str
    fields: Sequence[str]
    rows: Sequence[Mapping[str, Any]] = ()
    # For a spreadsheet's header row: the linked file, the worksheet, and every other text cell below it as
    # (its column's header, its text), so a contract's declared area figures can be taken there and nowhere else.
    file: str = ""
    sheet: str = ""
    # Whether a declaration may be taken here: the sheet's first row is the header and every cell below is under one.
    declarable: bool = False
    elsewhere: Sequence[tuple[str, str]] = ()


@dataclass(frozen=True)
class Page:
    fetch: RawFetch
    records: list[dict[str, Any]]
    # The sha256 of each table's column list this page was read from (Tableau worksheets), for the manifest.
    layout: dict[str, str] = field(default_factory=dict)
    # The tables the records were projected from, when that is not the records themselves (dashboard worksheets):
    # the core guards each one by its own labels as well as the page.
    tables: tuple[GuardTable, ...] = ()
    # Provenance beyond the fetched URL: the member read inside an archive and its own sha256 (manifest notes).
    provenance: dict[str, str] = field(default_factory=dict)
    # Records that couldn't be read, each as set_aside makes it: listed beside the load, never dropped silently.
    rejected: tuple[dict[str, str], ...] = ()
    # Why the row guard reads this page as one row per person (field names, never a value); "" when it doesn't.
    person_level: str = ""
    # The tables of this page held back by the row guard, named as a person reads them; their rows are left out.
    held: tuple[str, ...] = ()


def set_aside(text: str, reason: str) -> dict[str, str]:
    """One record that couldn't be read: its sha256 and why. Never its values, which the person-level guard can't
    judge without column names."""
    return {"sha256": hashlib.sha256(text.encode()).hexdigest(), "reason": reason}


def not_objects(values: list[Any]) -> tuple[dict[str, str], ...]:
    """The entries of a JSON row array that aren't objects, as rejected records."""
    reason = "not a JSON object"
    return tuple(set_aside(json.dumps(v), reason) for v in values if not isinstance(v, dict))


@dataclass(frozen=True)
class Read:
    """What a type's reader gets: the entry, its validated config, a scoped getter and the read's limits."""

    entry: CatalogEntry
    config: Any
    get: Fetcher
    max_rows: int | None = None
    fields: list[str] | None = None
    live: bool = False
    lake: Path | None = None  # where a long crawl keeps its checkpoints and pace (refresh only)
    pace_for: Callable[[str], float] | None = (
        None  # the access policy's pace for a host, when the getter has one
    )
    # Reads a host's robots.txt now through the getter's access policy (a request of its own, unless a copy under a
    # day old is held), so pace_for counts its Crawl-delay; True when its rules are known. None: no policy to ask.
    read_robots: Callable[[str], bool] | None = None
    # A read scoped to some of the pages a type declares (html_table's page parameters): field -> values asked for.
    # None reads every declared page. A type that declares no page parameters refuses any scope.
    scope: Mapping[str, frozenset[str]] | None = None
    # The requests this run may send (access.RequestBudget), for a crawl read in slices (listing.py); None: no limit.
    requests: RequestBudget | None = None


@dataclass(frozen=True)
class AdapterType:
    """One generic adapter type and its declared capabilities."""

    name: str
    config_model: type[Strict]
    pages: Callable[[Read], Iterator[Page]] | None  # None: built by its own runner, never paged here
    publisher_fields: Callable[[CatalogEntry, Fetcher], set[str]] | None
    version: str = "1"  # bumped when a change to the type changes the records it hands on (snapshot identity)
    accept: str = "application/json"  # the media types it asks the publisher for
    browser_capture: tuple[str, ...] = ()  # response paths a browser load keeps (the data, not the page)
    checks_layout_on_read: bool = False  # no separate drift check: every read checks the layout itself
    runner: Literal["refresh", "harvest"] = "refresh"
    follows_redirects: bool = True  # False: one call is one request; a redirect is reported, not followed
    host_is_publisher: bool = True  # False: its hosts are shared APIs, so a busy message names the host
    build_command: str | None = None  # how its private store is built, with {source} fields (refresh refuses)
    # Exact paths on the source's host the type reads besides its catalogued URLs (Socrata's column metadata).
    own_paths: Callable[[CatalogEntry], list[str]] = lambda _entry: []
    # Metadata the type adds to every row it reads (hard rule 15): its contract declares a column reading each.
    adds_fields: tuple[str, ...] = ()
    # A read can be scoped to some of the pages its config declares (Read.scope); a type without it refuses a scope.
    scoped_pages: bool = False
    # Its config may declare a POST request (ADR 0021): the core sends it, and the type picks a body by position.
    takes_request: bool = False
    # Our own read timeout on a declared request is retried like any read's. False: the publisher may still be working
    # on it, so it is not sent again, as after its own gateway timeout (ADR 0023 section 6).
    resends_timed_out_request: bool = True
    # Parses a large file from disk in chunks (RawFetch.path), so it is never held whole in memory.
    reads_files: bool = False
    # (when the publisher last changed its rows, how many it says there are), asked before and after a full load
    # to tell whether the table changed while it was paged; None: the type has no such check.
    load_state: Callable[[CatalogEntry, Fetcher], tuple[int, int]] | None = None
    # A type that looks up the records other catalogued stores hold (openalex_harvest), run as `ingest`'s own
    # "lookup" kind.
    looks_up_stores: bool = False
    # (host, environment variable): the one host a request of this type carries `Authorization: Bearer` to, and
    # where the key is read from. Declared by the type, never by a catalog entry, so no entry can name a secret.
    bearer: tuple[str, str] | None = None
    # A harvest type that reads what one search term selects, a publication year at a time (eutils_harvest), rather
    # than a conference's catalogued supplements (doi_harvest).
    selects_by_term: bool = False


TYPES: dict[str, AdapterType] = {}

# Metadata a document type adds to every row it reads (hard rule 8); defined in source_config.
DOCUMENT_FIELDS = source_config.DOCUMENT_FIELDS


def document_fields(fetch: RawFetch) -> dict[str, str]:
    """The provenance of the document a row was read from: its URL with any key stripped, the sha256 of its raw
    bytes and when it was fetched (ISO 8601, UTC)."""
    from health_data_registry.access import redact_url

    return dict(
        zip(
            DOCUMENT_FIELDS,
            (redact_url(fetch.url), fetch.sha256, fetch.retrieved_at.isoformat()),
            strict=True,
        )
    )


def with_document(records: Sequence[Mapping[str, Any]], fetch: RawFetch) -> list[dict[str, Any]]:
    """``records``, each with its document's provenance; a publisher label named like one is refused."""
    meta = document_fields(fetch)
    clash = sorted({k for r in records for k in r} & set(meta))
    if clash:
        raise LayoutError(
            f"the publisher's own labels include {', '.join(clash)}, a name kept for provenance"
        )
    return [{**r, **meta} for r in records]


def register(t: AdapterType) -> AdapterType:
    if t.name in TYPES:
        raise ValueError(f"adapter type {t.name} is registered twice")
    TYPES[t.name] = t
    return t


def adapter_type(entry: CatalogEntry) -> AdapterType:
    """The registered type that reads this entry; an unknown type is refused, never read as some other type."""
    t = TYPES.get(entry.source.kind)
    if t is None:  # the catalog model only accepts registered names; a type missing from TYPES is refused
        raise ValueError(f"{entry.id}: no adapter type is named {entry.source.kind!r}")
    return t


def _names_a_place(record: Mapping[str, Any]) -> bool:
    """Whether the record holds a ZIP code or city value."""
    from health_data_registry.adapters.row_guard import person_kind

    return any(person_kind(k) in ("zip", "city") and str(v or "").strip() for k, v in record.items())


def _figures_for_records(
    figures: Sequence[AreaFigure], records: Sequence[Mapping[str, Any]]
) -> list[AreaFigure]:
    """A declaration for the records check only when view and worksheet are on every record and every record that
    names a place came from that figure's table. Missing keys, or a place from another worksheet, apply none."""
    from health_data_registry.adapters.row_guard import record_table

    if not figures or not records or any(record_table(r) is None for r in records):
        return []
    place_rows = [r for r in records if _names_a_place(r)]
    if not place_rows:
        return []
    return [f for f in figures if all(record_table(r) == f.table for r in place_rows)]


def guard_page(name: str, page: Page, *, live: bool = False, figures: Sequence[AreaFigure] = ()) -> Page:
    """Hard rule 4's detection, for every page of every type: each table the page was read from, then the records
    handed on. A type cannot opt out: this is the only way a page leaves ``pages``.

    Ingestion gets the data in (ADR 0029): a page that reads as one row per person is handed on with the flag
    (``person_level``), and nothing is refused or deleted for it. What the flag holds back is serving: a live
    read, which answers from the page itself, is still refused here.

    ``figures`` are the source contract's declared area figures, each taken for its own table (and for the records,
    whose rows from that table carry it); with none passed the check is as strict as it can be.
    """
    from health_data_registry.adapters.row_guard import RowLevelRefused, check_grain

    try:
        held = _check_tables(name, page, live, figures)
        records = [r for r in page.records if _held_as(r) not in held]
        if held and not records:  # nothing left to load without them: the page is flagged whole
            raise RowLevelRefused(next(iter(held.values())))
        fields = list(dict.fromkeys(k for r in records for k in r))
        check_grain(name, fields, records, figures=_figures_for_records(figures, records))
    except RowLevelRefused as e:
        if live:
            raise
        return replace(page, person_level=str(e))
    if not held:
        return page
    said_why = _held_said(page, held)
    aside = tuple(
        set_aside(why, f"{said}: held back by the person-level row check") for said, why in said_why
    )
    # A field only the held tables carry is empty on the rows kept, not gone from the publisher's layout.
    held_only = dict.fromkeys(k for r in page.records if _held_as(r) in held for k in r)
    kept = [{**dict.fromkeys(held_only), **r} for r in records]
    return replace(
        page, records=kept, rejected=page.rejected + aside, held=tuple(said for said, _why in said_why)
    )


def _held_as(record: Mapping[str, Any]) -> str | None:
    """The table a record is held back with: a spreadsheet's worksheet, or a dashboard's "<view>/<worksheet>"."""
    from health_data_registry.adapters.row_guard import record_table

    sheet = record.get("sheet_name")
    return str(sheet) if sheet is not None else record_table(record)


def _check_tables(name: str, page: Page, live: bool, figures: Sequence[AreaFigure]) -> dict[str, str]:
    """Each table of the page through the row guard. A table the contract declares figures on is held back alone,
    returned with why, so the rest of the page still loads: a dashboard's on every read, a spreadsheet's worksheet
    on a read that is kept. Any other table that is refused refuses the page."""
    from health_data_registry.adapters.row_guard import RowLevelRefused, check_grain

    declared = {(f.file, f.table) for f in figures}
    held: dict[str, str] = {}
    # A dashboard table is held only when every record says which table it came from, so its rows can be left out.
    tagged = all(_held_as(r) is not None for r in page.records)
    for table in page.tables:
        where = (table.file, table.sheet) if table.file else ("", table.name)
        mine = [f for f in figures if (f.file, f.table) == where and (table.declarable or not table.file)]
        try:
            check_grain(
                f"{name}: {table.name}",
                list(table.fields),
                table.rows,
                figures=mine,
                elsewhere=table.elsewhere,
            )
        except RowLevelRefused as e:
            if where not in declared or (table.file and live) or not (table.file or tagged):
                raise
            held[table.sheet or table.name] = str(e)
    return held


def _held_said(page: Page, held: Mapping[str, str]) -> list[tuple[str, str]]:
    """Each held table as a person reads it (a worksheet with the file it is in), with why."""
    files = {t.sheet: t.file for t in page.tables if t.file and t.sheet in held}
    return [(f"{files[k]}, worksheet {k}" if k in files else k, why) for k, why in held.items()]


class _Distinct(str):
    """A provenance value two or more pages gave differently: the JSON list of the values, in page order."""

    values: tuple[str, ...]

    def __new__(cls, values: tuple[str, ...]) -> _Distinct:
        self = super().__new__(cls, json.dumps(values))
        self.values = values
        return self

    def __reduce__(self) -> tuple[type[_Distinct], tuple[tuple[str, ...]]]:
        return _Distinct, (self.values,)  # what a copy (dataclasses.asdict) is rebuilt from


def merge_provenance(read: dict[str, str], page: Mapping[str, str]) -> None:
    """Add one page's provenance to the read's (#737). A key given once, or the same way by every page, keeps the
    value as given; different values are all kept, each once, in page order, as a JSON list. Nothing is refused
    (ADR 0029) and no page's value wins."""
    for key, value in page.items():
        had = read.get(key)
        if had is None:
            read[key] = value
            continue
        seen = had.values if isinstance(had, _Distinct) else (had,)
        given = (
            value.values if isinstance(value, _Distinct) else (value,)
        )  # a read of several pages, joined on
        if new := [v for v in given if v not in seen]:
            read[key] = _Distinct((*seen, *new))


def parse_page(content: bytes) -> Any:
    """A publisher's HTML page as a tree (adapters.html); a page too large or too deeply nested to read is refused
    as a layout change, in the same plain words as any other."""
    from health_data_registry.adapters.html import PageTooLarge, parse_html

    try:
        return parse_html(content)
    except PageTooLarge as e:
        raise LayoutError(str(e)) from e


class NoDeclaredRequest(LayoutError):
    """A source's declared request can't be sent: the getter isn't bound to the source, or it declares none."""


@dataclass(frozen=True)
class Scoped:
    """A getter checked against one source's scope (``scoped``), and the one way to send its declared request.

    ``declared()`` sends every body the source declares to its own ``api_url`` (the normalised address the scope
    check passed), in declared order, and yields one fetch per body as it is read (ADR 0021): the adapter never
    holds, picks or builds a body, URL, header or method.
    """

    entry: CatalogEntry
    check: Callable[[str], str]
    inner: Fetcher
    declarer: Callable[[str], Iterator[RawFetch]] | None

    def __call__(self, url: str) -> RawFetch:
        return self.inner(self.check(url))

    def declared(self) -> Iterator[RawFetch]:
        if self.declarer is None:
            raise NoDeclaredRequest(
                f"{self.entry.id}: its declared request is sent only by the access-policy getter bound to it, so "
                "nothing was sent"
            )
        return self.declarer(self.check(self.entry.source.api_url))


def scoped(entry: CatalogEntry, get: Fetcher) -> Scoped:
    """``get``, refusing before any request a URL outside this source's own hosts and declared paths.

    The URL fetched is the normalised one that was checked (access.normalise), never the string as given: a path
    the check and the server would resolve differently (``a%2Fx/../..``) can't pass the one and reach the other.
    A getter that can be bound to one source (``for_source``) is: its redirects and the capabilities it fetches
    with are this source's, never decided by looking the URL up across the catalog.
    """
    from health_data_registry.access import ScopeRefused, in_scope, normalise

    own = adapter_type(entry).own_paths(entry)
    bind = getattr(get, "for_source", None)
    inner: Fetcher = bind(entry.source) if callable(bind) else get
    # Only a getter bound to this very source may send its declared request (never one found by URL prefix).
    declared_for = getattr(get, "declared_for", None)
    declarer = declared_for(entry.source) if callable(declared_for) and callable(bind) else None

    def checked(url: str) -> str:
        try:
            norm = normalise(url)
        except ScopeRefused:
            norm = None
        if norm is None or not in_scope(entry.source, norm, own_paths=own):
            from health_data_registry.access import redact_url

            raise ScopeRefused(
                f"{redact_url(url)} is outside what the catalog entry {entry.id} may read (its own hosts and "
                "declared paths), so it was not fetched"
            )
        return norm

    return Scoped(entry=entry, check=checked, inner=inner, declarer=declarer)


# Redirects followed for a resolving source's metadata or file, each a request checked on its own (resolve_file).
MAX_RESOLVE_HOPS = 3


def resolve_file(entry: CatalogEntry, get: Fetcher) -> tuple[RawFetch, RawFetch] | None:
    """The metadata at ``api_url`` and the file the source's ``resolve`` extension (the catalog allows one) names in
    it, as (metadata, file); None when the source names no resolve extension.

    The whole resolve step happens here, so a type that takes the ``resolve`` hook never holds the link and has no
    way to fetch it with a wider check (ADR 0016 section 4). The metadata is held to the entry's whole scope, the
    link to its own hosts and ``scope_paths`` alone (access.in_declared_scope); every hop of each is checked before
    it is asked for, and the address each answer came from is checked again after
    (tests/adapters/test_metastore_url.py holds every type that takes ``resolve`` to this).
    """
    from health_data_registry.access import in_declared_scope, in_scope
    from health_data_registry.adapters.extensions import resolved

    found = resolved(entry.source.extensions, "resolve")
    if not found:
        return None
    ext, args = found[0]
    own = adapter_type(entry).own_paths(entry)
    index = _hops(
        entry,
        get,
        entry.source.api_url,
        lambda u: in_scope(entry.source, u, own_paths=own),
        "its own hosts, catalogued URLs and declared paths",
    )
    link = ext.run(args, index.content, index.url)
    if not isinstance(link, str):
        raise LayoutError(f"{entry.id}: extension {ext.name} gave no link to read")
    file = _hops(
        entry,
        get,
        link,
        lambda u: in_declared_scope(entry.source, u),
        "its own hosts and the paths it declares for a link the publisher's metadata names",
    )
    return index, file


def _hops(
    entry: CatalogEntry, get: Fetcher, url: str, allowed: Callable[[str], bool], scope: str
) -> RawFetch:
    """``url`` through a getter that follows no redirect (crawl binds it so for a resolving source): each hop is
    checked by ``allowed`` before it is asked for, the URL asked for is the normalised one that was checked, and
    the address the answer came from is checked too, so a getter that followed a redirect itself can't land
    outside."""
    from health_data_registry.access import ScopeRefused, normalise, redact_url
    from health_data_registry.fetch import FetchRefused

    def refuse(u: str) -> ScopeRefused:
        return ScopeRefused(
            f"{redact_url(u)} is outside what the catalog entry {entry.id} may read ({scope}), so it was not fetched"
        )

    for _hop in range(MAX_RESOLVE_HOPS + 1):
        try:
            norm = normalise(url)
        except ScopeRefused:
            raise refuse(url) from None
        if not allowed(norm):
            raise refuse(url)
        try:
            raw = get(norm)
        except FetchRefused as e:
            if e.code != "too_many_redirects" or e.location is None:
                raise
            url = e.location
            continue
        if not allowed(raw.url):
            raise refuse(raw.url)
        return raw
    raise LayoutError(f"{entry.id}: the publisher redirected more than {MAX_RESOLVE_HOPS} times")


def pages(
    entry: CatalogEntry,
    fetcher: Fetcher,
    *,
    max_rows: int | None = None,
    fields: list[str] | None = None,
    live: bool = False,
    lake: Path | None = None,
    scope: Mapping[str, frozenset[str]] | None = None,
    requests: RequestBudget | None = None,
    figures: Sequence[AreaFigure] = (),
) -> Iterator[Page]:
    """Every page of a source, each checked by the row-level guard before it is handed on (hard rule 4).

    ``fields`` are the contract's source fields; when the source stages through an extension, the raw fields that
    extension reads are handed on instead (staging.raw_fields).
    """
    from health_data_registry.staging import raw_fields

    t = adapter_type(entry)
    if t.pages is None:
        raise ValueError(f"{entry.id} is not read through a portal adapter; it is built by its own command")
    if scope is not None and not t.scoped_pages:
        from health_data_registry.adapters.errors import PageScopeRefused

        raise PageScopeRefused(
            "This source is read whole: its pages can't be chosen by place, condition or year."
        )
    read = Read(
        entry=entry,
        config=entry.source.config(),
        get=scoped(entry, fetcher),
        max_rows=max_rows,
        fields=None if fields is None else raw_fields(entry, fields),
        live=live,
        lake=lake,
        pace_for=getattr(fetcher, "pace_for", None),
        read_robots=getattr(fetcher, "read_robots", None),
        scope=scope,
        requests=requests,
    )
    name = f"{entry.id} ({entry.source.host})"
    for page in t.pages(read):
        yield guard_page(name, page, live=live, figures=figures)


def publisher_fields(entry: CatalogEntry, fetcher: Fetcher) -> set[str]:
    """The field names the publisher serves today, for the contract drift check (any type that has one)."""
    t = adapter_type(entry)
    if t.publisher_fields is None or t.checks_layout_on_read:
        raise ValueError(f"{entry.id}: this source checks its layout itself on every read")
    return t.publisher_fields(entry, scoped(entry, fetcher))


def method_digest(entry: CatalogEntry) -> str:
    """A digest of everything besides the raw bytes that shapes a source's records: its type and the type's
    version, its config block (and, for the older types, their settings still on the shared block), and each
    extension's name, hook, arguments and version. Part of a snapshot's
    identity, so a config-only change builds a new snapshot instead of returning the old parse."""
    from health_data_registry.adapters.extensions import EXTENSIONS, _load
    from health_data_registry.source_config import LEGACY_FIELDS

    _load()
    t = adapter_type(entry)
    src = entry.source
    doc = {
        "type": t.name,
        "type_version": t.version,
        "config": src.config().model_dump(mode="json"),
        # The settings older types still keep on the shared block (https_csv's encoding, tableau's
        # views, a doi source's years), so a change to them is a new snapshot too.
        "legacy": {
            name: src.model_dump(mode="json", include={name}).get(name)
            for name, owner in sorted(LEGACY_FIELDS.items())
            if owner == t.name
        },
        "extensions": [
            {**use.model_dump(mode="json"), "version": EXTENSIONS[use.name].version}
            for use in entry.source.extensions
        ],
    }
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


def capabilities(entry: CatalogEntry) -> AdapterType:
    """The declared capabilities of the type that reads this entry (accept, runner, ...)."""
    return adapter_type(entry)


def _register_types() -> None:
    """Import the module that registers every type in TYPES (a static import, so a frozen build bundles it)."""
    from health_data_registry.adapters import _types

    del _types  # imported only so each type registers itself


_register_types()
