"""The read-only tools, as plain functions (server.py exposes them over MCP).

The spec's one tool list: list_sources, search_datasets, describe_dataset, suggest_datasets, get_series,
get_aligned_with_gbd, get_rate, get_provenance, list_caveats, find_prior_work, and query_sql as a guarded
escape hatch. Results are CSV by default (as the GBD connector's are), followed by plain lines saying where
the numbers came from. Every refusal is written for a clinician: what happened, and what to try next.
"""

from __future__ import annotations

import csv
import difflib
import io
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple

import duckdb

from health_data_registry import geo
from health_data_registry.deadline import DeadlineExceeded
from health_data_registry.paging import paged, respond
from health_data_registry.query import (
    DEFAULT_NEXT_STEP,
    SQL_NEXT_STEP,
    SQL_NEXT_STEPS,
    Engine,
    QueryRefused,
    next_step_for,
)
from health_data_registry.registry import (
    BREAKDOWN_AGE_GROUP,
    BREAKDOWN_SEX,
    Dataset,
    Registry,
    Series,
    UnknownDataset,
    norm_label,
    spelling_key,
)

Fmt = Literal["csv", "json"]
Out = str | dict[str, Any]
GBD_LAST_YEAR = 2023

_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "could",
        "data",
        "dataset",
        "datasets",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "our",
        "project",
        "public",
        "rising",
        "show",
        "support",
        "that",
        "the",
        "their",
        "there",
        "this",
        "to",
        "use",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "any",
        "rate",
        "rates",
        "trend",
        "trends",
        "compare",
        "compared",
        "versus",
        "vs",
        "since",
    ]
)

NO_PATIENT_DATA = "Never put patient information in the chat."


# ------------------------------------------------------------------------------------------ result shape


@dataclass
class Result:
    """A table plus the lines a clinician needs to trust it: source, date, method, caveats."""

    columns: list[str]
    rows: list[list[Any]]
    notes: list[str] = field(default_factory=list)
    # Named parts beside the table (e.g. presentation_rules): their own keys in JSON, note lines in CSV.
    extra: dict[str, list[str]] = field(default_factory=dict)

    def render(self, fmt: Fmt = "csv") -> Out:
        self.notes = list(dict.fromkeys(self.notes))  # one dataset with several series repeats its notes
        if fmt == "json":
            return {"columns": self.columns, "rows": self.rows, "notes": self.notes, **self.extra}
        self.notes += [f"{k}: {v}" for k, vs in self.extra.items() for v in vs]
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(self.columns)
        w.writerows(["" if v is None else v for v in r] for r in self.rows)
        text = buf.getvalue()
        if self.notes:
            text += "\n" + "\n".join(f"# {n}" for n in self.notes) + "\n"
        return text


PRESENTATION_RULES = [
    "Never add up rates, percents or estimates, and never add year-to-date (running) totals across weeks: a "
    "year-to-date figure is read at one week.",
    "Different condition labels (clinical and screening, confirmed and probable, or any two labels) are different "
    "things: show them apart and never add them.",
    "Give a change, ratio, difference or share that a tool worked out (compare_rates, get_trend and the others), "
    "quoted as returned and labelled as worked out here; never do arithmetic of your own on the numbers.",
    "Never give a number from memory or from another source. A figure a tool worked out (a sum, rate, ratio or "
    "trend it returned) may be given, labelled as worked out here, with the notes that came with it; a figure no "
    "tool returned is not given.",
    "Name the source of every number in plain words (its 'Name the source' line) and give the caveats that came "
    "with it. Give the citation (APA, with URL and retrieved date) only when asked where the data came from or how "
    "to cite it. Never quote the audit record (hashes, snapshot ids, contract versions), even when asked.",
]

# Optional parts of a decline, in the order a clinician reads them. In CSV each is one `key: values` line, named as
# in JSON so any client reads the same fields either way, after a line saying in plain words what it holds.
_DECLINE_PARTS = {
    "did_you_mean": "Close spellings of what you asked; check one means what you meant before using it.",
    "nearest_served": "The nearest that is served here.",
    "served_elsewhere": "Where the publisher serves what this copy doesn't hold.",
    "outside_registry": "Outside this registry: what to ask another connector.",
    "available": "The values that exist.",
}


def _part_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return "; ".join(f"{k}: {_part_text(v)}" for k, v in value.items())
    if isinstance(value, list | tuple):
        return "; ".join(_part_text(v) for v in value)
    return str(value)


def message(text: str, fmt: Fmt = "csv", **meta: Any) -> Out:
    """A message with no table. A decline (meta `refused`) always carries next_step, plus where they apply
    did_you_mean, nearest_served, served_elsewhere, outside_registry and available; empty parts are left out."""
    if "refused" in meta:
        meta["next_step"] = meta.get("next_step") or next_step_for(meta["refused"])
        meta = {k: v for k, v in meta.items() if v not in (None, "", [], {})}
    if fmt == "json":
        return {"message": text, **meta}
    if "refused" not in meta:
        return text
    lines = [text, f"refused: {meta['refused']}", f"next_step: {meta['next_step']}"]
    for k, label in _DECLINE_PARTS.items():
        if k in meta:
            lines += [label, f"{k}: {_part_text(meta[k])}"]
    return "\n".join(lines)


def plain(e: Exception) -> str:
    """Any failure in plain words with a next step. Never a stack trace or a status code."""
    code = getattr(e, "code", None)
    if code == "no_snapshot":
        return f"{e} Run the Something's wrong helper, which walks you through loading this source again."
    if isinstance(e, UnknownDataset):
        # Only the registry's own message is echoed; any other KeyError would leak an internal name.
        return f"{e}. Use search_datasets to see what is available."
    if isinstance(e, QueryRefused | DeadlineExceeded):
        return str(e)
    return (
        "The data for this question couldn't be read, so no numbers are shown. Try again; if it keeps "
        "happening, run the Something's wrong helper and mention this question."
    )


def refusal(e: Exception, fmt: Fmt = "csv") -> Out:
    code = getattr(e, "code", None) or ("unknown_dataset" if isinstance(e, UnknownDataset) else "error")
    step = getattr(e, "next_step", None)
    if isinstance(e, UnknownDataset):
        step = "Use search_datasets to find the source_id you want, then ask again with it."
    elif code == "error":
        step = "Try again; if it keeps happening, run the Something's wrong helper and mention this question."
    return message(plain(e), fmt, refused=code, next_step=step)


# ------------------------------------------------------------------------------------------ helpers


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9][a-z0-9\-]*", text.lower().replace(".", ""))
    return {w for w in words if w not in _STOP and len(w) > 1}


def _haystack(ds: Dataset) -> set[str]:
    e = ds.entry
    parts = [e.title, e.grain, " ".join(e.research_areas), e.agency, e.publisher]
    parts += [f"{c.condition.replace('_', ' ')} {c.cause} {c.pathogen or ''}" for c in e.gbd.causes]
    parts += [f"{s.condition.replace('_', ' ')} {s.label}" for s in ds.semantic.series]
    parts += [f"{m.name.replace('_', ' ')} {m.description}" for m in ds.semantic.metrics]
    parts += [*e.conditions.labels, *(a.alias for a in e.conditions.aliases)]
    return _tokens(" ".join(parts))


def _years(ds: Dataset) -> str:
    return f"{ds.entry.years.start}-{ds.entry.years.end or 'present'}"


def _years_overlap(ds: Dataset, start: int | None, end: int | None) -> bool:
    y = ds.entry.years
    hi = y.end if y.end is not None else 9999
    return not ((start is not None and start > hi) or (end is not None and end < y.start))


def _freshness(engine: Engine | None, ds: Dataset) -> str:
    if engine is None:
        return ""
    engine.connect()
    m = engine.manifests.get(ds.id)
    return m.retrieved_at[:10] if m else "not fetched yet"


# source_name is how an answer names the source; citation (APA 7, with source_url and retrieved_at) is given only
# when the doctor asks; the audit_ columns are the registry's record, never quoted (server INSTRUCTIONS).
PROVENANCE_COLUMNS = [
    "source_name", "source_url", "retrieved_at", "citation", "licence", "contract_status", "audit_raw_sha256",
    "audit_version",
]  # fmt: skip


def provenance_fields(ds: Dataset, engine: Engine | None) -> dict[str, str]:
    """Hard rule 8 for a source, without downloading anything: where it comes from, when it was fetched (if it
    has been), the raw files' sha256, the snapshot and contract version, the licence, citation and review state."""
    m = None
    if engine is not None:
        engine.connect()
        m = engine.manifests.get(ds.id)
    hashes = list(m.raw_sha256 or []) if m else []
    sha = " ".join(hashes[:2]) + (
        f" (+{len(hashes) - 2} more; get_provenance lists all)" if len(hashes) > 2 else ""
    )
    return {
        "source_name": source_name(ds),
        "source_url": cite_url(ds),
        "retrieved_at": str(m.retrieved_at)[:19] if m else "not fetched yet",
        "citation": apa_citation(ds, str(m.retrieved_at) if m else ""),
        "licence": f"{ds.entry.licence.plain_name} ({ds.entry.licence.terms_url})",
        "contract_status": ds.entry.status,
        "audit_raw_sha256": sha if hashes else (_no_hash(m) if m else "not fetched yet"),
        "audit_version": f"snapshot {m.snapshot_id}; contract {m.contract_version}"
        if m
        else f"contract {ds.contract.version}",
    }


def _no_hash(m: Any) -> str:
    """What to say when a manifest lists no raw file hash: only a live read has none by design (hard rule 8)."""
    if m.origin == "publisher":
        return "read live, not stored"
    return "missing: this stored copy lists no raw file hash; run the Something's wrong helper"


# Words too general to name a condition on their own: a label is matched by its specific words (the pathogen or
# disease), never by these alone. "population" would otherwise pull in an indicator name, "acute" dozens of labels.
STOP_WORDS = frozenset(
    [
        "a",
        "acute",
        "all",
        "and",
        "case",
        "cases",
        "chronic",
        "clinical",
        "confirmed",
        "disease",
        "diseases",
        "fever",
        "for",
        "in",
        "infection",
        "infections",
        "invasive",
        "of",
        "other",
        "per",
        "population",
        "probable",
        "screening",
        "syndrome",
        "the",
        "total",
        "unspecified",
        "virus",
        "viral",
        "year",
    ]
)


def _specific_words(text: str) -> set[str]:
    return {w for w in norm_label(text).split() if w not in STOP_WORDS}


