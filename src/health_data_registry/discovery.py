"""Dataset discovery: what public data the publishers list that the registry hasn't loaded (ADR 0025).

Once a week (`.github/workflows/discovery.yml`, `health-data-registry discover`) the job:

1. lists each portal the private discovery settings name (discovery.yaml, private_settings.py) through the portal's own catalog API, on the publisher's
   own host, keeping only its official datasets, with the publisher's own metadata for each: name, description,
   column names, the data's last-updated date, category, licence and link. GET only, through the shared fetch core
   (fetch.py) to that one host;
2. marks each dataset already in the registry's catalog (its source's host and dataset id);
3. sends each dataset that is new, or whose publisher's last-updated date changed, to the automated screen named
   in the config, with the publisher's metadata alone (never a data row), and keeps the earlier answers for the
   rest. The answers are a suggestion for a reviewer (hard rule 9): stored and shown labelled as an automated
   screen, never as a fact, and never used to load anything;
4. writes the run: ``candidates.json`` (the publisher's metadata), ``scored.csv`` (one row per dataset with the
   screen's answers), ``questions.json`` (what the screen was asked) and ``run.json`` (what the run did and didn't
   do), for the workflow to upload to the private ops dataset ``health-data-registry-ops-source-index``.

Nothing here loads a dataset or reads a data row. Every value that changes what is listed or asked (portals,
hosts, model, questions, caps, day counts) is read from those settings (hard rule 16). Because they change
without a pull request, the limits are fixed here: HTTPS only, the one screen host, government portals only, at
least GOVERNMENT_PACE_S between requests to one, and a run of at most MAX_RUN_MINUTES.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlencode, urlsplit

import yaml

from health_data_registry import fetch, private_settings
from health_data_registry.access import HostPace
from health_data_registry.registry import is_government_host, load_yaml

logger = logging.getLogger(__name__)

CONFIG_PATH: Final = Path(private_settings.DISCOVERY)
# The least time between two requests to a government host (ADR 0013): no setting can shorten it.
GOVERNMENT_PACE_S: Final = 10.0
# The longest run: the workflow's job timeout leaves at least 20 minutes beyond it for setup and the upload.
MAX_RUN_MINUTES: Final = 130
_PORTAL_HOST: Final = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
KEY_ENV: Final = "GEMINI_API_KEY"
KEY_HEADER: Final = "x-goog-api-key"
# The one host the screen's key may be sent to, pinned here as well as named in the config: ADR 0025 makes this
# host, and no other, the exception to hard rule 6, so an edit to screen.url can't send the key anywhere else.
# Another host needs a change to that ADR first.
SCREEN_HOSTS: Final = frozenset({"generativelanguage.googleapis.com"})
JSON: Final = "application/json; charset=utf-8"
QUESTION_TYPES: Final = frozenset({"noul", "choice", "score"})
# The columns of scored.csv, in order. Each question adds its own column (a choice also its probability, <name>_p).
BASE_COLUMNS: Final = ("id", "domain", "name")
TAIL_COLUMNS: Final = (
    "updated",
    "link",
    "known",
    "overlap_source",
    "overlap_shared",
    "overlap_of",
    "stated_frequency",
    "possibly_person_level",
    "description_cut",
    "screened_at",
    "model",
    "screen_version",
    "screen_note",
)
_KEYS: Final = frozenset(
    {"version", "portals", "catalog_api", "screen", "person_level_below", "person_level_terms", "currency"}
)
_CATALOG_KEYS: Final = frozenset({"url", "page_size", "max_pages"})
# A busy catalog page is retried only when the config names both of these; with neither, it isn't (#946).
_CATALOG_RETRY_KEYS: Final = frozenset({"max_retries", "max_wait_seconds"})
_SCREEN_KEYS: Final = frozenset(
    {
        "url",
        "model",
        "description_chars",
        "max_columns",
        "max_per_run",
        "max_retries",
        "max_wait_seconds",
        "max_run_minutes",
        "questions",
    }
)
PORTAL: Final = "{portal}"
_CURRENCY_KEYS: Final = frozenset({"recent_days", "stale_days"})
_CATALOG_MAX_BYTES: Final = 20_000_000
_SCREEN_MAX_BYTES: Final = 1_000_000


class DiscoveryError(ValueError):
    """The discovery config can't be used, or a publisher catalog answered with something unreadable."""


@dataclass(frozen=True)
class Question:
    name: str
    type: Literal["noul", "choice", "score"]
    instructions: str
    criteria: Mapping[str, str] | Sequence[str] | None = None

    def as_api(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "instructions": self.instructions}
        if self.criteria is not None:
            out["criteria"] = (
                dict(self.criteria) if isinstance(self.criteria, Mapping) else list(self.criteria)
            )
        return out


