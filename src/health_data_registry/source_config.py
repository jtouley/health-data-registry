"""The catalog schema of the crawler factory (ADR 0016): adapter type names and each type's strict config block.

A catalog entry's ``source`` names one adapter type (``type:``, or the older ``portal:`` for one release) and gives
that type's config as a block named after it. Every model here is strict (``extra="forbid"``, frozen), so a typo in
a catalog entry (``zip_memeber``, ``max_document``) is refused at load instead of silently switching a check off.

Safety caps are integers with a floor and a type-owned ceiling: ``0``, a negative number, ``null`` or a value past
the ceiling is refused, never read as "no cap". Patterns that scope a crawl are compiled when the catalog loads, are
matched whole (``fullmatch``) against a normalised path, and run on RE2, a linear-time engine, over input of bounded
length, because they run over pages a publisher controls.

This module imports nothing from the package, so ``registry.py`` can use it without an import cycle; the behaviour
of each type (how it pages, what it accepts, its capabilities) lives in ``adapters`` (``adapters.TYPES``).
"""

from __future__ import annotations

import codecs
import functools
import importlib
import re
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from health_data_registry.fetch import MAX_POST_BODY

# The closed set of adapter types (ADR 0016: a new type is a new ADR). adapters.TYPES registers one behaviour for
# each, and a test checks that the two agree.
TypeName = Literal[
    "socrata",
    "odata",
    "https_csv",
    "https_file",
    "html_table",
    "pdf_table",
    "tableau",
    "doi",
    "dashboard_export",
    "eutils",
    "openalex",
]
TYPE_NAMES: Final[tuple[str, ...]] = get_args(TypeName)
# The older ``portal:`` values, read for one release, and the type each one means.
PORTAL_TYPES: Final[dict[str, str]] = {
    "socrata": "socrata",
    "who_gho": "odata",
    "https_csv": "https_csv",
    "tableau": "tableau",
    "doi": "doi",
}
# Source fields that belong to one type and sit on the shared block for one release (they predate the nested
# blocks). Set on a source of another type, they are refused: one place for each setting.
LEGACY_FIELDS: Final[dict[str, str]] = {
    "encoding": "https_csv",
    "tableau": "tableau",
    "supplements": "doi",
    "enrich_hosts": "doi",
    "conference": "doi",
    "conference_name": "doi",
}
# Legacy fields another type may also give: a listing of conference abstracts (html_table, shape listing) names its
# conference on every row as the DOI conferences do, so the research index finds it by that name.
ALSO_FOR: Final[dict[str, frozenset[str]]] = {"conference_name": frozenset({"html_table", "eutils"})}
# Legacy fields a type cannot do without.
REQUIRED_LEGACY: Final[dict[str, tuple[str, ...]]] = {
    "tableau": ("tableau",),
    "doi": ("supplements", "conference", "conference_name"),
}
# Types whose nested block must be given (it has a setting with no safe default).
BLOCK_REQUIRED: Final[frozenset[str]] = frozenset(
    {"https_file", "html_table", "pdf_table", "dashboard_export", "eutils"}
)

# The longest text a catalogued pattern is ever matched against; longer input is refused before matching.
MAX_MATCH_INPUT: Final = 2048
HOOKS: Final[tuple[str, ...]] = ("resolve", "locate", "parse", "staging")
Hook = Literal["resolve", "locate", "parse", "staging"]
# Which hooks each type runs. A staging hook runs in the shared projection, so every type that stores or stages
# records takes one; the rest run inside the type's own reader.
TYPE_HOOKS: Final[dict[str, frozenset[str]]] = {
    "socrata": frozenset({"staging"}),
    "odata": frozenset({"staging"}),
    "https_csv": frozenset({"staging"}),
    "https_file": frozenset({"resolve", "locate", "staging"}),  # resolve: the link from dataset metadata
    "html_table": frozenset({"parse", "staging"}),
    "pdf_table": frozenset({"parse", "staging"}),  # parse: facts the document prints once, from its text
    "tableau": frozenset({"staging"}),
    "doi": frozenset({"staging"}),
    "dashboard_export": frozenset({"staging"}),
    "eutils": frozenset({"staging"}),
    "openalex": frozenset({"staging"}),
}


class _AddedLater:
    """The mark of a config field added after the sources that don't set it had their method digests (LATER)."""


# Every field added to an adapter config, or to a model inside one, is declared ``Annotated[<type>, LATER]``. It is
# then left out of the dumped config while it equals its default, so it never changes the method digest
# (adapters.method_digest), and so the snapshot identity, of a source that doesn't use it (#603).
# tests/adapters/test_digest_fields.py fails on a field added without the mark.
LATER: Final = _AddedLater()


class Strict(BaseModel):
    """The base of every catalog model: unknown keys are refused and a loaded value never changes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # One serializer for every model: pydantic keeps only the last a class declares, so no subclass declares one.
    @model_serializer(mode="wrap")
    def _later_at_default_left_out(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for name, f in type(self).model_fields.items():
            if LATER in f.metadata and getattr(self, name) == f.get_default(call_default_factory=True):
                data.pop(name, None)
        return data


def cap(default: int, *, ceiling: int, floor: int = 1) -> Any:
    """A bounded safety cap: an integer from ``floor`` to ``ceiling``; never ``None`` or 0 meaning "no cap"."""
    return Field(default=default, ge=floor, le=ceiling)


@functools.lru_cache(maxsize=512)
def compile_pattern(pattern: str, *, ignore_case: bool = False) -> Any:
    """A catalogued pattern compiled for RE2, the linear-time engine every catalogued pattern runs on.

    RE2 never backtracks, so a crafted page can't stall a crawl; it refuses what it can't run in linear time
    (back-references, look-arounds), and so a pattern that uses them is refused when the catalog loads.
    """
    import re2

    try:
        return re2.compile(f"(?i){pattern}" if ignore_case else pattern)
    except re2.error as e:
        detail = e.args[0].decode() if e.args and isinstance(e.args[0], bytes) else str(e)
        raise ValueError(
            f"{pattern!r} can't be matched in linear time (RE2 refuses it: {detail}); write it without "
            "back-references or look-arounds"
        ) from e


def safe_pattern(pattern: str, *, groups: int | None = None) -> str:
    """Check a catalogued pattern: it compiles for RE2, and has ``groups`` groups when given."""
    compiled = compile_pattern(pattern)
    if groups is not None and compiled.groups != groups:
        raise ValueError(f"{pattern!r} must have exactly {groups} group(s), it has {compiled.groups}")
    return pattern


# A scope_paths pattern puts every path it matches whole on the source's own hosts in scope: for a link publisher
# metadata names (a resolve extension), the patterns are the whole limit. A catch-all ("/.*") would make that limit
# empty, so every path a pattern can match must start with the same literal first segment ("/provider-data/",
# "/view/", or a whole literal path such as "/search"). That segment is the only floor: a folder-wide pattern such as
# "/provider-data/.*" is allowed, and how wide is too wide inside the publisher's own folder is the catalog
# reviewer's call (#560).
#
# The check reads the pattern's parse tree, not its text, so a top-level alternation ("/view/x|/[^a].*"), a
# repeat ("/view/?.*") or a class ("/[a-z]+/") can't satisfy it with its first characters alone. Python's parser
# factors a prefix common to every branch, so "/view/x|/view/y" is the literal "/view/" and is kept.
_SEGMENT_CHARS: Final = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~!$&'()*+,;=:@%"
)


def _literal_first_segment(pattern: str) -> bool:
    """Whether every match of ``pattern`` starts with "/", one or more literal path characters, then "/" or its end."""
    # The standard library's own regex parser (re._parser and re._constants); untyped in typeshed, hence importlib.
    c = importlib.import_module("re._constants")
    _parser = importlib.import_module("re._parser")

    try:
        items = list(_parser.parse(pattern))
    except (re.error, OverflowError, RecursionError):
        return False  # written in syntax only RE2 reads, so it can't be checked: refused, never let through
    if items and items[0] in ((c.AT, c.AT_BEGINNING), (c.AT, c.AT_BEGINNING_STRING)):
        items = items[1:]
    if not items or items[0] != (c.LITERAL, ord("/")):
        return False
    rest = items[1:]
    segment = 0
    while segment < len(rest) and rest[segment][0] is c.LITERAL and chr(rest[segment][1]) in _SEGMENT_CHARS:
        segment += 1
    if segment == 0:
        return False
    after = rest[segment:]
    return not after or after[0] == (c.LITERAL, ord("/")) or after == [(c.AT, c.AT_END)]


def scope_pattern(pattern: str) -> str:
    """A catalogued scope_paths pattern: RE2 (safe_pattern), and every match starts with one literal path segment."""
    safe_pattern(pattern)
    if any(ch.isspace() or not ch.isprintable() for ch in pattern):
        raise ValueError(
            f"scope_paths {pattern!r} contains a space, line break or control character, which no URL path holds; "
            "remove it (a YAML block scalar can leave a trailing line break)"
        )
    if not _literal_first_segment(pattern):
        raise ValueError(
            f"scope_paths {pattern!r} must start with a literal first path segment such as '/provider-data/', "
            "shared by every alternative, so it can't reach every path on the host; put a '|' after that segment "
            "or write one pattern per folder"
        )
    return pattern


def check_selector(selector: str) -> str:
    """A CSS selector the HTML reader supports (adapters.html), checked when the catalog loads."""
    from health_data_registry.adapters.html import SelectorError, parse_selector

    try:
        parse_selector(selector)
    except SelectorError as e:
        raise ValueError(str(e)) from e
    return selector


def match_whole(pattern: str, text: str) -> Any:
    """``fullmatch`` of a catalogued pattern, with RE2, on bounded input: what every scope check uses.

    The match (``group``, ``groups``), or None; input longer than MAX_MATCH_INPUT never matches."""
    if len(text) > MAX_MATCH_INPUT:
        return None
    return compile_pattern(pattern).fullmatch(text)


# --------------------------------------------------------------------------------------------- per-type blocks


class SocrataAskBy(Strict):
    """A table too big to read whole on a question (a source read live): each read asks SODA only for the rows of the
    states the question names, and of its years where it gives them. A question naming no state reads nothing."""

    place_field: str = Field(pattern=r"^[a-z][a-z0-9_]*$")  # the publisher's column holding the state
    place_values: Literal["postal_lower"]  # how that column writes a state: its two-letter code, lower case
    date_field: str = Field(pattern=r"^[a-z][a-z0-9_]*$")  # a text or date column written YYYY-MM-DD...


class Fetching(Strict):
    """How a private-store job reads this source's publisher (ingest.py): asking for nothing it
    already holds, and leaving the whole host alone after a refusal."""

    # The least seconds between two requests. It can only slow a read: never under the 10 s of the access policy.
    file_gap_s: float = Field(default=10.0, ge=10.0, le=3_600.0, allow_inf_nan=False)
    # After a refusal (401, 403, 429 or a block page), how long no job asks that host for anything.
    refused_wait_hours: int = cap(168, ceiling=1_440, floor=24)
    # A scheduled run leaves a source alone for this long after a pass that read everything, and a file with no
    # edition marker is not asked about again within it.
    recheck_days: int = cap(6, ceiling=90)
    # Query parameters whose value changes with each edition of a file (a publisher's revision id): a saved file
    # whose whole address is unchanged is then never asked for again.
    version_params: list[str] = Field(default_factory=list)


class SocrataConfig(Strict):
    """SODA 2.x: rows per page (this repo's default, 50,000; SODA itself returns 1,000 when no $limit is sent)."""

    page_size: int = cap(50_000, ceiling=50_000)
    # Which columns each page asks for. "contract" names the contract's columns in $select, and a list too long for
    # one link is refused. "all" sends no $select and fetches every column the publisher serves, for a contract too
    # wide for one link (NHSN's 322); staging still reads only the contract's columns. Declared here, so a reviewer
    # sees it and it is part of the source's method digest.
    select: Annotated[Literal["contract", "all"], LATER] = "contract"
    max_pages: Annotated[int, LATER] = cap(10_000, ceiling=10_000)
    ask_by: Annotated[SocrataAskBy | None, LATER] = None


class ODataConfig(Strict):
    """OData v4: the most ``@odata.nextLink`` pages read before the source is refused as changed."""

    max_pages: int = cap(200, ceiling=1_000)


class HttpsCsvConfig(Strict):
    """https_csv keeps its settings (``encoding``) on the shared block for one release; no block."""


def _member_path(v: str, field: str) -> str:
    if not v or v.startswith(("/", "\\")) or "\\" in v or any(p in ("", ".", "..") for p in v.split("/")):
        raise ValueError(f"{field} {v!r} must be a plain relative path inside the archive (no /, .., or \\)")
    return v


class PrintedField(Strict):
    """A value the file prints once, above its header, carried on every record (HttpsFileConfig.printed_fields)."""

    field: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    row: int = Field(ge=1, le=50)  # 1-based, above the header row
    pattern: str

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v, groups=1)