def series_for(
    registry: Registry,
    condition: str,
    measure: str | None = None,
    source_id: str | None = None,
    *,
    kind: Literal["plain", "weekly", "age"] = "plain",
) -> list[tuple[Dataset, Series]]:
    """Series whose condition code or clinical label matches the words asked for.

    kind "plain" (the default, used by get_series) leaves out weekly and age-specific series, so a year is never
    built by adding up provisional weeks; "weekly" and "age" return only those (check_signal, age_adjust). A series
    with asked_with words (vaccination coverage, a percent of deaths) answers only a question that uses one of them.
    """
    want = norm_label(condition)
    said = set(want.split())
    found: list[tuple[Dataset, Series]] = []

    def asked(s: Series) -> bool:
        # A question pinned to one source by source_id has chosen what it wants: its gated series answer it too.
        return source_id is not None or asks_for(s, said)

    def fits(s: Series) -> bool:
        s_kind = "weekly" if s.week_dimension else "age" if s.age_dimension else "plain"
        return s_kind == kind and (measure is None or s.measure == measure)

    def named(s: Series) -> bool:
        if _names_match(want, {s.condition, s.label}):
            return True
        # A gated series is also named by its disease words in any order beside one of its words ("COVID-19
        # mortality", "deaths from RSV" for "COVID-19 deaths", "RSV deaths"), compared whole, never as a part:
        # "RSV deaths" never names a combined series whose condition merely holds "RSV".
        gate = _gate_words(s)
        core = set(norm_label(s.condition).split()) - gate - _CONNECTORS
        return bool(gate) and bool(core) and core == said - gate - _CONNECTORS

    for ds in registry:
        if source_id and ds.id != source_id:
            continue
        # A gated series the question doesn't ask for is not counted as named, so the catalog's labels still
        # answer the question below (a plain "MMR" question beside a gated "MMR vaccination coverage" series).
        matched = [s for s in ds.semantic.series if asked(s) and named(s)]
        if matched:
            found += [(ds, s) for s in matched if fits(s)]
            continue
        # Any other label the publisher uses (the catalog's vocabulary) reads through the generic series.
        for label in _generic_labels(ds, condition):
            found += [(ds, s) for s in ds.condition_series(label) if fits(s) and asked(s)]
    return found


def _generic_labels(ds: Dataset, condition: str) -> list[str]:
    """The catalog labels a question names, read through the generic series: as asked, else with the generic
    series' asked_with words taken out ("hepatitis B vaccination coverage" names the label "Hepatitis B")."""
    labels = catalogued_labels(ds, condition)
    if labels:
        return labels
    gate = {w for g in ds.semantic.generic_series for x in g.asked_with for w in norm_label(x).split()}
    core = " ".join(w for w in norm_label(condition).split() if w not in gate and w not in _CONNECTORS)
    return catalogued_labels(ds, core) if gate and core and core != norm_label(condition) else []


def gated_out(
    registry: Registry, condition: str, source_id: str | None = None
) -> list[tuple[Dataset, Series]]:
    """Series the words name that answer only a question using one of their asked_with words (vaccination coverage
    named like a disease, a percent of deaths): left out of the answer, and named in it so the question can be
    asked again with the word. Never read here."""
    if source_id is not None:
        return []  # a pinned source already answers with its gated series
    want = norm_label(condition)
    said = set(want.split())
    out: list[tuple[Dataset, Series]] = []
    for ds in registry:
        for s in ds.semantic.series:
            if s.asked_with and not asks_for(s, said) and _names_match(want, {s.condition, s.label}):
                out.append((ds, s))
        for label in catalogued_labels(ds, condition):
            out += [(ds, s) for s in ds.condition_series(label) if s.asked_with and not asks_for(s, said)]
    return out


def table_only_sources(registry: Registry, condition: str) -> list[str]:
    """Sources whose declarations name the condition but whose semantic model maps no series yet, so get_series
    can't read them and query_sql can: named so a question never misses them silently."""
    q = read_question(registry, condition)
    return [
        f"{ds.id} ({ds.entry.title}) also reports this, but has no series get_series can read yet: query_sql can "
        f"read its table, {ds.id}"
        for ds in registry
        if not ds.semantic.series and not ds.semantic.generic_series and names_conditions(ds, q, registry)
    ]


def gated_hints(registry: Registry, condition: str, source_id: str | None = None) -> list[str]:
    """One line per series left out because the question didn't use its words, with the question to ask instead."""
    return list(
        dict.fromkeys(
            f"{s.label} ({ds.id}, a {s.measure}): ask for '{condition} {s.asked_with[0]}' to see it"
            for ds, s in gated_out(registry, condition, source_id)
        )
    )


# Words that join a disease to a word like "deaths" without changing what is asked ("deaths from RSV").
_CONNECTORS = frozenset({"from", "of", "for", "due", "to", "involving", "with", "by", "in", "and"})


def _gate_words(s: Series) -> set[str]:
    return {x for w in s.asked_with for x in norm_label(w).split()}


def asks_for(s: Series, said: set[str]) -> bool:
    """Whether a question (its normalised words) may get series s: always for a series with no asked_with words;
    else only when the question uses one of them whole and also names something beyond them, so a bare
    "vaccination" or "deaths" question never gets every gated series."""
    if not s.asked_with:
        return True
    uses = any(set(norm_label(w).split()) <= said for w in s.asked_with)
    return uses and bool(said - _gate_words(s) - _CONNECTORS)


def _names_match(want: str, names: set[str]) -> bool:
    keys = {norm_label(n) for n in names}
    return bool(want) and (want in keys or any(re.search(rf"\b{re.escape(want)}\b", n) for n in keys))


def catalogued_labels(ds: Dataset, condition: str) -> list[str]:
    """The catalog labels the words name, each a separate series: every spelling the publisher uses of the label
    asked for (or of a declared alias), else, for 3 characters or more that include a specific word (not only
    words like "acute", "virus" or "population"), the labels holding those words whole."""
    exact = ds.labels_for(condition)
    if exact:
        return exact
    want = norm_label(condition)
    if len(want) < 3 or not _specific_words(want):
        return []
    return [x for x in ds.condition_labels if _names_match(want, {x})]


def spelling_notes(labels: Sequence[str]) -> list[str]:
    """A note for each condition the publisher spells more than one way (e.g. in different years): the spellings
    are shown as separate rows, never merged, until a maintainer declares them one condition (hard rule 1)."""
    groups: dict[str, list[str]] = {}
    for x in dict.fromkeys(labels):
        groups.setdefault(spelling_key(x), []).append(x)
    return [
        f"The publisher spells this condition {len(g)} ways ({'; '.join(repr(x) for x in g)}), often in "
        "different years. Each spelling is shown as its own rows and never added to the other; read them "
        "together for the full span of years."
        for g in groups.values()
        if len(g) > 1
    ]


def _all_labels(registry: Registry) -> dict[str, str]:
    """Every condition label served here (catalog vocabulary and named series), normalised -> as published."""
    out: dict[str, str] = {}
    for ds in registry:
        for x in [*ds.condition_labels, *(s.label for s in ds.semantic.series)]:
            out.setdefault(norm_label(x), x)
    return out


def unknown_condition(
    registry: Registry,
    condition: str,
    fmt: Fmt,
    what: str = "",
    *,
    places: Sequence[str] = (),
    year: int | None = None,
    gbd_fallback: bool = False,
) -> Out:
    """No source serves these words (as `what`, when a tool needs one kind of figure): say so, with what is served
    under these words as other figures, spelling suggestions (did_you_mean, never the words just asked),
    labels sharing a word (nearest_served), series that answer only a question using their words, and, when the
    words name a GBD cause or ask for a modelled measure, the IHME GBD connector call (outside_registry). GBD is
    never fetched."""
    modelled = read_question(registry, condition).modelled
    if modelled:
        return gbd_handoff(registry, condition, places, year, modelled, fmt)
    want = norm_label(condition)
    if what:
        served = [
            (ds, s) for kind in ("plain", "weekly") for ds, s in series_for(registry, condition, kind=kind)
        ]
        if served:
            figures = sorted({s.measure for _, s in served})
            return message(
                f"'{condition}' is served here, but as {' and '.join(figures)} figures, not as {what}, so this tool "
                "can't work with it.",
                fmt,
                refused="served_as_other_measure",
                nearest_served=list(dict.fromkeys(f"{s.label} ({ds.id}, {s.measure})" for ds, s in served))[
                    :8
                ],
                outside_registry=_gbd_causes_named(registry, condition, places, year),
            )
    labels = _all_labels(registry)
    close = difflib.get_close_matches(want, [k for k in labels if k != want], n=3, cutoff=0.75)
    did_you_mean = [labels[k] for k in close]
    # Only a label sharing a specific word (the pathogen or disease, never "virus" or "infection") is offered.
    words = {w for w in _specific_words(want) if len(w) >= 4}
    nearest = [v for k, v in sorted(labels.items()) if words & set(k.split()) and v not in did_you_mean][:8]
    return message(
        f"No loaded source reports '{condition}'" + (f" as {what}" if what else "") + ".",
        fmt,
        refused="unknown_condition",
        did_you_mean=did_you_mean,
        nearest_served=[
            *gated_hints(registry, condition),
            *table_only_sources(registry, condition),
            *nearest,
        ],
        outside_registry=_gbd_causes_named(registry, condition, places, year)
        or (gbd_burden_calls(registry, condition, places, year, "incidence") if gbd_fallback else []),
    )


def _gbd_places(places: Sequence[str]) -> list[str]:
    """Places as the IHME GBD connector names them: a US state or the nation by its GBD name, others as asked."""
    return [p.name if (p := geo.place(x)) else x for x in places]


def gbd_burden_calls(
    registry: Registry, topic: str, places: Sequence[str], year: int | None, measure: str
) -> list[str]:
    """The IHME GBD connector call for a modelled measure: one per GBD cause the words name (from the catalogs'
    crosswalks), else the topic as said, which the connector matches to its own cause names."""
    crosswalk = _gbd_crosswalk_named(registry, topic)
    if crosswalk:
        # The declared crosswalk names the GBD cause and, for a pathogen within it, GBD's etiology call.
        return list(
            dict.fromkeys(
                gbd_call(c, p, _gbd_places(places), None, year)
                if p
                else _burden_call(c, places, year, measure)
                for c, p in crosswalk
            )
        )
    causes = _gbd_cause_names(registry, topic)
    if not causes:
        # No catalog crosswalk names a GBD cause for these words: the call passes the words as asked, and says so,
        # so no GBD cause name is ever made up here.
        return [
            f"No GBD cause is mapped here for '{topic.strip()}'; this call passes those words, which the IHME GBD "
            f"connector matches to its own cause names: " + _burden_call(topic.strip(), places, year, measure)
        ]
    return [_burden_call(c, places, year, measure) for c in causes]


def _top_causes_call(places: Sequence[str], year: int | None, measure: str) -> str:
    """The IHME GBD connector's ranking of causes, for the first place asked (Global when none)."""
    gbd = _gbd_places(places)
    loc = f"location_name={gbd[0]!r}, " if gbd else ""
    end = min(year or GBD_LAST_YEAR, GBD_LAST_YEAR)
    return f"get_top_causes({loc}year={end}, measure={measure!r}, fmt='csv', language='en')"


def _burden_call(cause: str, places: Sequence[str], year: int | None, measure: str) -> str:
    gbd = _gbd_places(places)
    locs = f"locations=[{', '.join(repr(p) for p in gbd)}], " if gbd else ""
    end = min(year or GBD_LAST_YEAR, GBD_LAST_YEAR)
    return f"get_cause_burden(cause_name={cause!r}, {locs}year={end}, measure={measure!r}, fmt='csv', language='en')"