@dataclass(frozen=True)
class Config:
    portals: tuple[str, ...]
    catalog_url: str
    page_size: int
    max_pages: int
    screen_url: str
    model: str
    description_chars: int
    max_columns: int
    max_per_run: int
    max_retries: int
    max_wait_seconds: int
    max_run_minutes: int
    questions: tuple[Question, ...]
    person_level_below: float
    person_level_terms: tuple[str, ...]
    recent_days: int
    stale_days: int
    # How often one busy catalog page (429 or 503) is asked for again, and the longest single wait: both None when
    # the config names neither, and then a busy page fails that portal's listing at once.
    listing_retries: int | None = None
    listing_max_wait_seconds: int | None = None
    # The settings file's sha256 and dataset commit (private_settings.Settings.record), kept with each run.
    settings: Mapping[str, str | None] = field(default_factory=dict)

    def catalog_url_for(self, portal: str) -> str:
        """The portal's own catalog endpoint: the config's URL with {portal} as the portal's domain."""
        return self.catalog_url.replace(PORTAL, portal)

    @property
    def screen_host(self) -> str:
        return urlsplit(self.screen_url).hostname or ""

    def score_columns(self) -> list[str]:
        cols: list[str] = []
        for q in self.questions:
            cols.append(q.name)
            if q.type == "choice":
                cols.append(f"{q.name}_p")
        return cols

    def columns(self) -> list[str]:
        return [*BASE_COLUMNS, *self.score_columns(), *TAIL_COLUMNS]

    @property
    def screen_version(self) -> str:
        """A short fingerprint of everything in the screen block that shapes an answer (url, model, what is sent and
        the questions with their criteria): an answer with another fingerprint is asked again."""
        block = {
            "url": self.screen_url,
            "model": self.model,
            "description_chars": self.description_chars,
            "max_columns": self.max_columns,
            "questions": {q.name: q.as_api() for q in self.questions},
        }
        return hashlib.sha256(json.dumps(block, sort_keys=True).encode()).hexdigest()[:12]