class FileField(Strict):
    """A value a file's cells print once ("Data as of ..."), carried on every record of that file
    (HttpsFileConfig.file_fields)."""

    field: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    pattern: str  # matched whole against each cell; its one group is the value

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v, groups=1)


class SectionLevel(Strict):
    """One level of the rows that head the rows under them in a csv or xlsx file (HttpsFileConfig.section_rows)."""

    field: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    # RE2, matched whole against the heading's text as stored, nothing trimmed. The pattern decides which rows are
    # headings rather than records, so list the publisher's headings literally ('Sex|Region of residencej'), never a
    # catch-all such as '.+': a row whose figures are all blank and whose label it matches would be read as a
    # heading. Each heading row read is recorded with the file's provenance (heading_rows).
    pattern: str

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v)


class LabelColumn(Strict):
    """A column the file prints with no label above it (its row labels, such as 'Male' and 'Total'), kept under a
    name the catalog gives (HttpsFileConfig.label_column)."""

    column: int = Field(default=1, ge=1, le=50)  # 1-based
    field: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")


_JSON_KEY: Final = r"^[A-Za-z][A-Za-z0-9_]{0,63}$"


class JsonRecords(Strict):
    """Where the records sit in a JSON document (https_file, format json): named top-level arrays of flat objects.

    Each array's objects are read as records keyed by the publisher's own field names, every number as the exact
    text the document holds (never re-rounded through a float). ``array_field`` is the field the adapter adds to
    every record, naming the array it came from (metadata, hard rule 15). ``document_fields`` are top-level scalar
    values the document prints once for all its arrays (a summary's year), copied onto each record under their own
    names, as pdf_table's parse hook copies facts a document prints once.
    """

    arrays: list[str] = Field(min_length=1, max_length=20)
    array_field: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    document_fields: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("arrays", "document_fields")
    @classmethod
    def _keys(cls, v: list[str]) -> list[str]:
        for k in v:
            if not re.fullmatch(_JSON_KEY, k):
                raise ValueError(
                    f"{k!r} is not a plain top-level JSON key (a letter, then letters, digits or _)"
                )
        if len(set(v)) != len(v):
            raise ValueError("a JSON key is listed twice")
        return v

    @model_validator(mode="after")
    def _apart(self) -> JsonRecords:
        if set(self.arrays) & set(self.document_fields):
            raise ValueError("a top-level key is either an array of records or a document field, not both")
        if self.array_field in self.document_fields:
            raise ValueError(
                "array_field names a field the adapter adds, so it can't also be a document field"
            )
        return self


class QueryYears(Strict):
    """One request per year: the catalogued ``api_url`` with ``?<param>=<year>`` for each year first..last.

    Each year's document is its own raw fetch. ``echo_field`` is the top-level field in which the document states
    the year it holds: a document whose value there is not the year asked for is refused, so a publisher that
    answers an unknown year with a default year is never read as that year.
    """

    param: str = Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")
    first: int = Field(ge=1900, le=2100)
    last: int = Field(ge=1900, le=2100)
    echo_field: str = Field(pattern=_JSON_KEY)

    @model_validator(mode="after")
    def _order(self) -> QueryYears:
        if not 0 <= self.last - self.first <= 60:
            raise ValueError("query years run from first to last, at most 60 years")
        return self


# ------------------------------------------------------------------------------------ declared POST requests
# ADR 0021: a publisher read endpoint that serves its data only to a POST is declared here, as data. The ceilings
# are bounds of this schema (ADR 0021 section 2): they limit what a catalog entry may ask the core to send, and
# raising one is a change to that record, not a config change.

MAX_BODY_BYTES: Final = (
    MAX_POST_BODY  # each serialised body: the fetcher's own ceiling, one constant for both
)
MAX_BODY_DEPTH: Final = 8  # nesting of objects and lists in a JSON body
MAX_TEXT: Final = 512  # any one key or text value
MAX_PARAM_VALUES: Final = 64  # values one parameter fills its list with
MAX_PARAM_VALUE: Final = 100_000
MAX_PARAMS: Final = 4
MAX_ELEMENT_KEYS: Final = 8
MAX_BODIES: Final = 8  # requests one https_file source sends to its api_url (atlasplus: MAX_ATLASPLUS_BODIES)
CONTENT_TYPES: Final[dict[str, str]] = {
    "json": "application/json; charset=utf-8",
    "form": "application/x-www-form-urlencoded",
}
ElementKind = Literal["number", "text"]


class BodyParam(Strict):
    """A declared parameter: fills the list at one top-level key of every body with one element per integer from
    ``first`` to ``last``, each shaped by ``each``, as whole JSON values (never text inside a string)."""

    at: str = Field(pattern=r"^/[^/~]{1,64}$")  # a JSON pointer of one step: a top-level key
    first: int = Field(ge=0, le=MAX_PARAM_VALUE)
    last: int = Field(ge=0, le=MAX_PARAM_VALUE)
    each: ElementKind | dict[str, ElementKind]

    @field_validator("each")
    @classmethod
    def _element(cls, v: ElementKind | dict[str, ElementKind]) -> ElementKind | dict[str, ElementKind]:
        if isinstance(v, dict):
            if not 0 < len(v) <= MAX_ELEMENT_KEYS:
                raise ValueError(f"an element shape has 1 to {MAX_ELEMENT_KEYS} keys")
            # Its keys are body keys like any other: text of bounded length, never a credential's name.
            _checked_value(dict.fromkeys(v, 0), 1, "a parameter's element shape")
        return v

    @model_validator(mode="after")
    def _bounded(self) -> BodyParam:
        if self.last < self.first:
            raise ValueError(f"a parameter range ends ({self.last}) before it starts ({self.first})")
        if self.last - self.first + 1 > MAX_PARAM_VALUES:
            raise ValueError(f"a parameter range may hold at most {MAX_PARAM_VALUES} values")
        return self

    @property
    def key(self) -> str:
        return self.at[1:]

    def elements(self) -> list[Any]:
        def one(kind: ElementKind, n: int) -> int | str:
            return n if kind == "number" else str(n)

        each = self.each
        if isinstance(each, dict):
            return [{k: one(kind, n) for k, kind in each.items()} for n in range(self.first, self.last + 1)]
        return [one(each, n) for n in range(self.first, self.last + 1)]


def _checked_value(value: Any, depth: int, where: str) -> None:
    """A declared body value: JSON with whole numbers, bounded depth and text, and no credential-named key."""
    from health_data_registry.access import _secret

    if depth > MAX_BODY_DEPTH:
        raise ValueError(f"{where}: the body nests deeper than {MAX_BODY_DEPTH} levels")
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, float):
        raise ValueError(f"{where}: a body holds whole numbers only, not {value!r}")
    if isinstance(value, str):
        if len(value) > MAX_TEXT:
            raise ValueError(f"{where}: a text value may be at most {MAX_TEXT} characters")
        return
    if isinstance(value, list):
        for i, v in enumerate(value):
            _checked_value(v, depth + 1, f"{where}[{i}]")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str) or not k or len(k) > MAX_TEXT:
                raise ValueError(f"{where}: {k!r} is not a body key (text of 1 to {MAX_TEXT} characters)")
            if _secret(k):
                raise ValueError(f"{where}: {k!r} is a credential's name; a declared request carries none")
            _checked_value(v, depth + 1, f"{where}.{k}")
        return
    raise ValueError(f"{where}: {type(value).__name__} is not a JSON value")