def gbd_handoff(
    registry: Registry, condition: str, places: Sequence[str], year: int | None, measure: str, fmt: Fmt
) -> Out:
    """A modelled measure (DALYs, YLLs, YLDs) is GBD's alone: hand it to the IHME GBD connector with the call to
    run, and name what is observed here for the same condition. No verdict (hard rule 7)."""
    q = read_question(registry, condition)
    topic = " ".join(w for w in norm_label(condition).split() if _stem(w) in q.condition_words) or condition
    observed = series_for(registry, topic) if q.condition_words else []
    calls = (
        [_top_causes_call(places, year, measure)]
        if q.ranks_causes
        else gbd_burden_calls(registry, topic, places, year, measure)
    )
    said = (
        "A ranking of causes comes from the Global Burden of Disease study's model"
        if q.ranks_causes
        else f"{measure.upper()} for {topic} are modelled estimates from the Global Burden of Disease study"
    )
    return message(
        f"{said}, not observed figures, so no source here reports them, and this server never fetches GBD.",
        fmt,
        refused="modelled_measure",
        outside_registry=calls,
        nearest_served=list(dict.fromkeys(f"observed here: {s.label} ({ds.id})" for ds, s in observed))[:8],
    )


def _gbd_crosswalk_named(registry: Registry, text: str) -> list[tuple[str, str | None]]:
    """The GBD (cause, pathogen) pairs the catalogs' crosswalks declare for the conditions the words name."""
    q = read_question(registry, text)
    out: list[tuple[str, str | None]] = []
    for ds in registry:
        named = {norm_label(t) for t in names_conditions(ds, q, registry)}
        for g in ds.entry.gbd.causes:
            if norm_label(g.condition) in named or (g.pathogen and norm_label(g.pathogen) in named):
                out.append((g.cause, g.pathogen))
    return list(dict.fromkeys(out))


def _gbd_cause_names(registry: Registry, text: str) -> list[str]:
    """GBD causes (by name, from the catalogs' crosswalks) whose distinctive words are all in the text."""
    said = _words(text)
    return sorted(
        {
            c.cause
            for ds in registry
            for c in ds.entry.gbd.causes
            if (cw := _term_words(c.cause)) and cw <= said
        }
    )


def _gbd_causes_named(
    registry: Registry, text: str, places: Sequence[str] = (), year: int | None = None
) -> list[str]:
    """Where modelled burden for the GBD causes the words name lives, with the IHME GBD connector call to run.
    Only the name and the call are given; this server never fetches GBD."""
    return [
        f"For modelled burden of {c} (GBD cause '{c}'), ask the IHME GBD connector: {call}"
        for c in _gbd_cause_names(registry, text)
        for call in gbd_burden_calls(registry, c, places, year, "incidence")
    ]


# ------------------------------------------------------------------------------------------ catalog tools


def list_sources(
    registry: Registry,
    engine: Engine | None = None,
    *,
    condition: str | None = None,
    geography_level: str | None = None,
    fmt: Fmt = "csv",
) -> Out:
    rows = []
    for ds in registry:
        e = ds.entry
        if geography_level and geography_level not in e.geography:
            continue
        if condition and not series_for(registry, condition, None, ds.id):
            continue
        rows.append(
            [e.id, e.title, e.publisher, _years(ds), " ".join(e.geography), e.refresh,
             _freshness(engine, ds), e.status, ds.contract.version,
             engine.provenance(ds.id)["data_from"] if engine else "",
             *provenance_fields(ds, engine).values()]
        )  # fmt: skip
    notes = (
        ["review = draft means no maintainer has checked this source's contract yet."]
        if rows
        else [
            "No source matches; try without a condition or geography.",
            "Next step: " + next_step_for("unknown_condition"),
        ]
    )
    cols = [
        "source_id",
        "title",
        "publisher",
        "years",
        "geography",
        "updated",
        "last_fetched",
        "review",
        "contract_version",
        "data_from",
        *PROVENANCE_COLUMNS,
    ]
    return Result(cols, rows, notes).render(fmt)


def search_datasets(
    registry: Registry,
    *,
    topic: str = "",
    id_area: str | None = None,
    geography: str | None = None,
    year_start: int | None = None,
    year_end: int | None = None,
    limit: int = 5,
    engine: Engine | None = None,
    fmt: Fmt = "csv",
) -> Out:
    want = _tokens(topic)
    ranked: list[tuple[int, str, list[Any]]] = []
    for ds in registry:
        e = ds.entry
        if id_area and id_area not in e.research_areas:
            continue
        if geography and geography not in e.geography:
            continue
        if not _years_overlap(ds, year_start, year_end):
            continue
        hits = sorted(want & _haystack(ds))
        if want and not hits:
            continue
        reason = ("mentions " + ", ".join(hits) + "; " if hits else "") + e.grain
        ranked.append(
            (len(hits), e.id, [e.id, e.title, e.agency, _years(ds), " ".join(e.geography), reason,
                               *provenance_fields(ds, engine).values()])
        )  # fmt: skip
    ranked.sort(key=lambda t: (-t[0], t[1]))
    rows = [r for _, _, r in ranked[: max(1, min(limit, 20))]]
    if not rows:
        return message(
            f"No dataset matched '{topic}'" + (" with those filters" if id_area or geography else "") + ".",
            fmt,
            refused="no_dataset_matched",
            next_step="Try a broader topic, or suggest_datasets with your whole question.",
            outside_registry=_gbd_causes_named(registry, topic),
        )
    notes = ["Next: describe_dataset with a source_id to see what it can and can't answer."]
    cols = ["source_id", "title", "agency", "years", "geography", "why_it_fits", *PROVENANCE_COLUMNS]
    return Result(cols, rows, notes).render(fmt)


def describe_dataset(
    registry: Registry, source_id: str, engine: Engine | None = None, *, fmt: Fmt = "csv"
) -> Out:
    try:
        ds = registry.get(source_id)
    except KeyError as err:
        # A program or network name a source declares as one of its conditions ("FluSurv-NET") names that source.
        by_name = [
            d for d in registry if norm_label(source_id) in {norm_label(t) for t in condition_terms(d)}
        ]
        if len(by_name) != 1:
            return refusal(err, fmt)
        ds = by_name[0]
    e, c, s = ds.entry, ds.contract, ds.semantic
    counts = [
        f"{m.name}: {m.kind}"
        + {
            "count": " (added up)",
            "running_count": " (a running total: added across places only at one week, never across weeks)",
        }.get(m.kind, " (never added up)")
        for m in s.measures
    ]
    running = [
        f"{m.name}: observation_type year_end_ytd is the running total ({m.measure}) at the last week of each "
        "year that has a number, always provisional ('provisional: as published at year end (through week N)', "
        "'provisional: running total so far', or 'incomplete' when later weeks have no number)"
        + (
            f"; observation_type subsequent_year_restatement is next year's table's figure for the same year "
            f"({m.restated_by.measure}), with the week it reaches, marked unverified_restatement. An unverified "
            "restatement is not a final disease count: the publisher doesn't say the two count the same thing, so "
            f"both are kept as separate observations and neither is final (resolution policy: "
            f"{m.restated_by.resolution_policy})"
            if m.restated_by
            else ""
        )
        for m in s.metrics
        if m.aggregation == "cumulative_latest"
    ]
    info: dict[str, Any] = {
        "source_id": e.id,
        "title": e.title,
        "publisher": e.publisher,
        "one_row_is": e.grain,
        "years": _years(ds),
        "geography": e.geography,
        "conditions": [
            {
                "condition": x.label,
                "measure": x.measure,
                "case_status": x.case_status,
                "case_definition": x.case_definition,
            }
            for x in s.series
        ],  # fmt: skip
        "columns": [
            {
                "name": col.name,
                "means": col.description,
                "unit": col.unit,
                "missing_codes": list(col.missing_codes),
                "flag_codes": dict(col.flag_codes),
                "partial_places": dict(col.partial_places),
                "renamed_labels": dict(col.renamed_labels),
            }
            for col in c.columns
        ],  # fmt: skip
        "total_rows": c.total_rows or "none: every row is one group",
        "counts_and_rates": counts,
        "running_totals": running,
        "unreliable_values": c.unreliable_rule,
        "geography_basis": c.geography_basis,
        "rate_denominator": c.rate_denominator,
        "caveats": e.caveats,
        "open_questions": list(c.open_questions),
        "how_to_cite": e.citation,
        "licence": f"{e.licence.id} ({e.licence.terms_url})",
        "review": e.status,
        "last_fetched": _freshness(engine, ds),
        "provenance": engine.provenance(ds.id) if engine else None,
        **provenance_fields(ds, engine),
        "condition_labels": ds.condition_labels,
        "condition_labels_from": e.conditions.source,
        "condition_aliases": [a.model_dump() for a in e.conditions.aliases],
        "dimension_values": dimension_values(ds, engine),
        "presentation_rules": PRESENTATION_RULES,
    }
    if fmt == "json":
        return info
    lines = [
        f"{e.title} ({e.id})",
        f"Publisher: {e.publisher}",
        f"One row is: {e.grain}",
        f"Years: {info['years']}. Places: {', '.join(e.geography)}. Last fetched: {info['last_fetched'] or 'n/a'}.",
        "",
        "Conditions you can ask for with get_series:",
    ]
    # One line per condition, named as get_series takes it, with each of its series beside it: never the same
    # condition repeated per series, and never a "label: measure" string that can't be pasted back.
    by_condition: dict[str, list[Series]] = {}
    for x in s.series:
        by_condition.setdefault(x.condition, []).append(x)
    for cond, xs in by_condition.items():
        gate = xs[0].asked_with
        lines.append(
            f"- condition={cond!r}"
            + (f" with one of the words {', '.join(repr(w) for w in gate)}" if gate else "")
            + ": "
            + "; ".join(
                f"{x.label} ({x.measure}"
                + (f", case status {x.case_status}" if x.case_status else "")
                + (f", case definition: {x.case_definition}" if x.case_definition else "")
                + ")"
                for x in xs
            )
        )
    for b in s.breakdowns:
        lines.append(f"- by {b.by.replace('_', ' ')}: get_series with {b.by}= (from {b.source})")
    if e.gbd.causes:
        # The declared crosswalk: what to ask the IHME GBD connector for, never a cause name made up.
        lines += ["", "GBD causes these conditions are modelled under (for the IHME GBD connector):"]
        lines += [
            f"- condition={g.condition!r}: GBD cause {g.cause!r}"
            + (f", pathogen {g.pathogen!r}" if g.pathogen else "")
            for g in e.gbd.causes
        ]
    if not s.series:
        lines.append("- none mapped yet (query_sql can still read the table)")
    if ds.condition_labels and s.generic_series:
        lines += [
            "",
            f"You can ask for any of these conditions, named exactly as {e.agency} publishes them:",
            "; ".join(ds.condition_labels),
            f"Where these names come from: {e.conditions.source}",
        ]
    lines += ["", "Values you can filter on (dimension_values):"]
    columns_of = {d.name: d.column for d in s.dimensions}
    for name, dv in info["dimension_values"].items():
        shown = ", ".join(str(v) for v in dv["values"]) or "none listed"
        # The column query_sql reads is named beside the filter's name whenever the two differ.
        sql_col = columns_of.get(name, name)
        shown_name = name if sql_col == name else f"{name} (column {sql_col} in query_sql)"
        lines.append(f"- {shown_name} ({dv['from']}): {shown}")
    lines += ["", "What each column means:"] + [f"- {col.name}: {col.description}" for col in c.columns]
    for col in c.columns:
        if col.flag_codes:
            lines.append(f"  {col.name} codes: " + "; ".join(f"'{k}' = {v}" for k, v in col.flag_codes))
        lines += [f"  '{k}' is {v}." for k, v in col.partial_places if k != "*"]
        lines += [f"  Every {col.name} place is {v}." for k, v in col.partial_places if k == "*"]
        lines += [f"  '{k}' continues '{v}' (renamed by the publisher)." for k, v in col.renamed_labels]
    lines += ["", f"Total rows: {info['total_rows']}", "Counts and rates: " + "; ".join(counts)]
    lines += [f"Running totals: {r}." for r in running]
    lines.append(f"Values marked unreliable or suppressed: {info['unreliable_values']}")
    lines += [f"Places are by: {c.geography_basis}"] if c.geography_basis else []
    lines += [f"Rate denominator: {c.rate_denominator}"] if c.rate_denominator else []
    if e.caveats:
        lines += ["", "What this data can't tell you:"] + [f"- {x}" for x in e.caveats]
    if c.open_questions:
        lines += ["", "Not yet confirmed with the publisher:"] + [f"- {x}" for x in c.open_questions]
    lines += [
        "",
        f"{NAME_LABEL} {info['source_name']}",
        f"{CITE_LABEL} {info['citation']}",
        f"Licence: {info['licence']}",
        f"Review status: {e.status}",
    ]
    lines.append(
        f"Provenance for {ds.id}: ({AUDIT_LABEL}) "
        + "; ".join(
            f"{k} {info[k]}" for k in PROVENANCE_COLUMNS if k not in ("licence", "citation", "source_name")
        )
    )
    lines += ["", "When you present numbers from this source:"] + [f"- {r}" for r in PRESENTATION_RULES]
    if prov := info["provenance"]:
        lines += [
            f"Contract: {prov['contract_id']} version {prov['contract_version']}"
            + (
                f"; data product {prov['data_product']}, port {prov['output_port']}"
                if prov["data_product"]
                else ""
            ),
            f"Data from: {prov['data_from']}"
            + (
                f" (built with contract version {prov['release_contract_version']})"
                if prov["release_id"]
                else ""
            ),
            "",
            "Add it to a Claude project:",
            *prov["add_to_claude"],
        ]
    return "\n".join(lines) + "\n"