def _https_url(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise DiscoveryError(f"{CONFIG_PATH}: {where} must be an https URL.")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query:
        raise DiscoveryError(
            f"{CONFIG_PATH}: {where} must be an https URL with a host and no query or login."
        )
    return value


def _screen_url(value: object) -> str:
    url = _https_url(value, "screen.url")
    if (urlsplit(url).hostname or "") not in SCREEN_HOSTS or urlsplit(url).port not in (None, 443):
        raise DiscoveryError(
            f"{CONFIG_PATH}: screen.url must be on {', '.join(sorted(SCREEN_HOSTS))}, the one host ADR 0025 lets the "
            "screen's key go to."
        )
    return url


def _count(value: object, where: str, *, low: int = 1, high: int = 100_000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise DiscoveryError(f"{CONFIG_PATH}: {where} must be a whole number from {low} to {high}.")
    return value


def _question(name: object, raw: object) -> Question:
    if not isinstance(name, str) or not name.isidentifier() or name != name.lower():
        raise DiscoveryError(f"{CONFIG_PATH}: a question name must be a snake_case word, not {name!r}.")
    if name in BASE_COLUMNS or name in TAIL_COLUMNS or name.endswith("_p"):
        raise DiscoveryError(f"{CONFIG_PATH}: the question name {name!r} is taken by a stored column.")
    if not isinstance(raw, Mapping) or set(raw) - {"type", "instructions", "criteria"}:
        raise DiscoveryError(
            f"{CONFIG_PATH}: question {name} must have type, instructions and, if needed, criteria."
        )
    kind, text, criteria = raw.get("type"), raw.get("instructions"), raw.get("criteria")
    if kind not in QUESTION_TYPES:
        raise DiscoveryError(
            f"{CONFIG_PATH}: question {name} has type {kind!r}; use one of {sorted(QUESTION_TYPES)}."
        )
    if not isinstance(text, str) or not text.strip():
        raise DiscoveryError(f"{CONFIG_PATH}: question {name} needs its instructions.")
    if kind == "noul" and criteria is not None:
        raise DiscoveryError(f"{CONFIG_PATH}: question {name} is a yes-or-no question and takes no criteria.")
    if kind == "choice" and not (
        isinstance(criteria, Mapping)
        and len(criteria) >= 2
        and all(isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in criteria.items())
    ):
        raise DiscoveryError(
            f"{CONFIG_PATH}: question {name} needs two or more named choices, each described."
        )
    if kind == "score" and not (
        isinstance(criteria, list)
        and len(criteria) >= 2
        and all(isinstance(v, str) and v.strip() for v in criteria)
    ):
        raise DiscoveryError(f"{CONFIG_PATH}: question {name} needs a list of two or more score levels.")
    return Question(name, kind, text, criteria)


def _and(keys: Iterable[str]) -> str:
    """Key names in a sentence: "a, b and c"."""
    names = sorted(keys)
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _yaml_doc(source: private_settings.Settings) -> Any:
    try:
        return load_yaml(source.text)
    except (ValueError, yaml.YAMLError) as e:
        raise DiscoveryError(f"{CONFIG_PATH} can't be read ({type(e).__name__}).") from e


def load_config(folder: Path | None = None) -> Config:
    """The discovery settings, from `folder` or the private dataset (private_settings.read), read strictly: none,
    or a file it can't use, stops the run with the reason (SettingsUnavailable, DiscoveryError)."""
    source = private_settings.read(private_settings.DISCOVERY, folder=folder)
    doc = _yaml_doc(source)
    if not isinstance(doc, Mapping) or set(doc) != _KEYS or doc.get("version") != 1:
        raise DiscoveryError(
            f"{CONFIG_PATH} must be a version 1 file with exactly {', '.join(sorted(_KEYS))}."
        )
    portals = doc["portals"]
    if (
        not isinstance(portals, list)
        or not portals
        or not all(isinstance(p, str) and _PORTAL_HOST.fullmatch(p) for p in portals)
    ):
        raise DiscoveryError(
            f"{CONFIG_PATH}: portals must list one or more portal domains, such as data.cdc.gov."
        )
    if not all(is_government_host(p) for p in portals):
        raise DiscoveryError(
            f"{CONFIG_PATH}: every portal must be a government host (registry.is_government_host)."
        )
    cat, scr, cur = doc["catalog_api"], doc["screen"], doc["currency"]
    if not isinstance(cat, Mapping) or not _CATALOG_KEYS <= set(cat) <= _CATALOG_KEYS | _CATALOG_RETRY_KEYS:
        raise DiscoveryError(
            f"{CONFIG_PATH}: catalog_api must have {_and(_CATALOG_KEYS)}, and may have only those and the optional "
            f"{_and(_CATALOG_RETRY_KEYS)}."
        )
    if set(cat) & _CATALOG_RETRY_KEYS not in (set(), _CATALOG_RETRY_KEYS):
        raise DiscoveryError(
            f"{CONFIG_PATH}: catalog_api must have either both {_and(_CATALOG_RETRY_KEYS)} or neither."
        )
    retry = set(cat) >= _CATALOG_RETRY_KEYS
    if not isinstance(scr, Mapping) or set(scr) != _SCREEN_KEYS:
        raise DiscoveryError(f"{CONFIG_PATH}: screen must have exactly {', '.join(sorted(_SCREEN_KEYS))}.")
    if not isinstance(cur, Mapping) or set(cur) != _CURRENCY_KEYS:
        raise DiscoveryError(
            f"{CONFIG_PATH}: currency must have exactly {', '.join(sorted(_CURRENCY_KEYS))}."
        )
    questions = scr["questions"]
    if not isinstance(questions, Mapping) or not questions:
        raise DiscoveryError(f"{CONFIG_PATH}: screen.questions must name one or more questions.")
    model = scr["model"]
    if not isinstance(model, str) or not model.strip():
        raise DiscoveryError(f"{CONFIG_PATH}: screen.model must name the model.")
    terms = doc["person_level_terms"]
    if not isinstance(terms, list) or not terms or not all(isinstance(t, str) and t.strip() for t in terms):
        raise DiscoveryError(f"{CONFIG_PATH}: person_level_terms must list one or more words or phrases.")
    template = cat["url"]
    if not isinstance(template, str) or urlsplit(template).netloc != PORTAL:
        raise DiscoveryError(
            f"{CONFIG_PATH}: catalog_api.url must name each portal's own host as {PORTAL}, so a listing is read only "
            "from the publisher's host."
        )
    _https_url(template.replace(PORTAL, "portal.example"), "catalog_api.url")
    cutoff = doc["person_level_below"]
    if isinstance(cutoff, bool) or not isinstance(cutoff, int | float) or not 0 < cutoff < 1:
        raise DiscoveryError(f"{CONFIG_PATH}: person_level_below must be a probability between 0 and 1.")
    recent = _count(cur["recent_days"], "currency.recent_days", high=3650)
    stale = _count(cur["stale_days"], "currency.stale_days", high=3650)
    if recent >= stale:
        raise DiscoveryError(f"{CONFIG_PATH}: currency.recent_days must be fewer than currency.stale_days.")
    config = Config(
        portals=tuple(portals),
        catalog_url=template,
        page_size=_count(cat["page_size"], "catalog_api.page_size", high=1000),
        max_pages=_count(cat["max_pages"], "catalog_api.max_pages", high=1000),
        screen_url=_screen_url(scr["url"]),
        model=model,
        description_chars=_count(scr["description_chars"], "screen.description_chars", low=100, high=8000),
        max_columns=_count(scr["max_columns"], "screen.max_columns", high=500),
        max_per_run=_count(scr["max_per_run"], "screen.max_per_run", low=0, high=100_000),
        max_retries=_count(scr["max_retries"], "screen.max_retries", low=0, high=20),
        max_wait_seconds=_count(scr["max_wait_seconds"], "screen.max_wait_seconds", high=3600),
        max_run_minutes=_count(scr["max_run_minutes"], "screen.max_run_minutes", high=MAX_RUN_MINUTES),
        questions=tuple(_question(k, v) for k, v in questions.items()),
        person_level_below=float(cutoff),
        person_level_terms=tuple(t.strip().lower() for t in terms),
        recent_days=recent,
        stale_days=stale,
        listing_retries=_count(cat["max_retries"], "catalog_api.max_retries", low=0, high=20)
        if retry
        else None,
        listing_max_wait_seconds=_count(cat["max_wait_seconds"], "catalog_api.max_wait_seconds", high=3600)
        if retry
        else None,
        settings=source.record(),
    )
    if "population_level" not in {q.name for q in config.questions if q.type == "noul"}:
        raise DiscoveryError(
            f"{CONFIG_PATH}: screen.questions must keep population_level (a yes-or-no question): person_level_below "
            "reads it (hard rule 4)."
        )
    return config


# ------------------------------------------------------------------------------------------------ the catalog


@dataclass(frozen=True)
class Candidate:
    """One dataset as its publisher's catalog lists it."""

    domain: str
    id: str
    name: str
    description: str
    columns: tuple[str, ...]
    updated: str
    category: str
    license: str
    link: str
    known: bool = False
    field_names: tuple[str, ...] = ()  # the API field names, which a contract's sourceField names
    stated_frequency: str = ""  # how often the publisher says it updates, as the catalog states it


Getter = Callable[[str], bytes]
Poster = Callable[[str, bytes, Mapping[str, str]], bytes]


def _get(host: str) -> Getter:
    pace = HostPace(GOVERNMENT_PACE_S, sleep=time.sleep, clock=time.monotonic)

    def get(url: str) -> bytes:
        if is_government_host(host):
            pace.wait(url)
        return fetch.fetch(url, allowed_hosts=frozenset({host}), max_bytes=_CATALOG_MAX_BYTES).content

    return get


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _candidate(domain: str, result: Mapping[str, Any]) -> Candidate | None:
    """One listed dataset, or None for anything that isn't the portal's own official dataset: the endpoint also
    returns other portals' assets, community uploads, views, charts and maps."""
    res = result.get("resource")
    metadata = result.get("metadata")
    if (
        not isinstance(res, Mapping)
        or not isinstance(metadata, Mapping)
        or not _text(res.get("id"))
        or _text(metadata.get("domain")).lower() != domain
        or _text(res.get("type")) != "dataset"
        or _text(res.get("provenance")) != "official"
    ):
        return None
    cols = res.get("columns_name")
    fields = res.get("columns_field_name")
    classification = result.get("classification")
    return Candidate(
        domain=domain,
        id=_text(res.get("id")),
        name=_text(res.get("name")),
        description=_text(res.get("description")),
        columns=tuple(c for c in cols if isinstance(c, str)) if isinstance(cols, list) else (),
        updated=_text(res.get("data_updated_at")),  # the data's own date, never a metadata edit's
        category=_text(classification.get("domain_category")) if isinstance(classification, Mapping) else "",
        license=_text(metadata.get("license")),
        link=_text(result.get("link")),
        field_names=tuple(f for f in fields if isinstance(f, str)) if isinstance(fields, list) else (),
        stated_frequency=_stated_frequency(classification),
    )


def _stated_frequency(classification: object) -> str:
    """The publisher's own stated update frequency from the catalog's domain metadata (a key naming a frequency),
    kept as stated; empty when it states none."""
    meta = classification.get("domain_metadata") if isinstance(classification, Mapping) else None
    for item in meta if isinstance(meta, list) else ():
        if (
            isinstance(item, Mapping)
            and "frequency" in _text(item.get("key")).lower()
            and _text(item.get("value"))
        ):
            return _text(item.get("value"))
    return ""


def _backoff(attempt: int) -> float:
    """The wait before a retry when a busy reply says nothing in Retry-After."""
    return min(60.0, 5.0 * 2.0**attempt)


def _get_page(
    url: str,
    domain: str,
    page: int,
    config: Config,
    get: Getter,
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    deadline: float | None,
) -> bytes:
    """One catalog page. A busy page (429 or 503) is asked for again, waiting as its Retry-After asks, only when the
    config names catalog_api's retries and longest wait; never more often, never a longer single wait, and never
    past the run's deadline. Anything else, or a page still busy, fails this portal's listing."""
    attempt = 0
    while True:
        try:
            return get(url)
        except fetch.FetchRefused as e:
            if (
                config.listing_retries is None
                or config.listing_max_wait_seconds is None
                or e.status not in fetch.RETRY_AFTER_STATUSES
            ):
                raise
            where = f"page {page + 1} of the catalog listing"
            if attempt >= config.listing_retries:
                tries = "1 retry" if attempt == 1 else f"{attempt} retries"
                raise DiscoveryError(
                    f"{where} was still busy (status {e.status}) after {tries} (catalog_api.max_retries)"
                ) from None
            wait = e.retry_after if e.retry_after is not None else _backoff(attempt)
            if wait > config.listing_max_wait_seconds:
                raise DiscoveryError(
                    f"{where} asked to wait {wait:g} s, longer than catalog_api.max_wait_seconds "
                    f"({config.listing_max_wait_seconds})"
                ) from None
            if deadline is not None and clock() + wait > deadline:
                raise DiscoveryError(
                    f"{where} was busy, and waiting {wait:g} s would pass the run's {config.max_run_minutes} "
                    "minutes (screen.max_run_minutes)"
                ) from None
            sleep(wait)
            attempt += 1


def list_portal(
    domain: str,
    config: Config,
    *,
    get: Getter | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    deadline: float | None,
) -> tuple[list[Candidate], bool]:
    """Every dataset the publisher catalog lists for one portal, and whether the listing stopped at max_pages. A busy
    page is retried as the config allows (_get_page). deadline has no default: a caller passes the run's deadline,
    or None on purpose for no bound but the config's retries and longest wait."""
    get = get or _get(domain)
    found: dict[str, Candidate] = {}
    total: int | None = None
    for page in range(config.max_pages):
        query = urlencode(
            {
                "domains": domain,
                "only": "dataset",
                "provenance": "official",
                "limit": config.page_size,
                "offset": page * config.page_size,
            }
        )
        try:
            raw = _get_page(
                f"{config.catalog_url_for(domain)}?{query}",
                domain,
                page,
                config,
                get,
                sleep=sleep,
                clock=clock,
                deadline=deadline,
            )
            doc = json.loads(raw)
        except json.JSONDecodeError as e:
            raise DiscoveryError(f"The catalog listing of {domain} was not JSON (page {page + 1}).") from e
        results = doc.get("results") if isinstance(doc, Mapping) else None
        if not isinstance(results, list):
            raise DiscoveryError(f"The catalog listing of {domain} had no results list (page {page + 1}).")
        size = doc.get("resultSetSize")
        if isinstance(size, int) and not isinstance(size, bool):
            total = size
        for r in results:
            c = _candidate(domain, r) if isinstance(r, Mapping) else None
            if c is not None:
                found.setdefault(c.id, c)
        if not results or (total is not None and (page + 1) * config.page_size >= total):
            return list(found.values()), False
    return list(found.values()), True


def catalog_fields(datasets: Iterable[Any]) -> dict[str, dict[str, frozenset[str]]]:
    """For each publisher host, each catalogued source's contract source fields: a listed dataset whose columns hold
    all of one source's fields may be the same data (its values are never compared here)."""
    out: dict[str, dict[str, frozenset[str]]] = {}
    for ds in datasets:
        host = getattr(getattr(getattr(ds, "entry", None), "source", None), "host", None)
        columns = getattr(getattr(ds, "contract", None), "columns", ())
        fields = frozenset(
            c.source_field for c in columns if isinstance(getattr(c, "source_field", None), str)
        )
        if isinstance(host, str) and fields:
            out.setdefault(host.lower(), {})[ds.id] = fields
    return out


def overlap(c: Candidate, sources: Mapping[str, frozenset[str]]) -> tuple[str, int, int] | None:
    """The catalogued source all of whose contract fields are among this dataset's API field names (the one sharing
    the most, then by name), as (source id, fields shared, the source's field count); None when none is held whole.
    Column names only: whether the values are the same is never checked here."""
    names = frozenset(c.field_names)
    held = [(sid, len(f)) for sid, f in sources.items() if names and f <= names]
    if not held:
        return None
    sid, n = sorted(held, key=lambda x: (-x[1], x[0]))[0]
    return sid, n, n


def known_ids(entries: Iterable[Any]) -> set[tuple[str, str]]:
    """(host, dataset id) of every catalog entry's source, so a listed dataset already loaded is marked."""
    out: set[tuple[str, str]] = set()
    for entry in entries:
        source = getattr(entry, "source", None)
        host, dataset = getattr(source, "host", None), getattr(source, "dataset", None)
        if isinstance(host, str) and isinstance(dataset, str):
            out.add((host.lower(), dataset))
    return out


# ------------------------------------------------------------------------------------------------- the screen


class ScreenError(RuntimeError):
    """The screen gave no usable answer for one dataset (the run records why and goes on)."""


REFUSED_KEY: Final = "the screen refused the key"


def run_minutes_reached(config: Config) -> str:
    return f"the run reached its {config.max_run_minutes} minutes"


class ScreenStopped(RuntimeError):
    """The screen can't be asked any more this run (refused the key, or asked for a wait longer than the run
    allows); the datasets not yet asked wait for the next run."""


def screen_input(c: Candidate, config: Config, *, description_chars: int | None = None) -> str:
    """The text the screen reads for one dataset: the publisher's public metadata, never a data row."""
    chars = config.description_chars if description_chars is None else description_chars
    return (
        f"Publisher portal: {c.domain}\nTitle: {c.name}\nCategory: {c.category}\nLicence: {c.license}\n"
        f"Last updated: {c.updated}\nColumns: {', '.join(c.columns[: config.max_columns])}\n\n"
        f"{c.description[:chars]}"
    )


def request_body(c: Candidate, config: Config) -> tuple[bytes, bool]:
    """The screen's request for one dataset, shortened from the description's end to fit one POST, and whether the
    description sent was cut (so an answer about its later text, such as suppression, can be read with that)."""
    questions = {q.name: q.as_api() for q in config.questions}
    chars = config.description_chars
    while True:
        body = json.dumps(
            {
                "model": config.model,
                "input": screen_input(c, config, description_chars=chars),
                "questions": questions,
            },
            ensure_ascii=False,
        ).encode()
        if len(body) <= fetch.MAX_POST_BODY or chars == 0:
            break
        chars = max(0, chars - max(100, len(body) - fetch.MAX_POST_BODY))
    if len(body) > fetch.MAX_POST_BODY:
        raise ScreenError("its metadata is too long to send even without the description")
    return body, len(c.description) > chars


def _post(host: str) -> Poster:
    def post(url: str, body: bytes, headers: Mapping[str, str]) -> bytes:
        return fetch.fetch(
            url,
            allowed_hosts=frozenset({host}),
            method="POST",
            body=body,
            content_type=JSON,
            headers=headers,
            max_redirects=0,
            max_bytes=_SCREEN_MAX_BYTES,
        ).content

    return post


def _probability(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not 0 <= value <= 1
        or math.isnan(value)
    ):
        raise ScreenError(f"a probability outside 0 to 1 ({value!r})")
    return round(float(value), 4)


def parse_answers(doc: object, config: Config) -> dict[str, Any]:
    """The screen's answers, one stored value per column (a choice also its probability); anything else refused."""
    answers = doc.get("answers") if isinstance(doc, Mapping) else None
    if not isinstance(answers, Mapping):
        raise ScreenError("no answers in the reply")
    out: dict[str, Any] = {}
    for q in config.questions:
        a = answers.get(q.name)
        if not isinstance(a, Mapping):
            raise ScreenError(f"no answer to {q.name}")
        if q.type == "noul":
            out[q.name] = _probability(a.get("noul"))
        elif q.type == "choice":
            choice = a.get("choice")
            if not isinstance(q.criteria, Mapping) or choice not in q.criteria:
                raise ScreenError(f"{q.name} answered with a choice it wasn't given ({choice!r})")
            out[q.name] = choice
            out[f"{q.name}_p"] = _probability(a.get("confidence"))
        else:
            score = a.get("score")
            top = len(q.criteria or ()) - 1
            if isinstance(score, bool) or not isinstance(score, int | float) or not 0 <= score <= top:
                raise ScreenError(f"{q.name} answered with a score outside 0 to {top} ({score!r})")
            out[q.name] = round(float(score), 2)
    return out


def screen_one(
    c: Candidate,
    config: Config,
    key: str,
    *,
    post: Poster | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    deadline: float | None = None,
) -> tuple[dict[str, Any], int, bool]:
    """The screen's answers for one dataset, the tokens it reports using, and whether the description sent was cut.
    The key goes in a header only. A wait that would end after the run's deadline stops the screen instead, so the
    run's minutes hold inside the retries too."""
    post = post or _post(config.screen_host)
    body, cut = request_body(c, config)
    attempt = 0
    while True:
        try:
            reply = post(config.screen_url, body, {KEY_HEADER: key})
        except fetch.FetchRefused as e:
            if e.status in (401, 403):
                raise ScreenStopped(f"{REFUSED_KEY} (status {e.status})") from None
            if e.status not in fetch.RETRY_AFTER_STATUSES:
                raise ScreenError(
                    f"the screen answered {e.code}" + (f" {e.status}" if e.status else "")
                ) from None
            if attempt >= config.max_retries:
                raise ScreenStopped(
                    f"the screen was still busy (status {e.status}) after {attempt} retries"
                ) from None
            wait = e.retry_after if e.retry_after is not None else _backoff(attempt)
            if wait > config.max_wait_seconds:
                raise ScreenStopped(f"the screen asked to wait {wait:.0f} s") from None
            if deadline is not None and clock() + wait > deadline:
                raise ScreenStopped(run_minutes_reached(config)) from None
            sleep(wait)
            attempt += 1
            continue
        try:
            doc = json.loads(reply)
        except json.JSONDecodeError:
            raise ScreenError("the reply was not JSON") from None
        usage = doc.get("usage") if isinstance(doc, Mapping) else None
        tokens = usage.get("total_tokens") if isinstance(usage, Mapping) else None
        used = tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else 0
        return parse_answers(doc, config), used, cut


# ---------------------------------------------------------------------------------------------------- one run


@dataclass
class RunReport:
    """What one run did and didn't do, written beside the run as run.json."""

    started_at: str
    model: str
    portals: dict[str, int] = field(default_factory=dict)
    listings_cut_short: list[str] = field(default_factory=list)
    # A portal whose listing failed, with why: its rows from the last run are kept as they were, unscreened.
    listings_failed: dict[str, str] = field(default_factory=dict)
    listed: int = 0
    known: int = 0
    screened: int = 0
    kept_from_last_run: int = 0
    not_screened: int = 0
    screen_errors: int = 0
    tokens: int = 0
    screen_stopped: str | None = None
    no_key: bool = False
    # Seconds the listings spent waiting on busy catalog pages: that time comes out of the run's minutes, before any
    # dataset is screened.
    listing_wait_seconds: float = 0.0
    settings: dict[str, str | None] = field(default_factory=dict)


def read_previous(folder: Path | None) -> dict[tuple[str, str], dict[str, str]]:
    """The last run's scored rows by (domain, id), from its scored.csv; empty when there is none."""
    path = folder / "scored.csv" if folder is not None else None
    if path is None or not path.is_file():
        return {}
    with path.open(encoding="utf-8", newline="") as f:
        return {(r.get("domain", ""), r.get("id", "")): r for r in csv.DictReader(f)}


def _reusable(prev: Mapping[str, str] | None, c: Candidate, config: Config) -> bool:
    """The last run's answers still stand: same publisher date, same model, and an answer to every question."""
    return (
        prev is not None
        and prev.get("updated", "") == c.updated
        and prev.get("screen_version", "") == config.screen_version
        and all(prev.get(col, "") != "" for col in config.score_columns())
    )


def run(
    config: Config,
    known: set[tuple[str, str]],
    previous: Mapping[tuple[str, str], Mapping[str, str]],
    key: str | None,
    *,
    get: Getter | None = None,
    post: Poster | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
    clock: Callable[[], float] = time.monotonic,
    fields: Mapping[str, Mapping[str, frozenset[str]]] | None = None,
) -> tuple[list[Candidate], list[dict[str, Any]], RunReport]:
    """List every portal, mark what is loaded, and screen what is new or changed, within the run's caps (the number
    of requests and the minutes), and mark each dataset that may hold one row per person."""
    deadline = clock() + config.max_run_minutes * 60
    started = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    report = RunReport(started_at=started, model=config.model, no_key=not key, settings=dict(config.settings))
    candidates: list[Candidate] = []
    carried: list[dict[str, Any]] = []

    def listing_sleep(seconds: float) -> None:
        report.listing_wait_seconds += seconds
        sleep(seconds)

    for domain in config.portals:
        try:
            listed, cut = list_portal(
                domain, config, get=get, sleep=listing_sleep, clock=clock, deadline=deadline
            )
        except (fetch.FetchRefused, DiscoveryError) as e:
            # One portal's outage doesn't cost the others' results, and its last answers are kept for next week.
            report.listings_failed[domain] = str(e)
            carried += [dict(r) for (d, _), r in previous.items() if d == domain]
            continue
        report.portals[domain] = len(listed)
        if cut:
            report.listings_cut_short.append(domain)
        candidates += [Candidate(**{**asdict(c), "known": (domain.lower(), c.id) in known}) for c in listed]
    report.listed = len(candidates)
    report.known = sum(c.known for c in candidates)
    rows: list[dict[str, Any]] = []
    asked = 0
    for c in candidates:
        row: dict[str, Any] = {"id": c.id, "domain": c.domain, "name": c.name, "updated": c.updated, "link": c.link,
                               "known": c.known}  # fmt: skip
        if c.stated_frequency:
            row["stated_frequency"] = c.stated_frequency
        same = None if c.known else overlap(c, (fields or {}).get(c.domain.lower(), {}))
        if same is not None:
            row |= {"overlap_source": same[0], "overlap_shared": same[1], "overlap_of": same[2]}
        prev = previous.get((c.domain, c.id))
        if prev is not None and _reusable(prev, c, config):
            row |= {col: prev.get(col, "") for col in config.score_columns()}
            row |= {k: prev.get(k, "") for k in ("screened_at", "model", "screen_version", "description_cut")}
            report.kept_from_last_run += 1
        elif c.known:
            row["screen_note"] = "already in the registry's catalog; not screened"
        elif key and not report.screen_stopped and clock() > deadline:
            report.screen_stopped = run_minutes_reached(config)
            row["screen_note"] = f"not screened yet ({report.screen_stopped})"
            report.not_screened += 1
        elif not key or report.screen_stopped or asked >= config.max_per_run:
            row["screen_note"] = "not screened yet" + (
                " (no key for the screen)"
                if not key
                else " (this run's cap reached)"
                if not report.screen_stopped
                else f" ({report.screen_stopped})"
            )
            report.not_screened += 1
        else:
            asked += 1
            try:
                answers, tokens, cut = screen_one(
                    c, config, key, post=post, sleep=sleep, clock=clock, deadline=deadline
                )
            except ScreenStopped as e:
                report.screen_stopped = str(e)
                row["screen_note"] = f"not screened yet ({e})"
                report.not_screened += 1
            except ScreenError as e:
                row["screen_note"] = f"the screen gave no usable answer: {e}"
                report.screen_errors += 1
            else:
                row |= answers
                row |= {
                    "screened_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
                    "model": config.model,
                    "screen_version": config.screen_version,
                    "description_cut": cut,
                }
                report.screened += 1
                report.tokens += tokens
        # A catalogued source is a reviewed entry, never screened: the mark is left empty (not assessed here).
        row["possibly_person_level"] = "" if c.known else possibly_person_level(row, config, c)
        rows.append(row)
    return candidates, rows + carried, report


def write_run(
    folder: Path,
    config: Config,
    candidates: Sequence[Candidate],
    rows: Sequence[Mapping[str, Any]],
    report: RunReport,
) -> None:
    """The run's four files. Candidates carry the publisher's metadata; scored rows carry the screen's answers."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "candidates.json").write_text(
        json.dumps(
            [asdict(c) | {"columns": list(c.columns)} for c in candidates], indent=1, ensure_ascii=False
        )
        + "\n",
        encoding="utf-8",
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=config.columns(), extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    ranked = sorted(rows, key=lambda r: (-_as_float(r.get("usefulness")), str(r.get("name", ""))))
    for r in ranked:
        writer.writerow({k: _cell(v) for k, v in r.items()})
    (folder / "scored.csv").write_text(buf.getvalue(), encoding="utf-8")
    (folder / "questions.json").write_text(
        json.dumps(
            {"model": config.model, "questions": {q.name: q.as_api() for q in config.questions}},
            indent=1,
            ensure_ascii=False,
        )
        + "\n",  # fmt: skip
        encoding="utf-8",
    )
    (folder / "run.json").write_text(json.dumps(asdict(report), indent=1) + "\n", encoding="utf-8")


# A spreadsheet runs a cell that starts with one of these as a formula. scored.csv is the file a maintainer opens to
# pick what to add next, and it holds the publisher's own titles and links, so such a text cell is written with a
# leading ' (shown as text). candidates.json keeps every value as sent.
_FORMULA_START: Final = ("=", "+", "-", "@", "\t", "\r")


def _cell(value: object) -> object:
    if value is True or value is False:
        return "true" if value else "false"
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def _as_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return -1.0
    try:
        return float(value)
    except ValueError:
        return -1.0


# --------------------------------------------------------------------------------------------------- currency

Currency = Literal["recent", "past_year", "stale", "unknown"]


def currency(updated: str, today: date, config: Config) -> tuple[Currency, str]:
    """How current a dataset is, from the publisher's own last-updated date alone (never from the screen)."""
    try:
        when = datetime.fromisoformat(updated.replace("Z", "+00:00")).date()
    except ValueError:
        return "unknown", "the publisher's catalog gives no last-updated date"
    days = (today - when).days
    on = when.isoformat()
    if days <= config.recent_days:
        return "recent", f"updated recently (last updated {on})"
    if days <= config.stale_days:
        return "past_year", f"updated in the past year (last updated {on})"
    return "stale", f"not updated for over a year (last updated {on})"


def person_level_wording(candidate: Candidate, config: Config) -> bool:
    """Whether the publisher's own name, description or column names use one of the config's person_level_terms
    ("public use", "line list" and others), which marks a dataset as possibly one row per person whatever the screen
    said (hard rule 4)."""
    text = " ".join([candidate.name, candidate.description, *candidate.columns]).lower()
    return any(term in text for term in config.person_level_terms)


def possibly_person_level(row: Mapping[str, Any], config: Config, candidate: Candidate | None = None) -> bool:
    """Whether a listed dataset is treated as possibly holding one row per person (hard rule 4), so it is listed by
    name and column names only and never loaded. It fails closed: it is marked unless the current screen (same
    fingerprint) answered population_level at or above the config's cut-off, and it is marked whatever the screen
    said when the publisher's own name, description or column names use one of the config's person_level_terms."""
    if candidate is not None and person_level_wording(candidate, config):
        return True
    if row.get("screen_version") != config.screen_version:
        return True
    try:
        value = float(row.get("population_level", ""))
    except (TypeError, ValueError):
        return True
    return math.isnan(value) or value < config.person_level_below