class PostRequest(Strict):
    """A declared POST to the source's own ``api_url`` (ADR 0021): fixed bodies, expanded when the catalog loads.

    Nothing here comes from a question, a tool argument, the environment, the clock or a response: the bodies are
    data in the catalog, and a parameter fills a declared empty list with whole JSON values. The core sends every
    body; an adapter never holds or chooses one. No header, URL or method other than POST can be declared.
    """

    method: Literal["POST"]
    encoding: Literal["json", "form"]
    bodies: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_BODIES)
    params: list[BodyParam] = Field(default_factory=list, max_length=MAX_PARAMS)

    @model_validator(mode="after")
    def _payloads_checked(self) -> PostRequest:
        keys = [p.key for p in self.params]
        if len(set(keys)) != len(keys):
            raise ValueError("each parameter fills a different key")
        self.payloads()  # every body expands, serialises and fits, or the catalog entry is refused
        return self

    @functools.cached_property
    def _serialised(self) -> tuple[bytes, ...]:
        import json
        from urllib.parse import urlencode

        out: list[bytes] = []
        for i, body in enumerate(self.bodies):
            where = f"request body {i + 1}"
            if not body:
                raise ValueError(f"{where} is empty (a POST with no body is a GET the endpoint should allow)")
            _checked_value(body, 1, where)
            if _has_id_text(body):
                raise ValueError(
                    f"{where}: an {{id_text: [...]}} value is read only on a dashboard_export atlasplus request "
                    "(ADR 0023)"
                )
            filled = dict(body)
            for p in self.params:
                if filled.get(p.key) != []:
                    raise ValueError(f"{where}: a parameter fills {p.at}, which the body must declare as []")
                filled[p.key] = p.elements()
            if self.encoding == "form":
                if not all(isinstance(v, str) for v in filled.values()):
                    raise ValueError(f"{where}: a form body maps text to text only")
                data = urlencode(sorted(filled.items())).encode("ascii")
            else:
                data = json.dumps(filled, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
            if len(data) > MAX_BODY_BYTES:
                raise ValueError(
                    f"{where} is {len(data):,} bytes; the most a body may be is {MAX_BODY_BYTES:,}"
                )
            out.append(data)
        if len(set(out)) != len(out):
            raise ValueError("two request bodies are the same; declare each once")
        return tuple(out)

    def payloads(self) -> tuple[bytes, ...]:
        """The exact bytes of each body, in declared order: what is sent and what provenance hashes."""
        return self._serialised

    @property
    def content_type(self) -> str:
        return CONTENT_TYPES[self.encoding]


# ADR 0023: AtlasPlus's data service takes one text value of integer ids joined by commas. An id_text value builds it
# from integers only, when the catalog loads; its ceilings, and the atlasplus body count, are bounds of this schema
# like ADR 0021's (ADR 0023 section 3).
MAX_ID_TEXT_IDS: Final = 256  # ids in one id_text value
MAX_ID_TEXT_CHARS: Final = 2048  # characters in one id_text value, commas included
MAX_ATLASPLUS_BODIES: Final = 32  # requests one atlasplus source sends to its api_url
ID_TEXT: Final = "id_text"


def _id_text(segments: Any, where: str) -> str:
    """The one text value an ``{id_text: [segment, ...]}`` declares: its integer ids in declared order, joined by
    ',' and nothing else (ADR 0023 section 2). A segment is a list of integers or a ``{first, last}`` range; text,
    floats, nested segments, ids outside 0 to MAX_PARAM_VALUE, a repeated id and a value past its ceilings are
    refused."""
    if not isinstance(segments, list) or not segments:
        raise ValueError(
            f"{where}: id_text lists one or more segments (a list of ids, or a {{first, last}} range)"
        )
    ids: list[int] = []
    for k, seg in enumerate(segments):
        at = f"{where}.id_text[{k}]"
        if isinstance(seg, dict):
            if set(seg) != {"first", "last"}:
                raise ValueError(f"{at}: a range is {{first, last}} and nothing else")
            first, last = seg["first"], seg["last"]
            for v in (first, last):
                _one_id(v, at)
            if first > last:
                raise ValueError(f"{at}: a range ends ({last}) before it starts ({first})")
            if last - first + 1 > MAX_ID_TEXT_IDS:
                raise ValueError(f"{at}: one id_text value holds at most {MAX_ID_TEXT_IDS} ids")
            ids.extend(range(first, last + 1))
        elif isinstance(seg, list):
            for v in seg:
                _one_id(v, at)
            ids.extend(seg)
        else:
            raise ValueError(f"{at}: a segment is a list of ids or a {{first, last}} range, not {seg!r}")
        if len(ids) > MAX_ID_TEXT_IDS:
            raise ValueError(f"{where}: one id_text value holds at most {MAX_ID_TEXT_IDS} ids")
    if len(set(ids)) != len(ids):
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        raise ValueError(f"{where}: id_text names {repeated[:5]} more than once; each id is declared once")
    text = ",".join(str(i) for i in ids)
    if len(text) > MAX_ID_TEXT_CHARS:
        raise ValueError(
            f"{where}: an id_text value is {len(text):,} characters; the most is {MAX_ID_TEXT_CHARS:,}"
        )
    if match_whole(r"[0-9]+(,[0-9]+)*", text) is None:  # only digits and commas, whatever the YAML held
        raise ValueError(f"{where}: an id_text value holds digits and commas only")
    return text


def _one_id(v: Any, where: str) -> None:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"{where}: an id is a whole number, not {v!r}")
    if not 0 <= v <= MAX_PARAM_VALUE:
        raise ValueError(f"{where}: an id is from 0 to {MAX_PARAM_VALUE:,}, not {v}")