MAX_DIMENSION_VALUES = 300
NO_VALUES = "not available: no copy of the data is on this computer yet, and the contract lists none"


def _contract_values(ds: Dataset, column: str) -> tuple[list[Any], str]:
    """A column's documented values (enum) from the contract, else its examples, saying which."""
    for p in (ds.contract.raw.get("schema") or [{}])[0].get("properties") or []:
        if p.get("name") != column:
            continue
        enum = [x.get("value") if isinstance(x, Mapping) else x for x in p.get("enum") or []]
        if enum:
            return enum, "the contract's documented values"
        if p.get("examples"):
            return list(p["examples"]), "examples from the contract, not the full list"
    return [], NO_VALUES


def dimension_values(ds: Dataset, engine: Engine | None) -> dict[str, dict[str, Any]]:
    """The values each filterable dimension takes: the catalog's labels for the condition dimension, else the
    values in a copy already on this computer, else what the contract documents. Read from the data, never
    invented, and never downloaded: describing a source fetches nothing (Engine.loaded_values)."""
    out: dict[str, dict[str, Any]] = {}
    for d in ds.semantic.dimensions:
        values: list[Any]
        if d.name == ds.entry.conditions.dimension:
            values, src = ds.condition_labels, "the catalog's condition labels (the publisher's own)"
        elif engine is not None and (raw := engine.loaded_values(ds.id, d.column)) is not None:
            values = [v if isinstance(v, int | float | str) else str(v) for v in raw]
            src = "the loaded copy of the data"
        else:
            values, src = _contract_values(ds, d.column)
        out[d.name] = {
            "column": d.column,
            "values": values[:MAX_DIMENSION_VALUES],
            "from": src
            + (
                f"; first {MAX_DIMENSION_VALUES} of {len(values)}"
                if len(values) > MAX_DIMENSION_VALUES
                else ""
            ),
        }
        if d.non_additive_reason:
            # Why counts are never added across these values, so a refused question can be asked again well.
            out[d.name]["never_added_up_because"] = d.non_additive_reason
    return out


@dataclass
class Question:
    """A plain question read against the declarations: places, years, the measure asked, a modelled (GBD-only)
    measure, and the words left that can only name a condition. Every word list comes from
    semantic/_question_words.yaml; every place from geo (US) or the names abstracts are tagged with."""

    text: str
    words: set[str]
    states: list[str]
    nation: list[str]  # the nation's name when the question names it
    elsewhere: list[str]
    levels: set[str]
    years: list[int]
    measures: set[str]
    modelled: str | None
    condition_words: set[str]
    ranks_causes: bool = False


def _stem(w: str) -> str:
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def _words(text: str) -> set[str]:
    return {_stem(w) for w in norm_label(text).split()}


def _blank(text: str, phrase: str) -> tuple[bool, str]:
    """Whether the phrase is in the (normalised) text as whole words, and the text with it blanked out, so a
    shorter phrase inside it ("states" in "united states") is not read again."""
    pat = rf"\b{re.escape(norm_label(phrase))}\b"
    return bool(re.search(pat, text)), re.sub(pat, " ", text)


def read_question(registry: Registry, question: str) -> Question:
    from health_data_registry.research_tags import PLACE_NAMES

    qw = registry.words
    text = f" {norm_label(question)} "
    states: list[str] = []
    nation: list[str] = []
    named = sorted(((n, p) for p in geo.PLACES for n in geo.names_of(p)), key=lambda np: -len(np[0]))
    for name, p in named:
        hit, text = _blank(text, name)
        if hit:
            if p.level == "nation" and p.name not in nation:
                nation.append(p.name)
            if p.level == "state" and p.name not in states:
                states.append(p.name)
    elsewhere: list[str] = []
    for name in sorted(PLACE_NAMES, key=len, reverse=True):
        if geo.place(name) is None:
            hit, text = _blank(text, name)
            if hit:
                elsewhere.append(name)
    levels: set[str] = set()
    for level, ws in sorted(qw.geography_words.items(), key=lambda kv: -max(len(w) for w in kv[1])):
        for w in sorted(ws, key=len, reverse=True):
            hit, text = _blank(text, w)
            if hit:
                levels.add(level)
    if states:
        levels.add("state")
    if nation:
        levels.add("nation")
    if elsewhere:
        levels.add("country")
    ranks_causes = False
    for phrase in sorted(qw.cause_ranking_phrases, key=len, reverse=True):
        hit, text = _blank(text, phrase)
        ranks_causes |= hit
    modelled = None
    for mm in qw.modelled_measures:
        for w in sorted(mm.words, key=len, reverse=True):
            hit, text = _blank(text, w)
            if hit and modelled is None:
                modelled = mm.measure
    if ranks_causes and modelled is None:
        modelled = qw.cause_ranking_measure or None  # ranking causes is GBD's alone, whatever the measure
    years = [int(y) for y in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", text)]
    words = _words(text) - {str(y) for y in years}
    measures = {m for m, ws in qw.measures.items() if words & {_stem(w) for w in ws}}
    measure_words = {_stem(w) for ws in qw.measures.values() for w in ws}
    noise = STOP_WORDS | _STOP | _CONNECTORS | set(qw.question_words)
    condition_words = {w for w in words - measure_words - {_stem(x) for x in noise} if not w.isdigit()}
    return Question(
        question,
        words,
        states,
        nation,
        elsewhere,
        levels,
        years,
        measures,
        modelled,
        condition_words,
        ranks_causes,
    )


def _said_words(question: str, q: Question) -> list[str]:
    """The condition words as the question wrote them (they are compared stemmed)."""
    return sorted({w for w in norm_label(question).split() if _stem(w) in q.condition_words})


def condition_terms(ds: Dataset) -> list[str]:
    """Every name the declarations give this source's conditions: catalog labels and aliases, the named series'
    conditions, and the GBD causes and pathogens of its crosswalk.

    This is the routing's interface to the condition ontology. Until dim_condition (ADR 0020) is built, it reads the
    same declarations that dimension will be built from; once it exists, this reads the dimension, and its callers
    (suggest_datasets, describe_dataset, table_only_sources) don't change. read_question's places likewise stand in
    for dim_place, and declared_measures for dim_measure and each mart's declared coverage."""
    e = ds.entry
    terms = [
        *e.conditions.labels,
        *(a.alias for a in e.conditions.aliases),
        *(s.condition for s in ds.semantic.series),
    ]
    terms += [x for c in e.gbd.causes for x in (c.cause, c.pathogen) if x]
    return list(dict.fromkeys(terms))


def _term_words(term: str) -> set[str]:
    return _words(term) - {_stem(w) for w in STOP_WORDS if len(w) > 1}


def _vocabulary(ds: Dataset) -> set[str]:
    return {w for t in condition_terms(ds) for w in _term_words(t)}


def _whole(ds: Dataset, q: Question) -> list[str]:
    return [
        t for t in condition_terms(ds) if (tw := _term_words(t)) and tw <= q.words and tw & q.condition_words
    ]


def names_conditions(ds: Dataset, q: Question, registry: Registry | None = None) -> list[str]:
    """The declared condition names a question names: whole (every distinctive word of the name is in it). Only
    when no source's name is named whole, a name holding every condition word of the question that any source's
    names use ("auris" in "C. auris" names "Candida auris, clinical"; "RSV" names "RSV-NET"). Words no source's
    names use (a misspelling, "flu") name nothing here."""
    sources = list(registry) if registry is not None else [ds]
    if any(_whole(other, q) for other in sources):
        return _whole(ds, q)
    # Words that only gate a series (vaccination, deaths) and single letters (the "C" of "C. diff") never name a
    # condition by themselves here.
    gate = {_stem(w) for other in sources for x in _all_gates(other) for w in norm_label(x).split()}
    vocab = {w for other in sources for w in _vocabulary(other)}
    known = {w for w in q.condition_words - gate if len(w) > 1} & vocab
    return [t for t in condition_terms(ds) if known and known <= _term_words(t)]


def _all_gates(ds: Dataset) -> list[str]:
    return [w for s in ds.semantic.series for w in s.asked_with] + [
        w for g in ds.semantic.generic_series for w in g.asked_with
    ]


def _term_series(ds: Dataset, term: str) -> list[Series]:
    """The series a condition name reaches: named for it, or the generic series bound to it; a name (a GBD cause,
    a label read by named series under another name) that reaches none of them stands for every series here."""
    series = [s for s in ds.semantic.series if term in (s.condition, s.label)]
    series += ds.condition_series(term) if term in ds.condition_labels else []
    return series or [
        *ds.semantic.series,
        *(g.bind("(any catalogued condition)", None) for g in ds.semantic.generic_series),
    ]


def _term_answers(ds: Dataset, term: str, said: set[str]) -> bool:
    """Whether a named condition reaches a series the question may get: a name whose every series answers only a
    question using its words (asked_with) needs one of them, as get_series does (series_for)."""
    series = _term_series(ds, term)
    return not series or any(asks_for(s, said) for s in series)


def declared_measures(ds: Dataset) -> set[str]:
    return {s.measure for s in ds.semantic.series} | {g.measure for g in ds.semantic.generic_series}


def suggest_datasets(
    registry: Registry, question: str, *, engine: Engine | None = None, fmt: Fmt = "csv"
) -> Out:
    """Which sources can answer a question, read only from what each declares: the conditions it names (catalog
    labels and aliases, series, GBD crosswalk), its country and geography levels, its years and its measures."""
    q = read_question(registry, question)
    y0, y1 = (min(q.years), max(q.years)) if q.years else (None, None)
    rows: list[list[Any]] = []
    for ds in registry:
        e = ds.entry
        said = set(norm_label(question).split())
        named_all = names_conditions(ds, q, registry)
        named = [t for t in named_all if _term_answers(ds, t, said)]
        why_not = []
        if q.modelled:
            why_not.append(f"reports observed figures, not {q.modelled.upper()} (modelled by GBD)")
        if named_all and not named:
            gate = list(
                dict.fromkeys(w for t in named_all for x in _term_series(ds, t) for w in x.asked_with)
            )
            why_not.append(
                f"answers only a question that asks about {' or '.join(repr(w) for w in gate[:3])}"
            )
        elif q.condition_words and not named:
            why_not.append("doesn't report this condition")
        if q.elsewhere and e.country:
            why_not.append(f"covers {e.country} places only, not {', '.join(q.elsewhere)}")
        missing = sorted(lvl for lvl in q.levels if lvl not in e.geography)
        if missing and not (q.elsewhere and e.country):
            why_not.append(f"goes down to {', '.join(e.geography)} only, not {', '.join(missing)}")
        if q.years and not _years_overlap(ds, y0, y1):
            why_not.append(f"covers {_years(ds)} only")
        kinds = {b.by for b in ds.semantic.breakdowns}
        for kind, ws in registry.words.subgroup_question_words.items():
            if kind not in kinds and q.words & {_stem(w) for w in ws}:
                why_not.append(f"doesn't publish its figures by {kind.replace('_', ' ')}")
        if not q.condition_words and q.measures and not q.measures & declared_measures(ds):
            why_not.append(f"doesn't publish {' or '.join(sorted(q.measures))} figures")
        if not why_not and engine is not None and (reason := engine.not_served_reason(ds.id)):
            why_not.append(reason)
        measures = declared_measures(ds)
        # Condition names exactly as get_series takes them, and the measures apart, so neither is pasted as one.
        supports = "; ".join(dict.fromkeys([*named, *(s.condition for s in ds.semantic.series[:4])]))
        rank = (len(named) > 0, len(q.measures & measures), sum(len(_term_words(t)) for t in named))
        rows.append([e.id, "yes" if not why_not else "no", "; ".join(why_not) or "fits", supports, rank,
                     ", ".join(sorted(measures)), *provenance_fields(ds, engine).values()])  # fmt: skip
    rows.sort(key=lambda r: (r[1] != "yes", tuple(-x for x in r[4]), r[0]))
    places = [*q.states, *q.nation, *q.elsewhere]
    notes = [
        f"Read as: condition words {_said_words(question, q)}, places {places or 'none'}, years {q.years or 'any'}"
        + (f", measure {', '.join(sorted(q.measures))}" if q.measures else "")
        + ".",
        "Public data shows what and where; your hospital's own data, kept in approved systems, answers why.",
        NO_PATIENT_DATA,
    ]
    extra: dict[str, list[str]] = {"presentation_rules": PRESENTATION_RULES}
    if q.modelled:
        topic = " ".join(sorted(q.condition_words)) or question
        extra["outside_registry"] = (
            [_top_causes_call(places, y1, q.modelled)]
            if q.ranks_causes
            else gbd_burden_calls(registry, topic, places, y1, q.modelled)
        )
        notes.append(
            f"Next step: {q.modelled.upper()} are modelled estimates from the Global Burden of Disease study, which "
            "this server never fetches: run the outside_registry call with the IHME GBD connector."
        )
    elif not any(r[1] == "yes" for r in rows):
        notes.append("Next step: " + next_step_for("unknown_condition"))
        words = " ".join(_said_words(question, q))
        extra["outside_registry"] = [
            f"For modelled burden of {c}" + (f" ({p})" if p else "") + f", ask the IHME GBD connector: {call}"
            for c, p in _gbd_crosswalk_named(registry, words)
            for call in [gbd_call(c, p, _gbd_places(places), None, y1)]
        ] or _gbd_causes_named(registry, words, places, y1)
        if words and not extra["outside_registry"]:
            extra["outside_registry"] = [f"No GBD cause is mapped here for '{words}'."]
    if engine is not None and any("isn't served by this server" in r[2] for r in rows):
        notes.append(
            "Sources marked as not served here are in the registry but not in this server's data; a copy of the "
            "server on your own computer can load them (see the setup guide)."
        )
    return Result(
        ["source_id", "can_answer", "why", "what_it_supports", "measures", *PROVENANCE_COLUMNS],
        [r[:4] + r[5:] for r in rows],
        notes,
        extra=extra,
    ).render(fmt)


# ------------------------------------------------------------------------------------------ series


def _match_places(
    engine: Engine, ds: Dataset, s: Series, locations: Sequence[str]
) -> tuple[dict[Any, str], list[str]]:
    """Map the dataset's own location labels to the places asked for: (raw label -> place name, unmatched).

    A label the publisher renamed between years (declared in the contract) matches the place its earlier
    label does, so both years come back under one name.
    """
    assert s.location_dimension is not None  # noqa: S101 - callers check; a series without places has none
    col = ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
    raw_values = engine.distinct_values(ds.id, col.name)

    def key(text: str) -> str:
        p = geo.place(text)
        return p.name if p else norm_label(col.canonical_label(text))

    wanted = {loc: key(loc) for loc in locations}
    out: dict[Any, str] = {}
    for raw in raw_values:
        k = key(str(raw))
        if not locations or k in wanted.values():
            out[raw] = k if geo.place(str(raw)) else col.display_label(str(raw))
    got = {key(v) for v in out.values()}
    return out, [a for a, k in wanted.items() if k not in got]


class SeriesRow(NamedTuple):
    place: str
    year: Any
    value: Any
    status: str
    lower: Any
    upper: Any
    flag: Any = None
    # as_published; or, for a running total, year_end_ytd (the year's own figure) and
    # subsequent_year_restatement (next year's table's figure for it: unverified, never a final count)
    observation_type: str = "as_published"
    partial: str | None = None  # the contract's note when the place label covers only part of that place


def series_rows(
    engine: Engine,
    ds: Dataset,
    s: Series,
    locations: Sequence[str],
    year_start: int | None,
    year_end: int | None,
) -> tuple[list[SeriesRow], list[str], str]:
    if s.location_dimension is None and locations:
        raise QueryRefused(
            "no_place_breakdown",
            f"{s.label} from this source is one figure for "
            f"{s.place_coverage or 'the publisher areas combined, not by state'}, so nothing is shown for "
            f"{', '.join(locations)}. Ask again without "
            "places to see the combined figures, or use list_sources to find a source with state values.",
        )
    places: dict[Any, str] = {}
    unmatched: list[str] = []
    filters: dict[str, Any] = dict(s.filters)
    group_by = [s.time_dimension]
    if s.location_dimension:
        places, unmatched = _match_places(engine, ds, s, locations)
        if not places:
            return [], unmatched, ""
        filters[s.location_dimension] = list(places)
        group_by = [s.location_dimension, s.time_dimension]
    out = engine.query_metric(
        ds.id,
        s.metric,
        filters=filters,
        group_by=group_by,
        period={"dimension": s.time_dimension, "start": year_start, "end": year_end},
    )
    if out.get("truncated"):
        raise QueryRefused(
            "too_many_rows",
            f"{s.label} has more than {len(out['rows'])} rows for this question"
            + ("" if locations else " (every place, every period)")
            + ", so nothing is shown rather than a table cut off part way. Ask again for fewer places or a "
            "shorter span of years.",
        )
    rows: list[SeriesRow] = []
    at = {c: i for i, c in enumerate(out["columns"])}

    def get(r: Sequence[Any], name: str) -> Any:
        return r[at[name]] if name in at else None

    n_keys = 2 if s.location_dimension else 1
    loc_col = (
        ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
        if s.location_dimension
        else None
    )
    running = "period_status" in at
    # Running totals come back keyed by the label key, other metrics by the raw label: map both to the place.
    by_key = {loc_col.canonical_label(str(k)): v for k, v in places.items()} if loc_col else {}
    for r in out["rows"]:
        label, partial = s.place_coverage or "as published", None
        if loc_col is not None:
            raw = str(r[0])
            label = places.get(r[0]) or by_key.get(loc_col.canonical_label(raw)) or raw
            partial = loc_col.partial_note(raw) if geo.place(label) else None
        year = r[n_keys - 1]
        # Every row says how final it is, so a running total part way through a year never reads as final.
        status = str(get(r, "period_status") or "") or (
            "the publisher marks no provisional or final status for this row"
        )
        if get(r, "suppressed_rows"):
            n_empty = int(get(r, "suppressed_rows"))
            status = (
                f"no total: {n_empty} value{'s' if n_empty != 1 else ''} suppressed or missing in the source"
            )
        elif get(r, "not_published"):
            # A published cell left empty is a gap, never a blank read as a value (hard rule 2).
            status = "suppressed or not published: the publisher's cell for this row is empty"
        elif "lower" in at and (get(r, "lower") is None or get(r, "upper") is None):
            status += "; the publisher gives no uncertainty interval for this row"
        rows.append(
            SeriesRow(label, year, r[n_keys], status, get(r, "lower"), get(r, "upper"),
                      get(r, "flag"), "year_end_ytd" if running else "as_published", partial)
        )  # fmt: skip
        r_status = str(get(r, "restated_status") or "")
        if r_status.startswith("unverified_restatement"):
            revised = (
                f"{ds.entry.agency}'s revised provisional figure, from the {int(year) + 1} table "
                f"({r_status}); kept apart from the year-end figure, never merged with it"
            )
            rows.append(
                SeriesRow(label, year, get(r, "restated"), revised, None, None, get(r, "restated_flag"),
                          "subsequent_year_restatement", partial)
            )  # fmt: skip
    return rows, unmatched, str(out["method"])


_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")  # fmt: skip


def apa_citation(ds: Dataset, retrieved_at: str) -> str:
    """The APA 7th edition data set citation, from declared catalog fields only: Author. (Year). *Title* [Data set].
    Publisher. URL. A data set with no publication year (one that updates) is "(n.d.)" with "Retrieved <date>,
    from URL"; the publisher is left out when it is the author. The URL is the data set's own: apa.url, else the
    first link in the declared citation, else the landing page."""
    e = ds.entry
    apa = e.apa
    author = apa.author if apa else e.agency
    publisher = apa.publisher if apa and apa.publisher and apa.publisher != author else None
    url = cite_url(ds)
    head = f"{author}. ({apa.year if apa and apa.year else 'n.d.'}). *{e.title}* [Data set]."
    head += f" {publisher}." if publisher else ""
    if (apa and apa.year) or not str(retrieved_at)[:10].strip():
        return f"{head} {url}"  # a dated data set, or one not read yet (no retrieval date to give)
    y, mo, d = (str(retrieved_at)[:10].split("-") + ["", "", ""])[:3]
    when = (
        f"{_MONTHS[int(mo) - 1]} {int(d)}, {y}"
        if y and mo.isdigit() and d.isdigit()
        else str(retrieved_at)[:10]
    )
    return f"{head} Retrieved {when}, from {url}"


# A reply cites each source in APA 7 (source, title, URL, retrieved date); the audit record (raw file hashes,
# snapshot id, contract version) stays in the tool result and the provenance log and is never quoted to a doctor.
NAME_LABEL = "Name the source in your answer as:"
CITE_LABEL = "Citation, give only when asked for sources or a citation:"
AUDIT_LABEL = "audit record, never quote it in a reply"


def source_name(ds: Dataset) -> str:
    """The source in plain words, as an answer names it: the agency and the data set's title, from the catalog."""
    return f"{ds.entry.agency}, {ds.entry.title}"


def cite_url(ds: Dataset) -> str:
    """The one canonical URL of a source's data, from the catalog: apa.url, else the first whole link in the
    declared citation (the data set itself, e.g. data.cdc.gov), else the landing page."""
    e = ds.entry
    if e.apa and e.apa.url:
        return e.apa.url
    cited = [u.rstrip(".") for u in re.findall(r"https://[^\s,;)]+", e.citation) if "<" not in u]
    return cited[0] if cited else e.source.landing_url


def cite_note(ds: Dataset, m: Any) -> str:
    return f"{CITE_LABEL} {apa_citation(ds, m.retrieved_at)}"


def provenance_notes(ds: Dataset, m: Any) -> list[str]:
    """What every answer carries for each source it read: the plain name an answer uses, the citation (given only
    when the doctor asks where the data came from), and the audit record (never quoted)."""
    return [f"{NAME_LABEL} {source_name(ds)} ({ds.id})", cite_note(ds, m), provenance_note(ds, m)]


def provenance_note(ds: Dataset, m: Any) -> str:
    """One line with everything hard rule 8 asks of a result, for one source: where the numbers come from, when
    they were fetched, the raw files' sha256, the version, the contract status, the licence and the citation."""
    hashes = list(m.raw_sha256 or [])
    sha = (
        "raw file sha256 "
        + ", ".join(hashes[:2])
        + (f" and {len(hashes) - 2} more (get_provenance lists every file)" if len(hashes) > 2 else "")
        if hashes
        else "read live, not stored (no stored raw file)"
        if m.origin == "publisher"
        else "raw file sha256 " + _no_hash(m)
    )
    release = f"; hub release {m.release_ref} ({m.release_id})" if getattr(m, "release_id", None) else ""
    return (
        f"Provenance for {ds.id}: ({AUDIT_LABEL}) {cite_url(ds)}; retrieved_at {str(m.retrieved_at)[:19]}; {sha}; "
        f"snapshot {m.snapshot_id}; contract version {m.contract_version} (contract_status: {ds.entry.status})"
        f"{release}; licence: {ds.entry.licence.plain_name} ({ds.entry.licence.terms_url})"
    )


def _dataset_notes(ds: Dataset, m: Any, method: str, got: Sequence[SeriesRow]) -> list[str]:
    """The lines every answer from a dataset carries: method, provenance, caveats, review state, flags."""
    notes = [f"{ds.id}: {method}"] if method else []
    notes += provenance_notes(ds, m)
    notes += [
        f"{ds.id}: {c}" for c in ds.entry.caveats
    ]  # every declared caveat, beside the rows it qualifies
    if ds.entry.status != "reviewed":
        notes.append(f"{ds.id}: this source's contract is still a draft; no maintainer has reviewed it yet.")
    if m.partial:
        notes.append(f"{ds.id}: the local copy is a partial sample, not the full dataset.")
    if any(r.observation_type == "subsequent_year_restatement" for r in got):
        notes.append(
            f"{ds.id}: each year has two observations. year_end_ytd is the year's own running total at the last "
            f"week that has a number (provisional). subsequent_year_restatement is {ds.entry.agency}'s revised "
            "provisional figure for the same year, from the next year's table (unverified_restatement): the "
            "publisher doesn't say they count the same thing, so it is not a final disease count, and neither is "
            "final until a domain reviewer approves them as one."
        )
    if ds.contract.geography_basis:
        notes.append(f"{ds.id}: places are by {ds.contract.geography_basis}.")
    if ds.contract.rate_denominator:
        notes.append(f"{ds.id}: rate denominator: {ds.contract.rate_denominator}.")
    pairs = dict(p for col in ds.contract.columns for p in col.flag_codes)
    zero = next((c.no_cases_code for c in ds.contract.columns if c.no_cases_code), None)
    if pairs:
        who = ds.entry.agency
        notes.append(
            f"{ds.id}: the flag column gives the publisher's reason for an empty value: "
            + "; ".join(f"'{c}' = {t}" for c, t in pairs.items())
            + "."
            + (
                f" '{zero}' is {who}'s 'no reported cases': the area did not submit any cases. It is read as not "
                f"reported (the maintainer's declaration in the contract), so a count flagged '{zero}' has no number "
                "and is never counted as 0: no total, rate or trend point is worked out from it."
                if zero
                else ""
            )
        )
    return notes


def _failure_note(ds: Dataset, e: Exception) -> str:
    """One source that couldn't be read, in plain words, with its own next step, never a bare error."""
    step = getattr(e, "next_step", None) or (next_step_for(e.code) if isinstance(e, QueryRefused) else None)
    text = plain(e)
    tail = f" Next step: {step}" if step and step != DEFAULT_NEXT_STEP and step not in text else ""
    return f"{ds.id} ({ds.entry.title}) also reports this, but couldn't be read: {text}{tail}"


def _subgroup_keys(registry: Registry, kind: str, text: str) -> set[str]:
    """The keys a subgroup asked in plain words matches: the asked words, and the declared synonyms of them."""
    noise = set(registry.words.subgroup_value_noise.get(kind, []))
    key = " ".join(w for w in norm_label(text).split() if w not in noise)
    keys = {key}
    for value, ws in registry.words.subgroup_words.get(kind, {}).items():
        if key in {norm_label(w) for w in [value, *ws]}:
            keys |= {norm_label(w) for w in [value, *ws]}
    return keys


def _value_key(registry: Registry, kind: str, value: str) -> str:
    noise = set(registry.words.subgroup_value_noise.get(kind, []))
    return " ".join(w for w in norm_label(value).split() if w not in noise)


def with_breakdowns(
    registry: Registry,
    engine: Engine,
    matches: Sequence[tuple[Dataset, Series]],
    asked: Mapping[str, str],
) -> tuple[list[tuple[Dataset, Series]], list[str], dict[str, str]]:
    """The matched series for the subgroups asked (sex, age group), read from each model's declared breakdowns
    and the publisher's own values in the data: (series, notes on series with no such split, values that exist)."""
    out: list[tuple[Dataset, Series]] = []
    notes: list[str] = []
    available: dict[str, str] = {}
    seen: set[tuple[str, str, str]] = set()
    for ds, s in matches:
        bound: list[Series] = [s]
        for kind, text in asked.items():
            b = next((b for b in ds.semantic.breakdowns if b.by == kind and b.applies_to(s)), None)
            if b is None:
                notes.append(
                    f"{ds.id}: {s.label} isn't published by {kind.replace('_', ' ')}, so it isn't shown."
                )
                bound = []
                break
            col = ds.semantic.dimension(b.dimension).column
            try:
                values = [str(v) for v in engine.distinct_values(ds.id, col)]
            except DeadlineExceeded:
                raise
            except Exception as e:  # noqa: BLE001 - one source failing must not hide the others' rows
                notes.append(_failure_note(ds, e))
                bound = []
                break
            keys = _subgroup_keys(registry, kind, text)
            hits = [v for v in values if _value_key(registry, kind, v) in keys]
            if not hits:
                available[f"{ds.id} {kind.replace('_', ' ')} values"] = ", ".join(values[:60])
                bound = []
                break
            bound = [b.bind(x, v) for x in bound for v in hits]
        for x in bound:
            key = (ds.id, x.metric, repr(sorted(x.filters.items())))
            if key not in seen:
                seen.add(key)
                out.append((ds, x))
    return out, notes, available


def condition_group(ds: Dataset, s: Series) -> tuple[str, ...]:
    """What condition a series is about, from its declared GBD crosswalk (cause and pathogen), else its own
    condition name: C. auris clinical and screening are one condition; hepatitis A and B are two."""
    xw = next((g for g in ds.entry.gbd.causes if g.condition == s.condition), None)
    return (xw.cause, xw.pathogen or "") if xw else (spelling_key(s.condition),)


def _which_condition(
    condition: str, matches: Sequence[tuple[Dataset, Series]], fmt: Fmt, also: Sequence[str] = ()
) -> Out | None:
    """A broad term that names several conditions ("hepatitis", "fungal infections") is asked back: each matching
    condition with its series and source, before any number. A named condition's rows are never hidden."""
    if len({condition_group(ds, s) for ds, s in matches}) < 2:
        return None
    if all(norm_label(s.condition) == norm_label(condition) for _, s in matches):
        return None
    by_condition: dict[str, list[str]] = {}
    for ds, s in matches:
        by_condition.setdefault(s.condition, []).append(f"{s.label} ({ds.id}, {s.measure})")
    return message(
        f"'{condition}' names {len(by_condition)} different conditions here. Which one is meant? Each is listed "
        "below with what is served for it.",
        fmt,
        refused="ambiguous_condition",
        next_step="Ask which condition is meant, then ask again with that condition's name as written in did_you_mean.",
        did_you_mean=list(by_condition)[:20],
        available={c: "; ".join(dict.fromkeys(v)) for c, v in list(by_condition.items())[:20]},
        nearest_served=list(also),
    )


@paged("get_series")
def get_series(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    locations: Sequence[str] = (),
    year_start: int | None = None,
    year_end: int | None = None,
    measure: str | None = None,
    sex: str | None = None,
    age_group: str | None = None,
    source_id: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    modelled = read_question(registry, condition).modelled
    if modelled:
        return gbd_handoff(registry, condition, locations, year_end, modelled, fmt)
    matches = series_for(registry, condition, measure, source_id)
    if not matches:
        return unknown_condition(registry, condition, fmt, measure or "", places=locations, year=year_end)
    if ask := _which_condition(condition, matches, fmt, gated_hints(registry, condition, source_id)):
        return ask
    asked = {
        k: str(v)
        for k, v in zip((BREAKDOWN_SEX, BREAKDOWN_AGE_GROUP), (sex, age_group), strict=True)
        if v not in (None, "")
    }
    notes: list[str] = []
    if asked:
        matches, split_notes, available = with_breakdowns(registry, engine, matches, asked)
        if not matches:
            said = " and ".join(f"{k.replace('_', ' ')} '{v}'" for k, v in asked.items())
            return message(
                f"No source that reports '{condition}' publishes it for {said}"
                + (" (the groups each one publishes are listed below)." if available else "."),
                fmt,
                refused="no_breakdown",
                available=available,
                nearest_served=split_notes[:8],
            )
        notes += split_notes
    columns = ["location", "year", "value", "lower", "upper", "observation_type", "period_status", "flag",
               "measure", "condition", "case_status", "case_definition", "source_id", "retrieved_at"]  # fmt: skip
    rows: list[list[Any]] = []
    ran: list[tuple[Dataset, Series, list[str]]] = []
    answered: list[tuple[Dataset, Series]] = []
    placeless: list[tuple[Dataset, Series]] = []
    failed = False
    for ds, s in matches:
        if s.location_dimension is None and locations:
            placeless.append((ds, s))  # one figure for the publisher's whole area: never shown as a place's
            continue
        try:
            got, unmatched, method = series_rows(engine, ds, s, locations, year_start, year_end)
            m = engine.manifest(ds.id)
        except DeadlineExceeded:
            raise  # out of time: no partial answer, whose pages could not be matched up later
        except Exception as e:  # noqa: BLE001 - one source failing must not hide the others' rows
            notes.append(_failure_note(ds, e))
            failed = True
            continue
        ran.append((ds, s, unmatched))
        if got:
            answered.append((ds, s))
        for r in got:
            rows.append(
                [r.place, r.year, r.value, r.lower, r.upper, r.observation_type, r.status, r.flag, s.measure, s.label, s.case_status or "", s.case_definition or "", ds.id, m.retrieved_at[:19]]
            )  # fmt: skip
        if unmatched and got:
            notes.append(f"{ds.id} has no rows for: {', '.join(unmatched)}.")
        for place, note in sorted({(r.place, r.partial) for r in got if r.partial}):
            notes.append(f"{ds.id}: '{place}' here is {note}.")
        if got:
            notes += _dataset_notes(ds, m, method, got)
    if placeless and not rows and not ran and not failed:
        return message(
            f"'{condition}' is served here only as one figure for the publisher's whole area, not by place, so "
            f"nothing is shown for {', '.join(locations)}.",
            fmt,
            refused="no_place_breakdown",
            nearest_served=[
                f"{s.label}: {s.place_coverage or 'the publisher areas combined'} ({ds.id})"
                for ds, s in placeless
            ][:8],  # fmt: skip
        )
    if not rows and ran and not failed:
        return matched_nothing(engine, ran, condition, locations, year_start, year_end, fmt)
    if placeless:
        notes.append(
            "Also served, as one figure for a whole area rather than by place, so not in this table (ask again "
            "without places to see them): "
            + "; ".join(f"{s.label} ({ds.id})" for ds, s in placeless[:6])
            + (f" and {len(placeless) - 6} more" if len(placeless) > 6 else "")
            + "."
        )
    if not source_id:
        notes += table_only_sources(registry, condition)
    if hints := gated_hints(registry, condition, source_id):
        notes.append("Also served, and shown only when asked for by name: " + "; ".join(hints[:6]) + ".")
    if len({s.measure for _, s in answered}) > 1:
        notes.insert(
            0, "Rows mix measures (see the measure column); never compare or add them across measures."
        )
    labels = sorted({s.label for _, s in answered})
    if len({spelling_key(x) for x in labels}) > 1:
        notes.insert(
            0,
            f"Rows cover {len({spelling_key(x) for x in labels})} different condition labels (see the condition "
            "column): they are different things, so never add them together.",
        )
    notes[0:0] = spelling_notes(labels)
    notes.append(
        "lower and upper are the publisher's own uncertainty bounds, shown only where published; observed counts "
        "have none. An empty value is never a zero: where the publisher gives a reason, it is in the flag column."
    )
    return Result(columns, rows, notes)


def _series_places(engine: Engine, ds: Dataset, s: Series) -> dict[Any, str]:
    """The places this series itself has rows for (its own filters: one network, one condition), never every
    place in the dataset; the whole dataset's places only when the series' own can't be read."""
    every = _match_places(engine, ds, s, [])[0]
    try:
        out = engine.query_metric(
            ds.id, s.metric, filters=dict(s.filters), group_by=[str(s.location_dimension), s.time_dimension]
        )
    except DeadlineExceeded:
        raise
    except Exception:  # noqa: BLE001 - a decline still lists what the dataset holds
        return every
    col = ds.contract.column(ds.semantic.dimension(str(s.location_dimension)).column)
    own = {col.canonical_label(str(r[0])) for r in out["rows"]}  # a running total comes back by its label key
    return {raw: name for raw, name in every.items() if col.canonical_label(str(raw)) in own} or every


def matched_nothing(
    engine: Engine,
    ran: Sequence[tuple[Dataset, Series, list[str]]],
    condition: str,
    locations: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    fmt: Fmt,
) -> Out:
    """A condition that is served, filtered by places or years that match no row: decline with the values that
    exist (available), the state that contains a county or city asked for (nearest_served), and the publisher's
    own page when the years asked fall outside this copy (served_elsewhere)."""
    available: dict[str, str] = {}
    nearest: list[str] = []
    elsewhere: list[str] = []
    for ds, s, unmatched in ran:
        places: list[str] = []
        partial: set[str] = set()
        if s.location_dimension:
            by_raw = _series_places(engine, ds, s)
            places = sorted(set(by_raw.values()))
            col = ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
            # A state row that covers only part of the state (NNDSS New York leaves out New York City) may not
            # hold the place asked for, so it is never offered as the nearest thing served.
            partial = {name for raw, name in by_raw.items() if col.partial_note(str(raw))}
            available[f"{ds.id} places"] = ", ".join(places[:80]) + (" ..." if len(places) > 80 else "")
        available[f"{ds.id} years"] = _years(ds)
        for loc in unmatched:
            st = geo.containing_state(loc)
            if st is not None and st.name in places and st.name not in partial:
                nearest.append(f"{st.name}: {ds.entry.title} reports by state, not by county or city")
        if not _years_overlap(ds, year_start, year_end):
            elsewhere.append(
                f"{ds.entry.publisher}: {ds.entry.source.landing_url} (this copy covers {_years(ds)} only)"
            )
    asked = ", ".join([*(f"'{x}'" for x in locations), *(str(y) for y in (year_start, year_end) if y)])
    return message(
        f"'{condition}' is served here, but no row matches {asked or 'what was asked'}.",
        fmt,
        refused="filter_matched_nothing",
        nearest_served=list(dict.fromkeys(nearest)),
        served_elsewhere=list(dict.fromkeys(elsewhere)),
        available=available,
    )


def gbd_call(
    cause: str,
    pathogen: str | None,
    places: list[str],
    y0: int | None,
    y1: int | None,
    measure: str = "incidence",
) -> str:
    """The IHME GBD connector call that returns the modelled counterpart (parameter names as that server documents),
    in the GBD measure matching what was observed (semantic/_question_words.yaml gbd_measures)."""
    locs = "[" + ", ".join(repr(p) for p in places) + "]"
    end = min(y1 or GBD_LAST_YEAR, GBD_LAST_YEAR)
    if pathogen:
        return (
            f"get_etiology(pathogen_name={pathogen!r}, cause_name={cause!r}, locations={locs}, "
            f"year={end}, fmt='csv', language='en')"
        )
    start = max(min(y0 or 1990, end), 1990)
    return (
        f"get_multi_location_trend(cause_name={cause!r}, locations={locs}, start_year={start}, "
        f"end_year={end}, measure={measure!r}, fmt='csv', language='en')"
    )


@paged("get_aligned_with_gbd")
def get_aligned_with_gbd(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    locations: Sequence[str] = (),
    year_start: int | None = None,
    year_end: int | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    modelled = read_question(registry, condition).modelled
    if modelled:
        return gbd_handoff(registry, condition, locations, year_end, modelled, fmt)
    matches = series_for(registry, condition)
    if not matches:
        # The GBD side can still be read: the call names the words asked, which the connector matches itself.
        return unknown_condition(registry, condition, fmt, places=locations, year=year_end, gbd_fallback=True)
    columns = ["gbd_location_name", "fips", "location_as_published", "year", "condition", "observed_value",
               "lower", "upper", "observation_type", "period_status", "flag", "measure", "case_status", "source_id", "retrieved_at",
               "gbd_cause", "gbd_pathogen", "suggested_gbd_call"]  # fmt: skip
    rows: list[list[Any]] = []
    notes = [
        "This server never calls GBD and never judges GBD against local data: run the suggested call with the "
        "IHME GBD connector and compare them yourself.",
        "GBD values are modelled, with 95% uncertainty intervals; observed counts have none. GBD's interval is not "
        "a test of observed surveillance data: before reading anything into a difference, establish how the two "
        "differ in case definition, ascertainment, geography and uncertainty model.",
        f"GBD 2023 ends in {GBD_LAST_YEAR}; later observed years have no GBD match.",
        "Don't compare age-standardised GBD rates with crude or US 2000-standardised local rates.",
    ]
    for ds, s in matches:
        xw = next((g for g in ds.entry.gbd.causes if g.condition == s.condition), None)
        if xw is None:
            notes.append(f"{ds.id}: '{s.label}' has no GBD cause mapping in its catalog entry yet.")
            continue
        if s.location_dimension is None and locations:
            notes.append(
                f"Also served, as one figure for a whole area rather than by place (ask again without places to see "
                f"it): {s.label} ({ds.id})."
            )
            continue
        try:
            got, unmatched, method = series_rows(engine, ds, s, locations, year_start, year_end)
            m = engine.manifest(ds.id)
        except DeadlineExceeded:
            raise  # out of time: no partial answer, whose pages could not be matched up later
        except Exception as e:  # noqa: BLE001 - one source failing must not hide the others' rows
            notes.append(_failure_note(ds, e))
            continue
        # Only a whole US state or the nation has a GBD location; a partial area, the publisher's pooled sites, or
        # places whose basis (facility or residence) is unresolved are left unkeyed with the reason.
        blocked = ds.contract.geography_basis_unresolved
        keyed = {
            r.place
            for r in got
            if r.partial is None and s.location_dimension and geo.place(r.place) and not blocked
        }
        gbd_measure = registry.words.gbd_measures.get(s.measure, "incidence")
        call = (
            gbd_call(xw.cause, xw.pathogen, sorted(keyed), year_start, year_end, gbd_measure) if keyed else ""
        )
        for r in got:
            p = geo.place(r.place) if r.place in keyed else None
            rows.append(
                [p.name if p else "", p.fips if p else "", r.place, r.year, s.label, r.value, r.lower, r.upper, r.observation_type,
                 r.status, r.flag, s.measure, s.case_status or "", ds.id, m.retrieved_at[:19], xw.cause,
                 xw.pathogen or "", call if p else ""]
            )  # fmt: skip
        if got and blocked:
            notes.append(
                f"{ds.id}: no row is keyed to a GBD location, because it isn't settled whether places here are by "
                "facility location or patient residence (GBD is by residence). Comparison is blocked until a "
                "maintainer resolves it."
            )
        elif got and not s.location_dimension:
            notes.append(
                f"{ds.id}: {s.label} is one figure for {s.place_coverage or 'the publisher areas combined'}, so it "
                "has no GBD location and no suggested call."
            )
        for place, note in sorted({(r.place, r.partial) for r in got if r.partial}):
            notes.append(f"{ds.id}: '{place}' is {note}, so it is not keyed to a GBD location.")
        if s.location_dimension and not blocked:
            for place in sorted({r.place for r in got if r.partial is None and r.place not in keyed}):
                notes.append(f"{ds.id}: '{place}' has no GBD location name here, so it is not keyed.")
        if xw.pathogen:
            notes.append(
                f"{s.label}: GBD models {xw.pathogen} as a share of {xw.cause}; pathogen shares don't add up to "
                "the cause total."
            )
        if unmatched:
            notes.append(f"{ds.id} has no rows for: {', '.join(unmatched)}.")
        if got:
            notes += _dataset_notes(ds, m, method, got)
    extra: dict[str, list[str]] = {}
    if not any(r[-1] for r in rows):
        # No row could be keyed to a GBD location (none matched, or the place basis is unresolved): the GBD side
        # can still be read, for the places asked, under the GBD causes the crosswalks name, or the words asked.
        causes = sorted(
            {x.cause for ds, s in matches for x in ds.entry.gbd.causes if x.condition == s.condition}
        )
        topic = causes or _gbd_cause_names(registry, condition) or [condition]
        extra["suggested_gbd_call"] = list(
            dict.fromkeys(
                gbd_call(c, None, _gbd_places(locations), year_start, year_end, m)
                for c in topic
                for m in sorted({registry.words.gbd_measures.get(s.measure, "incidence") for _, s in matches})
            )
        )
        notes.append(
            "No row here is keyed to a GBD location, so suggested_gbd_call is given for the places you asked: run "
            "it with the IHME GBD connector, and read it beside these observed rows with the cautions above."
        )
    return Result(columns, rows, notes, extra=extra)


def get_rate(
    registry: Registry,
    engine: Engine,
    *,
    condition: str,
    locations: Sequence[str] = (),
    year: int,
    page: int | None = None,
    pin: str | None = None,
    fmt: Fmt = "csv",
) -> Out:
    """Crude rate per 100,000 with an exact Poisson interval: see analysis.get_rate."""
    from health_data_registry import analysis

    return analysis.get_rate(
        registry, engine, condition=condition, locations=locations, year=year, page=page, pin=pin, fmt=fmt
    )


# ------------------------------------------------------------------------------------------ provenance


@paged("get_provenance")
def get_provenance(
    registry: Registry, engine: Engine, *, source_id: str, year: int | None = None, fmt: Fmt = "csv"
) -> Result | Out:
    try:
        ds = registry.get(source_id)
        m = engine.manifest(source_id)
    except (KeyError, QueryRefused) as e:
        return refusal(e, fmt)
    rows: list[list[Any]] = [
        [ds.id, url, m.retrieved_at, sha, m.snapshot_id, m.contract_version]
        for url, sha in zip(m.source_urls, m.raw_sha256, strict=True)
    ]
    defs = [f"{s.label}: {s.case_definition}" for s in ds.semantic.series if s.case_definition]
    notes = [
        f"Case definitions: {'; '.join(defs)}" if defs else "Case definitions: see describe_dataset.",
        "Each content hash identifies the exact bytes fetched; the same hash means the same data. Hashes, snapshot "
        "ids and contract versions are kept for the record and the registry's provenance log, not for a reply.",
    ]
    prov = engine.provenance(source_id)
    notes.append(
        f"Data from: {prov['data_from']}. Contract {prov['contract_id']} version {prov['contract_version']}"
        + (
            f"; data product {prov['data_product']}, port {prov['output_port']}"
            if prov["data_product"]
            else ""
        )
        + "."
    )
    notes.append("Add it to a Claude project: " + " ".join(prov["add_to_claude"]))
    if prov["release_id"]:
        notes.append(
            f"Hub release {prov['release_id']} (run {prov['run_date']}, contract version "
            f"{prov['release_contract_version']}). Release file fingerprints (sha256): "
            + "; ".join(f"{k} {v}" for k, v in sorted(prov["release_files"].items()))
        )
    if year is not None:
        notes.insert(0, f"Every row for {year} in this source comes from the fetches listed.")
    cols = [
        "source_id",
        "url",
        "retrieved_at",
        "audit_content_sha256",
        "audit_snapshot_id",
        "audit_contract_version",
    ]
    return Result(cols, rows, notes)


def list_caveats(
    registry: Registry, *, source_id: str | None = None, condition: str | None = None, fmt: Fmt = "csv"
) -> Out:
    rows: list[list[Any]] = []
    for ds in registry:
        if source_id and ds.id != source_id:
            continue
        if condition and not series_for(registry, condition, None, ds.id):
            continue
        rows += [[ds.id, "caveat", c] for c in ds.entry.caveats]
        rows += [[ds.id, "not yet confirmed", q] for q in ds.contract.open_questions]
        rows.append([ds.id, "unreliable values", ds.contract.unreliable_rule])
        if not ds.contract.quality:
            rows.append(
                [
                    ds.id,
                    "data checks",
                    "This source's contract sets no checks of its own on these numbers. Only the general checks "
                    "run: that the table has rows, and a warning when an optional column is empty in every row. "
                    "Compare with the publisher's page before relying on them.",
                ]
            )
        if ds.entry.status != "reviewed":
            rows.append([ds.id, "review", "Contract is a draft; no maintainer has reviewed it yet."])
    return Result(["source_id", "kind", "caveat"], rows).render(fmt)


def find_prior_work(
    registry: Registry,
    *,
    condition: str,
    geography: str | None = None,
    years: str | None = None,
    dataset: str | None = None,
    fmt: Fmt = "csv",
) -> Out:
    """Prior work is not searched here yet. Say so, and name the abstract collections the catalog holds (each in
    its own private store, terms permitting no public copy), with each one's page, so the answer agrees with
    describe_dataset and query_sql about where the abstracts are."""
    where = f" in {geography}" if geography else ""
    stores = [ds for ds in registry if ds.entry.tier == "private" and (not dataset or ds.id == dataset)]
    pages = [f"{ds.entry.title}: {ds.entry.source.landing_url} (source_id {ds.id})" for ds in stores]
    held = (
        " The registry catalogues these abstract collections, each kept in its own private store because its "
        "terms don't allow a public copy; query_sql reads one only where the maintainer has connected its store, "
        "and otherwise says so. Their pages are listed below."
        if pages
        else ""
    )
    return message(
        "Prior work isn't searched here yet: the index linking conference abstracts, case reports and health "
        f"department reports to conditions and datasets isn't built, so nothing is listed rather than a partial "
        f"list.{held}",
        fmt,
        refused="index_not_built",
        next_step=f"Search PubMed for '{condition}'{where}"
        + (f", {years}" if years else "")
        + (", and browse the abstract pages listed." if pages else "."),
        served_elsewhere=pages,
    )


def unlisted_condition_labels(registry: Registry, engine: Engine) -> dict[str, list[str] | str | None]:
    """For each source with a condition dimension: the labels its loaded copy holds that its catalog entry doesn't
    list (validate fails on any), None when there is no copy to check, or, when the copy can't be read (a corrupt
    or half-written snapshot), why in plain words; one unreadable source never stops the others being checked."""
    out: dict[str, list[str] | str | None] = {}
    for ds in registry:
        dim = ds.entry.conditions.dimension
        if dim is None:
            continue
        try:
            values = engine.distinct_values(ds.id, ds.semantic.dimension(dim).column)
        except QueryRefused as e:
            # A local copy that failed its checks is reported (validate must not pass over it); no copy is None.
            out[ds.id] = f"its local snapshot could not be read: {e}" if e.code == "lake_unverified" else None
            continue
        except (duckdb.Error, OSError) as e:
            out[ds.id] = (
                f"its local snapshot could not be read ({type(e).__name__}); refresh it and run validate again"
            )
            continue
        out[ds.id] = sorted({str(v) for v in values} - set(ds.condition_labels))
    return out


SQL_OTHER_TOOLS = "The other tools (get_series, describe_dataset) can usually answer the same question."


def query_sql(
    engine: Engine, sql: str, *, page: int | None = None, pin: str | None = None, fmt: Fmt = "csv"
) -> Out:
    return respond(
        "query_sql", {"sql": sql, "fmt": fmt}, engine, lambda eng: _query_sql(eng, sql, fmt), page=page, pin=pin,
        fmt=fmt,
    )  # fmt: skip


_SUM_RULE_CODES = frozenset({"weekly_sum", "empty_in_sum", "sum_over_subquery"})


def _query_sql(engine: Engine, sql: str, fmt: Fmt) -> Result | Out:
    from health_data_registry.sql_guard import SqlRefused

    try:
        out = engine.query_sql(sql)
    except (SqlRefused, QueryRefused) as e:
        code = getattr(e, "code", "refused")
        # A refusal with a next step of its own (too_large, too_slow, lake_unverified, a sum rule's, ...) keeps
        # it; the others point to the tools that answer most questions without SQL.
        if code in _SUM_RULE_CODES:
            step = next_step_for(code)
        elif isinstance(e, SqlRefused):
            step = SQL_NEXT_STEPS.get(code, SQL_NEXT_STEP)
        else:
            step = SQL_NEXT_STEP if e.next_step == DEFAULT_NEXT_STEP else e.next_step
        # A private store's refusal already names where to read the abstracts; no other tool can answer for them.
        own = code in ("lake_unverified", "private_store_unavailable", "private_store_refused")
        tail = "" if own else " " + SQL_OTHER_TOOLS
        if code.startswith("private_store"):
            step = next_step_for(code)
        return message(f"That query can't run: {e}{tail}", fmt, refused=code, next_step=step)
    sources = [out["source"]] if out.get("source") else list(out.get("sources") or [])
    notes = [f"SQL run: {out['sql']}", f"Method: {out['method']}"]
    for src in sources:  # every table the query read, never only the first
        ds = engine.registry.get(src["dataset"])
        notes += provenance_notes(ds, engine.manifest(src["dataset"]))
        # Why the source gives no interval, where its semantic model declares it, so a reply never implies one.
        notes += list(
            dict.fromkeys(
                f"{ds.id}: {m.uncertainty_reason}" for m in ds.semantic.metrics if m.uncertainty_reason
            )
        )
    return Result(out["columns"], out["rows"], notes + list(out.get("caveats", [])))