class AtlasPlusRequest(Strict):
    """A declared POST for CDC AtlasPlus's data service (ADR 0023): ADR 0021's declared request, with JSON bodies
    whose top-level values may be ``{id_text: [...]}``, each expanded into one text of integer ids when the catalog
    loads. Up to MAX_ATLASPLUS_BODIES bodies; every other ADR 0021 rule holds (credential names, depth, 512
    characters for any other text, MAX_BODY_BYTES per body, no two bodies alike)."""

    method: Literal["POST"]
    encoding: Literal["json"]
    bodies: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_ATLASPLUS_BODIES)

    @model_validator(mode="after")
    def _payloads_checked(self) -> AtlasPlusRequest:
        self.payloads()
        return self

    @functools.cached_property
    def _serialised(self) -> tuple[bytes, ...]:
        import json

        out: list[bytes] = []
        for i, body in enumerate(self.bodies):
            where = f"request body {i + 1}"
            if not body:
                raise ValueError(f"{where} is empty (a POST with no body is a GET the endpoint should allow)")
            filled: dict[str, Any] = {}
            for key, value in body.items():
                if isinstance(value, dict) and ID_TEXT in value:
                    if set(value) != {ID_TEXT}:
                        raise ValueError(
                            f"{where}.{key}: an id_text value is {{id_text: [...]}} and nothing else"
                        )
                    _checked_value(
                        {key: 0}, 1, where
                    )  # the key itself: bounded text, never a credential name
                    filled[key] = _id_text(value[ID_TEXT], f"{where}.{key}")
                else:
                    if _has_id_text(value):
                        raise ValueError(f"{where}.{key}: id_text is a top-level body value only")
                    if isinstance(value, str) and _ID_LIST.fullmatch(value):
                        # Ids typed as plain text would skip every id_text check and the codebook drift check.
                        raise ValueError(
                            f"{where}.{key}: a list of ids is declared as {{id_text: [...]}}, not as text"
                        )
                    _checked_value({key: value}, 1, where)
                    filled[key] = value
            data = json.dumps(filled, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
            if len(data) > MAX_BODY_BYTES:
                raise ValueError(
                    f"{where} is {len(data):,} bytes; the most a body may be is {MAX_BODY_BYTES:,}"
                )
            out.append(data)
        if len(set(out)) != len(out):
            raise ValueError("two request bodies are the same; declare each once")
        return tuple(out)

    def payloads(self) -> tuple[bytes, ...]:
        """The exact bytes of each body, in declared order: what is sent and what provenance hashes."""
        return self._serialised

    def declared_ids(self) -> frozenset[int]:
        """Every id an ``{id_text: [...]}`` value declares, across all bodies: what the codebook must still list.
        Only id_text values count; another body value is never read as an id."""
        return frozenset(
            int(one)
            for n, body in enumerate(self.bodies)
            for key, value in body.items()
            if isinstance(value, dict) and set(value) == {ID_TEXT}
            for one in _id_text(value[ID_TEXT], f"request body {n + 1}.{key}").split(",")
        )

    @property
    def content_type(self) -> str:
        return CONTENT_TYPES[self.encoding]


_ID_LIST: Final = re.compile(r"[0-9]+(,[0-9]+)+", re.ASCII)


def _has_id_text(value: Any) -> bool:
    """Whether ``value`` holds an ``{id_text: [...]}`` value (one key, a list) at any depth: the only shape ADR 0023
    reserves. An object that merely has an ``id_text`` key among others, or a text under it, is ordinary JSON."""
    if isinstance(value, dict):
        if set(value) == {ID_TEXT} and isinstance(value[ID_TEXT], list):
            return True
        return any(_has_id_text(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_id_text(v) for v in value)
    return False


class AtlasPlusConfig(Strict):
    """CDC AtlasPlus (ADR 0023): the codebook and technical notes read by GET, and the declared POST whose answers
    are ``sourcedata`` rows of integer codes. ``row_width`` is the number of values CDC's page script reads from each
    row (16 on 2026-12-12): a row of any other width is refused, never re-read by position."""

    codebook_url: str
    notes_url: str
    row_width: int = Field(ge=1, le=64)
    request: AtlasPlusRequest

    @field_validator("codebook_url", "notes_url")
    @classmethod
    def _https(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("the codebook and notes are read over https")
        return v


class DashboardExportConfig(Strict):
    """A dashboard's own data service (ADR 0016 section 1). Only flavour ``atlasplus`` is read through this type for
    now; Tableau views keep their own ``tableau`` type (ADR 0023, implementation note). The declared request sits in
    the flavour's block and is exposed as this config's ``request``, so every ADR 0021 guard reads it unchanged."""

    flavour: Literal["atlasplus"]
    atlasplus: AtlasPlusConfig

    @property
    def request(self) -> AtlasPlusRequest:
        return self.atlasplus.request


class LinkedFiles(Strict):
    """The files a page links (``api_url`` is that page), for a publisher whose file addresses change with each
    edition: each link whose whole text matches ``link_text_pattern`` and whose address is in the source's own
    scope is one file, and the pattern's one group (a county's name) is carried on its records under ``field``.

    Each file is its own request and raw fetch. A file that can't be read is kept as fetched and listed with the
    load, and the others still load; a load where no file can be read is refused.
    """

    link_text_pattern: str
    field: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    max_files: int = cap(1, ceiling=200)

    @field_validator("link_text_pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v, groups=1)


# The fields of a record read cell by cell (HttpsFileConfig.cells).
CELL_FIELDS: Final = ("sheet_name", "sheet_row", "sheet_column", "value", "number_format", "merged_range")


class HttpsFileConfig(Strict):
    """One file over HTTPS: csv or xlsx, alone, as one named member of a zip archive, or as several named members of
    one zip archive that share one header (``zip_members``, read in the order named, as one table), or that each
    have their own, every record named by its member (``member_field``); or a JSON
    document whose named arrays hold the records, alone or once per year (``query_years``).

    Records are keyed by the header row's labels, every value as stored: CSV text as written; for xlsx the cell's
    stored value (a number as stored, never the rounded or percent display) with its number format beside it,
    a formula's cached value, never a recalculation; for JSON each object's own field names, every number as the
    text the document holds.
    """

    format: Literal["csv", "xlsx", "json"]
    encoding: str = "utf-8"  # csv only, from the publisher's documentation
    # csv only: the character between fields. Comma is the default. Census ANSI code lists are pipe-delimited.
    delimiter: Annotated[str, LATER] = Field(default=",", pattern=r"^[,|\t;]$")
    zip_member: str | None = None  # the one member read from a .zip, by exact path
    # Several members of one .zip, by exact path, read in this order with the same layout settings (sheet,
    # header_row, skip_footer_rows) as one table. Without member_field, every member must have the same header labels
    # in the same order, or the read is refused. Never with zip_member or json.
    zip_members: Annotated[list[str] | None, LATER] = Field(default=None, min_length=2, max_length=100)
    # With zip_members only: each member is read with its own header instead, the labels unioned in first-seen order
    # (a member's columns another lacks are absent from its rows), and every record carries the member it came from
    # under this field (metadata the adapter adds, declared in the contract). Never with a declared request.
    member_field: Annotated[str | None, LATER] = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,40}$")
    sheet: str | None = None  # xlsx only, and required unless cells: by name, never by position
    header_row: int = cap(1, ceiling=1_000)  # 1-based
    # Label rows printed above the header row (a header over several rows: 'Diagnosis, 2024' over 'Persons aged >=13
    # years' over 'No.'): each column's label is its cells in those rows and the header row, top to bottom, joined by
    # header_separator, a merged cell's text read in every column it spans. 0 reads the header row alone.
    header_rows_above: int = Field(default=0, ge=0, le=5)
    # Printable ASCII only: it becomes part of column names and dbt identifiers.
    header_separator: str = Field(default=" | ", pattern=r"^[ -~]{1,10}$")
    # Opt-in: in a header label, in the header row and the header_rows_above rows, a run of white space holding a line
    # break becomes one space, so a heading printed over two lines in one cell can be named as a sourceField. Cell
    # values are never touched, and the saved file keeps the header as sent.
    join_header_line_breaks: Annotated[bool, LATER] = False
    # Opt-in metadata: each record's 1-based row number in the sheet (in a csv, its record number as parsed, the
    # header's records counted: a quoted value over two lines is one record) under this field name, for a file that
    # prints two rows alike (two 'Subtotal' rows), which only their position tells apart.
    row_field: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,40}$")
    # Opt-in metadata read from text the file prints above its header (a title row naming the table's year): each
    # entry's pattern, matched whole against the first non-empty cell of its 1-based row, has one group, whose text
    # every record carries under the entry's field. No match refuses the file rather than guessing the value.
    printed_fields: list[PrintedField] = Field(default_factory=list, max_length=5)
    # Opt-in: a column the file prints with no label in any header row it reads (a table's row labels) is kept under
    # this name; the file printing a label there refuses it, as a changed layout.
    label_column: Annotated[LabelColumn | None, LATER] = None
    # Opt-in metadata: rows that head the rows under them ('Sex', then 'Male' and 'Female'), one level per entry,
    # outermost first. A heading row has text in its first column and nothing but blanks or spaces in every other
    # labelled column; its text, as stored, must match exactly one level's pattern whole. It is not a record: each
    # record below it carries its text under that level's field, up to the next heading of that level or an outer
    # one, which clears the inner levels. A heading no level matches, or that two match, a record before the first
    # outermost heading, and an inner heading before its outer one are refused as a changed layout.
    section_rows: Annotated[list[SectionLevel], LATER] = Field(default_factory=list, max_length=3)
    skip_footer_rows: int = Field(default=0, ge=0, le=1_000)
    # With skip_footer_rows: a pattern the first row skipped must match whole, read as the text of its first
    # non-empty cell ('' for a blank row), so a footer that grows or shrinks can't move the cut into the data
    # unnoticed; no match refuses the file (#599).
    footer_first_row: Annotated[str | None, LATER] = None
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Caps on what an archive (a zip, or the xlsx container itself) may expand to.
    max_uncompressed_bytes: int = cap(200_000_000, ceiling=500_000_000)
    max_ratio: int = cap(100, ceiling=1_000)
    max_members: int = cap(1_000, ceiling=10_000)
    max_rows: int = cap(1_000_000, ceiling=5_000_000)
    json_records: JsonRecords | None = None  # format json only, and required there
    query_years: QueryYears | None = None  # format json only: one document per year
    # format json: a larger document is refused; the ceiling is the fetcher's own cap on any body (fetch.get)
    max_document_bytes: int = cap(20_000_000, ceiling=50_000_000)

    # xlsx only: a report sheet that isn't one table (blocks of labelled figures). One record per filled cell
    # (CELL_FIELDS), every value as stored, so no layout is assumed at load and staging reads the blocks. Without
    # sheet:, the workbook's only visible sheet is read, and a workbook with several is refused.
    cells: Annotated[bool, LATER] = False
    linked: Annotated[LinkedFiles | None, LATER] = None
    # With cells: every visible sheet is read, in the workbook's order (a report printed over several tabs).
    every_sheet: Annotated[bool, LATER] = False
    # With cells: each entry's value, printed in some cell of the file, is added to every record of the file; empty
    # where no cell prints it, and a file printing two different values is refused.
    file_fields: Annotated[list[FileField], LATER] = Field(default_factory=list, max_length=5)
    # With every_sheet: the most visible sheets one workbook is read over. max_rows caps the filled cells, and
    # max_uncompressed_bytes what is inflated, over all of them together.
    max_sheets: Annotated[int, LATER] = cap(50, ceiling=200)
    # Rows of a table with every cell empty are not records (a workbook formatted past its last row).
    skip_blank_rows: Annotated[bool, LATER] = False

    # A declared POST (ADR 0021), for a publisher whose download answers only a POST; absent: a GET, as before.
    request: Annotated[PostRequest | None, LATER] = None

    @property
    def _sheet_settled(self) -> bool:
        """Which sheet is read is said: by name, or for cells, as the workbook's only one."""
        return self.sheet is not None or self.cells

    def added_fields(self) -> list[str]:
        """The metadata fields the config adds to every record (row_field, member_field, printed_fields and
        section_rows), in that order."""
        return [
            f
            for f in (
                self.linked.field if self.linked else None,
                self.row_field,
                self.member_field,
                *(p.field for p in self.printed_fields),
                *(lv.field for lv in self.section_rows),
                *(f.field for f in self.file_fields),
            )
            if f is not None
        ]

    @field_validator("footer_first_row")
    @classmethod
    def _footer(cls, v: str | None) -> str | None:
        return None if v is None else safe_pattern(v)

    @field_validator("zip_member")
    @classmethod
    def _member(cls, v: str | None) -> str | None:
        return None if v is None else _member_path(v, "zip_member")

    @field_validator("zip_members")
    @classmethod
    def _members(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if len(set(v)) != len(v):
            raise ValueError("zip_members names a member twice, so its rows would load twice")
        return [_member_path(m, "zip_members") for m in v]

    @field_validator("encoding")
    @classmethod
    def _codec(cls, v: str) -> str:
        try:
            codecs.lookup(v)
        except LookupError as e:
            raise ValueError(f"{v!r} is not a text encoding") from e
        return v

    @model_validator(mode="after")
    def _format_fields(self) -> HttpsFileConfig:
        if self.expected_sha256 is not None and self.request is not None and len(self.request.bodies) > 1:
            # One pinned sha256 can match only one answer: each declared body gets its own file.
            raise ValueError(
                "expected_sha256 pins one file, so it can't be used with a request that declares more than one body"
            )
        if (self.format == "xlsx") != self._sheet_settled:
            raise ValueError("an xlsx file names its sheet (sheet:), and only an xlsx file does")
        if self.format == "xlsx" and self.encoding != "utf-8":
            raise ValueError("encoding applies to csv only; an xlsx file declares its own")
        if self.zip_member is not None and self.zip_members is not None:
            raise ValueError("name one zip member (zip_member) or several (zip_members), not both")
        if not self.header_separator.strip():
            raise ValueError("header_separator has a visible character, so joined labels stay readable")
        if self.member_field is not None and self.zip_members is None:
            raise ValueError("member_field names the member a record came from, so it needs zip_members")
        if self.member_field is not None and self.request is not None:
            raise ValueError(
                "member_field names each record's member of one downloaded archive; a declared POST request is not "
                "read with it"
            )
        added = [*self.added_fields(), *([self.label_column.field] if self.label_column else [])]
        for name in added:
            if added.count(name) > 1:
                raise ValueError(
                    f"the config names the field {name!r} twice (row_field, member_field, printed_fields, "
                    "section_rows, label_column)"
                )
            if name in ROW_FIELD_RESERVED:
                raise ValueError(
                    f"{name} is a field the adapter itself adds to every row; name it something else"
                )
        if (self.format == "json") != (self.json_records is not None):
            raise ValueError(
                "a json document names its record arrays (json_records:), and only a json document does"
            )
        if self.format == "json":
            grid: dict[str, Any] = {
                "header_row": 1,
                "skip_footer_rows": 0,
                "zip_member": None,
                "zip_members": None,
                "encoding": "utf-8",
                "join_header_line_breaks": False,
            }
            if any(getattr(self, k) != v for k, v in grid.items()):
                raise ValueError(
                    "header_row, skip_footer_rows, zip_member, zip_members, encoding and join_header_line_breaks apply "
                    "to csv and xlsx only"
                )
            if self.section_rows or self.label_column is not None:
                raise ValueError("section_rows and label_column apply to csv and xlsx only")
        if self.section_rows and self.label_column is not None and self.label_column.column != 1:
            raise ValueError(
                "section_rows reads each heading from the first column, so with section_rows label_column is column 1"
            )

        if self.format == "json" and self.request is not None:
            raise ValueError(
                "a json document is read with GET (once, or once per query_years year); a declared POST request "
                "applies to csv and xlsx files only"
            )
        if self.query_years is not None:
            if self.format != "json":
                raise ValueError("query_years applies to a json document only")
            if self.expected_sha256 is not None:
                raise ValueError("expected_sha256 pins one file; a document per year can't share one pin")
            if (
                self.json_records is not None
                and self.query_years.echo_field not in self.json_records.document_fields
            ):
                raise ValueError(
                    "query_years.echo_field is one of json_records.document_fields, so every row keeps it"
                )
        return self

    @model_validator(mode="after")
    def _cells_alone(self) -> HttpsFileConfig:
        if self.cells:
            table: dict[str, Any] = {
                "header_row": 1,
                "header_rows_above": 0,
                "join_header_line_breaks": False,
                "row_field": None,
                "label_column": None,
                "skip_footer_rows": 0,
                "footer_first_row": None,
                "zip_member": None,
                "zip_members": None,
            }
            if self.format != "xlsx":
                raise ValueError("cells applies to an xlsx file only")
            if self.every_sheet and self.sheet is not None:
                raise ValueError("every_sheet reads every visible sheet, so no sheet: is named")
            if (
                self.printed_fields
                or self.section_rows
                or any(getattr(self, k) != v for k, v in table.items())
            ):
                raise ValueError(
                    "cells reads the sheet as it is, so no header, footer, section, row or zip setting applies"
                )
        return self

    @model_validator(mode="after")
    def _cells_and_linked(self) -> HttpsFileConfig:
        if (self.every_sheet or self.file_fields) and not self.cells:
            raise ValueError("every_sheet and file_fields apply with cells only")
        if self.linked is not None and (
            self.format == "json" or self.request is not None or self.expected_sha256 is not None
        ):
            raise ValueError("linked files are csv or xlsx files read with GET, with no pinned sha256")
        taken = set(CELL_FIELDS) if self.cells else set()
        if self.linked is not None and self.linked.field in taken:
            raise ValueError(f"{self.linked.field} is a field every cell record has; name it something else")
        if clash := sorted(taken & {f.field for f in self.file_fields}):
            raise ValueError(f"{clash[0]} is a field every cell record has; name it something else")
        return self

    @model_validator(mode="after")
    def _footer_pattern_needs_a_footer(self) -> HttpsFileConfig:
        if self.footer_first_row is not None and not self.skip_footer_rows:
            raise ValueError("footer_first_row describes the first row skipped, so it needs skip_footer_rows")
        return self

    @model_validator(mode="after")
    def _delimiter_is_csv_only(self) -> HttpsFileConfig:
        if self.format != "csv" and self.delimiter != ",":
            raise ValueError("delimiter applies to csv only; an xlsx or json file has no field delimiter")
        return self


class ListingYears(Strict):
    first: int = Field(ge=1900, le=2100)
    last: int = Field(ge=1900, le=2100)

    @model_validator(mode="after")
    def _order(self) -> ListingYears:
        if not 0 <= self.last - self.first <= 60:
            raise ValueError("listing years run from first to last, at most 60 years")
        return self


_TEMPLATE_FIELDS: Final = frozenset({"host", "year", "page", "session"})


class NumberedHeading(Strict):
    """A heading that may start with the item's number: ``pattern`` matches the record's ``field`` whole, with two
    groups, the number and the title. The title (stored as ``title``) is the second group only when the first is
    the page's own number; otherwise it is the whole heading, so a title such as "HIV-1 - a review" is never cut."""

    field: str
    pattern: str
    title: str

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v, groups=2)


class ItemNumber(Strict):
    """The item's number: read from the item record's ``field`` (``field_pattern``, one group, matched whole), and
    compared with the number the listing's link text (``link_text_pattern``) and the ``heading`` print, where they
    print one. ``number_like`` says which leading words are numbers at all. None of this refuses a page: a number
    that is missing or differs is named in the record (adapters.html_table.item_records) for the contract's
    quality rule."""

    link_text_pattern: str
    field: str
    field_pattern: str
    number_like: str
    heading: NumberedHeading | None = None

    @field_validator("link_text_pattern", "field_pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v, groups=1)

    @field_validator("number_like")
    @classmethod
    def _like(cls, v: str) -> str:
        return safe_pattern(v)


class ListingConfig(Strict):
    """A paginated search listing, then one page per item, read by declared selectors (html_table, listing)."""

    url_template: (
        str  # https://{host}/...; placeholders {host} {year} {session} {page} only, values URL-encoded
    )
    years: ListingYears
    sessions: list[str] = Field(default_factory=list)  # filter values, one partition each (with the year)
    page_size: int = cap(10, ceiling=200)  # items the listing shows per page, as the publisher pages it
    first_page: int = Field(default=1, ge=0, le=1)
    max_pages: int = cap(500, ceiling=5_000)  # listing pages per partition before the crawl is refused
    item_link_selector: str
    item_path_pattern: str  # fullmatch on the normalised path of each item link
    results_count_selector: str
    results_count_pattern: str  # one group: the listing's own total, digits with optional thousands commas
    fields: dict[str, str]  # field name -> selector on the item page; each value is the element's text
    # Listing consistency: the group of item_path_pattern that holds the item's year, which must be the year the
    # listing was asked for (1-based; unset: not checked), and the item number the listing and the page share.
    item_year_group: int | None = Field(default=None, ge=1, le=9)
    item_number: ItemNumber | None = None
    # An element every item page of the site holds: a reply without it is a challenge or error page, and stops the
    # crawl. Unset: a page with none of ``fields`` is taken for one.
    page_selector: str | None = None
    # Fields every item page should print: one read as empty is named in parse_problems, never refused.
    expected: list[str] = Field(default_factory=list)

    @field_validator("url_template")
    @classmethod
    def _template(cls, v: str) -> str:
        if not v.startswith("https://{host}/"):
            raise ValueError(
                "url_template starts with https://{host}/, so it can only reach the source's own host"
            )
        names = set(re.findall(r"\{([^{}]*)\}", v))
        if names - _TEMPLATE_FIELDS:
            raise ValueError(
                f"url_template may use only {sorted(_TEMPLATE_FIELDS)}, not {sorted(names - _TEMPLATE_FIELDS)}"
            )
        if "page" not in names:
            raise ValueError("url_template must page with {page}")
        return v

    @field_validator("item_path_pattern")
    @classmethod
    def _item(cls, v: str) -> str:
        return safe_pattern(v)

    @field_validator("results_count_pattern")
    @classmethod
    def _count(cls, v: str) -> str:
        return safe_pattern(v, groups=1)

    @field_validator("fields")
    @classmethod
    def _fields(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("a listing reads at least one field from each item page")
        for sel in v.values():
            check_selector(sel)
        return v

    @field_validator("item_link_selector", "results_count_selector", "page_selector")
    @classmethod
    def _selectors(cls, v: str | None) -> str | None:
        return None if v is None else check_selector(v)

    @model_validator(mode="after")
    def _year_group(self) -> ListingConfig:
        groups = compile_pattern(self.item_path_pattern).groups
        if self.item_year_group is not None and self.item_year_group > groups:
            raise ValueError(
                f"item_year_group {self.item_year_group} names a group item_path_pattern doesn't have"
            )
        return self

    @model_validator(mode="after")
    def _sessions(self) -> ListingConfig:
        if ("{session}" in self.url_template) != bool(self.sessions):
            raise ValueError("sessions are listed exactly when url_template uses {session}")
        return self


# Metadata a document type adds to every row it reads (hard rule 8): which document the row was read from, as the
# provenance shows it. Added, never a publisher value, so ELT allows it; a contract declares the ones it keeps. It is
# defined here, beside the catalog schema, so that transform_gen can name it without importing the adapters.
DOCUMENT_FIELDS: Final[tuple[str, str, str]] = ("document_url", "document_sha256", "document_retrieved_at")

# The suffix on the field an xlsx https_file read adds beside each cell: the cell's number format, as the workbook
# stores it (adapters.https_file). Here for the same reason as DOCUMENT_FIELDS.
FORMAT_SUFFIX: Final = " (number format)"

# Fields an adapter adds to every row itself (DOCUMENT_FIELDS, and failed_checks when a source reconciles):
# a row_field or printed field can't take one of these names, or the load would refuse for a reason the catalog made.
ROW_FIELD_RESERVED: Final[frozenset[str]] = frozenset({*DOCUMENT_FIELDS, "failed_checks"})


FIELD_NAME: Final = r"^[a-z][a-z0-9_]{1,40}$"  # a metadata field the type adds to every row
# A page parameter's value: short, and only characters that mean the same in any part of a URL, so a value can't
# add a path segment, a query parameter or a fragment to the page it names (it is URL-encoded as well). A value made
# only of dots is refused: '.' and '..' would name another path segment.
PARAMETER_VALUE: Final = r"^(?!\.+$)[A-Za-z0-9._-]{1,64}$"
MAX_PARAMETER_VALUES: Final = 1_000  # values of one parameter set
MAX_TEMPLATE_PAGES: Final = 2_000  # pages one template may name across all its parameter sets
MAX_LIVE_PAGES: Final = 30  # pages one live read may fetch, whatever the deadline leaves time for
MAX_LIVE_SECONDS_PER_PAGE: Final = 60.0  # the most a templated page may be budgeted besides the host's pace


class PageParameters(Strict):
    """One declared set of page parameters: the template fields it fills, and every value tuple allowed.

    Fields that only make sense together (a place's type and its code) are one set, so a page is only ever asked
    for with a pair the catalog lists; separate sets combine (every value of one with every value of the other).
    """

    fields: list[str] = Field(min_length=1, max_length=8)
    values: list[list[str]] = Field(min_length=1, max_length=MAX_PARAMETER_VALUES)
    # The place each value tuple's page holds, as the publisher names it on that page (e.g. "Wayne County,
    # Michigan"), one per value tuple in order: a live read then fetches only the pages for the places a question
    # asks about. A declaration, checked against the page itself by place_field, where set.
    places: list[str] | None = None
    # The page field (page_fields) that prints the page's place: each page's text there must be the place listed
    # for its values, exactly, or nothing from the page is used (a publisher that renumbered its page codes).
    place_field: Annotated[str | None, LATER] = None
    # Places read with every place-scoped live read, for comparison (e.g. the state beside its county). At least one
    # when places are declared: a question naming none of them then reads these alone, and its answer says which
    # places the source has, rather than having no page to read.
    always: list[str] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def _place_field(self) -> PageParameters:
        if self.place_field is not None and self.places is None:
            raise ValueError("place_field checks each page against places, so the set declares places too")
        return self

    @field_validator("fields")
    @classmethod
    def _fields(cls, v: list[str]) -> list[str]:
        for name in v:
            if re.fullmatch(FIELD_NAME, name) is None:
                raise ValueError(f"page parameter field {name!r} must be lower case letters, digits and _")
        if len(set(v)) != len(v):
            raise ValueError("a page parameter set names each field once")
        return v

    @model_validator(mode="after")
    def _values(self) -> PageParameters:
        for row in self.values:
            if len(row) != len(self.fields):
                raise ValueError(f"page parameter values {row} don't fill the fields {self.fields}")
            for value in row:
                if re.fullmatch(PARAMETER_VALUE, value) is None:
                    raise ValueError(
                        f"page parameter value {value!r} must be 1 to 64 letters, digits, '.', '_' or '-', and not "
                        "dots alone"
                    )
        if len({tuple(r) for r in self.values}) != len(self.values):
            raise ValueError(f"page parameter values for {self.fields} are listed twice")
        if self.places is not None:
            if len(self.places) != len(self.values):
                raise ValueError("places names one place per value tuple, in the same order")
            if any(not p.strip() or len(p) > 120 for p in self.places):
                raise ValueError("each of places is a place's name, 1 to 120 characters")
            if len({p.casefold() for p in self.places}) != len(self.places):
                raise ValueError("places names each place once")
            if not self.always:
                raise ValueError("a set that declares places names at least one of them in always")
            # A live read is scoped, and a held read compared, one field at a time (Read.scope): that names exactly
            # the chosen tuples only when one field's value alone says which tuple it is, as MDHHS's area code does.
            # Otherwise (state, county) codes such as (26, 163) and (39, 0) would also reach (26, 0) and (39, 163).
            if len(self.fields) > 1 and not any(
                len({r[i] for r in self.values}) == len(self.values) for i in range(len(self.fields))
            ):
                raise ValueError(
                    f"a set that declares places has one field whose value differs on every page; none of "
                    f"{self.fields} does"
                )
        if self.always and (self.places is None or not set(self.always) <= set(self.places)):
            raise ValueError("always names places from this set's places")
        return self


class PageTemplate(Strict):
    """Shape table over several pages: one URL template, filled from declared, bounded parameter sets.

    The pages read are every combination of the sets' values (or the part of it a live read is scoped to), each
    the same table; every row carries the parameter values of the page it was read from, as metadata under the
    parameter field names (hard rule 15), and the contract declares a column for each."""

    # https://{host}/...; placeholders {host} and the parameter fields only, each value URL-encoded.
    url_template: str
    parameters: list[PageParameters] = Field(min_length=1, max_length=4)
    max_pages: int = cap(100, ceiling=MAX_TEMPLATE_PAGES)  # more combinations than this: refused at load
    # The most pages one live read (a clinician's question) may fetch; the hosted call's deadline may allow fewer.
    live_max_pages: int = cap(6, ceiling=MAX_LIVE_PAGES)
    # What one page costs a live read besides the host's pace (the request itself and reading the table), in
    # seconds: with the pace, it sets how many pages the hosted call's deadline leaves time for. Config can only
    # make a live read budget more per page, never less than one second.
    live_seconds_per_page: float = Field(default=5.0, ge=1.0, le=MAX_LIVE_SECONDS_PER_PAGE)

    @field_validator("url_template")
    @classmethod
    def _template(cls, v: str) -> str:
        if not v.startswith("https://{host}/"):
            raise ValueError(
                "url_template starts with https://{host}/, so it can only reach the source's own host"
            )
        if "#" in v or re.search(r"\{[^{}]*\{|\}[^{}]*\}", v.replace("{host}", "")):
            raise ValueError("url_template has no fragment and no nested or unbalanced braces")
        return v

    @model_validator(mode="after")
    def _placeholders(self) -> PageTemplate:
        declared = [f for p in self.parameters for f in p.fields]
        if len(set(declared)) != len(declared):
            raise ValueError("a page parameter field is declared in two sets")
        used = set(re.findall(r"\{([^{}]*)\}", self.url_template)) - {"host"}
        if used != set(declared):
            raise ValueError(
                f"url_template uses {sorted(used)}, but the parameter sets declare {sorted(declared)}; each "
                "declared field is used, and nothing else is"
            )
        if "{host}" in self.url_template[len("https://{host}/") :]:
            raise ValueError("url_template names {host} once, as its host")
        try:  # a lone '{' or '}' passes the checks above but breaks every read: refuse it here instead
            self.url_template.format(host="h", **dict.fromkeys(declared, "v"))
        except (ValueError, IndexError, KeyError) as e:
            raise ValueError(f"url_template has unbalanced braces ({e})") from e
        pages = 1
        for p in self.parameters:
            pages *= len(p.values)
        if pages > self.max_pages:
            raise ValueError(f"the parameter sets name {pages} pages, more than max_pages ({self.max_pages})")
        if sum(1 for p in self.parameters if p.places is not None) > 1:
            raise ValueError("one parameter set at most declares places")
        if self.live_max_pages > self.max_pages:
            raise ValueError("live_max_pages is at most max_pages")
        return self

    def fields(self) -> list[str]:
        return [f for p in self.parameters for f in p.fields]

    def place_set(self) -> PageParameters | None:
        """The one parameter set whose pages are each one place (it declares places), or None."""
        return next((p for p in self.parameters if p.places is not None), None)


class SectionRows(Strict):
    """Body rows that label the rows under them: a row whose one non-blank cell spans the table's remaining width.

    Its text, as printed, must match ``pattern`` whole (RE2); it is kept on every row below it, up to the next
    section row, under ``field`` (metadata, hard rule 15), and the section row itself is not a record. A spanning
    row whose text doesn't match, and a body row before the first section row, are refused as a layout change."""

    field: str = Field(pattern=FIELD_NAME)
    pattern: str

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v)


class PageField(Strict):
    """Text printed once on a page, outside its table: the one element ``selector`` matches (none or two refused),
    its text as a browser shows it. With ``pattern`` (RE2, one group, matched whole), the field keeps that group: a
    part of the text exactly as printed, such as the place in a heading; text the pattern doesn't match is refused
    as a layout change."""

    selector: str
    pattern: str | None = None

    @field_validator("selector")
    @classmethod
    def _selector(cls, v: str) -> str:
        return check_selector(v)

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str | None) -> str | None:
        return None if v is None else safe_pattern(v, groups=1)


class HtmlTableConfig(Strict):
    """HTML pages: one ``<table>`` by selector (shape table), or a listing of item pages (shape listing)."""

    shape: Literal["table", "listing"]
    table_selector: str | None = None
    caption: str | None = None  # the table's caption must match exactly
    header_separator: str | None = (
        None  # spanning header cells joined by this; unset: a spanning header is refused
    )
    # Shape table: each body row also carries its 1-based position among the table's body rows (section rows
    # counted, so the number is the row's place in the table as printed) under this field name, as metadata (hard
    # rule 15), so rows the publisher printed alike (blank spacer rows) stay apart. Unset: none.
    row_field: str | None = Field(default=None, pattern=FIELD_NAME)
    # Shape table: read the table from every page a URL template names, rather than from api_url alone.
    pages: Annotated[PageTemplate | None, LATER] = None
    # Shape table: body rows that label the rows under them (a spanning cell such as "Number of Gonorrhea Cases").
    section_rows: Annotated[SectionRows | None, LATER] = None
    # Shape table: text printed once on the page, outside the table (its heading, naming the place), kept on every
    # row as metadata: field name -> the one element on each page, and optionally the part of its text to keep.
    page_fields: Annotated[dict[str, PageField] | None, LATER] = Field(
        default=None, min_length=1, max_length=8
    )
    listing: ListingConfig | None = None

    @field_validator("table_selector")
    @classmethod
    def _selector(cls, v: str | None) -> str | None:
        return None if v is None else check_selector(v)

    @field_validator("page_fields")
    @classmethod
    def _page_fields(cls, v: dict[str, PageField] | None) -> dict[str, PageField] | None:
        for name in v or {}:
            if re.fullmatch(FIELD_NAME, name) is None:
                raise ValueError(f"page field {name!r} must be lower case letters, digits and _")
        return v

    @model_validator(mode="after")
    def _shape(self) -> HtmlTableConfig:
        if self.shape == "table" and (self.table_selector is None or self.listing is not None):
            raise ValueError("shape table names a table_selector and no listing")
        if self.shape == "listing" and (self.listing is None or self.table_selector is not None):
            raise ValueError("shape listing gives a listing block and no table_selector")
        if self.shape == "listing" and (
            self.row_field is not None
            or self.pages is not None
            or self.section_rows is not None
            or self.page_fields is not None
        ):
            raise ValueError("row_field, pages, section_rows and page_fields apply to shape table only")
        added = self.added_fields()
        for name in added:
            if name in ROW_FIELD_RESERVED:
                raise ValueError(
                    f"{name} is a field the adapter itself adds to every row; name the field something else"
                )
        if len(set(added)) != len(added):
            raise ValueError(
                "row_field, the page parameter fields, the section field and the page fields each need their own name"
            )
        return self

    @model_validator(mode="after")
    def _place_field_is_read(self) -> HtmlTableConfig:
        pset = None if self.pages is None else self.pages.place_set()
        named = None if pset is None else pset.place_field
        if named is not None and named not in (self.page_fields or {}):
            raise ValueError(f"place_field {named!r} is not one of the page_fields")
        return self

    def added_fields(self) -> list[str]:
        """The metadata fields this config adds to every row, beside the page's own labels and the document's."""
        return [
            *([self.row_field] if self.row_field is not None else []),
            *(self.pages.fields() if self.pages is not None else []),
            *([self.section_rows.field] if self.section_rows is not None else []),
            *(self.page_fields or {}),
        ]


GENERIC_HEADER_WORDS: Final[tuple[str, ...]] = ("Total", "Totals", "Average", "Group", "YTD")


# What a pdf_table row read by ``cells: titled`` holds, each as printed but the two ``_type`` fields, which say what
# the catalog declares the columns hold, and the page and row numbers (where on the report the value is).
TITLED_FIELDS: Final[tuple[str, ...]] = (
    "table_number",
    "table_title",
    "row_group",
    "row_label",
    "outcome",
    "count_text",
    "estimate_text",
    "interval_text",
    "estimate_type",
    "interval_type",
    "page_number",
    "row_number",
    "unplaced_text",
    "heading_printed",
)
# What a pdf_table row read by ``cells: lines`` holds beside LONG_FIELDS, each as printed (adapters/pdf_lines.py): the
# table's title, the heading above the block, the label the block's own is set in under, the block's label, the
# line's measure, the note at the right, the page's footnotes, and (metadata) the page's number in the file and the
# line's place among the report's lines of values, from 1.
LINE_FIELDS: Final[tuple[str, ...]] = (
    "table_title", "section", "parent_label", "row_label", "measure", "row_note", "page_notes", "page_number",
    "row_number",
)  # fmt: skip


class PdfLines(Strict):
    """The reviewed facts of a table that prints one measure to a line (``cells: lines``): each pattern matches a
    whole printed text. A block of lines starts at ``first_measure``; ``strata`` are the measures printed under a
    ``strata_heading`` inside a block, where the measure column is empty, and read as "<heading>: <measure>"."""

    title: str  # the line naming the table; words above the first one are not read
    # the word heading the measure column; None where no word does, and a line of column headers alone heads a table
    measure_header: str | None = Field(min_length=1)  # null, said outright: the measure column has no header
    column_pattern: str  # each value column's header
    measures: str
    first_measure: str = Field(min_length=1)
    strata_heading: str | None = None
    strata: str | None = None
    # add the PDF's character spacing after every glyph (pdf_tables.read_pdf): for a report that spaces a row of
    # figures out to its columns that way, which otherwise reads as one number
    char_spacing: bool = False
    # don't read characters painted white (pdf_tables.read_pdf): for a report that hides leftover text that way
    skip_white_text: bool = False
    # a line of words that finishes the label of the block above it (a label's explanation in parentheses, printed
    # under its one line of values), where it would otherwise head the block below
    label_below: str | None = None

    @field_validator("title", "column_pattern", "measures", "strata_heading", "strata", "label_below")
    @classmethod
    def _patterns(cls, v: str | None) -> str | None:
        return None if v is None else safe_pattern(v)

    @model_validator(mode="after")
    def _consistent(self) -> PdfLines:
        if not match_whole(self.measures, self.first_measure):
            raise ValueError("lines.first_measure must be one of lines.measures")
        if (self.strata_heading is None) != (self.strata is None):
            raise ValueError("lines.strata_heading and lines.strata are declared together")
        return self


class PdfPeriods(Strict):
    """The reviewed facts of a table whose columns are periods (``cells: periods``, adapters/pdf_periods.py): each
    pattern matches a whole line. ``columns``: the words a header line ends with, as printed. ``headings`` title the
    next block; ``label_below`` finishes the label of the row above; ``notes_start`` begins notes, which run to the
    next header line or the end of the page; ``group_before``: the word heading the label column, where a group's
    name is printed left of it."""

    columns: list[str] = Field(min_length=2, max_length=20)
    headings: str | None = None
    label_below: str | None = None
    notes_start: str | None = None
    group_before: str | None = Field(default=None, min_length=1)

    @field_validator("headings", "label_below", "notes_start")
    @classmethod
    def _patterns(cls, v: str | None) -> str | None:
        return None if v is None else safe_pattern(v)

    @field_validator("columns")
    @classmethod
    def _words(cls, v: list[str]) -> list[str]:
        if any(not c or c.split() != [c] for c in v) or len(set(v)) != len(v):
            raise ValueError("periods.columns are the header's own words, one a column, each once")
        return v


class PdfTitledOutcome(Strict):
    """One outcome of a titled table: its count, estimate and interval columns, left to right. ``name`` is the
    outcome as the table's header prints it, without footnote letters; ``estimate`` and ``interval`` say what its
    second and third columns hold."""

    name: str = Field(min_length=1)
    estimate: Literal["percent", "median"]  # said, never assumed: it changes what the number means
    interval: Literal["95% CI", "Interquartile range"]
    # A word the estimate column's header prints, only where the report heads it otherwise than its kind would (a
    # median score under "Row %"), as the report's own text shows: a reviewed fact.
    estimate_header: str | None = Field(default=None, min_length=1)


class PdfTitledTable(Strict):
    """One table of one report (a reviewed fact): the report's item page, the pages the table runs over, its number
    as its caption prints it ("Table 22b"), words of its title, and the outcomes each header block holds."""

    report: str
    pages: list[int] = Field(min_length=1, max_length=10)
    table: str = Field(pattern=r"^Table [0-9]+[a-z]?$")
    title: str = Field(min_length=1)
    blocks: list[list[PdfTitledOutcome]] = Field(min_length=1, max_length=6)
    rows: int = Field(ge=1, le=1_000)  # the rows the table prints, its blocks together
    # Where no section heading heads a table's rows, what its first row's label starts with; and the label of the
    # row that ends each block, as printed.
    first_row: Annotated[str | None, LATER] = Field(default=None, min_length=1)
    last_row: Annotated[str, LATER] = Field(default="Total", min_length=1)

    @field_validator("pages")
    @classmethod
    def _consecutive(cls, v: list[int]) -> list[int]:
        if v[0] < 1 or v != list(range(v[0], v[0] + len(v))):
            raise ValueError("a table's pages are consecutive page numbers from 1")
        return v

    @field_validator("blocks")
    @classmethod
    def _outcomes(cls, v: list[list[PdfTitledOutcome]]) -> list[list[PdfTitledOutcome]]:
        if any(not block for block in v):
            raise ValueError("each header block holds at least one outcome")
        return v


class PdfTitled(Strict):
    """The reviewed facts of tables found by their captions (``cells: titled``, adapters/pdf_titled.py); each
    pattern matches a whole line. ``headings`` head the rows under them; ``label_below`` finishes the label of the
    row above; ``furniture`` is a print's own date line and address, not part of any table."""

    headings: str
    label_below: str | None = None
    furniture: str | None = None
    # A heading over headings ("Reasons for never taking ART"): every row after it, up to the next or the table's last row,
    # carries it too.
    groups: Annotated[str | None, LATER] = None
    tables: list[PdfTitledTable] = Field(min_length=1, max_length=200)

    @field_validator("headings", "label_below", "furniture", "groups")
    @classmethod
    def _patterns(cls, v: str | None) -> str | None:
        return None if v is None else safe_pattern(v)


class PdfTableSpec(Strict):
    """Where a PDF table's label columns are and what marks a suppressed cell (reviewed facts, hard rule 1).

    ``cells`` says how the table's cells are found. ``geometry`` (the default): from where the words sit and the
    horizontal borders under each row, for Word exports with a merged group column (pdf_tables.parse_tables).
    ``ruled``: every cell is a drawn box, as in CDC's NNDSS annual tables, so the grid itself gives the cells
    (pdf_tables.parse_ruled); a header or label wrapped over several lines in its box is one cell, its lines
    joined with a space, and a header of several levels gives each column its stacked cells joined with
    ``header_separator``. A ruled table may have no group column (``group_header: null``); its rows are then
    grouped, for reconciliation only, by ``section_rows``: a row whose label matches heads the rows under it,
    up to the next such row (a region and its states).
    ``titled``: nothing is drawn, and each table is found by its caption on a declared page (pdf_titled.py), each
    row one group with a count, an estimate and its interval for each outcome; its rows are always long and hold
    TITLED_FIELDS, and of the settings below none apply.
    ``lines``: nothing is drawn, and each place or group is a block of lines, one measure to a line, with the
    periods across (pdf_lines.parse_lines); what its lines look like is declared in ``lines``, its rows are always
    long and hold LINE_FIELDS, and of the settings below only ``suppression_marks`` applies.
    ``periods``: one label column and a column to each period, under a header line printed again for each block
    (pdf_periods.parse_periods); declared in ``periods``, its rows are always long and hold LINE_FIELDS, and of the
    settings below only ``suppression_marks`` and ``allow_blank`` apply."""

    cells: Literal["geometry", "ruled", "lines", "titled", "periods"] = "geometry"
    lines: PdfLines | None = None
    periods: Annotated[PdfPeriods | None, LATER] = None
    titled: Annotated[PdfTitled | None, LATER] = None
    # titled only: don't read characters painted white (pdf_tables.read_pdf), per report item page: for a report
    # that hides leftover text that way
    skip_white_text: Annotated[list[str], LATER] = Field(default_factory=list)
    group_header: str | None = "Group"
    label_header: str = "Disease"
    suppression_marks: list[str] = Field(default_factory=lambda: ["*"])
    trailing_total: str | None = None  # a grand-total row below the table, by its label
    allow_blank: bool = False
    header_words: list[str] = Field(default_factory=lambda: list(GENERIC_HEADER_WORDS))
    # ruled only: label pattern (fullmatch) of a row heading the rows under it
    section_rows: str | None = None
    # ruled only: a header of several levels (a condition over its subtypes) is each column's stacked cells joined
    # with this; unset, such a header is refused
    header_separator: str | None = Field(default=None, min_length=1, max_length=10)
    # ruled only: a further cell a column may hold, matched whole, such as a count with a remark in parentheses
    # (made-up example: "901 (2)"). The cell is kept as printed and has no number of its own, so no total is checked against it
    noted_value: Annotated[str | None, LATER] = None

    @field_validator("trailing_total", "section_rows", "noted_value")
    @classmethod
    def _total(cls, v: str | None) -> str | None:
        return None if v is None else safe_pattern(v)

    @field_validator("header_separator")
    @classmethod
    def _separator(cls, v: str | None) -> str | None:
        # joined headers become condition labels and keys downstream: printable characters only, no line break
        if v is not None and not v.isprintable():
            raise ValueError("header_separator must be printable characters on one line")
        return v

    @model_validator(mode="after")
    def _cells(self) -> PdfTableSpec:
        if (self.cells == "lines") != (self.lines is not None):
            raise ValueError(
                "a table read by lines (cells: lines) declares them in table.lines, and no other does"
            )
        if (self.cells == "periods") != (self.periods is not None):
            raise ValueError("a table with period columns (cells: periods) declares them in table.periods")
        if self.cells == "periods" and (
            extra := self.model_fields_set - {"cells", "periods", "suppression_marks", "allow_blank"}
        ):
            raise ValueError(f"a table with period columns takes no {sorted(extra)[0]}")
        unused = self.model_fields_set - {"cells", "lines", "suppression_marks"}
        if self.cells == "lines" and unused:
            raise ValueError(f"a table read by lines takes no {sorted(unused)[0]}")
        if self.cells == "titled" and (
            other := self.model_fields_set - {"cells", "titled", "skip_white_text"}
        ):
            raise ValueError(f"a table found by its caption takes no {sorted(other)[0]}")
        if self.cells == "geometry" and (
            self.group_header is None or self.section_rows is not None or self.header_separator is not None
        ):
            raise ValueError(
                "a table read by geometry has a group column (group_header), and no section_rows or "
                "header_separator; "
                "a table without one is read with cells: ruled"
            )
        if self.cells != "ruled" and self.noted_value is not None:
            raise ValueError("noted_value is for a ruled table (cells: ruled)")
        if self.cells == "ruled" and self.trailing_total is not None:
            raise ValueError("a ruled table's total rows are inside its grid; trailing_total is for geometry")
        return self


class PdfLive(Strict):
    """How much one clinician's question may read live; the core clamps it to the hosted deadline as well."""

    max_documents: int = cap(3, ceiling=5)
    order_by: Literal["listed", "year_in_filename"] = "listed"


class ColumnSum(Strict):
    """A printed total column that should equal the sum of other printed columns in the same row.

    Columns pair by key: ``total`` and ``parts`` each have one group, and a total column whose key is k is checked
    against every part column whose key is k ("YTD (\\d{4})" against "Q[1-4]_(\\d{4})"), so headers that change
    from report to report still pair. Both match the whole header text, as printed."""

    total: str
    parts: str

    @field_validator("total", "parts")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v, groups=1)


class Reconcile(Strict):
    """Which of a table's printed totals to check against its printed parts (ADR 0016; ELT: metadata only).

    The type records every failed check on the row it concerns (``failed_checks``) and changes no value. A total
    row (its label matching ``total_rows`` whole, or the structural grand-total line below the table) should equal
    the sum of the rows it covers: a subtotal its own group's rows, the grand total every non-total row. Only the
    columns matching ``columns`` are summed down; ``column_sums`` checks across a row. A check with a suppressed
    or blank value in it is skipped, since its true sum is unknown. More than ``max_failed_rows`` failing rows
    means the table was misread, and the document is refused."""

    total_rows: str | None = None  # label pattern (fullmatch) of a subtotal row inside the table
    columns: list[str] = Field(default_factory=lambda: [".*"])  # header patterns (fullmatch) summed down
    column_sums: list[ColumnSum] = Field(default_factory=list)
    tolerance: float = Field(default=0.0, ge=0.0, le=1_000_000.0)  # absolute difference still counted equal
    max_failed_rows: int = Field(default=0, ge=0, le=1_000)

    @field_validator("total_rows")
    @classmethod
    def _total(cls, v: str | None) -> str | None:
        return None if v is None else safe_pattern(v)

    @field_validator("columns")
    @classmethod
    def _columns(cls, v: list[str]) -> list[str]:
        return [safe_pattern(p) for p in v]


# The fields of a pdf_table long-layout record besides its group and label: the printed column header and the
# printed cell text, both as printed.
LONG_FIELDS: Final[tuple[str, str]] = ("column_header", "cell_text")


class PdfTableConfig(Strict):
    """Text PDFs linked from an index page (``api_url``), or each from its own declared item page, tables rebuilt
    from word positions and borders, or from their drawn cell grid.

    ``item_pages``: the documents' landing pages, declared in the catalog (a reviewed list), for a publisher
    whose own listings don't list the whole series. Each is fetched (kept for provenance, with no records) and
    must link exactly one document matching ``index_link_pattern``, inside the source's scope; the index page is
    then not read. A live read takes the item pages in their declared order, and the contract drift check reads
    the first, so they are declared newest first (``live.order_by: year_in_filename`` reads report file names,
    which an item page's report needn't have, and is refused with them)."""

    # fullmatch on the normalised path of each link on the index page or an item page; none with ``reports``
    index_link_pattern: str = ""
    max_documents: int = cap(40, ceiling=200)  # more matching links than this: the page changed; refuse
    item_pages: list[str] = Field(default_factory=list)
    # The reports' own addresses, a reviewed list, for a publisher whose report is linked from no page that can be
    # read for it (or each edition has its own name): each is read as it is, and no index page is.
    reports: Annotated[list[str], LATER] = Field(default_factory=list)
    table: PdfTableSpec = Field(default_factory=PdfTableSpec)
    # wide: one record per table row, keyed by each printed column header. long: one record per printed cell
    # (group, label, column_header, cell_text), for tables whose headers change from document to document.
    layout: Literal["wide", "long"] = "wide"
    reconcile: Reconcile | None = None
    live: PdfLive = Field(default_factory=PdfLive)
    max_pdf_bytes: int = cap(10_000_000, ceiling=50_000_000)
    max_pdf_pages: int = cap(30, ceiling=200)

    def added_fields(self) -> list[str]:
        """The metadata this source's table adds to each row, which the contract must declare."""
        if self.table.cells == "titled":
            return [
                "page_number",
                "row_number",
                "estimate_type",
                "interval_type",
                "unplaced_text",
                "heading_printed",
            ]
        return ["page_number", "row_number"] if self.table.cells in ("lines", "periods") else []

    @field_validator("index_link_pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return safe_pattern(v) if v else v

    @model_validator(mode="after")
    def _where_from(self) -> PdfTableConfig:
        if self.reports:
            if self.item_pages or self.index_link_pattern:
                raise ValueError(
                    "reports names each report itself: no item_pages or index_link_pattern with it"
                )
            if any(not u.startswith("https://") for u in self.reports) or len(set(self.reports)) != len(
                self.reports
            ):
                raise ValueError("reports are https addresses, each declared once")
            if len(self.reports) > self.max_documents:
                raise ValueError("more reports than max_documents")
        elif not self.index_link_pattern:
            raise ValueError(
                "index_link_pattern says which links are the reports (or declare them in reports)"
            )
        return self

    @field_validator("item_pages")
    @classmethod
    def _items(cls, v: list[str]) -> list[str]:
        for url in v:
            if not url.lower().startswith("https://"):
                raise ValueError(f"item page {url!r} must be an https URL")
        if len(set(v)) != len(v):
            raise ValueError("an item page is declared twice")
        return v

    @model_validator(mode="after")
    def _item_count(self) -> PdfTableConfig:
        if len(self.item_pages) > self.max_documents:
            raise ValueError(
                f"{len(self.item_pages)} item pages, more than max_documents ({self.max_documents})"
            )
        if self.item_pages and self.live.order_by != "listed":
            raise ValueError(
                "item pages are read in their declared order; live.order_by must be 'listed' with them"
            )
        return self

    @model_validator(mode="after")
    def _sections(self) -> PdfTableConfig:
        t = self.table
        if (
            t.cells == "ruled"
            and t.group_header is None
            and t.section_rows is None
            and self.reconcile is not None
            and self.reconcile.total_rows is not None
        ):
            raise ValueError(
                "a ruled table with no group column checks its subtotals only within sections; with "
                "reconcile.total_rows, declare the rows heading them in table.section_rows"
            )
        return self

    @model_validator(mode="after")
    def _by_titles(self) -> PdfTableConfig:
        t = self.table
        if t.cells != "titled":
            if t.titled is not None or t.skip_white_text:
                raise ValueError("table.titled and table.skip_white_text are for cells: titled")
            return self
        if t.titled is None or self.layout != "long" or self.reconcile is not None:
            raise ValueError("cells: titled needs table.titled, layout: long and no reconcile block")
        named = {x.report for x in t.titled.tables}
        if named != set(self.item_pages):
            raise ValueError("table.titled declares tables for exactly the item pages")
        if unknown := sorted(set(t.skip_white_text) - named):
            raise ValueError(f"table.skip_white_text names no item page: {', '.join(unknown)}")
        return self

    @model_validator(mode="after")
    def _by_lines(self) -> PdfTableConfig:
        if self.table.cells in ("lines", "periods") and (self.layout != "long" or self.reconcile is not None):
            raise ValueError(
                "a table read by lines or by periods has layout: long, and no reconcile block: check its printed totals with the "
                "contract's quality rules"
            )
        return self

    @model_validator(mode="after")
    def _long_fields(self) -> PdfTableConfig:
        labels = {self.table.group_header, self.table.label_header}
        if self.layout == "long" and labels & set(LONG_FIELDS):
            raise ValueError(
                f"a long layout keeps {' and '.join(LONG_FIELDS)} for each cell; a label column can't be named so"
            )
        return self


class TableauConfig(Strict):
    """tableau keeps its views on the shared block (``source.tableau``) for one release; no block."""


class DoiConfig(Strict):
    """doi keeps its supplements on the shared block for one release; no block."""


class EutilsConfig(Strict):
    """NCBI E-utilities (ADR 0031): the records one search term selects, read from PubMed a publication year at a
    time (ESearch for the ids, EFetch for the records) into a private store. ``term`` is the whole selection, so
    widening what is held is a change to it, never to code. ``first_year`` is the first publication year read; the
    last is the current one."""

    database: Literal["pubmed"]
    term: str = Field(min_length=1, max_length=2000)
    first_year: int = Field(ge=1700, le=2100)
    # What else the collection is asked for by, besides its name (conference_name) and source id.
    also_known_as: list[str] = Field(default_factory=list)
    # ESearch returns at most the first 9,999 PubMed ids of a search (read 25 Dec 2026), so a larger year is split.
    ids_per_search: int = cap(9999, ceiling=9999)
    records_per_fetch: int = cap(200, ceiling=200)
    # Words in an answer that say PubMed couldn't answer just now: the job waits and sends the request again, and
    # doesn't split the batch as it does for any other bad answer.
    busy_phrases: Annotated[list[Annotated[str, Field(min_length=1)]], LATER] = Field(default_factory=list)

    @field_validator("term")
    @classmethod
    def _whole_term(cls, v: str) -> str:
        # Each year's search is "(term) AND year": an unbalanced term would change what that brackets.
        depth = 0
        for ch in re.sub(r'"[^"]*"', "", v):
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if depth < 0:
                break
        if not v.strip() or depth != 0 or v.count('"') % 2:
            raise ValueError("term is a search with its brackets and quotes closed")
        return v


# The fields of a work a source may ask for. The abstract is not one, so no entry can ask for it (ADR 0032).
OpenAlexField = Literal[
    "id", "doi", "ids", "title", "type", "publication_date", "publication_year", "language", "authorships",
    "is_authors_truncated", "biblio", "primary_location", "cited_by_count", "referenced_works", "is_retracted",
    "is_pulled", "pull_notice_works", "updated_date",
]  # fmt: skip


class OpenAlexSeed(Strict):
    """One store whose records are looked up in OpenAlex: the catalogued source that holds them, the column that
    names each record and what kind of id it is."""

    source: str = Field(pattern=r"^[a-z][a-z0-9_]{1,62}$")
    column: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    id: Literal["doi", "pmid"]
    # Its records are meeting abstracts: their first authors' later works are looked up too.
    follow_on: Annotated[bool, LATER] = False


class OpenAlexConfig(Strict):
    """OpenAlex works (ADR 0032): the works behind records other catalogued stores hold, asked for by DOI or PMID
    in filter requests. The source that declares ``seeds`` fills its own store and the
    store ``lookups`` names (what was asked, when, and what came back); that store's entry says ``store_of``."""

    seeds: list[OpenAlexSeed] = Field(default_factory=list)
    lookups: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,62}$")
    store_of: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,62}$")
    select: list[OpenAlexField] = Field(default_factory=list)  # OpenAlex's ``select``
    ids_per_request: int = cap(50, ceiling=100)  # OpenAlex takes at most 100 values in one filter
    recheck_days: int = Field(default=90, ge=1, le=3650)  # a record is asked for again after this
    # The private mart the lookup job builds and keeps after its walks (openalex_marts.py).
    mart: Annotated[str | None, LATER] = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,62}$")
    # How many years after an abstract's own year its first author's works are asked for.
    follow_on_years: Annotated[int, LATER] = Field(default=3, ge=1, le=10)
    authors_per_request: Annotated[int, LATER] = Field(default=25, ge=1, le=100)
    # The pairs the match thresholds are measured on (openalex_sample.py): how many from each group of shared title
    # words by shared authors, where both are cut into bands, and the draw's seed. No sample with 0.
    sample_per_group: Annotated[int, LATER] = Field(default=0, ge=0, le=500)
    sample_bands: Annotated[list[float], LATER] = Field(default_factory=list)
    sample_seed: Annotated[int, LATER] = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _bands_are_cuts(self) -> OpenAlexConfig:
        cuts = self.sample_bands
        if any(not 0 < c < 1 for c in cuts) or sorted(set(cuts)) != cuts:
            raise ValueError("sample_bands: cut points between 0 and 1, each larger than the one before")
        return self

    @model_validator(mode="after")
    def _fills_or_is_filled(self) -> OpenAlexConfig:
        if (self.store_of is None) != bool(self.seeds and self.lookups and self.select):
            raise ValueError("give seeds, lookups and select, or only store_of")
        if self.store_of is not None and (self.seeds or self.lookups or self.select):
            raise ValueError("a store filled by another source declares only store_of")
        # The match reads every work found by DOI as an abstract's, so where any is followed on, all are.
        if any(s.follow_on for s in self.seeds) and not all(s.follow_on for s in self.seeds if s.id == "doi"):
            raise ValueError("follow_on: give it to every doi seed or to none")
        return self


CONFIG_MODELS: Final[dict[str, type[Strict]]] = {
    "socrata": SocrataConfig,
    "odata": ODataConfig,
    "https_csv": HttpsCsvConfig,
    "https_file": HttpsFileConfig,
    "html_table": HtmlTableConfig,
    "pdf_table": PdfTableConfig,
    "tableau": TableauConfig,
    "doi": DoiConfig,
    "dashboard_export": DashboardExportConfig,
    "eutils": EutilsConfig,
    "openalex": OpenAlexConfig,
}


class ExtensionUse(Strict):
    """A source opting in to one named extension at one hook, with its arguments (checked by the extension)."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{2,40}$")
    hook: Hook
    args: dict[str, Any] = Field(default_factory=dict)
