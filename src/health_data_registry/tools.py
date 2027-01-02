"""The read-only tools, as plain functions (server.py exposes them over MCP).

The spec's one tool list: list_sources, search_datasets, describe_dataset, suggest_datasets, get_series,
get_aligned_with_gbd, get_rate, get_provenance, list_caveats, find_prior_work, and query_sql as a guarded
escape hatch. Results are CSV by default (as the GBD connector's are), followed by plain lines saying where
the numbers came from. Every refusal is written for a clinician: what happened, and what to try next.
"""

from __future__ import annotations

import csv
import functools
import io
import logging
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple
from urllib.parse import urlencode

import duckdb
import sqlglot
from sqlglot import exp

from health_data_registry import coverage, geo, next_steps, search_words
from health_data_registry.adapters.errors import LiveReadTooLarge, PageScopeRefused
from health_data_registry.conditions import Name
from health_data_registry.data_findings import every_finding, other_notes, said_of
from health_data_registry.deadline import DeadlineExceeded
from health_data_registry.gbd_relation import MEASURE_WORDS, Relation, RowFacts, Scope, relate
from health_data_registry.live import SCOPE_NOTE, asking, asks_places, left_out_notes
from health_data_registry.paging import paged, respond
from health_data_registry.period_status import PART_YEARS, not_final, row_status, year_not_over
from health_data_registry.private import CAVEAT_NOTE
from health_data_registry.publisher_advice import Figures, Read, advice_notes, same_figure_notes
from health_data_registry.query import (
    DEFAULT_NEXT_STEP,
    HASHES_IN_ROWS,
    NO_FLAG,
    PART_COUNT_PERIODS,
    SQL_NEXT_STEP,
    SQL_NEXT_STEPS,
    Engine,
    QueryRefused,
    breakdown_notes,
    measure_flag,
    next_step_for,
    no_number_columns,
)
from health_data_registry.registry import (
    ATTRIBUTION_LICENCES,
    BREAKDOWN_AGE_GROUP,
    BREAKDOWN_RACE_ETHNICITY,
    BREAKDOWN_SEX,
    COVARIATE,
    INFECTION_ONLY_CAVEAT,
    AdviceUse,
    Breakdown,
    Column,
    CombinedBreakdown,
    ConditionMatching,
    Context,
    Dataset,
    GbdCause,
    GenericSeries,
    Registry,
    SemanticModel,
    Series,
    UnknownDataset,
    as_fact,
    breakdown_words,
    data_notes,
    label_key,
    labelled_caveats,
    norm_label,
    series_covers_ages,
    spelling_key,
)
from health_data_registry.sql_quoting import quote_ident as _q
from health_data_registry.sql_quoting import quote_literal
from health_data_registry.store import UNCONFIRMED_NOTE, Manifest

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

_GEO_WORDS = {
    "county": "county", "counties": "county", "city": "city", "zip": "zip", "state": "state", "states": "state",
    "national": "nation", "nationally": "nation", "country": "country", "countries": "country",
    "global": "country", "worldwide": "country", "region": "region", "regions": "region", "regional": "region",
}  # fmt: skip

LOOKS_UP = "it looks up US places and countries only"
NO_PATIENT_DATA = "Never put patient information in the chat."


# ------------------------------------------------------------------------------------------ result shape


# The plain header each column is printed under in CSV (#951: a physician never reads a field name). fmt="json" keeps
# the field names for client code. A column not listed here is printed in words from its name ("points_used" reads
# "Points used"), so a new column is never printed as a field name; csv_records reads either back to the field name.
CSV_HEADERS: dict[str, str] = {
    "source_id": "Source", "source_name": "Source name", "source_url": "Source link", "source": "Source used",
    "title": "Title", "agency": "Publisher", "years": "Years", "year": "Year", "week": "MMWR week",
    "weeks": "MMWR weeks", "period": "Period", "location": "Place", "location_as_published": "Place as published",
    "gbd_location_name": "GBD location", "fips": "FIPS code", "geography": "Places covered",
    "place_level": "Place level", "reporting_area": "Reporting area", "condition": "Condition",
    "measure": "Measure", "value": "Reported value", "observed_value": "Reported value (observed)",
    "lower": "Published range, lower", "upper": "Published range, upper", "lower_95": "95% interval, lower",
    "upper_95": "95% interval, upper", "interval": "Interval", "interval_95": "95% interval",
    "interval_method": "How the interval is worked out", "observation_type": "Kind of figure",
    "period_status": "Final or provisional", "flag": "Publisher's flag", "flags": "Publisher's flags",
    "case_status": "Case status", "case_definition": "Case definition",
    "case_definition_from": "Case definition from", "retrieved_at": "Retrieved", "citation": "Citation",
    "licence": "Licence",
    "audit_raw_sha256": "Audit record: raw file", "audit_snapshot_id": "Audit record: copy",
    "audit_contract_version": "Audit record: reading rules", "audit_content_sha256": "Audit record: content",
    "data_from": "Data held here", "updated": "How often it updates",
    "why_it_fits": "Why it fits", "can_answer": "Can it answer?",
    "why": "Why", "what_it_supports": "What it supports", "role": "Role", "cases": "Cases",
    "population": "Population", "population_source": "Population from", "rate_per_100k": "Rate per 100,000",
    "crude_rate_per_100k": "Crude rate per 100,000", "crude_lower_95": "Crude rate 95% interval, lower",
    "crude_upper_95": "Crude rate 95% interval, upper",
    "age_adjusted_rate_per_100k": "Age-adjusted rate per 100,000", "age_group": "Age group",
    "standard": "Standard population", "estimate": "Estimate", "ratio": "Ratio", "difference": "Difference",
    "absolute_difference": "Absolute difference", "annual_percent_change": "Percent change per year",
    "change": "Change", "change_is": "Change is", "points_used": "Points used", "periods_used": "Periods used",
    "fit_on": "Fitted on", "what": "What", "unit": "Unit", "figure": "Figure", "group": "Group",
    "suggested_gbd_call": "IHME GBD connector call", "gbd_relationship_note": "How this row relates to GBD",
    "gbd_cause": "GBD cause", "gbd_pathogen": "GBD pathogen", "computed": "Worked out here",
    "current_4_week_total": "Last 4 weeks, total", "current_4_week_mean": "Last 4 weeks, mean",
    "historical_mean": "Past years, mean", "historical_sd": "Past years, standard deviation",
    "upper_limit": "Upper limit", "lower_limit": "Lower limit", "signal": "Unusual?", "history_used": "Past years used",
    "conference": "Conference", "doi": "DOI", "link": "Link", "excerpt": "Excerpt", "abstracts": "Abstracts",
    "condition_tags": "Condition tags", "design_tags": "Study design tags", "data_source_tags": "Data source tags",
    "geography_tags": "Place tags", "tag_kind": "Kind of tag", "tag": "Tag", "authors": "Authors",
    "journal": "Journal", "kind": "Kind", "caveat": "Caveat", "stage": "Stage", "n": "Number", "covers": "Covers",
}  # fmt: skip
_JSON_NAMES = {v: k for k, v in CSV_HEADERS.items()}


def csv_header(name: str) -> str:
    """A column's plain CSV header: the listed one, else its name in words (never a field name)."""
    if name in CSV_HEADERS:
        return CSV_HEADERS[name]
    words = name.replace("_", " ").strip()
    return words[:1].upper() + words[1:] if re.fullmatch(r"[a-z][a-z0-9_]*", name) else name


def json_name(header: str) -> str:
    """The field name a plain CSV header stands for (csv_header read back), for code that reads a CSV answer."""
    if header in _JSON_NAMES:  # the exact heading: a query_sql alias such as "source" is left as written
        return _JSON_NAMES[header]
    if re.fullmatch(r"[A-Z][a-z0-9 ]*", header):
        return header.lower().replace(" ", "_")
    return header


def csv_records(text: str) -> list[dict[str, str]]:
    """A CSV answer's rows as {field name: cell}, read past its notes (lines starting '#'), headers read back to
    the field names fmt="json" uses. A source suggest_datasets names only in its grouped "can't answer" lines is
    read back as a "no" row with that reason."""
    lines = [line for line in io.StringIO(text) if not line.startswith("#") and line.strip()]
    reader = csv.reader(lines)
    head = next(reader, None)
    if head is None:
        return []
    keys = [json_name(h) for h in head]
    return [*(dict(zip(keys, r, strict=False)) for r in reader), *_grouped_records(text, keys)]


def _grouped_records(text: str, keys: Sequence[str]) -> list[dict[str, str]]:
    _, found, after = text.partition(f"# {GROUPED_NO_ROWS}\n")
    records: list[dict[str, str]] = []
    for line in after.splitlines() if found else []:
        if not line.startswith("#   "):
            break
        why, _, ids = line[4:].removesuffix(".").rpartition(": ")
        records += [
            {**dict.fromkeys(keys, ""), "source_id": i, "can_answer": "no", "why": why, "role": "none"}
            for i in ids.split(", ")
        ]
    return records


# Named parts a clinician reads before the table: a short plan of the calls to run.
AHEAD_OF_TABLE = ("plan",)


def _ahead_of_table(extra: Mapping[str, list[Any]]) -> list[str]:
    return [
        line
        for k in AHEAD_OF_TABLE
        if extra.get(k)
        for line in (extra_heading(k), *(f"  {v}" for v in extra[k]))
    ]


@dataclass
class Result:
    """A table plus the lines a clinician needs to trust it: source, date, method, caveats."""

    columns: list[str]
    rows: list[list[Any]]
    notes: list[str] = field(default_factory=list)
    # Named parts beside the table (e.g. presentation_rules): their own keys in JSON, note lines in CSV.
    extra: dict[str, list[Any]] = field(default_factory=dict)
    # Keys of `extra` a paged answer carries on page 1 only, with a note on later pages (paging._render_page): a block
    # as long as the answer itself (compare_publications' review_worksheet) would otherwise repeat on every page.
    first_page_only: frozenset[str] = frozenset()
    # query_sql answers under the columns its own SELECT names, as written, never reworded.
    raw_headers: bool = False
    # The sources with something in this answer: a paged answer gives provenance and citation for these only
    # (#1302). None: every source it read.
    shown: set[str] | None = None

    def render(self, fmt: Fmt = "csv") -> Out:
        self.notes = list(dict.fromkeys(self.notes))  # one dataset with several series repeats its notes
        if fmt == "json":
            return {
                "columns": self.columns,
                "rows": self.rows,
                "notes": self.notes,
                **self.extra,
            }
        # Each named part under its plain heading (EXTRA_HEADINGS), never its key (#954); a decline's code stays in
        # fmt="json" only.
        for k, vs in self.extra.items():
            if k in JSON_ONLY_EXTRA or k in AHEAD_OF_TABLE or not vs:
                continue
            heading = extra_heading(k)
            items = [CSV_PART_NAMES.get(k, {}).get(str(v), v) for v in vs]
            if k in _SCORED_PARTS or len(items) == 1:
                # A decline's part keeps its heading on each line, as eval/scorer.py reads it (PLAIN_HEADINGS).
                self.notes += [f"{heading} {v}" for v in items]
            else:
                # The heading once, its items under it: a heading on every line reads as a stamp, not a heading.
                self.notes += [heading, *(f"  {v}" for v in items)]
        buf = io.StringIO()
        buf.writelines(f"# {line}\n" for line in _ahead_of_table(self.extra))
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(self.columns if self.raw_headers else map(csv_header, self.columns))
        w.writerows(["" if v is None else v for v in r] for r in self.rows)
        text = buf.getvalue()
        if self.notes:
            text += "\n" + "\n".join(f"# {n}" for n in self.notes) + "\n"
        return text


PRESENTATION_RULES = [
    "Do no arithmetic of your own: never add rows, round or widen a range, work out a bound, a lag, a fraction or a "
    "share, or give a code or number from memory. Every number in a reply is one a tool returned.",
    "A total, change, ratio or difference is given only when a tool returned it (get_rate, compare_rates, get_trend "
    "and the others); when the doctor asks for one, call the tool that works it out, and quote it as returned, "
    "labelled as worked out here, with the notes that came with it.",
    "Never add up rates, percents, estimates or year-to-date (running) totals yourself: ask a tool, which works out "
    "a sum when asked and says in a note what it can't mean. A year-to-date figure is read at one week.",
    "Different condition labels (clinical and screening, confirmed and probable, or any two labels) are different "
    "things: show them apart, and if a figure across them is asked for, give the tool's note with it (for C. auris "
    "screening: screening detections, not incidence).",
    "Name the source of every number in plain words: the publisher and the data set, as the 'Name the source' line "
    "gives them, with the caveats that came with it. Give the finished citation (publisher, data set, URL and "
    "retrieved date) only when asked where the data came from or how to cite it. Never quote the audit record "
    "(hashes, snapshot ids, versions), even when asked: it stays in the tool results.",
]

# Optional parts of a decline, in the order a clinician reads them.
# The plain heading each part of a decline is printed under in a text answer (never its field name, #949), and the
# words before the next step. eval/scorer.py reads declines by these same headings (a test checks they agree).
NEXT_STEP_HEADING = "What to do next:"
_DECLINE_PARTS = {
    "did_you_mean": "Close spellings (check one means what you meant):",
    "nearest_served": "Nearest served here (not the same as what was asked):",
    "served_elsewhere": "Where else to find it:",
    "outside_registry": "Outside this registry (ask another connector):",
    "available": "Values that exist:",
    "available_columns": "Columns in each source the query reads:",
}


# The plain heading each named part of a table answer (Result.extra) is printed under in CSV (#954: a physician never
# sees a field name; fmt="json" keeps the keys). A decline's parts carried in a table answer (get_series when no
# source could be read) read under the decline's own headings, which eval/scorer.py reads (PLAIN_HEADINGS). A note
# never starts with NEXT_STEP_HEADING: the scorer reads a line that does as a decline's next step.
EXTRA_HEADINGS: dict[str, str] = {
    "next_step": NEXT_STEP_HEADING,
    **_DECLINE_PARTS,
    "presentation_rules": "How to present these figures:",
    "hand_off_to": "Literature connectors to search:",
    "gbd_context": "GBD lookups:",
    "plan": "Plan, in the order to run it:",
    "pairing_summary": "Counts over the reporting areas:",
    "review_worksheet": "Review worksheet:",
}
# Named parts a table answer carries for programs only: a decline's code.
JSON_ONLY_EXTRA = frozenset({"refused"})
# A decline's parts, which eval/scorer.py reads line by line under their headings.
_SCORED_PARTS = frozenset({"next_step", *_DECLINE_PARTS})


def extra_heading(key: str) -> str:
    """The plain heading a named part prints under in CSV; a part with none of its own reads as plain words."""
    return EXTRA_HEADINGS.get(key) or key.replace("_", " ").capitalize() + ":"


def _part_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return "; ".join(f"{k}: {_part_text(v)}" for k, v in value.items())
    if isinstance(value, list | tuple):
        return "; ".join(_part_text(v) for v in value)
    return getattr(value, "said", str(value))


# The last decline built in this context, with its code, so the hosted server's counters can tell a decline from an
# answer without reading either: declined() compares the answer with it by identity, never by its text.
_LAST_DECLINE: ContextVar[tuple[Out, str] | None] = ContextVar("last_decline", default=None)


def message(text: str, fmt: Fmt = "csv", **meta: Any) -> Out:
    """A message with no table. A decline (meta `refused`) always carries next_step, plus where they apply
    did_you_mean, nearest_served, served_elsewhere, outside_registry, available and available_columns; empty parts
    are left out.

    In plain text a decline reads as sentences only: what happened, what to do next, then each part under its own
    plain heading. Its code is never shown there (#949: physicians see no status codes); fmt="json" keeps `refused`
    and `next_step` for programs, and declined() reads the code without reading the text."""
    if "refused" in meta:
        meta["next_step"] = meta.get("next_step") or next_step_for(meta["refused"])
        meta = {k: v for k, v in meta.items() if v not in (None, "", [], {})}
    if fmt == "json":
        out: Out = {"message": text, **meta}
    elif "refused" not in meta:
        return text
    else:
        lines = [text, f"{NEXT_STEP_HEADING} {meta['next_step']}"]
        for k, label in _DECLINE_PARTS.items():
            if k in meta:
                lines.append(f"{label} {_part_text(meta[k])}")
        out = "\n".join(lines)
    if "refused" in meta:
        _LAST_DECLINE.set((out, str(meta["refused"])))
    return out


_NEAREST_GIVEN: ContextVar[list[bool] | None] = ContextVar("nearest_given", default=None)


@contextmanager
def nearest_in_call() -> Iterator[list[bool]]:
    """A list that is filled when the call answers with the nearest figures held, not the ones asked for, so the
    hosted counters can tell the two apart. It holds no word of the question."""
    given: list[bool] = []
    token = _NEAREST_GIVEN.set(given)
    try:
        yield given
    finally:
        _NEAREST_GIVEN.reset(token)


def declined(out: Out) -> str | None:
    """The decline code of an answer a tool returned, or None when it answered. Reads no text of the answer: a
    JSON answer carries its code, and a plain-text decline is the very object the last message() decline built."""
    if isinstance(out, dict):
        code = out.get("refused")
        return code if isinstance(code, str) and code else None
    last = _LAST_DECLINE.get()
    return last[1] if last is not None and last[0] is out else None


def plain(e: Exception) -> str:
    """Any failure in plain words with a next step. Never a stack trace or a status code."""
    code = getattr(e, "code", None)
    if code == "no_snapshot":
        return f"{e} Run the Something's wrong helper, which walks you through loading this source again."
    if isinstance(e, UnknownDataset):
        # Only the registry's own message is echoed; any other KeyError would leak an internal name.
        return f"{e}. Use search_datasets to see what is available."
    if isinstance(e, QueryRefused | DeadlineExceeded | LiveReadTooLarge | PageScopeRefused):
        return str(e)  # each written in plain words with its own next step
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
    # A rate's unit ("per 100,000", "per 1,000 live births") says how a figure is scaled, not what it is about, so it
    # matches no source; a number written with thousands separators is one number, never the words "100" and "000"
    # (#858). Years and other bare numbers are kept.
    text = re.sub(r"\bper\s+\d{1,3}(?:,\d{3})+\b|\bper\s+\d+\b", " ", text.lower())
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    words = re.findall(r"[a-z0-9][a-z0-9\-]*", text.replace(".", ""))
    return {w for w in words if w not in _STOP and len(w) > 1}


def _subgroup_tokens(registry: Registry) -> set[str]:
    """Every word the question vocabulary declares for a subgroup value (sex: women, men, female, male, ...)."""
    words = registry.words.subgroup_words
    return _tokens(" ".join(f"{v} {' '.join(ws)}" for kind in words.values() for v, ws in kind.items()))


def _haystack(ds: Dataset) -> set[str]:
    e = ds.entry
    parts = [e.title, e.grain, " ".join(e.research_areas), e.agency, e.publisher]
    parts += [f"{c.condition.replace('_', ' ')} {c.cause} {c.pathogen or ''}" for c in e.gbd.causes]
    parts += [f"{s.condition.replace('_', ' ')} {s.label}" for s in ds.semantic.series]
    parts += [f"{m.name.replace('_', ' ')} {m.description}" for m in ds.semantic.metrics]
    parts += [*e.conditions.labels, *(x.synonym for x in ds.semantic.condition_synonyms)]
    return _tokens(" ".join(parts))


# A catalog geography level in plain words, for an answer a clinician reads (hard rule 12); the catalog keeps the
# short token, which list_sources' geography_level filter takes. nation, state, county and country are words already.
_GEOGRAPHY_WORDS = {
    "surveillance_sites": "pooled surveillance sites (such as CDC's Emerging Infections Program)",
    "sewershed": "wastewater sampling sites (each the area draining to one sewage plant)",
    "legislative_district": "state legislative districts (each named by its chamber and number)",
    "hospital": "single hospitals (where the building is, not where its patients live)",
}


def _geography_words(levels: list[str]) -> str:
    return ", ".join(_GEOGRAPHY_WORDS.get(lvl, lvl.replace("_", " ")) for lvl in levels)


def _years(ds: Dataset) -> str:
    y = ds.entry.years
    return str(y.start) if y.end == y.start else f"{y.start}-{y.end or 'present'}"


def _years_overlap(ds: Dataset, start: int | None, end: int | None) -> bool:
    y = ds.entry.years
    hi = y.end if y.end is not None else 9999
    return not ((start is not None and start > hi) or (end is not None and end < y.start))


def _look_up(engine: Engine | None, datasets: Iterable[Dataset]) -> None:
    """Before sources are listed: what their saved copies' manifests say (Engine.look_up)."""
    if engine is not None:
        engine.look_up(list(datasets))


def _open_saved(engine: Engine | None, ds: Dataset) -> None:
    """Before a source is described: its saved copy, loaded (Engine.open_saved)."""
    if engine is not None:
        engine.open_saved(ds.id)


def _freshness(engine: Engine | None, ds: Dataset) -> str:
    if engine is None:
        return ""
    m = engine.held_manifest(ds.id)
    return _dated(m, m.retrieved_at[:10]) if m else "not fetched yet"


def _dated(m: Manifest, date: str) -> str:
    """A copy's read date as a listing says it: "not stated" where the copy doesn't record one, and "part of it"
    where only part of a privately kept source is held."""
    said = date or "not stated"
    return f"{said} (part of it)" if m.origin == "private" and m.partial else said


# source_name is how an answer names the source; citation (APA 7, with source_url and retrieved_at) is given only
# when the doctor asks; the audit_ columns are the registry's record, never quoted (server INSTRUCTIONS).
PROVENANCE_COLUMNS = [
    "source_name", "source_url", "retrieved_at", "citation", "licence", "audit_raw_sha256",
    "audit_snapshot_id", "audit_contract_version",
]  # fmt: skip


def provenance_fields(ds: Dataset, engine: Engine | None) -> dict[str, str]:
    """Hard rule 8 for a source, without downloading anything: where it comes from, when it was fetched (if it
    has been), the raw files' sha256, the snapshot and contract version, the licence, citation and review state."""
    m = None
    if engine is not None:
        m = engine.held_manifest(ds.id)
    hashes = list(m.raw_sha256 or []) if m else []
    sha = " ".join(hashes[:2]) + (
        f" (+{len(hashes) - 2} more; get_provenance lists all)" if len(hashes) > 2 else ""
    )
    return {
        "source_name": source_name(ds),
        "source_url": cite_url(ds),
        "retrieved_at": _dated(m, str(m.retrieved_at)[:19]) if m else "not fetched yet",
        "citation": apa_citation(ds, str(m.retrieved_at) if m else ""),
        "licence": f"{ds.entry.licence.plain_name} ({ds.entry.licence.terms_url})",
        "audit_raw_sha256": sha if hashes else (_no_hash(m) if m else "not fetched yet"),
        # The copy read and the contract it was read with: two things, neither of them "the version" of the data.
        "audit_snapshot_id": m.snapshot_id if m else "not fetched yet",
        "audit_contract_version": m.contract_version if m else ds.contract.version,
    }


# The lead of the generic next step when no source fits (suggest_datasets drops it when its own sentences say more).
NO_SOURCE_FITS = "No source here fits what was asked. What to do next: "
# The plain line a "nothing here" answer carries: an answer once filled the gap from news reports and memory.
NO_DATA_HERE = (
    "If no tool here finds a source for this topic, tell the doctor this registry has no data for it, name the "
    "publisher that collects this data if you know it (saying the name comes from general knowledge, not from this "
    "registry), and don't present figures from news reports or memory as surveillance data."
)


def _no_hash(m: Any) -> str:
    """What to say when a manifest lists no raw file hash: only a live read has none by design (hard rule 8)."""
    if m.origin == "publisher":
        return "read live, not stored"
    if HASHES_IN_ROWS in m.notes:
        return HASHES_IN_ROWS
    return "missing: this stored copy lists no raw file hash; run the Something's wrong helper"


def _specific_words(text: str, matching: ConditionMatching) -> set[str]:
    """The words that name a condition: every word but the declared general ones ("acute", "virus")."""
    return {w for w in norm_label(text).split() if w not in matching.general}


def _measure_words(measure: str | None) -> set[str]:
    """The measure as words of the question: COVID-19 with measure="deaths" asks for its deaths, so a series gated on
    that word answers. "cases" is the plain question and opens no gate (people living with HIV, as cases, are never its
    new diagnoses)."""
    return set(norm_label(measure or "").split()) - {"cases"}


def _age_group_words(registry: Registry) -> set[str]:
    """Every word _question_words.yaml lists as naming an age group."""
    return {norm_label(w) for words in registry.words.age_groups.values() for w in words}


def asked_age_groups(registry: Registry, text: str) -> set[str]:
    """The age groups a question names, from the declared age-group words."""
    said = set(norm_label(text).split())
    return {g for g, words in registry.words.age_groups.items() if said & {norm_label(w) for w in words}}


def _without_age_words(text: str, age_words: set[str]) -> str:
    return " ".join(w for w in norm_label(text).split() if w not in age_words)


def _without_age_phrase(text: str, age_words: set[str], leads: set[str]) -> str:
    """_without_age_words, also leaving out a declared question word that introduces the age words ("among
    adolescents"), so it is never left over as part of a name (#449)."""
    words = norm_label(text).split()
    after = [*words[1:], ""]
    return " ".join(
        w
        for w, n in zip(words, after, strict=True)
        if w not in age_words and not (w in leads and n in age_words)
    )


def _as_vaccination(registry: Registry, text: str) -> str:
    """A question naming an age group and a vaccine no disease shares a name with, with the word for vaccination it
    means: "childhood MMR" as "childhood MMR vaccination". Any other question as it is."""
    said = set(norm_label(text).split())
    names = said & {norm_label(v) for v in registry.words.vaccine_names}
    words = registry.words.vaccination_words
    if (
        not names
        or not words
        or said & {*words, *registry.words.coverage_words}
        or not asked_age_groups(registry, text)
    ):
        return text
    return f"{text} {words[0]}"


def _one_group_only(registry: Registry, ds: Dataset, s: Series) -> bool:
    """Whether a coverage series' asked_with words hold no word for vaccination: its words name who it counts
    (coverage in pregnancy), so only a question that says one of them gets it, never one that asks for every
    vaccine."""
    if not s.asked_with or s.metric not in ds.semantic.vaccination_coverage:
        return False
    return not _gate_words(s) & set(registry.words.vaccination_words)


def _group_without_vaccination(registry: Registry, ds: Dataset, s: Series, want: str) -> bool:
    """Whether a question names one group but not vaccination ("influenza in pregnancy" asks about illness): a
    series about coverage in that group is not its answer."""
    words = {*registry.words.vaccination_words, *registry.words.coverage_words}
    return _one_group_only(registry, ds, s) and not set(want.split()) & words


def _asks_every_vaccine(registry: Registry, ds: Dataset, s: Series, condition: str) -> bool:
    """Whether a question asks for vaccination and names no vaccine ("vaccination", "childhood vaccination"), and
    this is a coverage series of the ages it names, if it names any: it gets every such series."""
    covers = series_covers_ages(ds.semantic, s)
    said = set(_without_age_words(condition, _age_group_words(registry)).split()) - ds.matching.connectors
    asks = set(registry.words.vaccination_words)
    if covers is None or s.metric not in ds.semantic.vaccination_coverage or _one_group_only(registry, ds, s):
        return False
    if not said & asks or not said <= asks | _gate_words(s):
        return False
    # A figure for everyone is no answer to a question about one age group, though it holds them too.
    ages, of = asked_age_groups(registry, condition), set(covers.groups)
    return not ages or bool(ages & of and set(registry.words.age_groups) - of)


def _names_series_of_ages(registry: Registry, ds: Dataset, s: Series, condition: str) -> bool:
    """Whether a question names a series, by its words as they are or, for a series that declares covers_ages, once
    its age words are left out (#204). Age words alone never name a vaccine: something besides the gate words must
    remain."""
    if _names_series(ds, s, norm_label(condition)):
        return True
    if series_covers_ages(ds.semantic, s) is None:
        return False
    beside = _age_group_words(registry)
    if ds.semantic.vaccination_coverage and s.metric not in ds.semantic.vaccination_coverage:
        # A series about vaccination that isn't coverage ("vaccination exemption") is named without that word.
        beside |= set(registry.words.vaccination_words)
    stripped = _without_age_phrase(condition, beside, {norm_label(w) for w in registry.words.question_words})
    if not stripped or stripped == norm_label(condition):
        return False
    said = set(stripped.split())
    if not (said - _gate_words(s) - ds.matching.connectors):
        return False
    return _names_series(ds, s, stripped)


def _generic_labels_asking(registry: Registry, ds: Dataset, condition: str) -> list[str]:
    """Catalog labels a question names, and when none match, the same after leaving out declared age words."""
    labels = _generic_labels(registry, ds, condition)
    if labels:
        return labels
    stripped = _without_age_words(condition, _age_group_words(registry))
    if not stripped or stripped == norm_label(condition):
        return []
    if ds.semantic.covers_ages is None and not any(
        g.covers_ages is not None for g in ds.semantic.generic_series
    ):
        return []
    gate = {w for g in ds.semantic.generic_series for x in g.asked_with for w in norm_label(x).split()}
    if not (set(stripped.split()) - gate - ds.matching.connectors):
        return []
    return _generic_labels(registry, ds, stripped)


def _hits_or_asked_with(ds: Dataset, hits: set[str], specific: set[str]) -> list[str]:
    """Condition-word hits, or the source's declared asked_with words when those are all the question shares."""
    if hits:
        return sorted(hits)
    gate = {w for s in _all_series(ds) for phrase in s.asked_with for w in coverage.words(phrase)}
    narrow = {w for s in _all_series(ds) for phrase in s.never_alone for w in coverage.words(phrase)}
    return sorted(specific & (gate - narrow))


def _asked_age_notes(ds: Dataset, asked_ages: set[str], *, ruled_out: bool) -> list[str]:
    """When a question names ages this source does not cover, a plain note; the figures are still shown. None for a
    source ruled out for another reason."""
    covered = _source_age_groups(ds)
    if ruled_out or not asked_ages or covered is None or asked_ages & covered:
        return []
    said_ages = ds.semantic.covers_ages.said if ds.semantic.covers_ages else "other ages"
    return [
        f"covers {said_ages}; the question asked about {', '.join(sorted(asked_ages))}. "
        "Its figures are still shown if asked"
    ]


def _source_age_groups(ds: Dataset) -> set[str] | None:
    """The age groups this source declares, or None when any series covers every age."""
    groups: set[str] = set()
    declared = False
    for g in ds.semantic.generic_series:
        covers = g.covers_ages or ds.semantic.covers_ages
        if covers is None:
            return None
        declared = True
        groups.update(covers.groups)
    for s in ds.semantic.series:
        covers = series_covers_ages(ds.semantic, s)
        if covers is None:
            return None
        declared = True
        groups.update(covers.groups)
    return groups if declared else None


def age_mismatch_notes(
    registry: Registry, condition: str, matches: Sequence[tuple[Dataset, Series]]
) -> list[str]:
    """When a question names an age group a matched series does not cover, say so; the figure is still shown."""
    asked = asked_age_groups(registry, condition)
    if not asked:
        return []
    notes: list[str] = []
    asked_said = ", ".join(sorted(asked))
    for ds, s in matches:
        covers = series_covers_ages(ds.semantic, s)
        if covers is None or asked & set(covers.groups):
            continue
        notes.append(
            f"'{s.label}' covers {covers.said}. The question asked about {asked_said}. "
            f"The figure is still shown ({ds.id})."
        )
    return list(dict.fromkeys(notes))


def _names(
    registry: Registry,
    ds: Dataset,
    s: Series,
    words: str,
    condition: str,
    measure: str | None,
    source_id: str | None,
) -> bool:
    """Whether words (the question's, or the label its synonym reads as) name a series that the question may get, or
    the question asks for every vaccine and this is one's coverage. Only the question's own words open a gate."""
    if _asks_every_vaccine(registry, ds, s, words):
        return True
    said = norm_label(condition)
    return _gate_open(ds, s, said, measure, source_id) and _names_series_of_ages(registry, ds, s, words)


def _synonym_labels(registry: Registry, ds: Dataset, condition: str) -> list[str]:
    """The publisher's labels source ds reads these words as through a declared synonym; [] when they are none."""
    labels, syn = registry.conditions.exact(ds.id, condition)
    return labels if syn is not None and syn.note is not None else []  # a catalog alias carries no note


def _pinned_label(ds: Dataset, s: Series, core: set[str]) -> list[str]:
    """The publisher's own label the series reads, where it holds the series' disease word and more ("Zoster
    (Shingles)" for "Shingles vaccination")."""
    dim = ds.entry.conditions.dimension
    pinned = s.filters.get(dim) if dim else None
    return [pinned] if isinstance(pinned, str) and core <= set(norm_label(pinned).split()) else []


def _without_unasked_groups(
    registry: Registry, found: list[tuple[Dataset, Series]], want: str, source_id: str | None
) -> list[tuple[Dataset, Series]]:
    """The series found, less coverage in one group of people where the question didn't ask about vaccination."""
    if source_id:
        return found
    return [(ds, s) for ds, s in found if not _group_without_vaccination(registry, ds, s, want)]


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
    with asked_with words (vaccination coverage, a percent of deaths) answers only a question that uses one of them,
    or one pinned to its source (_gate_open). A series that declares covers_ages is also named when the question's
    other words name it and the age words are left out, so "childhood Tdap vaccination" still finds the Tdap series,
    and "childhood vaccination" finds every coverage series of children (#204).

    A declared synonym is answered as each label it reads as would be, the question's own words still opening any
    gate (#781); only where those labels find nothing here is it read by its own words.
    """
    condition = _as_vaccination(registry, condition)

    def fits(s: Series) -> bool:
        return _series_kind(s) == kind and s.is_of(measure)

    found = [
        (ds, s)
        for ds in registry
        if not source_id or ds.id == source_id
        for s in _series_named(registry, ds, condition, fits, measure, source_id)
    ]
    # The series of the ages the question names come first; the others are still shown, after them (#449).
    ages = asked_age_groups(registry, condition)
    kept = _without_unasked_groups(registry, found, norm_label(condition), source_id)
    return sorted(kept, key=lambda x: _of_other_ages(x[0], x[1], ages))


def _series_kind(s: Series) -> str:
    return "weekly" if s.week_dimension else "age" if s.age_dimension else "plain"


def _series_named(
    registry: Registry,
    ds: Dataset,
    condition: str,
    fits: Callable[[Series], bool],
    measure: str | None,
    source_id: str | None,
) -> list[Series]:
    """The source's series the words name that fit the kind and measure asked."""
    # A series named by a phrase ("US-born") is the whole answer: its question gets no other series of the source.
    if by_phrase := _named_by_phrase(registry, ds, condition):
        return [s for s in by_phrase if fits(s)]
    want = norm_label(condition)

    def read(words: str) -> list[Series]:
        # A gated series the question doesn't ask for is not counted as named, so the catalog's labels still
        # answer the question below (a plain "MMR" question beside a gated "MMR vaccination coverage" series).
        # As asked, then in the other declared forms of its words ("hospitalizations", "hospitalisations").
        said_as = [words, *coverage.other_spellings(norm_label(words))]
        if matched := [
            s
            for s in ds.semantic.series
            if not s.named_by
            and any(_names(registry, ds, s, x, condition, measure, source_id) for x in said_as)
        ]:
            return [s for s in matched if fits(s)]
        # Any other label the publisher uses (the catalog's vocabulary) reads through the generic series.
        labels = dict.fromkeys(y for x in said_as for y in _generic_labels_asking(registry, ds, x))
        return [
            s
            for label in labels
            for s in ds.condition_series(label)
            if fits(s) and _gate_open(ds, s, want, measure, source_id)
        ]

    by_label = [s for label in _synonym_labels(registry, ds, condition) for s in read(label)]
    # Two labels can reach one series; a series is answered once.
    return [x for i, x in enumerate(by_label) if x not in by_label[:i]] or read(condition)


def _named_by_phrase(registry: Registry, ds: Dataset, condition: str) -> list[Series]:
    """The series a question names by one of their named_by phrases (Series.named_by), when what is left of the
    question names a condition of the source. A phrase after "non" is its opposite ("non-U.S.-born"), not a match."""
    want = f" {norm_label(condition)} "
    out = []
    for s in ds.semantic.series:
        for phrase in sorted(s.named_by, key=len, reverse=True):
            said = f" {norm_label(phrase)} "
            at = want.find(said)
            if at < 0 or f"{want[:at]} ".split()[-1:] == ["non"]:
                continue
            filler = ds.matching.connectors | set(ds.matching.general_words) | {s.measure, "rate", "people"}
            rest = " ".join(w for w in f"{want[:at]} {want[at + len(said) :]}".split() if w not in filler)
            if rest and catalogued_labels(registry, ds, rest):
                out.append(s)
            break
    return out


def _of_other_ages(ds: Dataset, s: Series, ages: set[str]) -> bool:
    covers = series_covers_ages(ds.semantic, s)
    return bool(ages and covers is not None and not ages & set(covers.groups))


def _coverage_wording(registry: Registry, named: str) -> str:
    """The words to ask a vaccine's coverage with: "<vaccine> vaccination coverage" (#449)."""
    asks, holds = registry.words.vaccination_words, registry.words.coverage_words
    if not asks or not holds:
        return named
    said = {norm_label(w) for w in (*asks, *holds)}
    vaccine = " ".join(w for w in named.split() if norm_label(w) not in said)
    return f"{vaccine} {asks[0]} {holds[0]}".strip()


def _coverage_ask(registry: Registry, ds: Dataset, hits: Iterable[str]) -> str:
    """For a source whose vaccination coverage a question named without saying so ("Tdap in Michigan"): the series
    of the vaccines named, and the words that reach them."""
    said = set(hits)
    named = [
        s
        for s in ds.semantic.series
        if s.asked_with
        and s.metric in ds.semantic.vaccination_coverage
        # The letter is part of the disease: "hepatitis a" never names the hepatitis B series by the bare word.
        and coverage.condition_hits(said, frozenset(coverage.words(s.condition)))
    ]
    if not named:
        return ""
    labels = "; ".join(dict.fromkeys(s.label for s in named))
    asks = dict.fromkeys(repr(_coverage_wording(registry, s.condition)) for s in named)
    return f"ask for {' or '.join(asks)}: it holds {labels}"


def _names_series(ds: Dataset, s: Series, want: str) -> bool:
    """Whether the words asked (normalised) name this series."""
    if _names_match(want, {s.condition, s.label}):
        return True
    # A gated series is also named by its disease words in any order beside one of its words ("COVID-19
    # mortality", "deaths from RSV" for "COVID-19 deaths", "RSV deaths"), compared whole, never as a part:
    # "RSV deaths" never names a combined series whose condition merely holds "RSV". The disease words may be
    # the condition's own label, one of the semantic model's condition_synonyms for it ("C. difficile SIR" for
    # CMS's "Clostridium Difficile (C.Diff)" SIR series), or one of the catalog's declared aliases. Like every
    # other alias route, any declared alias counts, whatever its review status (registry.ConditionAlias: quoted
    # from the codebook, or pending the maintainer).
    gate = _gate_words(s)
    rest = set(want.split()) - gate - ds.matching.connectors
    if not gate or not rest:
        return False
    # A synonym or alias is declared for the publisher's label; a gated series' condition is that label with a gate
    # word ("Clostridium Difficile (C.Diff) SIR"), so the two are compared without the gate words.
    core = set(norm_label(s.condition).split()) - gate - ds.matching.connectors
    declared = [(x.synonym, label) for x in ds.semantic.condition_synonyms for label in x.labels]
    declared += [(a.alias, a.label) for a in ds.entry.conditions.aliases]
    aliases = [
        name
        for name, label in declared
        if set(norm_label(label).split()) - gate - ds.matching.connectors == core
    ]
    aliases += _pinned_label(ds, s, core)
    return any(
        set(norm_label(text).split()) - gate - ds.matching.connectors == rest
        for text in (s.condition, *aliases)
    )


def _gate_open(ds: Dataset, s: Series, want: str, measure: str | None, source_id: str | None) -> bool:
    """Whether a question uses one of a series' asked_with words, in the condition or by the measure it asks for. One
    pinned to a source by source_id has chosen what it wants, so its gated series answer it too, but for _offered
    and a series that reads the source's days by week, which never sits beside the days unasked."""
    if source_id is None or ds.semantic.dimension(s.time_dimension).bucket:
        return asks_for(s, set(want.split()) | _measure_words(measure), ds.matching, want)
    return not _offered(ds, s, want, measure)


def _offered(ds: Dataset, s: Series, want: str, measure: str | None) -> bool:
    """Whether a pinned question is only told of this series (Series.offered_when_pinned): the source has another
    series of the measure asked, named exactly what was asked, or by the label a declared synonym asked for reads as
    ("group B strep" is the all-ages rate, not the infant onset ones beside it)."""
    if not s.offered_when_pinned:
        return False
    declared = ds.semantic.condition_synonyms
    asked = {want, *(norm_label(y) for x in declared if norm_label(x.synonym) == want for y in x.labels)}
    return norm_label(s.condition) not in asked and any(
        norm_label(x.condition) in asked and measure in (None, x.measure) for x in ds.semantic.series
    )


def _generic_labels(registry: Registry, ds: Dataset, condition: str) -> list[str]:
    """The catalog labels a question names, read through the generic series: as asked, else with the generic
    series' asked_with words taken out ("hepatitis B vaccination coverage" names the label "Hepatitis B"). A dataset
    that is one condition throughout reads its own named series' asked_with words the same way, so "Candidozyma
    auris resistance" names the label "Candida auris" through its declared synonym."""
    labels = catalogued_labels(registry, ds, condition)
    if labels:
        return labels
    words = [x for g in ds.semantic.generic_series for x in g.asked_with]
    if ds.entry.conditions.dimension is None:
        words += [x for s in ds.semantic.series for x in s.asked_with]
    gate = {w for x in words for w in norm_label(x).split()}
    core = " ".join(
        w for w in norm_label(condition).split() if w not in gate and w not in ds.matching.connectors
    )
    return catalogued_labels(registry, ds, core) if gate and core and core != norm_label(condition) else []


def gated_out(
    registry: Registry, condition: str, source_id: str | None = None, measure: str | None = None
) -> list[tuple[Dataset, Series]]:
    """Series the words name that answer only a question using one of their asked_with words (vaccination coverage
    named like a disease, a percent of deaths): left out of the answer, and named in it so the question can be
    asked again with the word. Never read here. Read as asked, then in the other declared forms of its words,
    as series_for reads them (#496)."""
    found: dict[tuple[str, str], tuple[Dataset, Series]] = {}
    for said_as in [condition, *coverage.other_spellings(norm_label(condition))]:
        for ds, s in _gated_out_as(registry, said_as, source_id, measure):
            found.setdefault((ds.id, s.label), (ds, s))
    return list(found.values())


def _gated_out_as(
    registry: Registry, condition: str, source_id: str | None, measure: str | None
) -> list[tuple[Dataset, Series]]:
    """gated_out for the words in one spelling."""
    condition = _as_vaccination(registry, condition)
    want = norm_label(condition)
    said = set(want.split())
    out: list[tuple[Dataset, Series]] = []
    if source_id is not None:  # a pinned source already answers with its other gated series
        ds = registry.get(source_id)
        return [
            (ds, s)
            for s in ds.semantic.series
            if _offered(ds, s, want, measure) and _names_series(ds, s, want)
        ]
    for ds in registry:
        for s in ds.semantic.series:
            if (
                s.asked_with
                and not asks_for(s, said, ds.matching, want)
                and not _asks_every_vaccine(registry, ds, s, condition)
                # Asked for vaccination in general, a series about one group of people is not offered either.
                and not (_one_group_only(registry, ds, s) and said <= set(registry.words.vaccination_words))
                and _names_match(want, {s.condition, s.label})
            ):
                out.append((ds, s))
        for label in catalogued_labels(registry, ds, condition):
            out += [
                (ds, s)
                for s in ds.condition_series(label)
                if s.asked_with
                and not asks_for(s, said, ds.matching, want)
                and not (_one_group_only(registry, ds, s) and said <= set(registry.words.vaccination_words))
            ]
    return out


def table_only_sources(registry: Registry, condition: str) -> list[str]:
    """Sources whose declarations name the condition but whose semantic model maps no series yet, so get_series
    can't read them and query_sql can: named so a question never misses them silently."""
    named = condition_names_by_source(registry, read_question(registry, condition))
    return [
        f"{ds.id} ({ds.entry.title}) also reports this, but has no series get_series can read yet: query_sql can "
        f"read its table, {ds.id}"
        for ds in registry
        if not ds.semantic.series and not ds.semantic.generic_series and named[ds.id]
    ]


def _is_code(condition: str) -> bool:
    """Whether a series' condition is a publisher's indicator code ("AMR_INFECT_MRSA"), never said to a doctor."""
    return re.search(r"_|^[A-Z]{9,}$", condition) is not None


def _beside(base: str, word: str) -> str:
    """base and word as one question, the word left off where base already says it."""
    return base if set(norm_label(word).split()) <= set(norm_label(base).split()) else f"{base} {word}"


def _says_twice(ask: str, name: str, connectors: Collection[str]) -> bool:
    """Whether ask holds a word more often than once and than the condition's own name does ("non-primary
    non-secondary" is a name; "deaths deaths" is not)."""
    named = Counter(norm_label(name).split())
    return any(
        n > max(1, named[w]) for w, n in Counter(norm_label(ask).split()).items() if w not in connectors
    )


def _pointer(
    registry: Registry, ds: Dataset, s: Series, condition: str, measure: str | None, source_id: str | None
) -> str | None:
    """The question that reaches a series left out for its words: the first of these that reads it and holds no
    indicator code and no word twice. A question that is only the series' own words ("homelessness") is asked
    beside the condition's name ("HIV homelessness"). None: no wording reaches it."""
    said = set(norm_label(condition).split())
    # The words to use: the condition asked plus the series' word, or, when the words asked are already its
    # word ("vaccination"), the series' own condition with it ("COVID-19 vaccination").
    words = set(norm_label(s.asked_with[0]).split())
    base, word = condition, s.asked_with[0]
    if words <= said:
        base = s.condition
    elif said <= _gate_words(s) | ds.matching.connectors:
        base = s.condition
        if any(set(norm_label(w).split()) <= said for w in s.asked_with):
            word = condition
    ask = _hint_wording(registry, ds, s, base, _beside(base, word), measure, source_id)
    # Its own name for a narrower group of the one asked for, and where a pinned source's gate word wouldn't
    # name it (an earlier edition's).
    unnamed = source_id is not None and not _names_series(ds, s, norm_label(ask))
    if s.offered_when_pinned and (words & said or unnamed):
        ask = s.condition
    named = s.label.split(" (")[0].split(", ")[0]
    for x in (ask, *(_beside(s.condition, w) for w in s.asked_with), s.condition, named, s.label):
        if (
            not _says_twice(x, s.condition, ds.matching.connectors)
            and not (_is_code(s.condition) and s.condition in x)
            and s in _series_named(registry, ds, _as_vaccination(registry, x), s.__eq__, measure, source_id)
            # One group's coverage is left out of a question that doesn't say vaccination (series_for).
            and (source_id or not _group_without_vaccination(registry, ds, s, norm_label(x)))
        ):
            return x
    return None


def gated_hints(
    registry: Registry, condition: str, source_id: str | None = None, measure: str | None = None
) -> list[str]:
    """The series left out because the question didn't use their words, each with the question to ask instead: one
    line for each question, so a source with many series under one word doesn't crowd out its others."""
    asks: dict[tuple[str, str], list[Series]] = {}
    for ds, s in gated_out(registry, condition, source_id, measure):
        if (ask := _pointer(registry, ds, s, condition, measure, source_id)) is not None:
            asks.setdefault((ds.id, ask), []).append(s)
    out = []
    for (sid, ask), series in asks.items():
        said_of = list(dict.fromkeys(f"{s.label} ({sid}, a {s.measure})" for s in series))
        more, it = (f" and {len(said_of) - 1} more", "them") if len(said_of) > 1 else ("", "it")
        out.append(f"{said_of[0]}{more}: ask for '{ask}' to see {it}")
    return out


def _coverage_asks(registry: Registry, condition: str, own_step: bool = False) -> list[str]:
    """The wording that reaches the vaccination coverage the words name without asking for it (#449): none where
    the answer has its own next step."""
    if own_step:
        return []
    worded = _coverage_wording(registry, condition)
    if any(
        s.asked_with and s.metric in ds.semantic.vaccination_coverage
        for ds, s in gated_out(registry, condition)
    ) and series_for(registry, worded):
        return [worded]
    return []


def _hint_wording(
    registry: Registry,
    ds: Dataset,
    s: Series,
    base: str,
    ask: str,
    measure: str | None,
    source_id: str | None,
) -> str:
    """A vaccination coverage series is asked as "<vaccine> vaccination coverage" where those words name it."""
    if s.metric not in ds.semantic.vaccination_coverage:
        return ask
    worded = _coverage_wording(registry, base)
    return worded if _names(registry, ds, s, worded, worded, measure, source_id) else ask


def _vaccination_step(asks: Sequence[str], otherwise: str | None) -> str | None:
    """The next step for a vaccine named without asking for its coverage (_coverage_asks), else `otherwise`."""
    if asks:
        return f"For the percent of people vaccinated, ask for {' or '.join(map(repr, asks))}."
    return otherwise


def offered_note(hints: Sequence[str], source_id: str | None) -> list[str]:
    """The note that names what else is served for the condition. A question for one source hears of everything that
    source holds; one for all of them, of the first few and how many more there are."""
    if not hints:
        return []
    shown = hints if source_id else hints[:6]
    more = (
        f" and {len(hints) - len(shown)} more (ask with one source's source_id)"
        if hints[len(shown) :]
        else ""
    )
    return ["Also served, and shown only when asked for by name: " + "; ".join(shown) + more + "."]


def meaning_notes(
    registry: Registry, condition: str, answered: Sequence[tuple[Dataset, Series]]
) -> list[str]:
    """What each answered figure is and is not, from its measure column's measureMeaning in the contract, read
    first. A gated series reached without its words (a bare disease name with source_id) also gets a next step to
    the sources that count the condition's cases, found in the catalog."""
    said = set(norm_label(condition).split())
    out: list[str] = []
    # A source with a count of cases of the condition does count them, whatever measure this question asked for.
    counts_cases = {
        ds.id
        for ds, s in answered
        if any(x.measure == "cases" and x.condition == s.condition for x in (s, *ds.semantic.series))
    }
    for ds, s in answered:
        if (m := ds.meaning(s)) is not None:
            out += [f"{ds.id}: what this figure is: {m[0]}", f"{ds.id}: what it is not: {m[1]}"]
        asked = norm_label(condition)
        if s.asked_with and not asks_for(s, said, ds.matching, asked) and ds.id not in counts_cases:
            out.append(case_count_pointer(registry, ds, condition))
    return list(dict.fromkeys(out))


def _names_elsewhere(registry: Registry, ds: Dataset, condition: str) -> list[str]:
    """The words asked, and the names source ds's catalog entry declares for the same label (a condition synonym its
    semantic model declares, in dim_condition: "COVID-19" for "SARS-CoV-2"), as other sources may know it by."""
    dim = registry.conditions
    names = [condition, *dim.exact(ds.id, condition)[0]]
    keys = {spelling_key(x) for x in names}
    names += [
        n.name for n in dim.of(ds.id) if n.name_kind != dim.label_kind and spelling_key(n.label) in keys
    ]
    return list(dict.fromkeys(names))


# From the smallest area to the largest: a decline names the source closest to the place asked first.
_CLOSEST_FIRST = ("city", "county", "state", "nation")


def _area_distance(ds: Dataset, s: Series, locations: Sequence[str]) -> int:
    """How far a series' area is from the places asked, from declarations only: 0 when it names one of them."""
    if s.location_dimension is None:
        return 0 if not elsewhere(s, locations) else len(_CLOSEST_FIRST) + 1
    if ds.contract.column(ds.semantic.dimension(s.location_dimension).column).enum:
        return 0 if may_hold_places(ds, s, locations) else len(_CLOSEST_FIRST) + 1
    levels = [i for i, level in enumerate(_CLOSEST_FIRST, 1) if level in ds.entry.geography]
    return min(levels, default=len(_CLOSEST_FIRST) + 1)


def _closest(found: Iterable[tuple[Dataset, Series]], locations: Sequence[str]) -> list[str]:
    """Series as a decline names them, the ones closest to the places asked first, each with its areas."""
    near = sorted(found, key=lambda x: _area_distance(x[0], x[1], locations)) if locations else found
    return list(
        dict.fromkeys(
            f"{s.label} ({ds.id}, {s.measure}, by {_geography_words(ds.entry.geography)})" for ds, s in near
        )
    )


def _reads_group(registry: Registry, ds: Dataset, s: Series, kind: str, text: str) -> bool:
    """Whether series s could answer for this group: it splits by this kind, or is a group's own figure. One that is
    only ever one group's figure (own_groups) counts only when it is the group asked."""
    own = _own_group(ds, s, kind)
    if own is None or not own[0].own_groups:
        return own is not None or _split_by(ds, s, kind) is not None
    return bool(_label_keys(registry, kind, *own) & _subgroup_keys(registry, kind, text))


def _found_elsewhere(
    registry: Registry,
    condition: str,
    source_id: str,
    locations: Sequence[str],
    *,
    measure: str | None = None,
    years: tuple[int | None, int | None] = (None, None),
    groups: Mapping[str, Any] | None = None,
) -> list[tuple[str, Dataset, Series]]:
    """What the other sources here have for a question the one source it named can't answer: the same condition, in
    the measure, years and kinds of subgroup asked, closest to the place first, each with the name that reaches it."""
    ds, asked = registry.get(source_id), dict(groups or {})
    found = [
        (n, d, s)
        for n in _names_elsewhere(registry, ds, condition)
        for d, s in series_for(registry, n, measure)
        if d.id != ds.id
        and _years_overlap(d, *years)
        and all(_reads_group(registry, d, s, k, str(v)) for k, v in asked.items())
    ]
    return sorted(found, key=lambda x: _area_distance(x[1], x[2], locations)) if locations else found


def other_sources(
    registry: Registry, condition: str, source_id: str | None, locations: Sequence[str], **ask: Any
) -> list[str]:
    """_found_elsewhere as a decline lists it. Empty when the question named no source: every one was looked at."""
    if source_id is None:
        return []
    found = _found_elsewhere(registry, condition, source_id, locations, **ask)
    return _closest([(d, s) for _, d, s in found], locations)[:6]


def _elsewhere_or_left_out(
    registry: Registry, condition: str, source_id: str | None, locations: Sequence[str], **ask: Any
) -> list[str]:
    """What a question that matched no row is pointed to: other_sources, else the series left out for its words."""
    return (
        other_sources(registry, condition, source_id, locations, **ask)
        or gated_hints(registry, condition, source_id, ask.get("measure"))[:6]
    )


def _split_by(ds: Dataset, s: Series, kind: str) -> Breakdown | None:
    """The breakdown that splits series s by this kind of subgroup (sex, age group, race and ethnicity), if any."""
    return next((b for b in ds.semantic.breakdowns if b.by == kind and b.applies_to(s)), None)


def case_count_pointer(registry: Registry, ds: Dataset, condition: str) -> str:
    """Where the condition's case counts are, when the pinned source ds has none: every other source whose
    ungated series name the words asked, or another name for them (_names_elsewhere). Counts of cases first; else the other measures, each named for what it is. No source is named in code."""
    names = _names_elsewhere(registry, ds, condition)
    others = [(n, d, s) for n in names for d, s in series_for(registry, n) if d.id != ds.id]
    cases = [(n, d) for n, d, s in others if s.measure == "cases"]
    if cases:
        # The name that reaches them, and one entry per source by its catalog title (many series, one name).
        said = " or ".join(f"'{n}'" for n in dict.fromkeys(n for n, _ in cases))
        sources = list(dict.fromkeys(f"{d.entry.title} ({d.id})" for _, d in cases))
        return (
            f"{ds.id} counts no cases. What to do next: For counts of cases, ask get_series for {said} without "
            "source_id, or with one of these sources: " + "; ".join(sources[:8]) + "."
        )
    other = list(dict.fromkeys(f"{s.label} ({d.id}, {s.measure})" for _, d, s in others))
    if other:
        return (
            f"No source here counts {condition.strip()} cases. What to do next: Ask for one of these, which report "
            "it as another measure, named for what each is: " + "; ".join(other[:6]) + "."
        )
    return (
        f"No other source here reports {condition.strip()}. What to do next: Open describe_dataset on {ds.id} for "
        "more about what it holds."
    )


def _gate_words(s: Series) -> set[str]:
    return {x for w in s.asked_with for x in norm_label(w).split()}


def asks_for(s: Series, said: set[str], matching: ConditionMatching, want: str = "") -> bool:
    """Whether a question (its normalised words) may get series s: always for a series with no asked_with words;
    else only when the question uses one of them whole and also names something beyond them, so a bare
    "vaccination" or "deaths" question never gets every gated series."""
    if not s.asked_with or _is_bare_label(s, want, matching):
        return True
    uses = any(set(norm_label(w).split()) <= said for w in s.asked_with if w not in s.never_alone)
    return (uses or _narrowed(s, said)) and bool(said - _gate_words(s) - matching.connectors)


def _is_bare_label(s: Series, want: str, matching: ConditionMatching) -> bool:
    """Whether the normalised words asked are the series' label and nothing else, where the series declares that
    enough (bare_label_asks). The words are compared in order, so "BA.1" never opens "BA.1.1"."""
    if s.bare_label_asks is None or s.condition in s.bare_label_asks:
        return False
    said, label = (
        [w for w in x.split() if w not in matching.connectors] for x in (want, norm_label(s.condition))
    )
    return said == label


def _with_label_word(registry: Registry, question: str) -> str:
    """The question, with the asked_with word it means added when it is one series' label and nothing else: "XFG"
    asks what "XFG variant" asks, as get_series reads it."""
    want = norm_label(question)
    word = next(
        (
            s.asked_with[0]
            for ds in registry
            for label in catalogued_labels(registry, ds, question)
            for s in ds.condition_series(label)
            if _is_bare_label(s, want, ds.matching)
        ),
        "",
    )
    return f"{question} {word}" if word else question


def _narrowed(s: Series, said: set[str]) -> bool:
    """A never_alone word (a drug's name) opens a series only beside its condition's own name: its last, most
    specific word ("auris")."""
    named = bool(s.never_alone) and norm_label(s.condition).split()[-1] in said
    return named and any(set(norm_label(w).split()) <= said for w in s.never_alone)


def _names_match(want: str, names: set[str]) -> bool:
    """Whether the normalised words `want` are one of the names, or appear in one as whole words."""
    return bool(want) and any(f" {want} " in f" {norm_label(n)} " for n in names)


_STAGES = {"acute", "chronic", "perinatal"}


def _only_negated(name_words: str, words: set[str]) -> bool:
    """Whether a name is of what the words leave out: "HIV-negative" does not name HIV, and an acute infection is
    not the chronic or perinatal one asked for, nor a chronic one the acute one. A question naming both keeps both."""
    said = name_words.split()
    asked, held = words & _STAGES, set(said) & _STAGES
    if asked and held and not asked & held:
        return True
    for word in words - {"negative"}:
        after = [said[i + 1] if i + 1 < len(said) else "" for i, w in enumerate(said) if w == word]
        if after and "negative" not in words and all(x == "negative" for x in after):
            return True
    return False


def _type_letters(want: str, general: set[str]) -> set[str]:
    """A single letter right after a specific word is a type, never filler: the "a" of "hepatitis a"."""
    said = want.split()
    return {b for a, b in zip(said, said[1:], strict=False) if len(b) == 1 and a not in general}


def catalogued_labels(registry: Registry, ds: Dataset, condition: str) -> list[str]:
    """The source's labels the words name, each a separate series, looked up in dim_condition (conditions.py):
    every spelling the publisher uses of the label asked for, or the labels of a synonym its semantic model
    declares; else, for text long enough that includes a specific word (not only declared general words like
    "acute" or "virus"), the labels holding those words whole as a phrase, then the labels or synonyms holding
    every word asked in any order ("primary and secondary syphilis" for "Syphilis, Primary and secondary"; "acute
    hepatitis B" for the acute labels only), else every specific word ("hepatitis B virus" for every hepatitis B
    label)."""
    dim = registry.conditions
    exact, _ = dim.exact(ds.id, condition)
    if exact:
        return exact
    want = norm_label(condition)
    words = _specific_words(want, ds.matching)
    if len(want) < ds.matching.min_phrase_length or not words:
        return []
    own = [n for n in dim.of(ds.id) if n.name_kind == dim.label_kind]
    asked = set(want.split())
    phrase = [
        n.label for n in own if f" {want} " in f" {n.name_words} " and not _only_negated(n.name_words, asked)
    ]
    if phrase:
        return phrase
    every = asked - ds.matching.connectors
    words |= _type_letters(want, set(ds.matching.general_words))
    names = [n for n in dim.of(ds.id) if not _only_negated(n.name_words, asked)]
    hits = {n.label for n in names if every <= set(n.name_words.split())} or {
        n.label for n in names if words <= set(n.name_words.split())
    }
    return [n.label for n in own if n.label in hits and not _other_letter(want, n.name_words)]


def _other_letter(want: str, name: str) -> bool:
    """Whether the words asked say one letter after a word ("group A", "hepatitis B") and the name says another
    letter there and not that one ("group B"): a different organism, never a looser match of the same words."""
    asked, named = want.split(), name.split()
    said = set(zip(asked, asked[1:], strict=False))
    held = set(zip(named, named[1:], strict=False))
    return any(
        len(letter) == 1 and (word, letter) not in held and any(w == word and len(x) == 1 for w, x in held)
        for word, letter in said
    )


def sources(datasets: Iterable[Dataset]) -> list[Dataset]:
    """Each source once, in the order first met (a Dataset is compared by its id)."""
    seen: dict[str, Dataset] = {}
    for ds in datasets:
        seen.setdefault(ds.id, ds)
    return list(seen.values())


def _synonyms_read(
    registry: Registry, condition: str, datasets: Sequence[Dataset]
) -> Iterator[tuple[Dataset, list[str], Name]]:
    """Each source that read the words through a declared synonym: the labels they were read as and its row."""
    for ds in sources(datasets):
        labels, syn = registry.conditions.exact(ds.id, condition)
        if (
            not labels
        ):  # the words are no name as they stand: a gated series' name beside one of its gate words
            labels, syn = _gated_synonym(registry, ds, condition)
        if (
            syn is not None and syn.note is not None
        ):  # a catalog alias reads as the label itself, with no note
            yield ds, labels, syn


def _gated_synonym(registry: Registry, ds: Dataset, condition: str) -> tuple[list[str], Name | None]:
    """``ConditionDim.exact`` with the gate words of the gated series the words name left out of both sides ("C.
    difficile SIR" reads the synonym "C. difficile"), compared as _names_series compares them: the labels and the
    synonym's row. As in _names_series_of_ages, the age words are left out when the rest names it ("adult Td or Tdap
    vaccination")."""
    named = [s for s in ds.semantic.series if _names_series_of_ages(registry, ds, s, condition)]
    gate = {w for s in named for w in _gate_words(s)}
    if not gate:
        return [], None
    dim = registry.conditions
    rows: list[Name] = []
    for words in (norm_label(condition), _without_age_words(condition, _age_group_words(registry))):
        rest = set(words.split()) - gate - ds.matching.connectors
        if rest and not rows:
            rows = [
                n for n in dim.of(ds.id) if set(n.name_words.split()) - gate - ds.matching.connectors == rest
            ]
    if any(n.name_kind == dim.label_kind for n in rows):  # the publisher's own label needs no synonym
        return [], None
    noted = next((n for n in rows if n.note is not None), None)
    return list(dict.fromkeys(n.label for n in rows)), noted


def synonym_notes_in(notes: Iterable[str], condition: str) -> list[str]:
    """The notes among these that synonym_notes wrote for the words asked, for an answer that carries another's."""
    return [n for n in notes if f": '{condition}' is read as " in n]


def synonym_notes(registry: Registry, condition: str, datasets: Sequence[Dataset]) -> list[str]:
    """For each source that read the words through a declared synonym (dim_condition): which of its labels they
    were read as, why (the declaration's note), and the publisher's own words with the page they are on."""
    notes = []
    for ds, labels, syn in _synonyms_read(registry, condition, datasets):
        shown = "; ".join(f"'{x}'" for x in labels)
        notes.append(
            f"{ds.id}: '{condition}' is read as {ds.entry.agency}'s label {shown}. {syn.note} "
            f"(Source for how the name is read: '{syn.quote}', {syn.source}.)"
        )
    return notes


def named_advice_notes(
    registry: Registry,
    engine: Engine,
    condition: str,
    reads: Sequence[Read],
    uses: Collection[AdviceUse],
    *,
    shown: Sequence[Dataset] = (),
    **kw: Any,
) -> list[str]:
    """What an answer built on these reads says about them: how each of their sources, and of any other it
    shows, read the words asked, where that was through a declared synonym (synonym_notes), then
    advice_notes, which leaves out a constraint such a note already says."""
    named = sources([*(r.ds for r in reads), *shown])
    told = {(ds.id, syn.name_key) for ds, _, syn in _synonyms_read(registry, condition, named)}
    return [
        *synonym_notes(registry, condition, named),
        *advice_notes(engine, reads, uses, synonyms_told=told, **kw),
    ]


def linked_labels(registry: Registry, ds: Dataset, labels: Sequence[str]) -> list[str]:
    """Labels dim_condition_link links to these (the same condition under another label in other years), not
    already among them, in catalog order."""
    dim = registry.conditions
    linked = {
        x for label in labels for link in dim.links_of(ds.id, label) for x in (link.earlier, link.later)
    }
    return [x for x in dim.labels(ds.id) if x in linked and x not in labels]


def with_linked(
    registry: Registry, matches: list[tuple[Dataset, Series]], measure: str | None
) -> list[tuple[Dataset, Series]]:
    """The matched series plus, for each source, the series of labels dim_condition_link links to them across
    years, each kept as its own series so both are shown apart."""
    out = list(matches)
    for ds in sources(ds for ds, _ in matches):
        shown = [s for d, s in matches if d.id == ds.id]
        kinds = {(s.metric, s.measure) for s in shown}
        for label in linked_labels(registry, ds, [s.condition for s in shown]):
            out += [
                (ds, s)
                for s in ds.condition_series(label)
                if (s.metric, s.measure) in kinds and s.is_of(measure)
            ]
    return out


def link_notes(registry: Registry, ds: Dataset, labels: Sequence[str]) -> list[str]:
    """One note per earlier label linked to the labels shown: what the publisher's evidence says, and whether the
    years may be read as one series (same_series) or must stay apart (related_not_same)."""
    dim = registry.conditions
    links = {
        (x.earlier, x.relation, x.evidence, x.quote, x.note): None
        for label in labels
        for x in dim.links_of(ds.id, label)
    }
    out = []
    for earlier, relation, evidence, quote, note in sorted(links):
        later = "; ".join(f"'{x.later}'" for x in dim.links_of(ds.id, earlier) if x.earlier == earlier)
        how = (
            "the publisher's text says it is the same series, so its years continue the earlier label's"
            if relation == dim.same_series
            else "related, not the same: both are shown apart and never joined or added"
        )
        out.append(
            f"{ds.id}: '{earlier}' was followed by {later} ({how}). {note} (Source: '{quote}', {evidence}.)"
        )
    return out


def spelling_notes(labels: Sequence[str]) -> list[str]:
    """A note for each condition the publisher spells more than one way (e.g. in different years): the spellings
    are shown as separate rows, never merged, until a maintainer declares them one condition (hard rule 1)."""
    groups: dict[str, list[str]] = {}
    for x in dict.fromkeys(labels):
        groups.setdefault(spelling_key(x), []).append(x)
    return [
        f"The publisher spells this condition {len(g)} ways ({'; '.join(repr(x) for x in g)}), often in "
        "different years. Each spelling is shown as its own rows and never added to the other: in a year where "
        "both have rows they may count the same cases twice."
        for g in groups.values()
        if len(g) > 1
    ]


def _all_labels(registry: Registry, source_id: str | None = None) -> dict[str, str]:
    """Every condition label served here (catalog vocabulary and named series), normalised -> as published; with
    source_id, only that source's."""
    out: dict[str, str] = {}
    for ds in registry:
        if source_id and ds.id != source_id:
            continue
        for x in [*ds.condition_labels, *(s.label for s in ds.semantic.series)]:
            out.setdefault(norm_label(x), x)
    return out


def _matching(registry: Registry) -> ConditionMatching:
    """The one condition-matching declaration every dataset of a registry shares."""
    return next((ds.matching for ds in registry), ConditionMatching())


def edits(a: str, b: str, limit: int) -> int:
    """Letters added, dropped, changed, or two side by side swapped to turn a into b (optimal string alignment
    distance), counted up to limit + 1."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = a[i - 1] != b[j - 1]
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return min(prev[len(b)], limit + 1)


@functools.lru_cache(maxsize=1 << 12)
def _near_words(known: frozenset[str], word: str, limit: int) -> tuple[str, ...]:
    """The known words within `limit` edits of `word`."""
    return tuple(
        sorted(k for k in known if abs(len(k) - len(word)) <= limit and edits(word, k, limit) <= limit)
    )


def near_spellings(registry: Registry, condition: str, source_id: str | None = None) -> list[str]:
    """The labels the words would name if a misspelt word were spelt as a known one: every word of the labels and
    declared synonyms within the declared number of edits is tried, so a word close to two diseases ('rubeolla':
    rubeola, measles; rubella) offers both and never picks one. Labels are returned for the clinician to choose;
    nothing is read on a guess. With source_id, only that source's labels are offered."""
    matching = _matching(registry)
    known = registry.conditions.words
    options: list[list[str]] = []
    changed = False
    for word in norm_label(condition).split():
        limit = matching.max_edits(word)
        if word in known or word in matching.general or word in matching.connectors or limit == 0:
            options.append([word])
            continue
        near = _near_words(known, word, limit)
        changed |= bool(near)
        options.append(list(near) or [word])
    if not changed:
        return []
    phrases = [""]
    for opts in options:
        phrases = [f"{p} {o}".strip() for p in phrases for o in opts]
    out: list[str] = []
    for phrase in phrases:
        for ds in registry:
            if source_id and ds.id != source_id:
                continue
            out += catalogued_labels(registry, ds, phrase)
    return list(dict.fromkeys(out))


def _served_as_other(
    registry: Registry,
    condition: str,
    fmt: Fmt,
    what: str,
    source_id: str | None,
    places: Sequence[str],
    year: int | None,
    served: Sequence[tuple[Dataset, Series]],
) -> Out:
    """The condition is held, but not as the kind of figure asked for: name the kinds held, and the other sources
    here that do have the kind asked for."""
    figures = sorted({s.measure for _, s in served})
    others = other_sources(registry, condition, source_id, places, measure=what)
    step = f"Use get_series with measure={' or '.join(map(repr, figures))} to read the figures as the publisher gives them."
    if others:
        step = "Ask again with one of the sources listed below as source_id. " + step
    return message(
        f"'{condition}' is served {f'by {source_id}' if source_id else 'here'}, but as {' and '.join(figures)} "
        f"figures, not as {what}." + (f" Other sources here do have {what}, listed below." if others else ""),
        fmt,
        refused="served_as_other_measure",
        next_step=step,
        nearest_served=_closest(served, places)[:8],
        served_elsewhere=others,
        outside_registry=_gbd_causes_named(registry, condition, places, year),
    )


# An age group written into a condition ("adults 65 and older", "65+"): the lowest age asked.
_AGE_IN_CONDITION = re.compile(
    r"\s*(?:\b(?:in|among|for)\s+)?(?:\b(?:adults?|people|persons)\s+)?(?:\b(?:aged?|ages)\s+)?"
    r"(?:\b(\d+)\s*(?:\+|(?:years?\s*)?(?:and|or)\s+(?:older|over|above))|(?:≥|>=)\s*(\d+))(?:\s*years?)?(?:\s+old)?",
    re.I,
)


def _age_in_condition(registry: Registry, condition: str, source_id: str | None) -> tuple[str, str] | None:
    """(the condition without its age words, the age group they ask), when the rest names series here."""
    m = _AGE_IN_CONDITION.search(condition)
    if m is None:
        return None
    bare = (condition[: m.start()] + condition[m.end() :]).strip()
    if not bare or not series_for(registry, bare, source_id=source_id):
        return None
    return bare, f"{m.group(1) or m.group(2)}+"


def _age_step(registry: Registry, condition: str, source_id: str | None, otherwise: str | None) -> str | None:
    """The next step for an age written into the condition, else `otherwise`."""
    if aged := _age_in_condition(registry, condition, source_id):
        bare, ages = aged
        return (
            f"Ask get_series for '{bare}' with age_group '{ages}': it shows each source's figures for that group, or "
            "names the age groups it holds instead."
        )
    return otherwise


def _left_out_hints(registry: Registry, condition: str, source_id: str | None) -> list[str]:
    """For a label the words name that its source's templates all leave out (except_labels), the source's own
    series of that label, each named with what to ask: said first, so word overlap never crowds them out."""
    out: list[str] = []
    for ds in registry:
        if not ds.semantic.generic_series or (source_id and ds.id != source_id):
            continue
        for label in _generic_labels_asking(registry, ds, condition):
            own = [s.label for s in ds.semantic.series if s.condition == label]
            if own and not ds.condition_series(label):
                said = " and ".join(f"{x} ({ds.id})" for x in dict.fromkeys(own))
                out.append(f"{said}: ask for '{label}'")
    return out


def unknown_condition(
    registry: Registry,
    condition: str,
    fmt: Fmt,
    what: str = "",
    source_id: str | None = None,
    *,
    places: Sequence[str] = (),
    year: int | None = None,
    gbd_fallback: bool = False,
    needed: Callable[[Dataset, Series], bool] | None = None,
) -> Out:
    """No source serves these words (as `what`, when a tool needs one kind of figure): say so, with what is served
    under these words as other figures, the labels a misspelt word would name (did_you_mean, every one when they
    are several, never the words asked back), labels sharing a specific word, most shared words first
    (nearest_served), series that answer only a question using their words, and, when the words name a GBD cause
    or ask for a modelled measure, the IHME GBD connector call (outside_registry). GBD is never fetched. With
    source_id, only that source is searched and suggested: the source asked for is honoured, never swapped for
    another. `needed` tells the series of the kind the tool needs, which are never listed as served "as other
    figures"."""
    modelled = read_question(registry, condition).modelled
    if modelled:
        return gbd_handoff(registry, condition, places, year, modelled, fmt)
    matching = _matching(registry)
    want = norm_label(condition)
    if what:
        served = [
            (ds, s)
            for kind in ("plain", "weekly")
            for ds, s in series_for(registry, condition, source_id=source_id, kind=kind)
            if needed is None or not needed(ds, s)
        ]
        if served:
            return _served_as_other(registry, condition, fmt, what, source_id, places, year, served)
    labels = _all_labels(registry, source_id)
    did_you_mean = [x for x in near_spellings(registry, condition, source_id) if norm_label(x) != want]
    # Only a label sharing a specific word (the pathogen or disease, never "virus" or "infection") is offered.
    words = {w for w in _specific_words(want, matching) if len(w) >= matching.nearest_min_word_length}
    shared = {v: len(words & set(k.split())) for k, v in labels.items()}
    nearest = sorted(
        (v for v, n in shared.items() if n and v not in did_you_mean), key=lambda v: (-shared[v], v)
    )
    who = f"{source_id} doesn't report" if source_id else "No loaded source reports"
    near = [
        *_left_out_hints(registry, condition, source_id),
        *gated_hints(registry, condition, source_id),
        *table_only_sources(registry, condition),
        *nearest[: matching.nearest_max_labels],
    ]
    # A decline for one source checks the whole catalog first: other sources that report the words are named.
    elsewhere = (
        list(dict.fromkeys(f"{s.label} ({ds.id})" for ds, s in series_for(registry, condition)))[:8]
        if source_id
        else []
    )
    if source_id:
        step: str | None = (
            "Ask again without source_id to get the other sources that report it, listed below."
            if elsewhere
            else f"Use describe_dataset on {source_id} to see the conditions it reports, then ask again with one "
            "of them, or ask without source_id."
        )
    elif near and not did_you_mean:
        step = (
            "Use one of the nearest names listed below (each says how to word it), or open describe_dataset for a "
            "source search_datasets lists and use one of its condition labels."
        )
    else:
        step = None
    # A vaccine named without asking for its coverage, unless the answer has its own next step (one source was
    # asked, a spelling is offered, or one kind of figure is needed).
    asks = _coverage_asks(registry, condition, bool(source_id or did_you_mean or what))
    step = _vaccination_step(asks, step)
    step = _age_step(registry, condition, source_id, step)
    return message(
        _declined(who, condition, what, bool(elsewhere), bool(asks)),
        fmt,
        refused="unknown_condition",
        next_step=step,
        did_you_mean=did_you_mean,
        nearest_served=near,
        served_elsewhere=elsewhere,
        outside_registry=_gbd_causes_named(registry, condition, places, year)
        or (gbd_burden_calls(registry, condition, places, year, "incidence") if gbd_fallback else []),
    )


def _declined(who: str, condition: str, what: str, elsewhere: bool, asks: bool) -> str:
    """The first line of an unknown condition's answer."""
    if asks:
        return f"'{condition}' alone doesn't say which figure you want."
    as_what = f" as {what}" if what else ""
    tail = ", but other sources here do, listed below." if elsewhere else "."
    return f"{who} '{condition}'{as_what}{tail}"


def _gbd_places(places: Sequence[str]) -> list[str]:
    """Places as the IHME GBD connector names them: a US state or the nation by its GBD name, others as asked."""
    return list(dict.fromkeys(p.name if (p := geo.place(x)) else _state_of(x) or x for x in places))


def _state_of(place: str) -> str | None:
    """The US state a county or city is in ("Detroit", "Travis County, Texas", "Orange County (CA)"), or None."""
    if geo.place(place) is not None:
        return None
    key = geo.key_for(re.sub(r"\s*\((\w\w)\)$", r", \1", place)) or ""
    return geo.name_of(key[:5]) if key.startswith("US-") else None


def _states_for_gbd(places: Sequence[str]) -> list[str]:
    """Why a GBD call names a state when a county or city was asked for."""
    inside = [f"{x} is in {st}" for x in places if (st := _state_of(x))]
    if not inside:
        return []
    return [
        f"GBD's US estimates go no lower than the state, and {_listed(inside)}: the GBD call is for the state, the "
        "nearest place GBD has, so read it as background to the local figures."
    ]


def _gbd_call_places(places: Sequence[str]) -> list[str]:
    """The places a GBD call may name: a recognised US place, country or WHO region, or the world. A town or any
    other word written where a place goes is never sent."""
    return [p for p in _gbd_places(places) if p == "Global" or geo.place(p) or geo.country_code(p)]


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
                gbd_call(c, p, _gbd_call_places(places), None, year, measure)
                if p
                else _burden_call(c, places, year, measure)
                for c, p in crosswalk
            )
        )
    causes = _gbd_cause_names(registry, topic)
    if not causes and (why := no_gbd_cause(registry, topic)):
        return why  # a catalog entry records that GBD has no cause for it: no call is made up
    if not causes:
        # No catalog crosswalk names a GBD cause for these words: each recognised name is passed as it is, and said
        # so, so no GBD cause name is ever made up here.
        names = _recognised(registry, topic, terms=False)
        return [
            f"No GBD cause is mapped here for '{n}'; this call passes that name, which the IHME GBD connector "
            f"matches to its own cause names: " + _burden_call(n, places, year, measure)
            for n in names
        ] or [NO_GBD_NAME]
    return [_burden_call(c, places, year, measure) for c in causes]


NO_GBD_NAME = (
    "No IHME GBD call is filled in, because no disease or organism name was recognised: look up the disease or "
    "organism you mean in the IHME GBD connector, without patient details."
)


def no_gbd_cause(registry: Registry, topic: str) -> list[str]:
    """Why GBD has no cause for these words, as the catalog entries of the sources reporting them record it
    (gbd.no_cause); [] when no entry records one. A no_cause often speaks of a source's measure ("vaccination
    coverage is not a GBD measure"), not of the condition, so it counts only when every source reporting the words
    records one and no catalog crosswalk maps them to a GBD cause: COVID-19 deaths still get their GBD call. A
    source with a crosswalk of its own that maps none of these words (a multi-condition table such as NNDSS's
    annual Table 2, which crosswalks other conditions) says nothing about them, so it is left out of that count."""
    want = coverage.question_words(topic) - coverage.GENERIC_WORDS - _matching(registry).general
    if not want or _gbd_crosswalk_named(registry, topic) or _gbd_cause_names(registry, topic):
        return []
    reporting = [
        ds
        for ds in registry
        if coverage.condition_hits(want, coverage.declared_coverage(ds).condition_words)
        and (ds.entry.gbd.no_cause or not ds.entry.gbd.causes)
    ]
    if not reporting or not all(ds.entry.gbd.no_cause for ds in reporting):
        return []
    ds = reporting[0]
    return [
        f"No IHME GBD call for '{' and '.join(_recognised(registry, topic)) or 'this'}': {ds.entry.gbd.no_cause} (recorded in {ds.id}'s catalog "
        "entry). The observed rows here are the figures there are."
    ]


def _top_causes_call(places: Sequence[str], year: int | None, measure: str) -> str:
    """The IHME GBD connector's ranking of causes, for the first place asked (Global when none)."""
    gbd = _gbd_call_places(places)
    end = min(year or GBD_LAST_YEAR, GBD_LAST_YEAR)
    return next_steps.gbd_top_causes(gbd[0] if gbd else None, end, measure).call + _year_capped(year)


def _burden_call(cause: str, places: Sequence[str], year: int | None, measure: str) -> str:
    end = min(year or GBD_LAST_YEAR, GBD_LAST_YEAR)
    return next_steps.gbd_burden(cause, _gbd_call_places(places), end, measure).call + _year_capped(year)


def _year_capped(year: int | None) -> str:
    """What follows a GBD call cut to GBD's last year, so it is never read as the year asked (#915)."""
    if year is None or year <= GBD_LAST_YEAR:
        return ""
    return f" (GBD's estimates end in {GBD_LAST_YEAR}, so this call is for {GBD_LAST_YEAR}, not {year})"


def _year_asked(year_start: int | None, year_end: int | None) -> int | None:
    """The year a hand-off is for: the last one asked, else the first."""
    return year_end or year_start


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
    by_source = condition_names_by_source(registry, read_question(registry, text))
    out: list[tuple[str, str | None]] = []
    for ds in registry:
        named = {norm_label(t) for t in by_source[ds.id]}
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
            if (cw := _term_words(c.cause, _general_stems(ds.matching))) and cw <= said
        }
    )


def _gbd_causes_named(
    registry: Registry, text: str, places: Sequence[str] = (), year: int | None = None
) -> list[str]:
    """Where modelled burden for the GBD causes the words name lives, with the IHME GBD connector call to run.
    Only the name and the call are given; this server never fetches GBD."""
    # The cause named is asked for itself: going back through the crosswalks would turn "lower respiratory
    # infections" into one call per pathogen under it, and never the cause's own.
    return [
        f"For modelled burden of {c} (GBD cause '{c}'), ask the IHME GBD connector: "
        + _burden_call(c, places, year, "incidence")
        for c in _gbd_cause_names(registry, text)
    ]


# ------------------------------------------------------------------------------------------ catalog tools


# list_sources answers "what is loaded?" for the whole catalog, so each source is one short row of what a clinician
# needs to choose one (#780): a short list is the better answer, and no length is enforced. Its address, fetch time,
# where its data is served from, first raw file's sha256 and version stay on the row (hard rule 8); the licences
# are named once in the notes.
# get_provenance gives every file, its sha256 and how to cite the source; describe_dataset its conditions, columns
# and caveats.
LIST_SOURCES_COLUMNS = [
    "source_id", "title", "agency", "years", "geography", "updated", "retrieved_at",
    "source_url",
    "data_from", "audit_raw_sha256", "audit_snapshot_id", "audit_contract_version",
]  # fmt: skip


def _retrieved_at(engine: Engine | None, ds: Dataset) -> str:
    """When the source was fetched, to the second, as every result's retrieved_at gives it (hard rule 8)."""
    if engine is None:
        return ""
    m = engine.held_manifest(ds.id)
    return _dated(m, str(m.retrieved_at)[:19]) if m else "not fetched yet"


def _audit_short(ds: Dataset, engine: Engine | None) -> tuple[str, str, str]:
    """Hard rule 8 on one short row: the first raw file's sha256 (with how many more get_provenance lists), the
    snapshot id and the contract version."""
    m = None
    if engine is not None:
        m = engine.held_manifest(ds.id)
    if m is None:
        return "not fetched yet", "not fetched yet", ds.contract.version
    hashes = list(m.raw_sha256 or [])
    sha = (hashes[0] + (f" (+{len(hashes) - 1} more)" if len(hashes) > 1 else "")) if hashes else _no_hash(m)
    return sha, m.snapshot_id, m.contract_version


def _licence_notes(listed: Sequence[Dataset]) -> list[str]:
    """The licences, once each with the sources under it, in name order. A licence that forbids a copy always names
    its sources and carries its terms' address, since those terms show with every result (hard rule 10). Only the
    most common licence that allows a copy (ties broken by name) is named last, for every source not named above."""
    by: dict[str, list[str]] = {}
    copyable: set[str] = set()
    for ds in listed:
        lic = ds.entry.licence
        # Terms that forbid a copy, or allow one only with attribution, carry their address (hard rule 10).
        terms = not lic.redistribution or lic.id in ATTRIBUTION_LICENCES
        name = f"{lic.plain_name} (terms: {lic.terms_url})" if terms else lic.plain_name
        by.setdefault(name, []).append(ds.id)
        if lic.redistribution:
            copyable.add(name)
    common = min(copyable, key=lambda n: (-len(by[n]), n)) if copyable else None
    if common is not None and len(by) == 1:
        return [f"Licence of every source listed: {common}."]
    named = [f"Licence of {', '.join(ids)}: {name}." for name, ids in sorted(by.items()) if name != common]
    if common is None:
        return named
    return [*named, f"Licence of every other source listed ({len(by[common])}): {common}."]


def list_sources(
    registry: Registry,
    engine: Engine | None = None,
    *,
    condition: str | None = None,
    geography_level: str | None = None,
    fmt: Fmt = "csv",
) -> Out:
    rows, listed = [], []
    # Asked across every source, never one source at a time: no source is pinned here, so a gated series (a
    # wastewater level, a vaccination coverage) lists its source only for a question that uses its words.
    serving = {d.id for d, _ in series_for(registry, condition)} if condition else set()
    for ds in registry:
        e = ds.entry
        if geography_level and geography_level not in e.geography:
            continue
        if condition and ds.id not in serving:
            continue
        listed.append(ds)
    _look_up(engine, listed)
    for ds in listed:
        e = ds.entry
        rows.append(
            [e.id, e.title, e.agency, _years(ds), " ".join(e.geography), e.refresh, _retrieved_at(engine, ds),
             cite_url(ds),
             engine.provenance(ds.id)["data_from"] if engine else "", *_audit_short(ds, engine)]
        )  # fmt: skip
    notes = (
        [
            *_licence_notes(listed),
            "One row per source. get_provenance gives each of a source's files with its sha256, and how to cite it; "
            "describe_dataset its conditions, columns and caveats.",
        ]
        if rows
        else [
            # One next step for one gap: the two ways forward in one sentence.
            f"No source matches. {NEXT_STEP_HEADING} Try again without a condition or geography, or "
            + (step := next_step_for("unknown_condition"))[0].lower()
            + step[1:],
            NO_DATA_HERE,
        ]
    )
    return Result(LIST_SOURCES_COLUMNS, rows, notes).render(fmt)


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
    asked = _tokens(topic)
    # A subgroup's words ("women", "men": _question_words.yaml subgroup_words) say who a figure is for, not what it is
    # about, so they never make a source match a topic; get_series' sex and age_group read them. A topic of those
    # words alone is searched as written.
    want = (asked - _subgroup_tokens(registry)) or asked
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
        if COVARIATE in e.research_areas:  # never a topic of its own (hard rule 11, ADR 0019)
            reason = f"{COVARIATE_NOTE}; {reason}"
        ranked.append((len(hits), e.id, [e.id, e.title, e.agency, _years(ds), " ".join(e.geography), reason]))
    ranked.sort(key=lambda t: (-t[0], t[1]))
    top = ranked[: max(1, min(limit, 20))]
    _look_up(engine, (registry.get(i) for _, i, _ in top))
    rows = [[*r, *provenance_fields(registry.get(i), engine).values()] for _, i, r in top]
    if not rows:
        return message(
            f"No dataset matched '{topic}'" + (" with those filters" if id_area or geography else "") + ".",
            fmt,
            refused="no_dataset_matched",
            next_step="Try a broader topic, or suggest_datasets with your whole question. " + NO_DATA_HERE,
            outside_registry=_gbd_causes_named(registry, topic),
        )
    notes = ["Next: describe_dataset with a source_id to see what it can and can't answer."]
    if any(COVARIATE in registry.get(r[0]).entry.research_areas for r in rows):
        notes.append(
            "A covariate here answers no question on its own: it is "
            f"{BESIDE}. Ask suggest_datasets about an infectious disease in those places to find the rate."
        )
    cols = ["source_id", "title", "agency", "years", "geography", "why_it_fits", *PROVENANCE_COLUMNS]
    return Result(cols, rows, notes).render(fmt)


def _series_context(ds: Dataset, series: Series | GenericSeries) -> dict[str, Any]:
    """How one series reads its figure: its metric, filters, places and time grain (describe_dataset, JSON only)."""
    time = ds.semantic.dimension(series.time_dimension)
    return {
        "metric": series.metric,
        "series_filters": dict(series.filters),
        "asked_with": list(series.asked_with),
        "location_dimension": series.location_dimension,
        "place_coverage": series.place_coverage,
        "time_dimension": series.time_dimension,
        "time_column": time.column,
        "time_grain": time.grain,
        "week_dimension": series.week_dimension,
        "group_metric": series.group_metric,
        "measure": series.measure,
        "case_status": series.case_status,
        "case_definition": series.case_definition,
    }


def _breakdown_lines(model: SemanticModel) -> list[str]:
    """describe_dataset's line for each grouping get_series can read, one kind alone or two together."""
    lines = [
        f"- by {b.by.replace('_', ' ')}: get_series with {b.by}= (from {b.source})" for b in model.breakdowns
    ]
    for c in model.combined_breakdowns:
        said = " and ".join(breakdown_words(k) for k in c.kinds)
        lines.append(f"- by {said} together: get_series with {c.by}= and {c.and_by}= (from {c.source})")
    return lines


def _series_metrics(ds: Dataset) -> dict[str, dict[str, Any]]:
    """Each metric a named or generic series can be answered through, resolved once: the series' own metric, its
    group_metric (compare_rates group_by) and each subgroup metric a breakdown maps it to (get_series sex=,
    age_group=, race_ethnicity=). Each gives the column, unit and aggregation behind it, what its measure is and isn't
    where the contract declares it, and `used_for`: which answers read it (describe_dataset, JSON only)."""
    model = ds.semantic
    uses: dict[str, list[str]] = {}

    def use(name: str, what: str) -> None:
        if what not in uses.setdefault(name, []):
            uses[name].append(what)

    declared: list[Series | GenericSeries] = [*model.series, *model.generic_series]
    for series in declared:
        use(series.metric, "series")
        if series.group_metric is not None:
            use(series.group_metric, "group comparison")
        for b in model.breakdowns:
            if series.metric in b.metrics:
                use(b.metrics[series.metric], f"by {b.by}")
    metrics: dict[str, dict[str, Any]] = {}
    for name, used_for in uses.items():
        metric = model.metric(name)
        measure = model.measure(metric.measure)
        meaning = (
            ds.contract.column(measure.column).meaning if measure.column in ds.contract.column_names else None
        )
        metrics[metric.name] = {
            "description": metric.description,
            "used_for": used_for,
            "measure": measure.name,
            "column": measure.column,
            "unit": measure.unit,
            "aggregation": metric.aggregation,
            "metric_filters": list(metric.filters),
            "exclude_total_rows": metric.exclude_total_rows,
            "single_value_of": list(metric.single_value_of),
            "measure_meaning": {"is": meaning[0], "is_not": meaning[1]} if meaning else None,
        }
    return metrics


def _context_fields(context: Context | None) -> dict[str, Any]:
    """The contract's `context` as describe_dataset's JSON carries it: no key at all when there is none."""
    if context is None:
        return {}
    constraints = [
        {"id": c.id or None, "constraint": c.text, "sources": list(c.sources)} for c in context.constraints
    ]
    asked = [{"question": v.question, "answer": v.answer} for v in context.verified]
    said = list(context.instructions)
    return {"context": {"instructions": said, "constraints": constraints, "verified_questions": asked}}


def _context_lines(context: Context | None) -> list[str]:
    """The contract's `context` under plain headings, for describe_dataset's text; an empty section is left out."""
    if context is None:
        return []
    constraints = [
        f"- {c.text}" + (f" (source: {', '.join(c.sources)})" if c.sources else "")
        for c in context.constraints
    ]
    questions: list[str] = []
    for v in context.verified:
        questions += [f"- {v.question}", *([f"  {v.answer}"] if v.answer else [])]
    # A stored query reads what its question asks and no more; get_series also gives a later figure the publisher
    # printed for the same year (hard rule 2: both are shown).
    examples = (
        " (each query under one is a checked example for query_sql; for a count or rate by place and year, ask "
        "get_series first: it also gives any later figure the publisher printed for the same year)"
        if any(v.answer for v in context.verified)
        else ""
    )
    asked_heading = f"Questions this source can answer{examples}:"
    sections = (
        ("How to use this source:", list(context.instructions)),
        ("What not to do with these figures:", constraints),
        (asked_heading, questions),
    )
    return [line for heading, body in sections if body for line in ("", heading, *body)]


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
    _open_saved(engine, ds)
    counts = [
        f"{m.name}: {m.kind}"
        + (
            f" ({m.added_up})"
            if m.added_up
            else {
                "count": " (added up)",
                "record_count": " (how many records there are, each counted once)",
                "running_count": " (a running total: added across places only at one week, never across weeks)",
                "running_rate": " (a rate that runs within each period: read at the period's last week, never added up)",
            }.get(m.kind, " (never added up)")
        )
        + (
            f"; empty where the publisher suppressed {m.suppressed.low} to {m.suppressed.high} (flagged in "
            f"{m.suppressed.flag}), so a sum of it is a lower bound"
            if m.suppressed is not None
            else ""
        )
        for m in s.measures
    ]
    running = [
        f"{m.name}: a row of Kind of figure (observation_type) year_end_ytd is the running total ({m.measure}) at the last week of each "
        "year that has a number, always provisional ('provisional: as published at year end (through week N)', "
        "'provisional: running total so far', or 'incomplete' when later weeks have no number)"
        + (
            f"; Kind of figure subsequent_year_restatement is next year's table's figure for the same year "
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
    profile = row_profile(ds, engine)
    info: dict[str, Any] = {
        "source_id": e.id,
        "title": e.title,
        "publisher": e.publisher,
        "one_row_is": e.grain,
        "years": _years(ds),
        "geography": e.geography,
        **_context_fields(c.context),
        "semantic_version": s.version,
        "series_metrics": _series_metrics(ds),
        "generic_series": [
            {"condition_dimension": e.conditions.dimension, **_series_context(ds, x)}
            for x in s.generic_series
        ],
        "conditions": [
            {"condition": x.label, "query_condition": x.condition, **_series_context(ds, x)} for x in s.series
        ],  # fmt: skip
        "columns": [
            {
                "name": col.name,
                "means": as_fact(col.description),
                "unit": col.unit,
                "missing_codes": list(col.missing_codes),
                "flag_codes": dict(col.flag_codes),
                "partial_places": dict(col.partial_places),
                "renamed_labels": dict(col.renamed_labels),
            }
            for col in c.columns
        ],  # fmt: skip
        "total_rows": c.total_rows or "none: every row is one group",
        "rows_in_copy": profile,
        "counts_and_rates": counts,
        "running_totals": running,
        "unreliable_values": c.unreliable_rule,
        "geography_basis": c.geography_basis,
        "rate_denominator": c.rate_denominator,
        "caveats": (caveats := e.labelled_caveats()),
        "about_the_figures": data_notes(ds),
        "found_in_copy": (found := _findings_in_copy(ds, engine)),
        "how_to_cite": e.citation,
        "licence": f"{e.licence.id} ({e.licence.terms_url})",
        "last_fetched": _freshness(engine, ds),
        "provenance": engine.provenance(ds.id) if engine else None,
        **provenance_fields(ds, engine),
        "condition_labels": ds.condition_labels,
        "condition_labels_from": e.conditions.source,
        "condition_synonyms": [
            {"synonym": n.name, "label": n.label, "kind": n.name_kind, "source": n.source, "quote": n.quote}
            for n in registry.conditions.of(ds.id)
            if n.name_kind != registry.conditions.label_kind
        ],
        "dimension_values": dimension_values(ds, engine, profile),
        "presentation_rules": PRESENTATION_RULES,
    }
    if fmt == "json":
        return info
    lines = [
        f"{e.title} ({e.id})",
        f"Publisher: {e.publisher}",
        f"One row is: {e.grain}",
        f"Years: {info['years']}. Places: {', '.join(e.geography)}. Last fetched: {info['last_fetched'] or 'n/a'}.",
        *_context_lines(c.context),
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
            # Series that read the same here (a condition's weekly, running-total and prior-year series) are said once.
            + "; ".join(
                dict.fromkeys(
                    f"{x.label} ({x.measure}"
                    + (f", case status {x.case_status}" if x.case_status else "")
                    + (f", case definition: {x.case_definition}" if x.case_definition else "")
                    + ")"
                    for x in xs
                )
            )
        )
    lines += _breakdown_lines(s)
    if e.gbd.causes:
        # The declared crosswalk: what to ask the IHME GBD connector for, never a cause name made up.
        lines += ["", "GBD causes these conditions are modelled under (for the IHME GBD connector):"]
        lines += [
            f"- condition={g.condition!r}: GBD cause {g.cause!r}"
            + (f", pathogen {g.pathogen!r}" if g.pathogen else "")
            for g in e.gbd.causes
        ]
    if COVARIATE in e.research_areas:  # hard rule 11, ADR 0019
        lines.append(
            f"- none: this is a covariate. It describes places, not a disease: it is {BESIDE}, never an answer on "
            "its own, and its population is never a denominator. query_sql reads one source at a "
            "time, so get the disease rate and this table separately and set them side by side by place."
        )
    elif not s.series:
        lines.append("- none mapped yet (query_sql can still read the table)")
    if ds.condition_labels and s.generic_series:
        lines += [
            "",
            f"You can ask for any of these conditions, named exactly as {e.agency} publishes them:",
            "; ".join(ds.condition_labels),
            f"Where these names come from: {e.conditions.source}",
        ]
    lines += ["", "Values you can filter on (dimension_values):"]
    lines += _filter_value_lines(ds, info["dimension_values"])
    lines += ["", "What each column means:"] + [
        f"- {col.name}: {as_fact(col.description)}" for col in c.columns
    ]
    for col in c.columns:
        if col.meaning:
            lines += [f"  What {col.name} is: {col.meaning[0]}", f"  Limits of {col.name}: {col.meaning[1]}"]
        if col.flag_codes:
            lines.append(f"  {col.name} codes: " + "; ".join(f"'{k}' = {v}" for k, v in col.flag_codes))
        lines += [f"  '{k}' is {v}." for k, v in col.partial_places if k != "*"]
        lines += [f"  Every {col.name} place is {v}." for k, v in col.partial_places if k == "*"]
        lines += [f"  '{k}' continues '{v}' (renamed by the publisher)." for k, v in col.renamed_labels]
    lines += ["", f"Total rows: {info['total_rows']}", "Counts and rates: " + "; ".join(counts)]
    lines.append(f"In the loaded copy: {profile_text(profile, ds) if profile else NO_COPY_YET}")
    lines += [f"Running totals: {r}." for r in running]
    lines.append(f"Values marked unreliable or suppressed: {info['unreliable_values']}")
    lines += [f"Places are by: {c.geography_basis}"] if c.geography_basis else []
    lines += [f"Rate denominator: {c.rate_denominator}"] if c.rate_denominator else []
    if caveats:
        lines += ["", "What this data can't tell you:"] + [f"- {x}" for x in caveats]
    if info["about_the_figures"]:
        lines += ["", "About these figures:"] + [f"- {x}" for x in info["about_the_figures"]]
    lines += _finding_lines(found)
    lines += [
        "",
        f"{NAME_LABEL} {info['source_name']} ({ds.id})",
        f"{CITE_LABEL} {info['citation']}",
        f"Licence: {info['licence']}",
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


def _filter_value_lines(ds: Dataset, dimension_values: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """describe_dataset's text line for each filterable dimension. A place spelled in two casings is one entry."""
    s = ds.semantic
    columns_of = {d.name: d.column for d in s.dimensions}
    place_names = {x.location_dimension for x in s.series} | {x.location_dimension for x in s.generic_series}
    lines = []
    for name, dv in dimension_values.items():
        if "first" in dv:
            shown = _period_text(dv)
        else:
            said = one_per_casing(dv["values"]) if name in place_names else [str(v) for v in dv["values"]]
            shown = ", ".join(said) or "none listed"
            if len(said) < len(dv["values"]):
                shown += f". {BOTH_CASINGS}"
        # The column query_sql reads is named beside the filter's name whenever the two differ.
        sql_col = columns_of.get(name, name)
        shown_name = name if sql_col == name else f"{name} (column {sql_col} in query_sql)"
        lines.append(f"- {shown_name} ({dv['from']}): {shown}")
    return lines


NO_VALUES = "not available: no copy of the data is on this computer yet, and this server's record of the source lists none"


BOTH_CASINGS = "'A / B' is one place the publisher spells both ways; query_sql matches the spelling exactly, so give it both."


def one_per_casing(values: Iterable[Any]) -> list[str]:
    """One entry for each value, naming every casing it comes in ('AMERICAN SAMOA / American Samoa'), in first-seen
    order: for text a person reads. Each spelling is kept as the publisher wrote it."""
    spellings: dict[str, list[str]] = {}
    for v in map(str, values):
        spellings.setdefault(v.casefold(), []).append(v)
    return [" / ".join(found) for found in spellings.values()]


def _contract_values(ds: Dataset, column: str) -> tuple[list[Any], str]:
    """A column's documented values (enum) from the contract, else its examples, saying which."""
    for p in (ds.contract.raw.get("schema") or [{}])[0].get("properties") or []:
        if p.get("name") != column:
            continue
        enum = [x.get("value") if isinstance(x, Mapping) else x for x in p.get("enum") or []]
        if enum:
            return enum, "the values this server's record of the source lists"
        if p.get("examples"):
            return list(p["examples"]), "examples from this server's record of the source, not the full list"
    return [], NO_VALUES


def row_profile(ds: Dataset, engine: Engine | None) -> dict[str, Any] | None:
    """What the copy on this computer holds, counted (Engine.row_profile), or None when there is none."""
    return engine.row_profile(ds.id) if engine is not None else None


def _findings_in_copy(ds: Dataset, engine: Engine | None) -> list[str]:
    """What the loaded copy holds that differs from how the source describes itself; empty when none is loaded."""
    m = engine.held_manifest(ds.id) if engine is not None else None
    return every_finding(ds, m) if m is not None else []


def _finding_lines(found: Sequence[str]) -> list[str]:
    lead = ["", "What the loaded copy holds that differs from how the source describes itself:"]
    return [*lead, *(f"- {x}" for x in found)] if found else []


NO_COPY_YET = "no copy loaded yet; rows are counted once one is."


def profile_text(profile: dict[str, Any] | None, ds: Dataset | None = None) -> str:
    """A row profile in plain words: "4,120 rows; Week flag: 120 rows marked '-' (no report received), 4,000 with
    no flag; year: 2019 to 2024 (5 distinct values; 1 missing between them)". Each flag code is named with the
    meaning the contract declares for it, where ds gives one. Empty when no copy is loaded."""
    if not profile:
        return ""
    parts = [f"{profile['total_rows']:,} rows"]
    for col, counts in profile["rows_by_flag"].items():
        meanings = (
            dict(ds.contract.column(col).flag_codes)
            if ds is not None and col in ds.contract.column_names
            else {}
        )
        parts.append(
            f"{col}: "
            + ", ".join(
                f"{n:,} with no flag"
                if v == NO_FLAG
                else f"{n:,} rows marked '{v}'" + (f" ({meanings[v]})" if v in meanings else "")
                for v, n in counts.items()
            )
        )
    parts += [f"{dim}: {_period_text(p)}" for dim, p in profile["periods"].items()]
    return "; ".join(parts)


def _period_text(p: Mapping[str, Any]) -> str:
    """A period's first and last value and how many distinct values it has, with the gaps a whole-number period
    (a year) has between them said outright, so no reader has to subtract."""
    first, last, n = p["first"], p["last"], p["count"]
    text = f"{first} to {last} ({n:,} distinct values"
    if isinstance(first, int) and isinstance(last, int) and (gap := last - first + 1 - n) > 0:
        text += f"; {gap:,} missing between them"
    return text + ")"


def dimension_values(
    ds: Dataset, engine: Engine | None, profile: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """The values each filterable dimension takes: the catalog's labels for the condition dimension, else the
    values in a copy already on this computer, else what the contract documents. Read from the data, never
    invented, and never downloaded: describing a source fetches nothing (Engine.loaded_values)."""
    out: dict[str, dict[str, Any]] = {}
    for d in ds.semantic.dimensions:
        values: list[Any]
        if d.name == ds.entry.conditions.dimension:
            values, src = ds.condition_labels, "the catalog's condition labels (the publisher's own)"
        elif profile and (p := profile["periods"].get(d.name)):
            # A date or year runs from first to last: never a list cut part way.
            out[d.name] = {"column": d.column, "first": p["first"], "last": p["last"], "count": p["count"],
                           "from": "the loaded copy of the data"}  # fmt: skip
            continue
        elif engine is not None and (raw := engine.loaded_values(ds.id, d.column)) is not None:
            values = [v if isinstance(v, int | float | str) else str(v) for v in raw]
            src = "the loaded copy of the data"
        else:
            values, src = _contract_values(ds, d.column)
        out[d.name] = {
            "column": d.column,
            "values": values,  # every value, never the first few (the maintainer's decision of 12 Dec 2026)
            "from": src,
        }
        if d.non_additive_reason:
            # Why counts are never added across these values, so a refused question can be asked again well.
            out[d.name]["never_added_up_because"] = d.non_additive_reason
        if d.additive_measures:
            # The counts that still add up across these values (each value holds its own events), for query_sql.
            out[d.name]["counts_that_add_up_across_it"] = list(d.additive_measures)
    return out


# How every answer names a covariate's place beside a disease (hard rule 11, ADR 0019), in one phrase.
BESIDE = "read beside an infectious-disease rate for the same places"
COVARIATE_NOTE = f"a covariate, {BESIDE}, never an answer on its own"
COVARIATE_ALONE = (
    f"a covariate: it describes places, not a disease, so it is {BESIDE} and never answers on its own; ask about "
    "an infectious disease in the same places"
)
COVARIATE_UNPAIRED = (
    f"a covariate, {BESIDE}: no loaded source for the disease asked about fits these places and years, so there is "
    "no rate here to set it beside"
)


def _named(ids: Sequence[str], most: int = 3) -> str:
    """Up to `most` source ids, saying how many more were left out."""
    shown = list(ids[:most]) + ([f"{len(ids) - most} more"] if len(ids) > most else [])
    return _listed(shown)


def _no_partner(registry: Registry, rows: list[list[Any]]) -> str:
    """Why a covariate has nothing to sit beside: the question named no disease, or it named one that no loaded
    source fits (its sources matched the condition and were all ruled out)."""
    asked = any(d[4][1] < 0 and "infectious_disease" in registry.get(d[0]).entry.research_areas for d in rows)
    return COVARIATE_UNPAIRED if asked else COVARIATE_ALONE


def _covariates_beside_disease(registry: Registry, rows: list[list[Any]]) -> None:
    """A covariate (hard rule 11, ADR 0019) fits only beside an infectious-disease source that fits too and reports
    at one of its geography levels: on its own it answers nothing, and its row says so (rows are [source_id,
    can_answer, why, supports, (unknowns, -condition hits, -other question words its labels hold), ...], changed
    in place; partners are ordered by that tuple too). Its own verdict, from its
    places, levels and years, caps the pairing: its own "no" stays "no" with its own reasons first, and its own
    "unknown" is never promoted to "yes". A disease source of unknown fit is a partner only when it matched the
    asked condition; beside one, or beside a source whose years miss the covariate's, the answer is "unknown"."""
    for r in rows:
        cov = registry.get(r[0])
        if COVARIATE not in cov.entry.research_areas:
            continue
        own = [] if r[2] == "fits" else [r[2]]
        candidates = [
            d
            for d in rows
            if d[1] in ("yes", "unknown")
            and "infectious_disease" in registry.get(d[0]).entry.research_areas
            and (d[1] == "yes" or d[4][1] < 0)  # an unknown partner matched the asked condition
        ]
        candidates.sort(key=lambda d: (d[1] != "yes", d[4], d[0]))
        partners = [
            d for d in candidates if set(registry.get(d[0]).entry.geography) & set(cov.entry.geography)
        ]
        if r[1] == "no":
            r[2] = "; ".join([*own, COVARIATE_NOTE if candidates else _no_partner(registry, rows)])
            continue
        if not partners:
            r[1] = "no"
            r[2] = (
                f"none of the infectious-disease sources that may answer ({_named([d[0] for d in candidates])}) "
                f"goes down to {_geography_words(cov.entry.geography)}, so there is no rate to set it beside; "
                f"{COVARIATE_NOTE}"
                if candidates
                else _no_partner(registry, rows)
            )
            continue
        years = (cov.entry.years.start, cov.entry.years.end)
        timed = [d for d in partners if _years_overlap(registry.get(d[0]), *years)]
        fitting = [d[0] for d in timed if d[1] == "yes"]
        if r[1] == "yes" and fitting:
            r[2] = f"fits beside {_named(fitting)}: {COVARIATE_NOTE}"
            continue
        r[1] = "unknown"
        first = partners[0]
        why = [f"{first[0]} is itself marked unknown: {first[2]}"] if first[1] == "unknown" else []
        why += [x for x in own if x != first[2]]  # its own unknowns, each said once
        if not timed:
            why.append(
                f"it covers {_years(cov)} only and {first[0]} covers {_years(registry.get(first[0]))}; which "
                "year's rate an edition sits beside is yours to state (an open question in its contract)"
            )
        r[2] = "; ".join([f"may fit beside {_named([d[0] for d in partners])}", *why, COVARIATE_NOTE])


_VOCAB = coverage.vocabulary()
# Measures only GBD models: no source here holds them, so a question about one is handed to the IHME GBD connector.
_GBD_MEASURE = coverage.phrase_pattern(_VOCAB.gbd_measures)
# A question about the literature (papers, abstracts, prior work), not about counts: it goes to the conference
# abstract tables here and to the fellow's own literature connectors, never to a surveillance source.
_LITERATURE = coverage.phrase_pattern(_VOCAB.literature_phrases)
# How often abstracts became papers: get_publication_outlook answers that here, from its reviewed base rates.
_OUTLOOK = re.compile(
    coverage.phrase_pattern(_VOCAB.outlook_verbs).pattern
    + r"[^.?]{0,200}"  # bounded: never scans a long text twice
    + coverage.phrase_pattern(_VOCAB.outlook_outcomes).pattern,
    re.IGNORECASE,
)
# Words that ask about population itself, which a population denominator answers whatever the condition.
_POPULATION = coverage.phrase_pattern(_VOCAB.population_words)
# Words that ask about population ("residents") are never a condition's words.
_CASE_REPORTS = re.compile(r"\bcase (?:reports?|series)\b", re.IGNORECASE)
_POPULATION_WORDS = frozenset(w for p in _VOCAB.population_words for w in coverage.words(p))
# The connectors a literature question is handed to: the fellow's own, named here and never called by this server.
LITERATURE_CONNECTORS = tuple(cid for cid, _ in _VOCAB.literature_connectors)
_CONNECTOR_NAMES = [name for _, name in _VOCAB.literature_connectors]
# The plain name a named part's value prints as in CSV, where it has one (fmt="json" keeps the id): the connectors'
# own names, never their ids.
CSV_PART_NAMES: dict[str, dict[str, str]] = {"hand_off_to": dict(_VOCAB.literature_connectors)}
# The one way every answer names that hand-off.
SEARCH_PUBMED = f"search your {_CONNECTOR_NAMES[0]} connector" + (
    f" (or {' or '.join(_CONNECTOR_NAMES[1:])}, if you have it)" if len(_CONNECTOR_NAMES) > 1 else ""
)


def abstract_search(sources: Sequence[Dataset]) -> str:
    """The one sentence every answer gives for searching the research index's tables here."""
    pages = _listed([ds.entry.source.landing_url for ds in sources], "or")
    return f"To search these now, use find_prior_work, or browse them at {pages}."


def _places_in(registry: Registry, question: str) -> tuple[list[tuple[str, str]], str, list[str]]:
    """The US places and countries a question names, as (name, conformed key); the words left; and the names written
    where a place goes that this server can't look up."""
    named, rest = geo.places_named(question)
    countries, rest = geo.countries_named(rest, _unplaced(registry, rest))
    return [*named, *countries], rest, _unplaced(registry, rest)


def _unplaced(registry: Registry, text: str) -> list[str]:
    """Capitalised words, written where a place goes ("in Lagos", "from Brazil", "in Lagos and Brazil"), that may
    name a place this registry can't resolve: any that is not a known place, condition, publisher or question
    word. A sentence's first word, a word anywhere else ("Did", "Black") and an acronym (TB, HIV) are never one.
    One linear pass over the words, so a long text never makes it slow."""
    known = (
        set().union(*(_haystack(ds) for ds in registry))
        | _STOP
        | _matching(registry).general
        | coverage.GENERIC_WORDS
    )
    known |= set(_GEO_WORDS) | _VOCAB.question_words
    out: list[str] = []
    known |= set(coverage.ABBREVIATIONS)
    lead = False  # the last word that wasn't a capitalised word, "and", "or" or "the" says a place may follow
    found = re.findall(r"[A-Za-z][A-Za-z'-]*", text)
    for i, w in enumerate(found):
        low = w.lower()
        if low in _VOCAB.place_lead:
            lead = True
        elif low in ("and", "or", "the"):
            continue
        elif lead and w[0].isupper():
            named_condition = i + 1 < len(found) and found[i + 1].lower() in _VOCAB.condition_heads
            if (
                any(c.islower() for c in w)
                and not named_condition  # "Legionnaires disease", "Chagas disease": a condition, not a place
                and low.strip("'") not in known
                and not (coverage.words(w) & known)
            ):
                out.append(w)
        else:
            lead = False
    return list(dict.fromkeys(out))


def _listed(items: Sequence[str], last: str = "and") -> str:
    """Items in plain words: "A", "A and B", "A, B and C"."""
    xs = list(items)
    return xs[0] if len(xs) == 1 else f"{', '.join(xs[:-1])} {last} {xs[-1]}" if xs else ""


def _level(key: str) -> str:
    level = geo.level_of(key)
    return "state" if level == "county" else level


def _meeting_of(ds: Dataset) -> str | None:
    """The meeting whose abstracts a source lists (the publication outlook's name for it), else None."""
    from health_data_registry.publication import find_conference  # publication imports this module

    key = ds.entry.source.conference
    if ds.entry.source.portal != "doi" or not key:
        return None
    found = find_conference(key)
    return found.name if found else ds.entry.source.conference_name or key


def _meetings_named(registry: Registry, question: str) -> tuple[list[str], list[str]]:
    """The meetings a question names, by the publication outlook's names and aliases or an abstract source's own
    conference name, in the order they appear; and the words that named them."""
    from health_data_registry.publication import load_base_rates  # publication imports this module

    terms: dict[str, str] = {}
    for c in load_base_rates().conferences:
        for t in (c.name, c.full_name, *c.aliases):
            if t.lower() not in _VOCAB.not_a_meeting:
                terms[t.lower()] = c.name
    for ds in registry:
        if (m := _meeting_of(ds)) and ds.entry.source.conference_name:
            terms[ds.entry.source.conference_name.lower()] = m
    found: dict[int, str] = {}  # where each name starts in the question -> the words as written
    for t in sorted(terms, key=len, reverse=True):  # the longest name first, so "SHEA Spring" beats "SHEA"
        for hit in re.finditer(rf"(?<![\w/&]){re.escape(t)}(?![\w/&])", question, re.IGNORECASE):
            if not any(s <= hit.start() < s + len(w) for s, w in found.items()):
                found[hit.start()] = hit.group(0)
    said = [found[i] for i in sorted(found)]
    return list(dict.fromkeys(terms[w.lower()] for w in said)), said


def _literature_search(question: str, meeting_words: Sequence[str]) -> str:
    """The question's own topic words, in its order, for the hand-off: what kind of answer is wanted, which meeting
    and the question's filler words are left out."""
    drop = (
        _STOP
        | _VOCAB.search_filler
        | _VOCAB.question_words
        | _VOCAB.literature_words
        | {w.lower() for m in meeting_words for w in m.split()}
    )
    found = re.findall(
        r"[A-Za-z]\.(?=\s)|[A-Za-z0-9](?:[\w\-]|\.(?=\w))*", question
    )  # "C. auris" kept as written
    kept = [w for w in found if w.lower() not in drop]
    # A word that starts with a digit is a year or a fact about a patient ("45-year-old"): never part of the search.
    return " ".join(w for w in kept if not w[0].isdigit())


def _papers_row(ds: Dataset, meetings: Sequence[str], y0: int | None, y1: int | None) -> tuple[str, str, str]:
    """A published-paper collection's verdict: it holds a named selection, so never a plain "yes"."""
    supports = f"published case reports, {_years(ds)}: the title, PMID, link and abstract of each"
    if meetings:
        return "no", f"holds published case reports, not {_listed(meetings, 'or')} abstracts", supports
    if y0 is not None and not coverage.declared_coverage(ds).holds_years(y0, y1):
        return "no", f"holds reports for {_years(ds)} only", supports
    return "unknown", f"holds only: {ds.entry.summary or ds.entry.title}", supports


def _literature_row(
    ds: Dataset, meetings: Sequence[str], y0: int | None, y1: int | None
) -> tuple[str, str, str]:
    """A source's verdict on a literature question: (can_answer, why, what_it_supports). Only a conference abstract
    table can hold the answer; a surveillance source holds numbers, never papers or abstracts."""
    e = ds.entry
    meeting = _meeting_of(ds)
    if _record_type(ds) == "published_paper":
        return _papers_row(ds, meetings, y0, y1)
    if meeting is None:
        return "no", "holds numbers (counts, rates or populations), not papers or abstracts", ""
    name = e.source.conference_name or meeting
    supports = f"{name} abstracts, {_years(ds)}: the title, DOI and link of each"
    if meetings and meeting not in meetings:
        return "no", f"holds {name} abstracts only, not {_listed(meetings, 'or')}", supports
    if y0 is not None and not coverage.declared_coverage(ds).holds_years(y0, y1):
        return "no", f"holds {name} abstracts for {_years(ds)} only", supports
    if e.served_by_infection_tag:  # a selection of the meeting, so never a plain "yes"
        return "unknown", INFECTION_ONLY_CAVEAT, supports
    return "yes", "fits", supports


def _hand_off_notes(
    question: str, search: str, outside: str, meetings: list[str], years: list[int], held: set[str]
) -> list[str]:
    """How a literature question was read, the find_prior_work call to run, and the short search for the
    connectors."""
    call = [f"condition='{search}'"] if search else []
    if years:
        first, last = min(years), max(years)
        call.append(f"years='{first}'" if first == last else f"years='{first}-{last}'")
    call += [f"conference='{m}'" for m in meetings if len(meetings) == 1 and m in held]
    query = f"{outside} AND Case Reports[pt]" if outside and _CASE_REPORTS.search(question) else outside
    return [
        f"Read as: a literature question (papers, abstracts or prior work) about '{search or 'no topic named'}', "
        f"meetings {_listed(meetings) or 'any'}, years {_year_span(years)}.",
        f"Run find_prior_work({', '.join(call)}): it searches the conference abstracts and published case reports "
        "held here.",
        f"For published papers beyond those, {SEARCH_PUBMED}" + (f" for '{query}'" if query else "") + ".",
    ]


def _suggest_literature(
    registry: Registry, question: str, meetings: list[str], meeting_words: list[str], years: list[int],
    engine: Engine | None, fmt: Fmt,
) -> Out:  # fmt: skip
    """suggest_datasets for a question about papers, abstracts or prior work: the conference abstract tables here,
    then the hand-off to the fellow's PubMed and OpenAlex connectors for published papers."""
    y0, y1 = (min(years), max(years)) if years else (None, None)
    rows: list[list[Any]] = []
    _look_up(engine, registry)
    for ds in registry:
        can, why, supports = _literature_row(ds, meetings, y0, y1)
        rows.append([ds.entry.id, can, why, supports, *provenance_fields(ds, engine).values()])
    rank = {"yes": 0, "unknown": 1, "no": 2}
    rows.sort(key=lambda r: (rank[r[1]], r[0]))
    search = _literature_search(question, meeting_words)
    held = {m for ds in registry if (m := _meeting_of(ds))}
    notes = _hand_off_notes(question, search, _search_query(registry, question), meetings, years, held)
    if outside := [m for m in meetings if m not in held]:
        notes.append(
            f"No abstract table here holds {_listed(outside)}: for its abstracts and papers, {SEARCH_PUBMED}."
        )
    if _OUTLOOK.search(question):
        notes.insert(
            1,
            "For how often a meeting's presented abstracts became full papers, use get_publication_outlook"
            + (f" with conference '{meetings[0]}'" if meetings else "")
            + ": it answers from reviewed published base rates.",
        )
    notes.append(NO_PATIENT_DATA)
    columns = ["source_id", "can_answer", "why", "what_it_supports", "role", *PROVENANCE_COLUMNS]
    # A "no" here holds numbers, or another meeting: one short line, as on the data path.
    short, cut_note = _briefly(
        columns,
        [[*r[:4], {"yes": "direct", "unknown": "unknown"}.get(r[1], "none"), *r[4:]] for r in rows],
        (),
        fmt,
    )
    extra: dict[str, Any] = {
        "presentation_rules": PRESENTATION_RULES,
        "hand_off_to": list(LITERATURE_CONNECTORS),
    }
    why = "This collection holds some abstracts and case reports; OpenAlex also covers papers and preprints beyond it."
    step = _openalex_beyond(
        _search_query(registry, question), why, search_words.years(question), _left_out(registry, question)
    )
    extra["outside_registry"] = next_steps.plan([step])
    return Result(columns, short, [*notes, *cut_note], extra=extra).render(fmt)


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


def _named_levels(said: set[str], states: list[str], nation: list[str], elsewhere: list[str]) -> set[str]:
    """The place levels a question's named places ask for. A state named beside a legislative district says which
    state's district, not that a state figure is asked."""
    named = {"state": bool(states) and "legislative_district" not in said, "nation": bool(nation)}
    named["country"] = bool(elsewhere)
    return {level for level, asked in named.items() if asked}


def _district_levels(registry: Registry, text: str, levels: set[str]) -> set[str]:
    """``levels``, and for a question about a legislative district, that level in place of the state's: the state
    named with it says whose district it is."""
    words = registry.words.geography_words.get("legislative_district")
    if not words or not coverage.phrase_pattern(words).search(text):
        return levels
    return (levels - {"state"}) | {"legislative_district"}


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
    levels |= _named_levels(levels, states, nation, elsewhere)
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
    matching = _matching(registry)
    noise = matching.general | _STOP | matching.connectors | set(qw.question_words)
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
    """Every name the declarations give this source's conditions: catalog labels, the semantic model's condition
    synonyms, the named series' conditions, and the GBD causes and pathogens of its crosswalk.

    This is the routing's interface to the condition ontology. Until dim_condition (ADR 0020) is built, it reads the
    same declarations that dimension will be built from; once it exists, this reads the dimension, and its callers
    (suggest_datasets, describe_dataset, table_only_sources) don't change. read_question's places likewise stand in
    for dim_place, and declared_measures for dim_measure and each mart's declared coverage."""
    e = ds.entry
    terms = [
        *e.conditions.labels,
        *(x.synonym for x in ds.semantic.condition_synonyms),
        *(a.alias for a in e.conditions.aliases),
        *(s.condition for s in ds.semantic.series),
    ]
    terms += [x for c in e.gbd.causes for x in (c.cause, c.pathogen) if x]
    return list(dict.fromkeys(terms))


def _general_stems(matching: ConditionMatching) -> frozenset[str]:
    """The declared general words (config/condition_matching.yaml), stemmed, less single letters."""
    return frozenset(_stem(w) for w in matching.general if len(w) > 1)


def _term_words(term: str, general: frozenset[str]) -> frozenset[str]:
    """A condition name's distinctive words, stemmed: its words less the declared general words."""
    return frozenset(_words(term) - general)


def condition_names_by_source(registry: Registry, q: Question) -> dict[str, list[str]]:
    """The declared condition names a question names, per source id: whole (every distinctive word of the name is
    in it). Only when no source's name is named whole, a name holding every condition word of the question that any
    source's names use ("auris" in "C. auris" names "Candida auris, clinical"; "RSV" names "RSV-NET"). Words no
    source's names use (a misspelling, "flu") name nothing here.

    Read for the whole registry at once: each source's names and their words are read once per question, and so
    are whether a name is named whole, the gate words and the vocabulary, which are the registry's (per source, a
    question at the length cap took seconds on CI as the catalog grew). Nothing is kept between calls."""
    general = _general_stems(_matching(registry))
    terms = {ds.id: [(t, _term_words(t, general)) for t in condition_terms(ds)] for ds in registry}
    whole = {
        sid: [t for t, tw in named if tw and tw <= q.words and tw & q.condition_words]
        for sid, named in terms.items()
    }
    if any(whole.values()):
        return whole
    # Words that only gate a series (vaccination, deaths) and single letters (the "C" of "C. diff") never name a
    # condition by themselves here.
    gate = {_stem(w) for ds in registry for x in _all_gates(ds) for w in norm_label(x).split()}
    vocab = {w for named in terms.values() for _, tw in named for w in tw}
    known = {w for w in q.condition_words - gate if len(w) > 1} & vocab
    return {sid: [t for t, tw in named if known and known <= tw] for sid, named in terms.items()}


def _all_gates(ds: Dataset) -> list[str]:
    return [w for s in ds.semantic.series for w in s.asked_with] + [
        w for g in ds.semantic.generic_series for w in g.asked_with
    ]


def declared_measures(ds: Dataset) -> set[str]:
    of = {s.estimate_of for s in ds.semantic.series if s.estimate_of}
    return of | {s.measure for s in ds.semantic.series} | {g.measure for g in ds.semantic.generic_series}


def _all_series(ds: Dataset) -> list[Series]:
    return [
        *ds.semantic.series,
        *(g.bind("(any catalogued condition)", None) for g in ds.semantic.generic_series),
    ]


def _all_words_asked(registry: Registry, label: str, asked: set[str]) -> bool:
    """Whether a question uses every word of a label that names what it counts: all but the words of a measure
    (mortality, deaths) and the generic label words (associated, infection)."""
    measure_words = {w.lower() for ws in registry.words.measures.values() for w in ws}
    # A hyphenated word is also read as its parts ("influenza-associated"), so only the parts count.
    own = {w for w in coverage.words(label) if "-" not in w} - measure_words - coverage.GENERIC_WORDS
    return bool(own) and own <= asked


def _answers_deaths(registry: Registry, ds: Dataset, asked: set[str]) -> bool:
    """True when `ds` declares deaths as a measure or has a countsDeaths label whose distinguishing words are asked."""
    return _holds_measure(registry, ds, "deaths") or any(
        ds.counts_deaths(x) and _all_words_asked(registry, x, asked) for x in ds.condition_labels
    )


def _gate_used(registry: Registry, s: Series, asked: set[str]) -> bool:
    """Whether a question's words use one of a series' asked_with words, or a word of the same measure
    (_question_words.yaml: "died" asks for deaths as "deaths" does). suggest_datasets reads the whole question, so
    "vaccination coverage" uses the gate even with no other word; get_series' stricter asks_for reads a condition."""
    if not s.asked_with:
        return True
    gate = {w.lower() for w in s.asked_with if w not in s.never_alone}
    for words in registry.words.measures.values():
        if gate & {w.lower() for w in words}:
            gate |= {w.lower() for w in words}
    return any(set(coverage.words(w)) <= asked for w in gate) or _narrowed(s, asked)


# The reason a source is unknown when it declares no places yet (#111); order() in suggest_datasets reads it.
UNDECLARED_PLACES = "this source doesn't declare which places it covers yet"


def _holds_measure(registry: Registry, ds: Dataset, measure: str) -> bool:
    """Whether a source declares a series of a measure (deaths, hospitalized): from its semantic model only, a series
    of that measure, one asked for with the measure's words, or one whose metric reads a measure named with them
    (RESP-NET's weekly_hospitalization_rate reads hospitalization_rate). A metric's own name is not read: RESP-NET's
    percent_in_hospital_death is a percent of hospitalized patients, not a count of deaths. The words are the
    measure's own in _question_words.yaml; free text (descriptions, measureMeaning) is never read."""
    ws = {w.lower() for w in registry.words.measures.get(measure, [])}
    metrics = {m.name: m.measure for m in ds.semantic.metrics}

    def named(s: Series) -> set[str]:
        names = metrics.get(s.metric, "").replace("_", " ")
        return {w.lower() for w in s.asked_with} | set(coverage.words(names))

    return any(s.measure == measure or ws & named(s) for s in _all_series(ds))


def _asks_positivity(registry: Registry, low: str) -> bool:
    """Whether a question asks for a percent of tests positive: a positivity word, or a positive word beside a
    percent word ("what percent of tests were positive"); a positive word alone asks for a count
    (_question_words.yaml)."""
    words = registry.words

    def says(ws: Sequence[str]) -> bool:
        return bool(ws) and coverage.phrase_pattern(ws).search(low) is not None

    return says(words.positivity_words) or (
        says(words.positive_words) and says(words.measures.get("percent", []))
    )


def _holds_positivity(registry: Registry, ds: Dataset) -> bool:
    """Whether a source declares a percent of tests positive: a series whose metric's measure, or whose own
    asked_with words, are named with the positivity words (NREVSS's and NSSP's test_positivity). A percent of
    visits, deaths or people vaccinated is a percent of something else. Declarations only, never free text."""
    ws = registry.words.positivity_words
    if not ws:
        return False
    pattern = coverage.phrase_pattern(ws)
    metrics = {m.name: m.measure for m in ds.semantic.metrics}
    return any(
        pattern.search(" ".join([metrics.get(s.metric, "").replace("_", " "), *s.asked_with]))
        for s in _all_series(ds)
    )


def _series_split(registry: Registry, ds: Dataset, kind: str) -> list[str]:
    """The subgroup values a source publishes as separate named series of one kind (sex, age group), from its
    semantic model's structure only: series of the same condition and metric that differ in one filter, pinned to
    two or more values that are not a total (Overall, All), where that filter's name or another filter's value is
    named with the kind's words (_question_words.yaml subgroup_question_words), such as NCHS's series pinned to
    group_kind "Age Group" and one age band each. get_series returns each such series as its own, but its sex and
    age_group arguments read only declared breakdowns. A series pinned to one value is not a split. Free text
    (descriptions, measureMeaning) is never read: it can say what a figure is not."""
    kind_words = coverage.phrase_pattern(registry.words.subgroup_question_words.get(kind, []))
    groups: dict[tuple[str, ...], list[str]] = {}
    for s in _all_series(ds):
        for key, value in s.filters.items():
            others = {k: v for k, v in s.filters.items() if k != key}
            if isinstance(value, list) or norm_label(str(value)) in NO_SUBGROUP:
                continue
            if kind_words.search(key.replace("_", " ")) or any(
                kind_words.search(str(v)) for v in others.values()
            ):
                group = (s.condition, s.metric, key, repr(sorted(others.items())))
                groups.setdefault(group, []).append(str(value))
    split = [v for vs in groups.values() if len(set(vs)) > 1 for v in vs]
    return list(dict.fromkeys(split))


def _kinds_asked(registry: Registry, question: str) -> list[str]:
    """The kinds of subgroup (sex, age group, race and ethnicity) a question's words ask by."""
    words = registry.words.subgroup_question_words
    return [kind for kind, ws in words.items() if coverage.phrase_pattern(ws).search(question)]


def _printed_inside(
    registry: Registry, ds: Dataset, kind: str, kinds: Sequence[str], question: str
) -> str | None:
    """The other kind a source prints this split inside, when the question names neither that kind nor one of its
    groups ("Black men" names a race and ethnicity group): then the split alone is not one the source answers."""
    declared = [b for b in ds.semantic.breakdowns if b.by == kind and not b.own_groups]
    if not declared or any(b.printed_within is None for b in declared):
        return None
    for inside in (b.printed_within for b in declared if b.printed_within):
        groups = {g for b in ds.semantic.breakdowns if b.by == inside for g in b.label_groups.values()}
        synonyms = registry.words.subgroup_words.get(inside, {})
        words = [w for g in sorted(groups) for w in [g, *synonyms.get(g, [])]]
        if inside in kinds or (words and coverage.phrase_pattern(words).search(question)):
            return None
    return declared[0].printed_within


def _subgroup_reason(
    registry: Registry, ds: Dataset, kind: str, kinds: Sequence[str] = (), question: str = ""
) -> tuple[str, bool]:
    """Why a source can or can't answer a question asked by one subgroup kind, as (reason, rules it out); ("",
    False) when a declared breakdown lets get_series split it. A source that holds the split only as separate
    series, or only as a dimension no breakdown declares, is never ruled out but never offered as a fit: its
    reason says what get_series will return."""
    said = breakdown_words(kind)
    declared = [b for b in ds.semantic.breakdowns if b.by == kind]
    if inside := _printed_inside(registry, ds, kind, kinds, question):
        return f"publishes figures by {said} only within each {breakdown_words(inside)} group", True
    if any(not b.own_groups for b in declared):
        return "", False
    if declared:  # only the groups its series are each a figure for, never every group of this kind
        groups = [
            b.said(str(v))
            for b in declared
            for s in ds.semantic.series
            if isinstance(v := s.filters.get(b.dimension), str)
        ]
        listed = _listed_labels(list(dict.fromkeys(groups)))
        return (
            f"has series by {said} for {listed} only (the table may hold other groups: describe_dataset lists them)",
            False,
        )
    if values := _series_split(registry, ds, kind):
        return (
            f"has a separate series for each {said} ({_listed(values[:6])}), which get_series returns side by "
            f"side, but its {kind} argument can't pick one yet",
            False,
        )
    kind_words = coverage.phrase_pattern(registry.words.subgroup_question_words.get(kind, []))
    if any(kind_words.search(d.name.replace("_", " ")) for d in ds.semantic.dimensions):
        return f"its data holds figures by {said}, but get_series can't split them by {said} yet", False
    return f"doesn't publish its figures by {said}", True


def _nearest_held(cov: coverage.Coverage, keys: Sequence[str]) -> str:
    """The nearest place a source's declared coverage holds for places it can't be said to report (a city's
    state), as a clause: "; the nearest place it reports is Michigan"; empty when there is none."""
    named = {geo.key_of(x): x.name for x in geo.PLACES}  # the places an answer can name: states, the nation
    near = []
    for key in keys:
        parent = geo.parent_key(key)
        while parent is not None and not (parent in named and cov.holds(parent) is True):
            parent = geo.parent_key(parent)
        if parent is not None:
            near.append(named[parent])
    near = list(dict.fromkeys(near))
    return f"; the nearest place it reports is {_listed(near, 'or')}" if near else ""


def _coverage_phrases(ds: Dataset) -> set[str]:
    """The asked_with phrases of more than one word of a source's vaccination coverage series."""
    return {
        w
        for s in _all_series(ds)
        if s.metric in ds.semantic.vaccination_coverage
        for w in s.asked_with
        if " " in w
    }


def _gate_phrase_words(registry: Registry, low: str) -> set[str]:
    """The words of each vaccination coverage gate phrase of more than one word the question uses whole ("up to
    date"): they say what is asked of a condition and never name one (#449)."""
    phrases = {p for ds in registry for p in _coverage_phrases(ds)}
    return set().union(*(coverage.words(p) for p in phrases if coverage.phrase_pattern([p]).search(low)))


def _figure_kind_words(registry: Registry, asked_ages: set[str]) -> set[str]:
    """Beside an age group, "coverage" and "vaccination" say what kind of figure is wanted, not which source matches
    better: the vaccine named does, then the ages (#449)."""
    if not asked_ages:
        return set()
    return {*registry.words.coverage_words, *registry.words.vaccination_words}


def _gate_words_answered(registry: Registry, ds: Dataset, hits: set[str], asked: set[str]) -> list[str]:
    """The asked_with words of the gated series, among those of the labels a question names, whose gate the
    question uses ("polio vaccination coverage" opens NIS-Child's "Polio" coverage), else []."""
    named, _ = _labels_asked(ds, hits, asked)
    words = {w.lower() for w in asked}
    return sorted(
        {
            w
            for x in named
            for s in _label_series(ds, x)
            if s.asked_with and _gate_used(registry, s, asked)
            for w in s.asked_with
            # "up to date" is one gate phrase, not a single word (#449).
            if w.lower() in words or (w in _coverage_phrases(ds) and coverage.words(w) <= words)
        }
    )


def _gated_labels(registry: Registry, ds: Dataset, hits: set[str], asked: set[str]) -> list[str]:
    """The asked_with words of the series of every label a question names, when each of those series is gated
    and the question uses none of their words, else []: the labels answer only a question about them in those
    words, as get_series reads them (series_for). The labels are those the roles read (_labels_asked: the catalog's
    and the named series' own conditions, matched by the source's condition hits), so an ungated series that holds
    the disease keeps the source, and "hepatitis B" never reaches a "Hepatitis A" label by the bare word."""
    named, _ = _labels_asked(ds, hits, asked)
    series = [s for x in named for s in _label_series(ds, x)]
    if not series or any(not s.asked_with or _gate_used(registry, s, asked) for s in series):
        return []
    return list(dict.fromkeys(w for s in series for w in s.asked_with))


def _only_when_asked_with(ds: Dataset) -> list[str]:
    """The asked_with words of a dataset whose every series, named or generic, is gated, else []."""
    series = _all_series(ds)
    if not series or any(not s.asked_with for s in series):
        return []
    return list(dict.fromkeys(w for s in series for w in s.asked_with))


def _question_gate_asked(
    registry: Registry, hits_by_source: Mapping[str, set[str]], asked_other: Sequence[str], low: str
) -> list[str]:
    """Gate words asked by a question that also names a condition outside the gate vocabulary (#1021)."""
    if asked_other:
        return []
    gate_vocab = {
        w.lower() for d in registry if _only_when_asked_with(d) for x in _all_series(d) for w in x.asked_with
    }
    if not any(set(h) - gate_vocab for h in hits_by_source.values()):
        return []
    words = coverage.words(low)
    return sorted(
        {
            w
            for d in registry
            if hits_by_source[d.id] and _only_when_asked_with(d)
            for w in _gate_words_answered(registry, d, set(hits_by_source[d.id]), words)
        }
    )


def _gate_only_why(ds: Dataset) -> str:
    """Why a source matched on its gate words alone is unknown: said as vaccination coverage only where it is that."""
    if ds.semantic.vaccination_coverage:
        return "holds vaccination coverage; its vaccine names don't include the question's condition word directly"
    return "answers only a question that uses its own words; the question's condition word isn't in its names"


def _gate_hit_only(ds: Dataset, hits: Sequence[str], gate_asked: Sequence[str]) -> bool:
    if not (gate_asked and hits):
        return False
    return not (set(hits) - {w.lower() for x in _all_series(ds) for w in x.asked_with})


def _beside_gate(
    registry: Registry, ds: Dataset, hits: Sequence[str], asked: set[str], gate_asked: Sequence[str]
) -> bool:
    return bool(
        gate_asked
        and hits
        and not _gate_words_answered(registry, ds, set(hits), asked)
        and not (set(gate_asked) & _haystack(ds))
    )


def _gated_why(
    registry: Registry, ds: Dataset, hits: Sequence[str], asked: set[str], topic_words: set[str]
) -> list[str]:
    gated = _only_when_asked_with(ds)
    if not (gated and topic_words and not any(_gate_used(registry, s, asked) for s in _all_series(ds))):
        gated = _gated_labels(registry, ds, set(hits), asked) if hits else []
    if not gated:
        return []
    why = f"answers only a question that asks about {' or '.join(repr(w) for w in gated)}"
    ask = _coverage_ask(registry, ds, hits)
    return [f"{why}; {ask}" if ask else why]


def _apply_beside_gate(ds: Dataset, role: str, gate_asked: Sequence[str], beside: bool) -> tuple[str, str]:
    if not (beside and role in ("direct", "unknown")):
        return role, ""
    note = (
        f"holds {_listed(sorted(declared_measures(ds))) or 'no'} figures of the condition, beside the "
        f"{_listed([repr(w) for w in gate_asked], 'or')} {NOT_ASKED}"
    )
    return "context", note


def _with_gate_note(gate_note: str, why: str) -> str:
    return f"{gate_note}; {why}" if gate_note else why


# What a source contributes to the question asked (#904), suggest_datasets' role column. "direct": it holds the
# figure asked for the condition asked. "supporting": read beside a direct answer (a population denominator for a
# rate, a covariate). "context": related, but not the figure asked (another level of geography, isolates rather than
# cases in people). "unknown": its declarations don't say enough yet. "none": it doesn't answer this question.
ROLES = ("direct", "supporting", "context", "unknown", "none")
# A population source's reason when a condition is named: the denominator of a rate, never an answer of its own.
DENOMINATOR_ONLY = "counts people, not cases: use it as the denominator of a rate (get_rate)"


def _rate_base_asked(registry: Registry, low: str) -> str | None:
    """The base a question's rate is asked per, when it isn't people: one a semantic model declares in a measure's
    unit ("per 100,000 live births" gives "live births"), whose words are none of _question_words.yaml's
    people_words, written in the question after "per" and a number ("per 100,000 live births", "per 100k live
    births"). None for a rate per person, or a question that asks per nothing declared (#1067)."""
    people = {w.lower() for w in registry.words.people_words}
    bases = {
        m[1].strip().lower()
        for ds in registry
        for measure in ds.semantic.measures
        if (m := re.match(r"per\s+[\d,]+\s+(.+)$", measure.unit.strip(), re.I))
    }
    for base in sorted((b for b in bases if not coverage.words(b) & people), key=len, reverse=True):
        if re.search(rf"\bper\s+[\d][\d,.\s\u202f]*k?\s*{re.escape(base)}\b", low):
            return base
    return None


def _labels_asked(ds: Dataset, hits: set[str], asked: set[str]) -> tuple[list[str], list[str]]:
    """The condition labels of a source the question's condition words name (from its catalog labels and the
    conditions of its named series), and of those the ones the question picks: where the labels differ only by a
    word the question uses ("clinical" against "screening"), the labels holding it. With no such word, all of them."""
    labels = [*ds.condition_labels, *(s.condition for s in ds.semantic.series)]
    named = [x for x in dict.fromkeys(labels) if coverage.words(x) & hits]
    if len(named) < 2:
        return named, named
    shared = set.intersection(*(coverage.words(x) for x in named))
    picked = [x for x in named if (coverage.words(x) - shared) & asked]
    return named, picked or named


def _what_it_supports(registry: Registry, ds: Dataset, specific: set[str], hits: Iterable[str]) -> str:
    """The labels a question's words name, then a few of the source's series: never only another condition's series
    beside a condition the source was matched on ("legionella" on NNDSS, whose first series are C. auris)."""
    labels = [x for x in ds.condition_labels if coverage.words(x) & specific][:6]
    series = list(ds.semantic.series[:4])
    # Only the words this source matched, and only where its first series aren't all it has: a long question stays fast.
    more = len(ds.semantic.series) > len(series)
    named = [s for w in sorted(hits)[:6] for _, s in series_for(registry, w, None, ds.id)] if more else []
    if named and not any(s in named for s in series):
        series = named[:4]
    return "; ".join(dict.fromkeys([*labels, *(f"{s.label} ({s.measure})" for s in series)]))


def _series_names(ds: Dataset, labels: Sequence[str]) -> list[str]:
    """The named series' own words for condition labels ("C. auris (clinical cases)"), else the label."""
    return list(
        dict.fromkeys(
            n for x in labels for n in ([s.label for s in ds.semantic.series if s.condition == x] or [x])
        )
    )


def _asked_not_in_people(
    registry: Registry, asked: set[str], hits_by_source: Mapping[str, set[str]]
) -> list[str]:
    """What a question asks about that is not cases in people, read from declarations only: a condition label the
    catalog declares is no count of people (not_a_human_case_count), whose series answer only a question using
    their own words (asked_with), and the question uses one of them that _question_words.yaml declares asks about
    isolates or specimens rather than people ("isolates", "susceptibility"; never a source's name). Its reasons."""
    unit = {w.lower() for w in registry.words.not_people_words}
    out: list[str] = []
    for ds in registry:
        named, _ = _labels_asked(ds, hits_by_source.get(ds.id, set()), asked)
        for label in named:
            why = ds.not_a_human_case_count(label)
            gate = {w.lower() for s in ds.semantic.series if s.condition == label for w in s.asked_with}
            if why and any(set(coverage.words(w)) <= asked for w in gate & unit):
                out.append(why)
    return list(dict.fromkeys(out))


def _direct_fit(ds: Dataset, named: Sequence[str], picked: Sequence[str]) -> str:
    """A direct answer's "fits", naming the series it is where a source holds more than one for the condition: the
    one asked, what the contract says it is not (notIncidence) with the incidence figure beside it, and the others
    as separate series, never added to it. Where the question picks none of several and none is declared not to be
    incidence, plain "fits": every series it holds for the condition is the answer."""
    if len(named) < 2 or (list(picked) == list(named) and not any(ds.not_incidence(x) for x in picked)):
        return "fits"
    flagged = [x for x in picked if ds.not_incidence(x)]
    if len(picked) == 1 and flagged:  # one series asked: its name once, then what it counts
        x = picked[0]
        parts = [
            f"fits: {_listed(_series_names(ds, [x]))}, {ds.not_incidence_label(x)}: {ds.not_incidence(x)}"
        ]
    else:
        parts = [f"fits: {_listed(_series_names(ds, picked))}"]
        parts += [
            f"{_listed(_series_names(ds, [x]))} is {ds.not_incidence_label(x)}: {ds.not_incidence(x)}"
            for x in flagged
        ]
    for x in flagged:
        if (other := ds.incidence_counterpart(x)) and other not in picked:
            parts.append(f"{_listed(_series_names(ds, [other]))} is the incidence figure beside it")
    if rest := [
        x for x in named if x not in picked and x not in {ds.incidence_counterpart(p) for p in picked}
    ]:
        parts.append(f"{_listed(_series_names(ds, rest))} is a separate series, never added to it")
    return "; ".join(parts)


def _label_series(ds: Dataset, label: str) -> list[Series]:
    """The series a condition label is read through: its named series, and the generic series bound to it."""
    named = [s for s in ds.semantic.series if s.condition == label]
    return named + (ds.condition_series(label) if label in ds.condition_labels and not named else [])


def _count_series(ds: Dataset, labels: Sequence[str]) -> list[Series]:
    """A direct answer's series for the labels asked that count people (cases, deaths, hospitalized patients) by
    year, as the rate tools decide it (analysis._is_count, analysis._why_not_by_year)."""
    from health_data_registry.analysis import _is_count, _why_not_by_year  # analysis imports this module

    return [
        s
        for x in labels
        for s in _label_series(ds, x)
        if _is_count(ds, s) and _why_not_by_year(ds, s) is None
    ]


def _divided_by(
    registry: Registry, pop: Dataset, counted: Sequence[Dataset], picked: Mapping[str, list[str]]
) -> list[Dataset]:
    """The direct answers whose counts get_rate would divide by this population source, by get_rate's own choice
    (analysis._population_series): the population of every age always, and the population of the counts' own ages
    where a series declares one."""
    from health_data_registry.analysis import _population_series  # analysis imports this module

    out = []
    for d in counted:
        series = _count_series(d, picked.get(d.id, []))
        if series and all(s.per_live_births for s in series):
            continue
        bands = {s.ages for s in series if s.ages is not None}
        read = [*_population_series(registry), *(x for b in bands for x in _population_series(registry, b))]
        if any(p.id == pop.id for p, _ in read):
            out.append(d)
    return out


def _ages_of(ds: Dataset, series: Sequence[Series]) -> str:
    """One source's picked counts: the ages or births each declares, and what get_rate does with them."""
    births = [s for s in series if s.per_live_births]
    bands = sorted({s.ages.words() for s in series if s.ages is not None})
    everyone = [
        s for s in series if s.condition in ds.semantic.label_scopes and not s.ages and s not in births
    ]
    undeclared = [s for s in series if not (s.ages or s.per_live_births or s in everyone)]
    said = []
    if bands:
        said.append(
            f"{ds.id}'s counts are of {' and '.join(bands)}: get_rate divides by the population of those ages where "
            "one is loaded, else by the population of every age, and says so."
        )
    if births:
        said.append(
            f"{ds.id}'s counts that are rated per 100,000 live births get no rate from get_rate, since no live "
            "births are loaded."
        )
    if undeclared or not series:
        other = "other " if bands or births else ""
        said.append(
            f"{ds.id} doesn't declare which ages its {other}counts cover, so get_rate divides by the population of "
            "every age, and whether the two cover the same ages isn't known."
        )
    elif everyone:
        said.append(f"{ds.id}'s {'other ' if bands or births else ''}counts are of every age.")
    return " ".join(said)


def _age_words(direct: Sequence[Dataset], picked: Mapping[str, list[str]]) -> str:
    """Whether the ages of a direct answer's counts are declared, for the denominator beside it: never implied."""
    out = [_ages_of(ds, _count_series(ds, picked.get(ds.id, []))) for ds in direct]
    return " ".join(out)


class Unread(NamedTuple):
    """A name a question gives as a place that this server can't look up, set aside beside places it can (#904)."""

    word: str  # the word _unplaced read ("Wayne")
    label: str  # as the clinician wrote it ("Wayne County")
    county: bool  # written as a county ("Wayne County") without its state


# A county's or a group of counties' names, as written before "County" or "counties": capitalised words joined by
# commas, "and" or "or" ("Wayne County", "Wayne and Oakland counties", "Wayne, Oakland or Macomb counties").
_COUNTY_NAMES = r"[A-Z][\w.'-]*(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+)[A-Z][\w.'-]*)*"


def _state_written() -> str:
    """Any US state as a question may write it after a county: its name or an alias in any case, or its postal code
    as written ("Michigan", "MI"), from dim_place's contract (geo)."""
    states = [p for p in geo.places() if p.level == "state"]
    names = sorted({n for p in states for n in geo.names_of(p)}, key=len, reverse=True)
    return (
        rf"(?:(?i:{'|'.join(re.escape(n) for n in names)})|{'|'.join(re.escape(p.postal) for p in states)})"
    )


def _set_aside(
    question: str, rest: str, named: Sequence[tuple[str, str]], unplaced: Sequence[str]
) -> tuple[list[Unread], str]:
    """The names set aside, and the question's remaining text without them. Only when the question also names a
    place this server can read: then a name it can't ("Lagos", a bare "Wayne County") never turns the places it can
    into unknowns (#904). A county written with its state ("Wayne County, Michigan", "Wayne County MI", "Wayne and
    Oakland counties, Michigan") is not set aside: it asks for a finer level of that state (#681). A bare county is
    taken out of the text, so "County" asks no county level of the places read; its own part says what is known of
    it. Counties named together ("Wayne and Oakland counties") are read together."""
    if not named:
        return [], rest
    state = _state_written()
    qualified = {
        w
        for m in re.finditer(
            rf"({_COUNTY_NAMES})\s+(?i:count(?:y|ies))\b\s*(?:,\s*|in\s+)?{state}\b", question
        )
        for w in re.findall(r"[A-Z][\w.'-]*", m.group(1))
    }
    counties: dict[str, str] = {}
    for m in list(re.finditer(rf"({_COUNTY_NAMES})\s+(?i:count(?:y|ies))\b", rest))[::-1]:
        members = [
            w for w in re.findall(r"[A-Z][\w.'-]*", m.group(1)) if w in unplaced and w not in qualified
        ]
        if members:
            counties.update({w: f"{w} County" for w in members})
            rest = rest[: m.start()] + " " + rest[m.end() :]
    out = [
        Unread(w, counties[w], True) if w in counties else Unread(w, w, False)
        for w in unplaced
        if w not in qualified
    ]
    return out, rest


def _unread_detail(
    registry: Registry,
    unread: Sequence[Unread],
    named: Sequence[tuple[str, str]],
    rows: Sequence[Sequence[Any]],
    roles: Mapping[str, str],
    hits: Mapping[str, set[str]],
    picked: Mapping[str, list[str]],
) -> str:
    """What is known of names set aside, all bare counties or all other names, in plain words with the exact
    spelling to ask with (status unknown, never a zero). A bare county is read as a county of the one state named
    only where the place resolver lists that county; it lists none yet, so the clinician is shown the spelling, and
    with two or more states named no state is picked. A source is named as reporting by county, or as holding the
    state's figure, only from the rows judged here: one that fits or may fit, for the condition and that state."""
    labels = [u.label for u in unread]
    them = "it" if len(labels) == 1 else "them"
    rest = f"the other places are answered without {them}"
    if not unread[0].county:
        return f"{_not_places(labels)} ({LOOKS_UP}); {rest}"
    states = [(n, k) for n, k in named if _level(k) == "state"]
    if len(states) > 1:
        spelled = " or ".join(f"'{lb}, {st}'" for lb in labels for st, _ in states)
        could = "could be" if len(labels) == 1 else "could each be"
        return (
            f"{_quoted(labels)} {could} in {_listed([st for st, _ in states], 'or')}, and this server doesn't "
            f"choose: write {spelled}; {rest}"
        )
    if not states:
        each = "it" if len(labels) == 1 else "each"
        return (
            f"{_not_places(labels)}; write {each} with its state after a comma ('{labels[0]}, ' and then the "
            f"state's name); {rest}"
        )
    st, key = states[0]
    detail = (
        f"{_not_places(labels)}; if you mean {'the county' if len(labels) == 1 else 'the counties'} in {st}, write "
        f"{_listed([f"'{lb}, {st}'" for lb in labels])}, and for another state put that state after the comma"
    )
    judged = {r[0] for r in rows if r[1] in ("yes", "unknown") and hits.get(r[0])}
    # A condition is named and some source fits or may fit it: what it reports, and at which levels.
    if judged:
        direct = [r[0] for r in rows if r[1] == "yes" and roles.get(r[0]) == "direct" and r[0] in judged]
        ds = registry.get(direct[0]) if direct else None
        what = _listed(_series_names(ds, picked.get(ds.id, []))[:1]) if ds else ""
        what = what or "it"
        by_county = [
            sid
            for sid in judged
            if "county" in registry.get(sid).entry.geography
            and coverage.declared_coverage(registry.get(sid)).holds(key) is not False
        ]
        if by_county:
            plain = [_plain_name(registry.get(s)) for s in sorted(by_county)]
            detail += f"; {_listed(plain)} {'reports' if len(plain) == 1 else 'report'} {what} by county"
        elif ds is not None:
            detail += (
                f"; no source here reports {what} by county, so {_plain_name(ds)}'s figure for {st} as a whole is "
                f"the closest: use get_series for {st}"
            )
    return f"{detail}; {rest}"


def _level_gap(
    registry: Registry, ds: Dataset, missing: list[str], partly_placed: bool, question: str
) -> tuple[str, str]:
    """For a source that lacks a place level the question names: why it can't answer, or why it isn't known whether
    it can (the other text is empty)."""
    if not missing:
        return "", ""
    # Sites a source reports by ("hospital") that the question names in those words, beside a wider place.
    sites = [
        lvl
        for lvl, ws in registry.words.site_words.items()
        if ws and lvl in ds.entry.geography and coverage.phrase_pattern(ws).search(question)
    ]
    if sites:
        return "", (
            f"reports {_geography_words(sites)}, so it may hold a site you name, but it has no figure for a whole "
            + _listed([_geography_words([lvl]) for lvl in missing], "or")
        )
    only = f"goes down to {_geography_words(ds.entry.geography)} only, not {_geography_words(missing)}"
    if partly_placed:  # it reports at a level of one named place ("Detroit"), not of another ("Wayne County")
        return "", f"{only}, so it may answer for some of the places asked and not others"
    return only, ""


def _modelled_burden_calls(
    registry: Registry, words: str, places: Sequence[str], year: int | None
) -> list[str]:
    """The IHME GBD connector's calls for the causes the condition words name: a pathogen's in deaths, said to be,
    since GBD has no incidence by pathogen."""
    lines = []
    for cause, pathogen in _gbd_crosswalk_named(registry, words):
        named = f"{cause} ({pathogen})" if pathogen else cause
        measure = "deaths" if pathogen else "incidence"
        call = gbd_call(cause, pathogen, _gbd_call_places(places), None, year, measure)
        instead = f" ({_pathogen_deaths_said('incidence')})" if pathogen else ""
        lines.append(f"For modelled burden of {named}, ask the IHME GBD connector: {call}{instead}")
    return lines or _gbd_causes_named(registry, words, places, year)


def _modelled_why(measure: str, ds: Dataset, other_condition: object) -> list[str]:
    """Why a source doesn't answer a question for a modelled GBD measure. A source that doesn't cover the condition
    says that first, so it is never grouped as holding this condition without the measure."""
    asked = measure.lower()
    said = f"{MEASURE_WORDS.get(asked, asked)} is a modelled GBD estimate, which no source here holds"
    if not other_condition:
        return [said]
    if "denominator" in ds.entry.research_areas:
        return [DENOMINATOR_ONLY, said]
    return [LISTS_REPORTS if ds.entry.shape == "registry" else NOT_COVERED, said]


def suggest_datasets(
    registry: Registry, question: str, *, engine: Engine | None = None, fmt: Fmt = "csv"
) -> Out:
    """Which sources' declared coverage (coverage.declared_coverage) holds the question's place, condition and
    years. A place that can't be read, or a source whose coverage isn't declared, is "unknown", never a fit; a
    fit needs a condition word the source declares, never a generic word alone ("cases", "years", "lost").

    A question about papers, abstracts or prior work, or one that names a meeting, is routed to the conference
    abstract tables and handed to the PubMed and OpenAlex connectors instead (_suggest_literature)."""
    question = _with_label_word(registry, question)
    meetings, meeting_words = _meetings_named(registry, question)
    if _about_literature(question, meetings):
        years_asked = [int(y) for y in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", question)]
        return _suggest_literature(registry, question, meetings, meeting_words, years_asked, engine, fmt)
    named, rest, unplaced = _places_in(registry, question)
    place_names = [n for n, _ in named]
    not_places = list(unplaced)  # every name read as a place it can't look up: never a condition word
    unread, rest = _set_aside(question, rest, named, unplaced)
    if unread:  # judged as the places that can be read; each name set aside gets a part of its own (#904)
        unplaced = [w for w in unplaced if w not in {u.word for u in unread}]
    low = _as_vaccination(registry, rest).lower()
    implied = coverage.words(low) - coverage.words(rest)  # words read into the question never rank a source
    levels = {lvl for w, lvl in _GEO_WORDS.items() if re.search(rf"\b{w}\b", low)} | {
        _level(k) for _, k in named
    }
    if re.search(r"\bwho regions?\b", low):  # a WHO region is its own level, not a US (HHS) region
        levels.discard("region")
        levels.add("who_region")
    levels = _district_levels(registry, low, levels)
    years = [int(y) for y in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", question)]
    y0, y1 = (min(years), max(years)) if years else (None, None)
    # A rate asked in other words ("how common", "per 100k"): its words ask for a rate, never name a condition (#925).
    rate_phrased = (
        coverage.phrase_pattern(registry.words.rate_phrases) if registry.words.rate_phrases else None
    )
    phrase_words = {
        w for m in (rate_phrased.finditer(low) if rate_phrased else ()) for w in coverage.words(m[0])
    }
    # A rate asked per something other than people ("per 100,000 live births", #1067): its base words never name a
    # condition, and a Census population is never its denominator.
    other_base = _rate_base_asked(registry, low)
    phrase_words |= coverage.words(other_base or "")
    not_topic = set(_GEO_WORDS) | {w.lower() for w in not_places} | phrase_words
    topic_words = {w for w in _tokens(low) if w not in not_topic and not re.fullmatch(r"[\d-]+", w)}
    specific = (
        coverage.question_words(low)
        - not_topic
        - _matching(registry).general
        - coverage.GENERIC_WORDS
        - _STOP
    )
    specific = {
        w
        for w in specific
        if not re.fullmatch(r"[\d-]+", w) and w not in _VOCAB.question_words and w not in _POPULATION_WORDS
    }
    gbd_measure = _GBD_MEASURE.search(question)
    asks_population = _POPULATION.search(low) is not None
    # A question for deaths ("died", "mortality"): words for a measure, never a condition's (_question_words.yaml).
    death_words = registry.words.measures.get("deaths", [])
    asks_deaths = bool(death_words) and coverage.phrase_pattern(death_words).search(low) is not None
    asks_cases = (
        coverage.phrase_pattern(registry.words.measures.get("cases", ["cases"])).search(low) is not None
    )
    # A question for hospitalized patients ("hospitalisation rate"), read the same way from the measure's words.
    hospital_words = registry.words.measures.get("hospitalized", [])
    asks_hospitalized = (
        bool(hospital_words) and coverage.phrase_pattern(hospital_words).search(low) is not None
    )
    # A percent of tests positive ("screening positivity"): positives over the people tested (_question_words.yaml).
    asks_positivity = _asks_positivity(registry, low)
    said = {w.lower() for w in registry.words.question_words}
    # How, when or where the figure is wanted ("season", "hospitalization"): never a fit on its own, but a source
    # whose declared labels also hold these words ranks first among sources that fit as well (the sort below).
    described = {w for w in topic_words if w in said}
    specific -= {w.lower() for w in death_words} | said | _age_group_words(registry)
    specific -= _gate_phrase_words(registry, low)
    if gbd_measure:
        specific -= coverage.words(gbd_measure.group(0))
    asked = coverage.words(low)
    # Whether the question names a condition: a word some source's declared conditions hold, never just a word left
    # over ("get" in "where do I get county population estimates"), so a population question still fits Census.
    hits_by_source = {
        d.id: coverage.condition_hits(specific, coverage.declared_coverage(d).condition_words)
        for d in registry
    }
    names_condition = any(hits_by_source.values())
    # What the question asks about that is not cases in people (isolates), from the sources' own declarations.
    asked_other = _asked_not_in_people(registry, asked, hits_by_source) if specific else []
    # A question in the own words of a source whose every series is gated ("polio vaccination coverage": the
    # coverage sources) about a condition it names: the gate words asked, so a source of the condition's case counts
    # is not its answer (#1021). Read from the series' declared asked_with words only.
    gate_asked = _question_gate_asked(registry, hits_by_source, asked_other, low)
    # "rate", or a rate asked in other words ("per 100,000", "how common"; their own key, which ranks nothing, #925).
    rate_words = [*registry.words.measures.get("rate", []), *registry.words.rate_phrases]
    asks_rate = coverage.phrase_pattern(rate_words).search(low) is not None
    picked_by_source: dict[str, list[str]] = {}
    roles: dict[str, str] = {}
    not_served: set[str] = set()  # sources this server can't read here
    measure_why: dict[str, str] = {}  # sources ruled out for holding another measure than the one asked
    subgroup_why: dict[
        str, dict[str, tuple[str, bool]]
    ] = {}  # by source, by kind asked: (reason, rules it out)
    # Population sources ruled out only for being populations: a rate's denominator when a rate is asked.
    denominators: list[str] = []
    coarser: list[tuple[str, list[str]]] = []  # (source, the named places it reports as a whole): context
    rows: list[list[Any]] = []
    partly_of: dict[str, tuple[str, str]] = {}  # by source id: the asked years it holds, and those it lacks
    # What the question's own words say is read here, once: reading a long question again for every source made
    # the call take seconds.
    whole_question = question.lower()
    # A place right after "County," or "County in" only says which county ("Lehigh County, Pennsylvania"): it is not
    # a place asked of its own, so it never keeps a source that lacks counties (#681).
    own_places = [
        k for n, k in named
        if not re.search(rf"\bcount(?:y|ies)\s*(?:,|in)\s*{re.escape(n.lower())}\b", whole_question)
    ]  # fmt: skip
    kinds = _kinds_asked(registry, low)
    asked_ages = asked_age_groups(registry, low)
    implied |= _figure_kind_words(registry, asked_ages)
    _look_up(engine, registry)
    for ds in registry:
        e = ds.entry
        cov = coverage.declared_coverage(ds)
        hits = _hits_or_asked_with(ds, hits_by_source[e.id], specific)
        why_not: list[str] = []
        unknown: list[str] = []
        if gbd_measure:
            why_not += _modelled_why(gbd_measure.group(0), ds, specific and not hits)
        elif COVARIATE in e.research_areas:
            pass  # no conditions by design: judged beside the disease sources (_covariates_beside_disease)
        elif asks_population and not names_condition and "denominator" in e.research_areas:
            pass  # a population denominator answers a question about population itself, naming no condition
        elif not specific:
            unknown.append("the question names no specific condition (a disease or pathogen)")
        elif "denominator" in e.research_areas:
            why_not.append(DENOMINATOR_ONLY)
        elif e.shape == "registry":
            why_not.append(LISTS_REPORTS)
        elif not cov.condition_words:
            unknown.append("this source doesn't declare which conditions it covers")
        elif not hits:
            why_not.append(NOT_COVERED)
        if unplaced:
            unknown.append(_not_places(unplaced))
        held = {name: cov.holds(key, y0, y1) for name, key in named}
        if outside := [n for n, h in held.items() if h is False]:
            # A place declared for other years only is named as such, as the fact's not_covered years are (#290).
            other_years = [
                n for n, k in named if n in outside and cov.holds(k) is not False and cov.holds_years(y0, y1)
            ]
            if elsewhere := [n for n in outside if n not in other_years]:
                why_not.append(f"covers {cov.place_words} only, not {_listed(elsewhere, 'or')}")
            if other_years:
                why_not.append(
                    f"doesn't declare {_listed(list(dict.fromkeys(other_years)))} for {_year_span(years)}"
                )
        elif cov.place_keys is not None and (cities := [n for n, h in held.items() if h is None]):
            if "city" in e.geography:  # otherwise its levels already say no, below
                unknown.append(
                    f"covers {cov.place_words}, but doesn't declare which cities it reports apart from their "
                    f"states, so not whether it reports {_listed(cities, 'or')}"
                    + _nearest_held(cov, [k for n, k in named if held.get(n) is None])
                )
        elif cov.place_keys is None and named:
            unknown.append(
                f"{UNDECLARED_PLACES}, so it isn't known whether it covers "
                + _listed(list(dict.fromkeys(n for n, _ in named)))
            )
        elif any(h is None for h in held.values()) or (not named and cov.place_keys is None):
            unknown.append(UNDECLARED_PLACES)
        elif not named and not cov.nationwide:
            unknown.append(f"covers {cov.place_words} only; say which place you mean")
        missing = sorted(lvl for lvl in levels if lvl not in e.geography)
        # A level word beside a name that can't be looked up ("Wayne County") names a place of its own; beside a
        # place that can ("Michigan counties") it asks for a breakdown of that place, which a coarser source lacks.
        partly_placed = bool(unplaced) and bool({_level(k) for k in own_places} & set(e.geography))
        level_why, level_unknown = _level_gap(registry, ds, missing, partly_placed, low)
        why_not += [level_why] if level_why else []
        unknown += [level_unknown] if level_unknown else []
        if years and not cov.holds_years(y0, y1):
            why_not.append(f"covers {_years(ds)} only")
        elif years and (gap := cov.years_outside(y0, y1)):
            partly_of[e.id] = (cov.held_words, _listed(gap, "or"))
        if (
            asks_deaths
            and not asks_cases
            and hits
            and not gbd_measure
            and not _answers_deaths(registry, ds, asked)
        ):
            why_not.append(f"holds {_listed(sorted(declared_measures(ds))) or 'no'} figures, not deaths")
            measure_why[e.id] = why_not[-1]
        elif (
            asks_hospitalized
            and not asks_cases
            and hits
            and not _holds_measure(registry, ds, "hospitalized")
            # A question that also uses this source's own gate words ("vaccination") asks for what it holds too.
            and not any(s.asked_with and _gate_used(registry, s, asked) for s in _all_series(ds))
        ):
            why_not.append(
                f"holds {_listed(sorted(declared_measures(ds))) or 'no'} figures, not figures for hospitalized patients"
            )
            measure_why[e.id] = why_not[-1]
        elif (
            asks_positivity and not asks_cases and hits and not _holds_positivity(registry, ds)
            # No gate-word exemption here, unlike hospitalized: "positivity" is a percent word, so it would open the
            # gate of every percent series (vaccination coverage) that is not a percent of tests.
        ):
            why_not.append(f"holds {_listed(sorted(declared_measures(ds))) or 'no'} figures, {NOT_TESTED}")
            measure_why[e.id] = why_not[-1]
        elif _gate_hit_only(ds, hits, gate_asked):
            # Matched on gate words ("vaccination") without a literal condition word match (e.g. MMR for measles,
            # DTaP for pertussis, Hep A/HepB for hepatitis): keep as unknown rather than falsely saying "no".
            unknown.append(_gate_only_why(ds))
        # The question asks for what a coverage source's series hold about a condition (its vaccination coverage):
        # this source's own figures for the condition (its case counts) sit beside that answer as context, still
        # offered, never the lead (#1021).
        beside_gate = _beside_gate(registry, ds, hits, asked, gate_asked)
        why_not.extend(_gated_why(registry, ds, hits, asked, topic_words))
        for kind in kinds:
            split_why, rules_out = _subgroup_reason(registry, ds, kind, kinds, low)
            subgroup_why.setdefault(e.id, {})[kind] = (split_why, rules_out)
            if split_why:
                (why_not if rules_out else unknown).append(split_why)
        if not why_not and engine is not None and (reason := engine.not_served_reason(ds.id)):
            why_not.append(reason)
            not_served.add(e.id)
        # What it contributes (ROLES), from its declarations: the condition labels named, which of them the question
        # picks, whether they count people, and the level it reports at.
        named_labels, picked = _labels_asked(ds, set(hits), asked) if hits else ([], [])
        supports = _what_it_supports(registry, ds, specific, hits)
        picked_by_source[e.id] = picked
        role = "none"
        if picked and not why_not and COVARIATE not in e.research_areas:
            not_people = [x for x in picked if ds.not_a_human_case_count(x)]
            if asked_other and not not_people:
                why_not.append(f"counts cases in people; the question asks about {asked_other[0]}")
                role = "context"
            elif asks_cases and not asked_other and len(not_people) == len(picked) and picked == named_labels:
                # Cases asked of a source whose figures are all something else (isolates tested): never the answer.
                why_not.append(f"counts {ds.not_a_human_case_count(picked[0])}: not cases in people")
                role = "context"
        elif (
            hits
            and level_why
            and why_not == [level_why]
            and (whole := [n for n, k in named if _level(k) in e.geography and cov.holds(k, y0, y1) is True])
        ):
            # Reports the condition for a place the question names, as a whole, at that place's own level, but not
            # the finer level asked inside it ("Wayne County, Michigan": Michigan's figure).
            role = "context"
            coarser.append((e.id, whole))
        elif why_not == [DENOMINATOR_ONLY] and other_base:
            why_not = [
                f"counts people, not {other_base}: the rate asked is per {other_base}, so a population count isn't "
                "its denominator"
            ]
        elif why_not == [DENOMINATOR_ONLY] and asks_rate:
            denominators.append(e.id)
        can = "no" if why_not else "unknown" if unknown else "yes"
        if role == "none":
            role = {"yes": "direct", "unknown": "unknown"}.get(can, "none")
        role, gate_note = _apply_beside_gate(ds, role, gate_asked, beside_gate)
        # A place the source covers only part of still fits, with the caveat in plain words; for the United States
        # the answer names what this source's national row includes (#223).
        partly = (
            [n for _, k in named if (n := cov.partial_note(k, y0, y1) or cov.scope_note(k, y0, y1))]
            if can == "yes"
            else []
        )
        # A "no" gives only its reasons for no; what is unknown besides adds nothing a clinician can act on.
        context = len(described & cov.label_words)
        years_held = len(range(max(y0, cov.year_start), min(y1, cov.year_end or y1) + 1)) if y0 and y1 else 0
        fit = _direct_fit(ds, named_labels, picked) if role == "direct" else "fits"
        # The ages a source covers are declared, not unknown: they go in the reason and leave the verdict alone.
        ages = _asked_age_notes(ds, asked_ages, ruled_out=bool(why_not))
        why = _with_gate_note(
            gate_note, "; ".join([*(why_not or unknown or [fit, *dict.fromkeys(partly)]), *ages])
        )
        roles[e.id] = role
        rows.append([e.id, can, why, supports,
                     (len(unknown), -len(set(hits) - implied), -context, -years_held,
                      sum(u.startswith(UNDECLARED_PLACES) for u in unknown), bool(ages)),
                     *provenance_fields(ds, engine).values()])  # fmt: skip

    _covariates_beside_disease(registry, rows)
    for r in rows:  # a covariate is read beside the disease sources: its role follows its verdict there
        if COVARIATE in registry.get(r[0]).entry.research_areas:
            roles[r[0]] = {"yes": "supporting", "unknown": "unknown"}.get(r[1], "none")
    # A rate asked of a direct source's counts: the population it is divided by supports it (never answers it).
    counted = [
        d
        for sid, role in roles.items()
        if role == "direct" and _count_series(d := registry.get(sid), picked_by_source.get(sid, []))
    ]
    for r in rows:
        if r[0] in denominators and (
            beside := _divided_by(registry, registry.get(r[0]), counted, picked_by_source)
        ):
            counted_here = beside
            roles[r[0]] = "supporting"
            r[2] = (
                f"the denominator of a rate (get_rate) from {_named([d.id for d in counted_here])}'s counts; it "
                f"counts people, not cases, so it is never an answer on its own. "
                f"{_age_words(counted_here, picked_by_source)}"
            )
    # The asked years a fitting or unknown source lacks, beside its verdict: added after the covariates are judged,
    # so neither a partner's gap nor "fits" enters a covariate's reason.
    for r in rows:
        if r[1] in ("yes", "unknown") and r[0] in partly_of:
            holds, lacking = partly_of[r[0]]
            lacks = f"holds {holds} only, so nothing for {lacking}"
            r[2] = f"fits, but {lacks}" if r[2] == "fits" else f"{r[2]}; {lacks}"
    # A county set aside beside a place read ("Detroit and Wayne County"): a source that answers for the place read
    # but has no counties keeps its verdict, and says which level it lacks (#725, #904).
    # The denominator's and context rows say what they add, never this: it describes an answer (#1032 review).
    if bare := [u.label for u in unread if u.county]:
        for r in rows:
            geography = registry.get(r[0]).entry.geography
            if (
                r[1] in ("yes", "unknown")
                and roles.get(r[0]) in ("direct", "unknown")
                and "county" not in geography
            ):
                may = "answers" if r[1] == "yes" else "may answer"
                r[2] = (
                    f"{r[2]}; goes down to {_geography_words(geography)} only, not county, so it {may} for "
                    f"{_listed(place_names)} and not for {_listed(bare)}"
                )
    rank = {"yes": 0, "unknown": 1, "no": 2}

    def order(r: list[Any]) -> tuple[Any, ...]:
        # A source unknown only because it declares no places yet ranks with the sources that fit, by the words it
        # matches, and keeps its verdict (#290; #798 declares their places). Then fewest other unknowns, most
        # condition words matched, then the sources of the ages asked (or that declare none) before those of other ages
        # only, then most of the question's other words its labels hold.
        unknowns, hits, context, years_held, undeclared, other_ages = r[4]
        only_places = r[1] == "unknown" and unknowns == undeclared
        # Among sources that match as well, for a question that names a place, one that declares it ranks before one
        # whose places are undeclared; a question that names none asks nothing of their places.
        return (
            0 if only_places else rank[r[1]],
            unknowns - undeclared,
            hits,
            other_ages,
            context,
            years_held,
            rank[r[1]] if named else 0,
            r[0],
        )

    rows.sort(key=order)
    notes = [
        f"Read as: condition words {_listed(sorted(specific)) or 'none'}, places {_listed(place_names) or 'none'}, "
        f"years {_year_span(years)}.",
        "Public data shows what and where; your hospital's own data, kept in approved systems, answers why.",
        NO_PATIENT_DATA,
    ]
    # One next step, chosen by what kept the sources from fitting.
    if any(r[1] == "yes" for r in rows) or gbd_measure or asks_deaths:
        pass
    elif unplaced:
        notes.append(
            f"{_not_places(unplaced)} ({LOOKS_UP}), so no source is marked as fitting there. What "
            f"to do next: Name a US state, the United States, {_listed([c.name for c in geo.CITIES], 'or')}, or ask "
            "again without the place."
        )
    elif not specific and not asks_population:
        notes.append(
            "No condition was named. What to do next: Name the condition (a disease or pathogen) and ask again."
        )
    elif any(r[1].endswith("unknown") for r in rows):
        notes.append(
            "No source is marked as fitting because none declares all of what was asked yet. What to do next: Use "
            "describe_dataset on a source marked unknown to see its places, conditions and years, then use "
            "get_series."
        )
    else:
        notes.append(NO_SOURCE_FITS + next_step_for("unknown_condition"))
        notes.append(NO_DATA_HERE)
    if coarser and "direct" not in roles.values():
        # The finer level asked is missing coverage, said as such; the figures for the named place as a whole stay
        # as context (#904). "No source reports it" is said only while no source at that level is still unknown.
        asked_levels = sorted(levels - {_level(k) for _, k in named})
        held_names = _listed(
            list(
                dict.fromkeys(
                    n for sid, _ in coarser for n in _series_names(registry.get(sid), picked_by_source[sid])
                )
            )
        )
        places = _listed(list(dict.fromkeys(p for _, ps in coarser for p in ps)))
        maybe = any(
            r[1] == "unknown" and set(asked_levels) & set(registry.get(r[0]).entry.geography) for r in rows
        )
        lead = (
            f"{_COARSER_LEADS[0]} {held_names} by {_listed(asked_levels, 'or')} but don't declare enough to tell"
            if maybe
            else f"{_COARSER_LEADS[1]} {held_names} by {_listed(asked_levels, 'or')}"
        )
        notes.append(
            f"{lead}. {_named([sid for sid, _ in coarser])} report{'s' if len(coarser) == 1 else ''} it for "
            f"{places} as a whole (shown as context in the table). For that figure, use get_series for {places}."
        )
    extra: dict[str, Any] = {"presentation_rules": PRESENTATION_RULES}
    gbd_year = max(search_words.said_years(question), default=None)
    if not any(r[1] == "yes" for r in rows) and not gbd_measure and not asks_deaths:
        # Nothing here fits: the GBD cause the condition words name, as a structured hand-off (outside_registry).
        words = " ".join(sorted(specific))
        gbd = _modelled_burden_calls(registry, words, place_names, gbd_year)
        if gbd:
            extra["outside_registry"] = gbd
    if gbd_measure or asks_deaths:
        # Modelled burden (DALYs, YLLs) or deaths: the IHME GBD connector's call is the first next step, then one
        # line on what this registry holds for the same condition (observed figures only).
        q = read_question(registry, question)
        topic = " ".join(_said_words(question, q)) or " ".join(sorted(specific))
        measure = q.modelled or ("deaths" if asks_deaths else "dalys")
        gbd_places = [*place_names, *q.elsewhere]  # GBD also models places outside the US
        extra["outside_registry"] = (
            [_top_causes_call(gbd_places, gbd_year, measure)]
            if q.ranks_causes
            else gbd_burden_calls(registry, topic, gbd_places, gbd_year, measure)
        )
        # Fits, or reports the condition.
        held_here = [r[0] for r in rows if r[1] != "no" or r[4][1] < 0]
        what = f"{measure[:-1].upper()}s" if measure != "deaths" else "Modelled deaths"
        notes.insert(
            0,
            f"{what} come from the Global Burden of Disease study, which this server never fetches. What to do "
            "next: "
            + (
                "run the IHME GBD connector call given below."
                if not no_gbd_cause(registry, topic)
                else "GBD has no cause for this condition, as noted below, so there is no IHME call to run."
            ),
        )
        notes.insert(
            1,
            "This registry holds observed figures only"
            + (
                f"; for this condition: {_listed(held_here)} (describe_dataset says what each holds; use get_series)."
                if held_here
                else ", and none of them reports this condition."
            ),  # fmt: skip
        )
    settled = (names_condition, asks_population, gbd_measure, asks_deaths)
    _add_papers_call(registry, extra, question, low, rows, settled)
    summary = _feasibility(
        registry,
        Asked(
            condition=_listed(sorted(specific)),
            named=named,
            years=years,
            finer=sorted(levels - {_level(k) for _, k in named}),
            subgroups=list(subgroup_why_kinds(subgroup_why)),
            indexed=names_condition,
            modelled=gbd_measure.group(0).lower() if gbd_measure else "",
        ),
        Found(
            rows=rows,
            roles=roles,
            hits={sid: h for sid, h in hits_by_source.items() if h},
            picked=picked_by_source,
            partly=partly_of,
            coarser=coarser,
            not_served=not_served,
            subgroup_why=subgroup_why,
            measure_why=measure_why,
        ),
    )
    if summary and not (gbd_measure or asks_deaths):  # a GBD hand-off is the answer there: no second one
        # What a clinician reads: the best available answer and the gap that changes how it reads, in plain words.
        # The coded parts are for client programs only (JSON), never in the text.
        plain = _feasibility_said(
            registry,
            summary,
            asked_places=place_names,
            found_coarser=coarser,
            picked=picked_by_source,
            roles=roles,
            hits={r[0]: hits_by_source[r[0]] for r in rows if hits_by_source[r[0]]},  # in the table's order
        )
        # Never two next steps for one gap: the plain sentences replace the generic ones they contradict.
        stale = [*_COARSER_LEADS, "No source is marked as fitting"]
        if names_condition:  # the condition is listed here, so "no data for it" would be false
            stale += [NO_SOURCE_FITS, NO_DATA_HERE]
        if unplaced and coarser:  # "Wayne County, Michigan": the county sentence says what to do
            stale.append(f"{_not_places(unplaced)} ({LOOKS_UP})")
        notes[:] = [n for n in notes if not n.startswith(tuple(stale))]
        notes[1:1] = plain
    if summary and unread:
        # Each name set aside, after the places read: its own part (JSON), and the same in plain words (#904).
        said_of = functools.partial(
            _unread_detail,
            registry,
            named=named,
            rows=rows,
            roles=roles,
            hits=hits_by_source,
            picked=picked_by_source,
        )
        last = max((i for i, p in enumerate(summary) if p["part"].startswith("place: ")), default=0)
        summary[last + 1 : last + 1] = [_part(f"place: {u.label}", "unknown", said_of([u])) for u in unread]
        # In the notes, the bare counties in one sentence and the other names in another: never one gap said twice.
        groups = [g for g in ([u for u in unread if u.county], [u for u in unread if not u.county]) if g]
        sentences = [said_of(g) for g in groups]
        notes.insert(min(len(notes), 2), " ".join(f"{t[0].upper()}{t[1:]}." for t in sentences))
    if summary and fmt == "json":
        extra["feasibility"] = summary
    if engine is not None and any("isn't served by this server" in r[2] for r in rows):
        notes.append(
            "Sources marked as not served here are in the registry but not in this server's data; a copy of the "
            "server on your own computer can load them (see the setup guide)."
        )
    columns = ["source_id", "can_answer", "why", "what_it_supports", "role", *PROVENANCE_COLUMNS]
    extra |= _study_plan(registry, question, rows, picked_by_source, place_names)
    short, cut_note = _briefly(
        columns,
        [[*r[:4], roles[r[0]], *r[5:]] for r in rows],
        _about(registry, hits_by_source, specific),
        fmt,
    )
    return Result(
        columns,
        short,
        [*notes, *cut_note],
        extra=extra,
    ).render(fmt)


# Every source is named. One that can't answer has no figure to cite, so it isn't given a row of its own in the
# text a client reads: the sources are grouped by reason, one line each (#1302). JSON keeps a short row for each.
BRIEF_NO_ROWS = (
    "To keep this answer readable, a source marked no takes one short line: why, its licence and, if it covers a "
    "condition you asked about, what it holds. None is left out: describing a source gives the rest."
)
GROUPED_NO_ROWS = (
    "Sources that can't answer, grouped by reason (describe_dataset gives each one's licence and more):"
)
NOT_COVERED = "doesn't cover this condition"
LISTS_REPORTS = "lists abstracts or published reports, not counts or rates"
_NO_ROW_KEEPS = frozenset({"source_id", "can_answer", "why", "role", "licence"})


def _about(registry: Registry, hits: Mapping[str, set[str]], specific: set[str]) -> set[str]:
    """The sources that cover a condition asked, by the same words their verdict was judged on."""
    return {ds.id for ds in registry if _hits_or_asked_with(ds, hits[ds.id], specific)}


def _briefly(
    columns: Sequence[str], rows: list[list[Any]], about: Collection[str], fmt: Fmt
) -> tuple[list[list[Any]], list[str]]:
    """The rows to show and the notes on the sources that can't answer. In text, each reason is said once with its
    sources' names (the ones `about` the condition asked first); a "no" row shown as context stays in the table."""
    cannot = sorted((r for r in rows if r[1] == "no"), key=lambda r: (r[0] not in about, r[2], r[0]))
    if not cannot:
        return rows, []
    fits = [r for r in rows if r[1] != "no"]
    if fmt == "json":
        return [*fits, *_short_rows(columns, cannot, about)], [BRIEF_NO_ROWS]
    at = columns.index("role")
    context = [r for r in cannot if r[at] == "context"]
    reasons: dict[str, list[str]] = {}
    for r in cannot:
        if r[at] != "context":
            # A source that covers the condition asked keeps its whole reason; any other is grouped by its first.
            why = str(r[2]) if r[0] in about else str(r[2]).split("; ")[0]
            reasons.setdefault(why, []).append(r[0])
    lines = [f"  {why}: {', '.join(ids)}." for why, ids in reasons.items()]
    return [*fits, *_short_rows(columns, context, about)], [GROUPED_NO_ROWS, *lines] if lines else []


def _short_rows(
    columns: Sequence[str], rows: Sequence[Sequence[Any]], about: Collection[str]
) -> list[list[Any]]:
    keep = {i for i, c in enumerate(columns) if c in _NO_ROW_KEEPS}
    related = keep | {i for i, c in enumerate(columns) if c == "what_it_supports"}
    return [[v if i in (related if r[0] in about else keep) else "" for i, v in enumerate(r)] for r in rows]


def _about_literature(question: str, meetings: Sequence[str]) -> bool:
    """Whether the question is about papers or abstracts, whatever else it says. The one exception: a request to plan
    a study that also asks for data is answered from the data, with the literature searches as steps of its plan."""
    if meetings:
        return True
    if not _LITERATURE.search(question):
        return False
    return not (_planning(question) and coverage.phrase_pattern(_VOCAB.data_phrases).search(question))


def _planning(question: str) -> bool:
    return coverage.phrase_pattern(_VOCAB.planning_phrases).search(question) is not None


def _study_plan(
    registry: Registry, question: str, rows: Sequence[Sequence[Any]], picked: Mapping[str, list[str]],
    places: Sequence[str],
) -> dict[str, list[str]]:  # fmt: skip
    """For a question asking for help planning a study, the calls to run in order: the registry's from the series of
    the best-fitting source, saying which it is; the searches under the disease's name; and GBD's figure, as
    background unless its scope is declared the same. Every place and the years asked are kept. {} for any other
    question (a plain count or rate is pointed at no other tool, #1302)."""
    if not _planning(question):
        return {}
    found = _planned_series(registry, question, rows, picked, places)
    if found is None:
        return {}
    ds, s = found
    years = search_words.said_years(question)
    span = (min(years), max(years)) if years else (None, None)
    word, names = _asked_names(registry, question, s.condition)
    usable = {r[0] for r in rows if r[1] != "no"}
    score = _named_as(question, places)
    ds, s = _fuller_named(registry, word, (ds, s), usable, score)
    choices = _series_choices(registry, word, (ds, s), usable, score)
    steps, background = _gbd_for_plan(registry, ds, s, places, span)
    steps = [*_registry_steps(word, choices, places, span), *steps, *_literature_steps(registry, names)]
    return {"plan": next_steps.plan(steps), "gbd_context": next_steps.background(background)}


def _base_name(condition: str) -> str:
    """A condition label without its qualifier: "Candida auris, clinical" -> "Candida auris"."""
    return re.split(r",| \(", condition)[0].strip()


# The kinds of declared synonym that name the same condition or its organism; a part_of name is a narrower one.
_WIDENING = frozenset({"abbreviation", "organism", "other_name"})


def _asked_names(registry: Registry, question: str, condition: str) -> tuple[str, list[str]]:
    """(the condition as the question names it, that name and its declared synonyms for a search). A name is a
    condition's own, without qualifier, or a declared synonym of it; where the question holds none of the planned
    condition's, the condition's own. A series' title is never one."""
    synonyms = [x for ds in registry for x in ds.semantic.condition_synonyms]
    named = {_base_name(x.condition): _base_name(x.condition) for ds in registry for x in ds.semantic.series}
    named |= {x.synonym: _base_name(x.labels[0]) for x in synonyms}
    planned = coverage.words(_base_name(condition).lower())
    asked = f" {norm_label(question)} "
    found = sorted(
        (
            n
            for n, own in named.items()
            if f" {norm_label(n)} " in asked and coverage.words(own.lower()) & planned
        ),
        key=lambda n: (-len(n), n),
    )
    word = found[0] if found else _base_name(condition)
    own = named.get(word, word)
    others = [
        x.synonym
        for x in synonyms
        if x.kind in _WIDENING and any(_base_name(label).casefold() == own.casefold() for label in x.labels)
    ]
    names = [word, own, *sorted(others), *_all_names(word)]
    return word, list({n.casefold(): n for n in names}.values())


def _choices_said(choices: Sequence[tuple[str, str]]) -> str:
    """The series to choose from: the first few by name, the rest as a count."""
    said = ", ".join(f"'{c}' ({sid})" for c, sid in choices[:MAX_CHOICES])
    more = len(choices) - MAX_CHOICES
    return said + (f", and {more} more (describe_dataset says what each source holds)" if more > 0 else "")


MAX_CHOICES = 4


def _named_as(question: str, places: Sequence[str]) -> Callable[[Series], int]:
    """How much of the question a series' own names hold, places aside: a question naming a stage ("late syphilis")
    is planned on that stage's series, not on whichever stage is listed first."""
    asked = coverage.words(question.lower()) - coverage.words(" ".join(places).lower())
    asked -= _STOP | coverage.GENERIC_WORDS  # "a", "of" and "cases" are in most names and say nothing
    return lambda s: len(asked & coverage.words(f"{s.condition} {s.label}".lower()))


def _planned_series(
    registry: Registry, question: str, rows: Sequence[Sequence[Any]], picked: Mapping[str, list[str]],
    places: Sequence[str],
) -> tuple[Dataset, Series] | None:  # fmt: skip
    """The series that holds the condition asked and most of the question's words, from the best-fitting source that
    has one."""
    held = [
        (ds, s)
        for ds in (registry.get(row[0]) for row in rows if row[1] == "yes")
        for s in ds.semantic.series
        if {norm_label(x) for x in picked.get(ds.id, [])} & {norm_label(s.condition), norm_label(s.label)}
    ]
    score = _named_as(question, places)
    return max(held, key=lambda m: score(m[1]), default=None)


def _fuller_named(
    registry: Registry, word: str, planned: tuple[Dataset, Series], usable: Collection[str],
    score: Callable[[Series], int],
) -> tuple[Dataset, Series]:  # fmt: skip
    """The series the question names more fully than the planned one, wherever it is held: the source ranking reads
    the disease's words, not a stage's."""
    named = max(series_for(registry, word), key=lambda m: (score(m[1]), m[0].id in usable), default=planned)
    return named if score(named[1]) > score(planned[1]) else planned


def _series_choices(
    registry: Registry, word: str, planned: tuple[Dataset, Series], usable: Collection[str],
    score: Callable[[Series], int],
) -> list[tuple[str, str]]:  # fmt: skip
    """(condition label, source id) for each different series the condition asked reads, in the sources that can
    answer, the planned one first; where the question names one of them more fully than the rest, only those. Labels
    count different things, so none is chosen for the clinician."""
    matches = [planned, *(m for m in series_for(registry, word) if m[0].id in usable)]
    best = score(planned[1])
    choices: dict[str, tuple[str, str]] = {}
    for ds, s in (m for m in matches if score(m[1]) >= best):
        label = re.sub(r"[†‡§*]+$", "", s.condition)  # the publisher's footnote marks aren't part of the name
        choices.setdefault(norm_label(label), (label, ds.id))
    return list(choices.values())


def _registry_steps(
    word: str, choices: Sequence[tuple[str, str]], places: Sequence[str], span: tuple[int | None, int | None]
) -> list[next_steps.Step]:
    y0, y1 = span
    asked: dict[str, Any] = {"locations": list(places)} if places else {}
    asked |= {"year_start": y0, "year_end": y1} if y0 else {}
    years = {"year_start": y0, "year_end": y1} if y0 != y1 else {}  # a trend needs more than one year
    one = choices[0] if len(choices) == 1 else None
    if one:
        first = next_steps.registry_call("get_series", "The observed figures, with their flags.",
                                         condition=one[0], **asked, source_id=one[1])  # fmt: skip
        trends = [
            next_steps.registry_call("get_trend", "Whether they are rising.", condition=one[0], location=place,
                                     **years, source_id=one[1])
            for place in places
        ]  # fmt: skip
    else:
        what = f"The observed figures, with their flags, from these series: {_choices_said(choices)}. " \
               "They count different things, so keep them apart."  # fmt: skip
        first = next_steps.registry_call("get_series", what, condition=word, **asked)
        trends = [
            replace(
                next_steps.registry_call(
                    "get_trend", "Whether one series is rising.", location=place, **years
                ),
                needs="condition and source_id: one of the series in step 1",
            )
            for place in places
        ]
    prior = next_steps.registry_call(
        "find_prior_work", "Abstracts and case reports held here.", condition=word
    )
    return [first, *trends, prior]


def _literature_steps(registry: Registry, names: Sequence[str]) -> list[next_steps.Step]:
    query = _search_query(registry, "; ".join(names), " OR ")
    unstudied = "Finding none doesn't show the topic is unstudied."
    pubmed = [
        replace(next_steps.pubmed_search(query),
                why=f"Published papers, which are held here only in part. {unstudied}")
    ] if query else []  # fmt: skip
    why = f"Follow-on work, meeting abstracts and papers outside PubMed. {unstudied}"
    return [*pubmed, replace(next_steps.openalex_search(query), why=why)]


def _scope_said(name: str, scope: Scope | None) -> str:
    """How what GBD's cause or pathogen covers compares with the figures here, as declared and no further."""
    if scope == "same":
        return f"GBD's {name} is declared to cover the same cases"
    if scope == "broader":
        return f"GBD's {name} covers more than what these figures count"
    if scope == "narrower":
        return f"GBD's {name} covers less than what these figures count"
    return f"GBD's {name} may not cover exactly the same cases"


def _gbd_for_plan(
    registry: Registry, ds: Dataset, s: Series, places: Sequence[str], span: tuple[int | None, int | None]
) -> tuple[list[next_steps.Step], list[next_steps.Step]]:
    """(steps, background): GBD's modelled figure for the series' condition. It is a step of the plan only where its
    scope is declared the same; otherwise background with why, and nothing where the cause is declared broader."""
    xw = next((g for g in ds.entry.gbd.causes if g.condition == s.condition), None)
    measure = s.gbd_measure(registry.words.gbd_measure_for_series_measure)
    if xw is None or not measure or not places:
        return [], []
    scope = _scope_for(registry, ds, s, xw)
    y0, y1 = span
    end = min(y1 or GBD_LAST_YEAR, GBD_LAST_YEAR)
    step = _row_step(xw, scope, _gbd_places(places), end, y0, end, measure)
    if step is None:
        return [], []
    if scope == "same":
        said = s.gbd_counterpart.note if s.gbd_counterpart else ""
        return [step.because(f"GBD's modelled figure for the same condition. {said}".rstrip())], []
    why = f"Background only: not a counterpart to the observed figures. {_scope_said(xw.pathogen or xw.cause, scope)}."
    if xw.pathogen and measure not in ETIOLOGY_MEASURES:
        why += f" {_pathogen_deaths_said(measure)}."
    if s.measure == "cases":
        why += f" {REPORTED_CASES_SAID}"
    return [], [step.because(why)]


# The county note of #922, said by the feasibility sentences instead whenever they speak (never twice).
_COARSER_LEADS = ("Some sources may report", "No source here reports")


def _plain_name(ds: Dataset) -> str:
    """A source as a clinician would name it: its agency and the short form of its title ("CDC NNDSS Weekly
    Data"), never its id."""
    title = re.split(r" \(|: ", ds.entry.title)[0].strip()
    return title if title.startswith(ds.entry.agency) else f"{ds.entry.agency} {title}"


def _feasibility_said(
    registry: Registry,
    parts: Sequence[Mapping[str, str]],
    *,
    asked_places: Sequence[str],
    found_coarser: Sequence[tuple[str, list[str]]],
    picked: Mapping[str, list[str]],
    roles: Mapping[str, str],
    hits: Mapping[str, set[str]],
) -> list[str]:
    """The feasibility summary as a helpful colleague would say it: one sentence with the best available answer
    and a next step, then at most two on the gaps that change how it reads. No status codes and no source ids;
    a gap is never a zero; how current a copy is is never volunteered (ADR 0022 section 4). Where the
    declarations can't decide, it says what is known and leaves the judgement to the reader (ADR 0018)."""
    by = {p["part"]: p for p in parts}
    status = {k: p["status"] for k, p in by.items()}

    def counts_people(sid: str) -> bool:
        ds = registry.get(sid)
        return any(not ds.not_a_human_case_count(x) for x in picked.get(sid, [])) or not picked.get(sid)

    # The table's order, with sources whose figures count people first: the one named is the closest to a case count.
    listing = sorted((sid for sid, h in hits.items() if h), key=lambda sid: not counts_people(sid))
    direct = [sid for sid in listing if roles.get(sid) == "direct"]
    measure_blocked = {sid for sid in listing if sid in by.get("measure", {}).get("detail", "")}

    def names(ids: Sequence[str]) -> str:
        return _plain_name(registry.get(ids[0])) if ids else "A source here"  # the best-ranked one

    def what(ids: Sequence[str]) -> str:
        sid = ids[0] if ids else ""
        labels = picked.get(sid, []) if sid else []
        found = list(dict.fromkeys(_series_names(registry.get(sid), labels))) if sid else []
        if len(found) > 2:  # many series for one condition (each drug tested): the condition's own name
            found = list(labels)
        return _listed([re.sub(r"[†‡§*]+$", "", n).strip() for n in found[:2]]) or "it"

    where = f" for {_listed(list(asked_places))}" if asked_places else ""
    cond = status.get("condition")
    if cond == "not_indexed":
        return [
            "None of the public sources here tracks the condition you asked about. That isn't evidence of zero "
            "cases: your state health department, or search_datasets under another name for it, may find it."
        ]
    if cond == "not_served":
        unread = [sid for sid in listing if roles.get(sid) != "direct"]
        return [
            f"{names(unread)} tracks {what(unread)}, but this server doesn't serve it; a copy of the server on your "
            "own computer can load it (see the setup guide)."
        ]
    out: list[str] = []
    if direct:
        lead = f"{names(direct)} has {what(direct)}{where}; get_series gives the numbers."
        out.append(lead)
    elif cond == "unknown":
        maybe = [sid for sid in listing if roles.get(sid) == "unknown"]
        place = asked_places[0] if asked_places else "the place you mean"
        out.append(
            f"{names(maybe)} may have {what(maybe)}{where}, but doesn't say which places and years it covers; "
            f"get_series for {place} shows whether it has rows."
        )
    gaps: list[str] = []
    level = next((p for k, p in by.items() if k.startswith("level: ")), None)
    if level is not None and level["status"] == "no_match":
        lvl = level["part"].removeprefix("level: ")
        if found_coarser:
            sid, places = found_coarser[0]
            gaps.append(
                f"No public source here breaks {what([sid])} down by {lvl}; {names([sid])}'s figure for "
                f"{_listed(places)} as a whole is the closest: use get_series for {_listed(places)}."
            )
        else:
            gaps.append(f"No public source here breaks {what(listing)} down by {lvl}.")
    elif level is not None and level["status"] == "unknown":
        gaps.append(
            f"Whether any source here reports it by {level['part'].removeprefix('level: ')} isn't declared yet."
        )
    for k, p in by.items():
        if k.startswith("place: ") and p["status"] == "no_match":
            gaps.append(f"None of the sources that track {what(listing)} covers {k.removeprefix('place: ')}.")
    years = by.get("years")
    pool = direct or listing
    if years is not None and years["status"] in ("partial_period", "no_match"):
        sid = next((x for x in pool if x in years["detail"]), pool[0] if pool else "")
        if sid:
            src = registry.get(sid)
            gaps.append(
                f"{names([sid])} covers {_span_held(src)}, so there is no figure for the other years you asked "
                "about, which isn't the same as zero cases."
            )
    for k, p in by.items():
        if k.startswith("subgroup: ") and p["status"] == "no_match":
            said = k.removeprefix("subgroup: ")
            gaps.append(
                f"{names(pool)} doesn't break {what(pool)} down by {said}; the overall figure is the closest."
            )
        elif k.startswith("subgroup: ") and p["status"] == "unknown":
            gaps.append(f"By {k.removeprefix('subgroup: ')}: {p['detail'].split(' ', 1)[1]}.")
    measure = by.get("measure")
    untested = (
        [x for x in listing if x in measure_blocked and NOT_TESTED in measure["detail"]] if measure else []
    )
    if untested and not direct:
        # A percent positive asked of counts alone: the counts are the best there is, and the number tested is the
        # gap. It leads when nothing else does, and follows a lead that can't give a percent positive either; a
        # source that may publish its own percent positive leads alone, with no gap of another source stacked on it.
        said_untested = (
            f"{names(untested)} has {what(untested)}{where}, but not how many people were tested, so the percent "
            "positive can't be worked out from it; get_series gives the counts."
        )
        if not out:
            out.append(said_untested)
        elif not any(_holds_positivity(registry, registry.get(sid)) for sid in listing):
            gaps.append(said_untested)
    elif measure is not None and measure["part"] == "measure" and not direct:
        sid = next((x for x in listing if x in measure_blocked), "")
        if sid:
            held = measure["detail"].split(f"{sid} holds ", 1)[-1].split(";")[0]
            gaps.append(f"{names([sid])} has {held}.")
    if not direct and not out:
        best = (
            [sid for sid, _ in found_coarser]
            or [sid for sid in listing if sid not in measure_blocked]
            or listing
        )
        out.append(f"{names(best)} tracks {what(best)}, but not quite as you asked:")
    return out + gaps[:2]


# Why a source of a condition's own figures (its case counts) is not the answer to a question in another source's
# gate words about it ("polio vaccination coverage"), #1021.
NOT_ASKED = "figures asked about"
# Why a source of counts alone can't answer a percent of tests positive (suggest_datasets' measure gap).
NOT_TESTED = "not the number of people tested, so no percent positive can be worked out from it"


# What each part of a question comes to (#904): suggest_datasets' feasibility summary, for client programs only
# (fmt="json"). A clinician reads _feasibility_said's plain sentences instead, never these codes. None is a zero.
FEASIBILITY = (
    "answerable",  # a direct source holds it, or (for one part) a source that lists the condition covers it
    "listed",  # the condition: a source lists it, and another part says what keeps it from answering
    "partial_period",  # a source holds some of the years asked, nothing for the others
    "no_match",  # no source that lists the condition covers this part
    "not_indexed",  # no source here lists the condition at all
    "not_served",  # a source that lists it isn't served by this server
    "unknown",  # a source may hold it but not enough is declared yet to tell
    "per_row",  # provisional or final: given on each row by get_series, not declared per year yet (ADR 0022)
)
# The one way every part says a gap is not a count.
NOT_ZERO = "no figure here, which is not zero cases"


@dataclass
class Asked:
    """The parts of a question the feasibility summary reads: what suggest_datasets read it as."""

    condition: str
    named: list[tuple[str, str]]
    years: list[int]
    finer: list[str]  # levels asked below every place named ("county" in "Wayne County, Michigan")
    subgroups: list[str]
    indexed: bool  # some source lists a condition word of the question
    modelled: str = ""  # a measure only GBD models (DALYs), when asked


@dataclass
class Found:
    """What suggest_datasets found for each source, as the feasibility summary reads it."""

    rows: list[list[Any]]
    roles: dict[str, str]
    hits: dict[str, set[str]]  # the sources that list the condition asked
    picked: dict[str, list[str]]
    partly: dict[str, tuple[str, str]]
    coarser: list[tuple[str, list[str]]]
    not_served: set[str]
    subgroup_why: dict[str, dict[str, tuple[str, bool]]]
    measure_why: dict[str, str] = field(default_factory=dict)


def subgroup_why_kinds(subgroup_why: Mapping[str, Mapping[str, Any]]) -> dict[str, None]:
    """The subgroup kinds a question asked by, in the order they were read."""
    return dict.fromkeys(k for by_kind in subgroup_why.values() for k in by_kind)


def _part(part: str, status: str, detail: str) -> dict[str, str]:
    return {"part": part, "status": status, "detail": detail}


def _they(ids: Sequence[str], one: str, many: str) -> str:
    """Source ids with the verb that agrees with how many they are: "x lists it", "x and y list it"."""
    return f"{_named(ids)} {one if len(ids) == 1 else many}"


def _span_held(ds: Dataset) -> str:
    """The years a source declares, in the words a question's years are read in ("2022 to 2024", "2022 onward")."""
    start, end = ds.entry.years.start, ds.entry.years.end
    return f"{start} onward" if end is None else _year_span([start, end])


def _covering_a_place(registry: Registry, listing: list[str], q: Asked) -> list[str]:
    """The listed sources whose groups can stand for the question's. One that covers none of the places asked about
    can't split its figures for them (a Michigan-only race table says nothing about Ohio by race), unless none of
    the listed sources covers one, when they are all kept."""
    keys = [k for _, k in q.named]
    placed = [
        sid
        for sid in listing
        if not keys or any(coverage.declared_coverage(registry.get(sid)).holds(k) is not False for k in keys)
    ]
    return placed or listing


def _feasibility(registry: Registry, q: Asked, f: Found) -> list[dict[str, str]]:
    """Which parts of the question the declarations can answer, each with one status (FEASIBILITY) and its reason
    in plain words. Read only from what suggest_datasets already found and the sources' declared coverage: nothing
    is fetched, and how current a copy is is never volunteered (ADR 0022 section 4). A part is blamed only for its
    own gap: a source ruled out for its years still covers the place it declares, and still publishes the subgroups
    it declares."""
    if not q.condition:
        return []
    if not q.indexed:
        return [_part("condition", "not_indexed", f"no source here lists {q.condition}: {NOT_ZERO}")]
    direct = [sid for sid, r in f.roles.items() if r == "direct" and sid in f.hits]
    listing = list(f.hits)
    can = {r[0]: r[1] for r in f.rows}
    maybe = [sid for sid in listing if can.get(sid) == "unknown"]
    y0, y1 = (min(q.years), max(q.years)) if q.years else (None, None)
    out: list[dict[str, str]] = []
    if direct:
        names = [n for sid in direct for n in _series_names(registry.get(sid), f.picked.get(sid, []))]
        out.append(
            _part("condition", "answerable", f"{_listed(list(dict.fromkeys(names)))} ({_named(direct)})")
        )
    elif unread := [sid for sid in listing if sid in f.not_served]:
        out.append(
            _part(
                "condition",
                "not_served",
                f"{_they(unread, 'lists', 'list')} it, but this server doesn't serve it",
            )
        )
    elif maybe:
        out.append(
            _part(
                "condition",
                "unknown",
                f"{_named(maybe)} may hold it, but not enough is declared yet (places, for example) to tell; "
                "describe_dataset says what each holds",
            )
        )
    else:
        out.append(
            _part(
                "condition",
                "listed",
                f"{_they(listing, 'lists', 'list')} it; the parts below say what keeps "
                f"{'it' if len(listing) == 1 else 'them'} from answering",
            )
        )
    if q.modelled:
        out.append(
            _part(f"measure: {q.modelled}", "no_match", "a modelled GBD estimate, which no source here holds; "
                  "the IHME GBD connector call is in outside_registry")
        )  # fmt: skip
    elif not direct and (blocked := [sid for sid in listing if sid in f.measure_why]):
        out.append(
            _part("measure", "no_match", "; ".join(f"{sid} {f.measure_why[sid]}" for sid in blocked[:3]))
        )
    for name, key in q.named:
        # Any year: a place declared for other years only is covered, and the years part says which (#290).
        held = {sid: coverage.declared_coverage(registry.get(sid)).holds(key) for sid in listing}
        covering = [sid for sid in direct] or [sid for sid, h in held.items() if h is True]
        if covering:
            out.append(_part(f"place: {name}", "answerable", f"{_they(covering, 'covers', 'cover')} {name}"))
        elif undeclared := [sid for sid, h in held.items() if h is None]:
            out.append(
                _part(
                    f"place: {name}",
                    "unknown",
                    f"{_they(undeclared, "doesn't", "don't")} declare whether {name} is covered; get_series for "
                    f"{name} says whether there are rows for it",
                )
            )
        else:
            out.append(
                _part(f"place: {name}", "no_match", f"no source that lists the condition covers {name}")
            )
    whole = {p: sid for sid, places in f.coarser for p in places}
    for level in q.finer:
        if direct:
            continue
        at_level = [sid for sid in listing if level in registry.get(sid).entry.geography]
        if unsure := [sid for sid in at_level if sid in maybe]:
            out.append(
                _part(
                    f"level: {level}",
                    "unknown",
                    f"{_named(unsure)} may report by {level}, but not enough is declared yet to tell; "
                    "describe_dataset says what each holds",
                )
            )
        elif at_level:
            out.append(
                _part(
                    f"level: {level}",
                    "answerable",
                    f"{_they(at_level, 'reports', 'report')} by {level}; the other parts say what keeps "
                    f"{'it' if len(at_level) == 1 else 'them'} from answering",
                )
            )
        else:
            held_names = list(
                dict.fromkeys(
                    n for sid, _ in f.coarser for n in _series_names(registry.get(sid), f.picked.get(sid, []))
                )
            )
            what = _listed(held_names) or q.condition
            pronoun = "them" if len(held_names) > 1 else "it"
            near = (
                f"; {_they([sid for sid, _ in f.coarser], 'reports', 'report')} {pronoun} for "
                f"{_listed(list(whole))} as a whole"
                if whole
                else ""
            )
            out.append(
                _part(f"level: {level}", "no_match", f"no source here reports {what} by {level}{near}")
            )
    if q.years:
        span = _year_span(q.years)
        pool = direct or listing
        dss = [registry.get(sid) for sid in pool]
        holding = [d.id for d in dss if coverage.declared_coverage(d).holds_years(y0, y1)]
        if full := [sid for sid in holding if sid not in f.partly]:
            out.append(_part("years", "answerable", f"{_they(full, 'covers', 'cover')} {span}"))
        elif partial := [sid for sid in holding if sid in f.partly]:
            sid = partial[0]
            holds, lacking = f.partly[sid]
            out.append(
                _part(
                    "years",
                    "partial_period",
                    f"{sid} holds {holds} only, so nothing for {lacking}: {NOT_ZERO}",
                )
            )
        else:
            spans = "; ".join(f"{d.id} covers {_span_held(d)}" for d in dss[:3])
            out.append(_part("years", "no_match", f"{spans}, so nothing for {span}: {NOT_ZERO}"))
    if direct:
        out.append(
            _part(
                "provisional or final",
                "per_row",
                "which years the publisher calls provisional isn't declared per year yet; get_series gives each "
                "row's own status (the Final or provisional column)",
            )
        )
    placed = _covering_a_place(registry, listing, q)
    for kind in q.subgroups:
        said = breakdown_words(kind)
        why = {sid: f.subgroup_why.get(sid, {}).get(kind, ("", False)) for sid in placed}
        publishes = [sid for sid, (reason, _) in why.items() if not reason]
        if able := [sid for sid in publishes if sid in direct]:
            out.append(
                _part(
                    f"subgroup: {said}", "answerable", f"{_they(able, 'publishes', 'publish')} it by {said}"
                )
            )
        elif publishes:
            out.append(
                _part(
                    f"subgroup: {said}",
                    "answerable",
                    f"{_they(publishes, 'publishes', 'publish')} it by {said}; the other parts say what keeps "
                    f"{'it' if len(publishes) == 1 else 'them'} from answering",
                )
            )
        elif partial := [sid for sid, (reason, rules_out) in why.items() if reason and not rules_out]:
            out.append(_part(f"subgroup: {said}", "unknown", f"{partial[0]} {why[partial[0]][0]}"))
        else:
            ruled = [sid for sid, (reason, rules_out) in why.items() if rules_out]
            out.append(
                _part(
                    f"subgroup: {said}",
                    "no_match",
                    f"{_they(ruled, "doesn't", "don't")} publish it by {said}",
                )
            )
    return out


def _year_span(years: Sequence[int]) -> str:
    """The years a question asks about, as the span it is read as: "any", "2024" or "2019 to 2021"."""
    return (
        "any"
        if not years
        else str(min(years))
        if min(years) == max(years)
        else f"{min(years)} to {max(years)}"
    )


def _quoted(words: Sequence[str]) -> str:
    return _listed([f"'{w}'" for w in words])


def _not_places(words: Sequence[str]) -> str:
    """'Lagos' isn't a place / 'Lagos' and 'Brazil' aren't places, ... this server can look up."""
    one = len(words) == 1
    return f"{_quoted(words)} {'isn' if one else 'aren'}'t {'a place' if one else 'places'} this server can look up"


# ------------------------------------------------------------------------------------------ series


# A footnote marker a publisher prints after a name: digits, or the asterisk, dagger, double dagger or section sign.
_FOOTNOTE_MARKER = r"[0-9*†‡§]+"


def _place_of(col: Column, text: str) -> geo.Place | None:
    """The place a label names: as written, or, when the contract's renamedLabels map it to the same name with only
    a footnote marker after it (such as 'United States1'), the place that name is. A rename to any other name never
    makes a label a place here: a drafted rename of a sub-area to its state ('Chicago' to 'Illinois') must not
    serve the sub-area as the whole state. A footnote can still mean a part (New York State without New York
    City), which the column's partialPlaces declares."""
    p = geo.place(col.place_name(text) or text)
    if p is not None:
        return p
    key, target = label_key(text), col.canonical_label(text)
    if target != key and re.fullmatch(re.escape(target) + _FOOTNOTE_MARKER, key):
        return geo.place(target)
    return None


def _only_state(ds: Dataset) -> geo.Place | None:
    """The one US state a source declares it covers, alone or with places inside it (contract conformedDimensions),
    or None."""
    places = ds.contract.conformed_places
    keys = {p.key for p in places if p.key}
    # A legislative district has no key of its own: it counts for the state it is declared inside.
    keys |= {p.parent for p in places if p.level == "legislative_district" and p.parent}
    whole = min(keys, key=len, default="")
    inside = bool(whole) and all(k.startswith(whole) for k in keys)
    state = geo.place(whole.removeprefix("US-")) if inside else None
    return state if state is not None and state.level == "state" else None


def _district_words(said: str, state: geo.Place) -> str:
    """A legislative district's words without the state's own name or "state" before them, and without a leading
    zero on its number: "Michigan's State Senate District 03" is "senate district 3". Other words are unchanged."""
    owner = rf"(?:(?:{norm_label(state.name)}(?: s)?|{state.postal.lower()}|state) )+"
    said = re.sub(rf"^{owner}(?=(?:senate|house) district \d)", "", said)
    return re.sub(r"^((?:senate|house) district )0+(?=\d)", r"\1", said)


def _place_key(col: Column, within: geo.Place | None = None) -> Callable[[str], str]:
    """How a place label is compared with a place asked for: the place geo.py knows it as (directly or through the
    contract's renamed labels), else the label's key with the contract's renamed labels mapped back. In a source that
    covers one state (``within``), a place is the same with or without that state after it ("Flint, Michigan",
    "Flint, MI"), and a name the contract says people ask by (askedAs) is the label it stands for.
    A US territory's declared names are one place, whichever of them the label or the question uses."""
    names = {norm_label(asked): label for asked, label in col.asked_as}

    def key(text: str) -> str:
        p = _place_of(col, text)
        if p:
            return p.name
        head, comma, tail = text.rpartition(",")
        if comma and head.strip() and within is not None and geo.place(tail.strip()) == within:
            text = head
        territory = geo.territory_name(text)
        asked = names.get(norm_label(text)) or names.get(norm_label(territory or ""))
        said = norm_label(col.canonical_label(asked) if asked else territory or col.canonical_label(text))
        return _district_words(said, within) if within is not None else said

    return key


def may_hold_places(ds: Dataset, s: Series, locations: Sequence[str]) -> bool:
    """Whether series s could hold any of the places asked, from declarations only (nothing is read): False only
    when the series' place column has a contract enum (every place it takes) and none of them is a place asked.
    With no places asked, or no enum, it can. Pure, so a caller can filter sources before fetching any.

    Nothing checks the enum against the data yet (no dbt accepted_values test is generated from it), so
    _match_places trusts it only for a source read live, where a needless fetch costs minutes; a stored copy is
    always read, so a place the publisher added since the contract was written is never hidden."""
    if not locations or s.location_dimension is None:
        return True
    col = ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
    if not col.enum:
        return True
    key = _place_key(col, _only_state(ds))
    return bool({key(v) for v in col.enum} & {key(loc) for loc in locations})


def _match_places(
    engine: Engine, ds: Dataset, s: Series, locations: Sequence[str]
) -> tuple[dict[Any, str], list[str]]:
    """Map the dataset's own location labels to the places asked for: (raw label -> place name, unmatched).

    A label the publisher renamed between years (declared in the contract) matches the place its earlier
    label does, so both years come back under one name; a label the contract maps to a place's name (a footnote
    marker printed after it, such as 'United States1') matches that place.
    """
    assert s.location_dimension is not None  # noqa: S101 - callers check; a series without places has none
    col = ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
    key = _place_key(col, _only_state(ds))
    # Series.place_is on a series by place: every row is a part of that place, so naming it reads them all.
    whole = [a for a in locations if s.place_is is not None and geo.same_place(a, s.place_is)]
    wanted = {loc: key(loc) for loc in locations}
    if ds.entry.tier == "live" and not may_hold_places(ds, s, locations):
        # A source read live from the publisher whose contract lists every place the column takes, none of them
        # asked for, is never fetched for it.
        return {}, list(locations)
    raw_values = engine.distinct_values(ds.id, col.name)
    if ds.entry.level == "international":
        return _match_countries(col, raw_values, locations)
    out: dict[Any, str] = {}
    for raw in raw_values:
        k = key(str(raw))
        if not locations or whole or k in wanted.values():
            out[raw] = k if _place_of(col, str(raw)) else col.display_label(str(raw))
    got = {key(v) for v in out.values()}
    return out, [a for a, k in wanted.items() if k not in got and not (a in whole and out)]


def _match_countries(
    col: Column, raw_values: Sequence[Any], locations: Sequence[str]
) -> tuple[dict[Any, str], list[str]]:
    """_match_places for a source whose places are codes (KEN): asked for by name ("Kenya") or code, shown by name."""
    key = _place_key(col)
    codes = {str(raw): raw for raw in raw_values}
    by_key = {key(name): code for code in codes for name in (code, geo.country_label(code) or code)}
    asked = {loc: geo.country_code(loc) or by_key.get(key(loc), "") for loc in locations}
    shown = set(asked.values()) if locations else set(codes)
    out = {raw: geo.country_label(c) or col.display_label(c) for c, raw in codes.items() if c in shown}
    return out, [loc for loc, code in asked.items() if code not in codes]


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


def _year_of(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def row_case_status(ds: Dataset, s: Series, r: SeriesRow) -> str:
    """The case status a row's count holds: the contract's caseStatusByCondition for the row's year where the
    publisher says it changed, else the series' own words. A restatement printed in the next year's table, when that
    year's declared status differs from its own year's (declared or not), says the publisher doesn't state which it
    counts (hard rule 1: never guessed)."""
    year = _year_of(r.year)
    own = ds.contract.case_status_in(s.condition, year) if year is not None else None
    if r.observation_type == "subsequent_year_restatement" and year is not None:
        later = ds.contract.case_status_in(s.condition, year + 1)
        if later is not None and later != own:
            said = f"count {own}" if own else "have no case status declared in the contract"
            return (
                f"not stated: printed in {ds.entry.agency}'s {year + 1} table, after its published case status "
                f"changed. {year}'s own tables {said}; from {year + 1} they count {later}; {ds.entry.agency} doesn't "
                "say which this figure counts"
            )
    return own if own is not None else s.case_status or ""


def row_case_definition(ds: Dataset, s: Series, r: SeriesRow) -> str:
    """The series' own case definition when it states one; otherwise the one the contract dates (caseDefinitions)
    for the row's year, empty before the first dated one. A restatement printed in the next year's table under a
    different dated definition says which it was printed under, since which one it counts is not stated."""
    from health_data_registry.analysis import case_definition_years  # analysis imports this module

    year = _year_of(r.year)
    if s.case_definition or year is None:
        return s.case_definition or ""
    dated = case_definition_years(ds, s.condition, whole=True)

    def in_force(y: int) -> str:
        found = [d for start, d in dated if start <= y]
        return found[-1] if found else ""

    own = in_force(year)
    if r.observation_type == "subsequent_year_restatement" and (later := in_force(year + 1)) != own:
        return f"printed under: {later}" if later else own
    return own


def is_share(unit: str) -> bool:
    """Whether the publisher's percent is carried as a share of 1 (0.01 is 1%)."""
    return unit.startswith(("fraction", "proportion"))


def in_percent(unit: str, *values: float | None, points: bool = False) -> str:
    """A share of 1 said as the percent a clinician reads ("0.174%", or a change in percentage points), beside the
    figure as published; "" for any other unit. Only a unit declared a proportion counts: a source that serves the
    percent its page prints declares that unit, and nothing is worked out again.
    Several values are a figure and its interval's bounds."""
    if not unit.startswith("proportion") or not values or values[0] is None:
        return ""
    said = [f"{100 * v:.3g}" for v in values if v is not None]
    what = " percentage points" if points else "%"
    return f"= {said[0]}{what}" + (f" ({said[1]} to {said[2]})" if len(said) == 3 else "")


_PERCENTS_SAID = 60  # a longer answer keeps only the source's own note on how to read its shares


def percent_note(ds: Dataset, s: Series, got: Sequence[SeriesRow]) -> list[str]:
    """Shares of 1 said as percents, so no one has to convert them (PRESENTATION_RULES: no arithmetic of your own)."""
    measure = ds.semantic.measure(ds.semantic.metric(s.metric).measure)
    unit = measure.unit
    said = [
        f"{r.place} {r.year} {in_percent(unit, r.value, r.lower, r.upper)}"
        for r in got
        if in_percent(unit, r.value)
    ]
    if not said or len(said) > _PERCENTS_SAID:
        return []
    # A scale nobody confirmed is never restated as fact (issue #1065).
    how = (
        "read as percents (the publisher hasn't confirmed this scale)"
        if measure.scale_unconfirmed
        else "the same figures as percents"
    )
    return [f"{ds.id}: {s.label}, {how}: {'; '.join(said)}."]


def case_status_change_notes(ds: Dataset, s: Series, got: Sequence[SeriesRow]) -> list[str]:
    """One note when the rows shown span years the contract gives different case statuses: the rows are labelled
    one by one and never joined across the change (ADR 0018: shown, qualified, not bridged)."""
    spans = ds.contract.case_status_spans_of(s.condition)
    years = {y for r in got if (y := _year_of(r.year)) is not None}
    hit = [sp for sp in spans if any(sp.covers(y) for y in years)]
    if len(hit) < 2 and not (hit and any(ds.contract.case_status_in(s.condition, y) is None for y in years)):
        return []
    said = "; ".join(f"{sp.years}, {sp.status}" for sp in spans)
    return [
        f"{ds.id}: what '{s.condition}' counts changed within these years ({said}; {ds.entry.agency}'s own notes, in "
        "the contract's caseStatusByCondition). Each row's case_status says which its count holds. The years are "
        "shown as published and are not one series across the change: part of any difference may be the change in "
        "what is counted, not the disease."
    ]


def not_listed_words(agency: str, release: Any) -> str:
    """Why a row from a table re-published in releases has no figure: the newest release for its period doesn't
    list the value asked for on its own (query.newest_release_gaps_sql). The same words in every tool."""
    return (
        f"not listed on its own in {agency}'s newest release for this period ({str(release)[:10]}), "
        "so there is no figure"
    )


def unconfirmed_places(s: Series, locations: Sequence[str]) -> list[str]:
    """The places asked for that the series' one figure may be for but whose publisher doesn't say it is
    (place_unconfirmed), in the words they were asked in."""
    declared = {p.name for name in s.place_unconfirmed if (p := geo.place(name)) is not None}
    return [loc for loc in locations if (p := geo.place(loc)) is not None and p.name in declared]


def split_unconfirmed(series: Sequence[Series], locations: Sequence[str]) -> tuple[list[str], list[str]]:
    """The places asked for, each once whatever its spelling, as a sentence names them (the nation as "the United
    States", any other place in the words it was asked in): (those to tell "nothing is shown for"; those every one
    of the series declares unconfirmed, for unconfirmed_clause). A place one of the series is known not to cover
    stays with the first, so no series is said to be unconfirmed for it."""
    asked: dict[str, str] = {}
    for loc in locations:
        asked.setdefault(p.name if (p := geo.place(loc)) is not None else loc, loc)
    maybe = [loc for loc in asked.values() if series and all(unconfirmed_places(s, [loc]) for s in series)]

    def named(loc: str) -> str:
        p = geo.place(loc)
        return f"the {p.name}" if p is not None and p.level == "nation" else loc

    return [named(loc) for loc in asked.values() if loc not in maybe], [named(loc) for loc in maybe]


def unconfirmed_clause(named: Sequence[str], done: str = "shown") -> str:
    """The one wording for a figure that may be for these places though its publisher doesn't say it is: never
    "not for" them (#747)."""
    return f"it is not {done} as the figure for {_listed(named, 'or')}, since the publisher does not say that it is"


def elsewhere(s: Series, locations: Sequence[str]) -> list[str]:
    """The places asked that a series with one figure for a whole area is not the figure for (Series.place_is)."""
    return [p for p in locations if s.place_is is None or not geo.same_place(p, s.place_is)]


def not_by_place(s: Series, locations: Sequence[str]) -> bool:
    """Whether a series has only one figure for a whole area, and that area is none of the places asked."""
    return s.location_dimension is None and bool(locations) and len(elsewhere(s, locations)) == len(locations)


def _fetched_in_a_year(engine: Engine, ds: Dataset, s: Series, rows: Sequence[object]) -> str:
    """When the copy of a yearly read was fetched; "" for a read that isn't by year or holds no rows, a population
    (one day's estimate) and a running total (which says so itself)."""
    grain = next((d.grain for d in ds.semantic.dimensions if d.name == s.time_dimension), None)
    by_year = grain == "year" and s.measure != "population"
    running = ds.semantic.metric(s.metric).aggregation == "cumulative_latest"
    return engine.manifest(ds.id).retrieved_at if by_year and not running and rows else ""


def _part_year(status: str, year: object, fetched: str) -> str:
    """The status, a year still running when the copy was fetched marked as a part year (period_status)."""
    # get_series joins several marks into one status, so a part year may be said after another of them.
    if not fetched or not str(year).isdigit() or any(m in status.lower() for m in PART_YEARS):
        return status
    return year_not_over(status, int(str(year)), fetched)


def _count_as_whole(ds: Dataset, s: Series) -> Callable[[Any], Any]:
    """How a series' value is given: a whole number of a count never as a float (14119, not 14119.0: a count held
    in a decimal column). A rate, percent or estimate, and a number with a fraction, is left exactly as it is."""
    kind = ds.semantic.measure(ds.semantic.metric(s.metric).measure).kind
    if kind not in ("count", "record_count", "running_count"):
        return lambda v: v
    return lambda v: int(v) if isinstance(v, float) and v.is_integer() else v


UNLISTED_CODE = "this source's notes say what its codes mean, where the publisher does"


def _no_number_words(ds: Dataset, metric: str, printed: str | None, marked: str | None) -> str:
    """Why a published figure has no number, as far as the registry's copy shows (hard rules 1 and 2): the code the
    publisher wrote, with its meaning only where the contract's flag codes give one; else that the cell is empty, or,
    where the contract has codes for no number that the copy doesn't keep, that it can't tell which."""
    measure = ds.semantic.measure(ds.semantic.metric(metric).measure)
    flag = measure_flag(ds, measure)
    meanings = dict(flag.flag_codes) if flag else {}
    meaning = meanings.get(printed or marked or "")
    # A meaning the contract or catalog gives only in prose is in the answer's notes, so none is denied here.
    means = f"meaning: {meaning.rstrip('. ')}" if meaning else UNLISTED_CODE
    if printed:
        return f'not published as a number: the publisher printed "{printed}"; {means}'
    if marked and meaning:
        # A flag kept in another field: only a declared code is read as one (a free note stays in the flag column). It
        # is given as the publisher's mark, never as the reason: some declared codes don't mean "no number".
        return f'no number is published for this row; the publisher marks it "{marked}"; {means}'
    codes = [c for c in ds.contract.column(measure.column).missing_codes if c.strip()]
    if codes and not no_number_columns(ds, measure)[0]:
        listed = ", ".join(f'"{c}"' for c in codes)
        return (
            "suppressed or not published: no number for this row. The publisher's cell is empty or holds a code "
            f"for no number ({listed}), and the registry's copy doesn't keep which"
        )
    return "suppressed or not published: the publisher's cell for this row is empty"


def series_rows(
    engine: Engine,
    ds: Dataset,
    s: Series,
    locations: Sequence[str],
    year_start: int | None,
    year_end: int | None,
) -> tuple[list[SeriesRow], list[str], str]:
    if not_by_place(s, locations):
        others, maybe = split_unconfirmed([s], locations)
        said = [f"nothing is shown for {_listed(others, 'or')}"] if others else []
        if maybe:
            said.append(unconfirmed_clause(maybe))
        raise QueryRefused(
            "no_place_breakdown",
            f"{s.label} from this source is one figure for "
            f"{s.place_coverage or 'the publisher areas combined, not by state'}, so {', and '.join(said)}. "
            + (
                "Ask again without places to see the combined figures, or use list_sources to find a source with "
                "state values."
                if others
                else "Ask again without places to see the figure as the publisher gives it."
            ),
        )
    places: dict[Any, str] = {}
    unmatched = elsewhere(s, locations)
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
    rows: list[SeriesRow] = []
    at = {c: i for i, c in enumerate(out["columns"])}
    counted = _count_as_whole(ds, s)

    def get(r: Sequence[Any], name: str) -> Any:
        return r[at[name]] if name in at else None

    n_keys = 2 if s.location_dimension else 1
    loc_col = (
        ds.contract.column(ds.semantic.dimension(s.location_dimension).column)
        if s.location_dimension
        else None
    )
    running = ds.semantic.metric(s.metric).aggregation == "cumulative_latest"
    # Running totals come back keyed by the label key, other metrics by the raw label: map both to the place.
    by_key = {loc_col.canonical_label(str(k)): v for k, v in places.items()} if loc_col else {}
    told = breakdown_notes(
        out["rows"], out["columns"], n_keys, [d.name for d in ds.semantic.dimensions if d.said_always]
    )
    # A year still running when the copy was fetched holds part of its cases, whether or not the publisher says so
    # (as the analysis tools mark it). A running total says so itself; a population is one day's estimate.
    fetched = _fetched_in_a_year(engine, ds, s, out["rows"])
    for r, apart in zip(out["rows"], told, strict=True):
        label, partial = s.place_coverage or "as published", None
        if loc_col is not None:
            raw = str(r[0])
            label = places.get(r[0]) or by_key.get(loc_col.canonical_label(raw)) or raw
            partial = loc_col.partial_note(raw) if geo.place(label) else None
        year = r[n_keys - 1]
        # Every row says how final it is, so a running total part way through a year never reads as final and a
        # row the publisher marks provisional says so (the contract's idDimensions or periodMarks declares where).
        mark = row_status(get(r, "period_mark"), get(r, "period_status"))
        status = mark or "the publisher marks no provisional or final status for this row"
        # An empty value keeps its period's status beside it (a part year stays a part year).
        also = f"; {mark}" if mark else ""
        if get(r, "suppressed_rows"):
            n_empty = int(get(r, "suppressed_rows"))
            why = " (the flag column says why)" if "flag" in at else ""
            status = (
                f"sum of the reported values only: {n_empty} value{'s' if n_empty != 1 else ''} with no number "
                f"in the source{why}, not counted (never as 0)"
                if r[n_keys] is not None
                else f"no total: its one value has no number in the source{why}"
                if n_empty == 1
                else f"no total: all {n_empty} values have no number in the source{why}"
            ) + also
        elif get(r, "not_listed"):
            # The newest release for this period doesn't list it on its own: a gap with its reason, never an older
            # release's figure. Why the publisher stopped listing it is the catalog's caveat, not said here.
            status = (
                not_listed_words(ds.entry.agency, get(r, "release"))
                + "; earlier releases' figures for this period are in the table (query_sql), under a different "
                "grouping" + also
            )
        elif get(r, "not_published"):
            # A published cell left empty is a gap, never a blank read as a value (hard rule 2, ADR 0018).
            status = _no_number_words(ds, s.metric, get(r, "printed"), get(r, "marked")) + also
        elif "lower" in at and (get(r, "lower") is None or get(r, "upper") is None):
            status += "; the publisher gives no uncertainty interval for this row"
        if get(r, "release") is not None and not get(r, "not_listed"):
            # A table that publishes every period again in each release: say which release this figure is from.
            status += (
                f"; from {ds.entry.agency}'s newest release that has this period ({str(get(r, 'release'))[:10]}); "
                "earlier releases' figures for it are in the table (query_sql)"
            )
        status = (
            _part_year(status, year, fetched) + apart
        )  # which of two published figures for one place and year this is
        rows.append(
            SeriesRow(label, year, counted(r[n_keys]), status, get(r, "lower"), get(r, "upper"),
                      get(r, "flag"), "year_end_ytd" if running else "as_published", partial)
        )  # fmt: skip
        r_status = str(get(r, "restated_status") or "")
        if r_status.startswith("unverified_restatement"):
            revised = (
                f"{ds.entry.agency}'s revised provisional figure, from the {int(year) + 1} table "
                f"({r_status}); kept apart from the year-end figure, never merged with it"
            )
            rows.append(
                SeriesRow(label, year, counted(get(r, "restated")), revised, None, None, get(r, "restated_flag"),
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
    notes = [f"{NAME_LABEL} {source_name(ds)} ({ds.id})", cite_note(ds, m), provenance_note(ds, m)]
    if ds.entry.discontinued:
        notes.append(discontinued_note(ds))
    if ds.entry.copy_of:
        notes.append(copy_note(ds))
    return notes


def finding_notes(
    ds: Dataset, m: Any, *, conditions: Iterable[str] | None = None, series: Sequence[Series] | None = None
) -> list[str]:
    """What the publisher's data holds that bears on these figures, as facts, for every answer that works from a
    source's figures (ADR 0018; data_findings.py)."""
    return [f"{ds.id}: {n}" for n in said_of(ds, m, conditions=conditions, series=series)]


def copy_note(ds: Dataset) -> str:
    """For a source read from another body's copy (catalog copy_of): whose figures they are, whose copy was read and
    why, in every answer, so the copy is never taken for the publisher's own file."""
    c = ds.entry.copy_of
    if c is None:
        return ""
    return f"{ds.id}: say this with the figures: {c.statement(ds.entry.agency)}"


def discontinued_note(ds: Dataset) -> str:
    """For a table its publisher stopped updating: the date and the publisher's own words, so no figure from it is
    read as current. Every answer from the source carries it."""
    d = ds.entry.discontinued
    if d is None:
        return ""
    return (
        f"{ds.id}: {ds.entry.publisher} stopped updating this table on {d.date:%d %B %Y}. In its words: "
        f'"{d.statement.strip()}" ({d.source})'
    )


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
    commit = f", commit {m.release_commit}" if getattr(m, "release_commit", None) else ""
    release = (
        f"; hub release {m.release_ref} ({m.release_id}){commit}" if getattr(m, "release_id", None) else ""
    )
    return (
        f"Provenance for {ds.id}: ({AUDIT_LABEL}) {cite_url(ds)}; retrieved_at {str(m.retrieved_at)[:19]}; {sha}; "
        f"snapshot {m.snapshot_id}; contract version {m.contract_version}"
        f"{release}; licence: {ds.entry.licence.plain_name} ({ds.entry.licence.terms_url})"
    )


def _dataset_notes(
    ds: Dataset,
    m: Any,
    method: str,
    got: Sequence[SeriesRow],
    conditions: Sequence[str] = (),
    series: Sequence[Series] | None = None,
) -> list[str]:
    """The lines every answer from a dataset carries: method, provenance, caveats, review state, flags."""
    # A stored or live copy's attribution leads every series' method: it is said once, on its own line (#1302).
    said_once = m.notes[0] if m.origin in ("publisher", "private") and getattr(m, "notes", None) else ""
    if said_once and method.startswith(f"{said_once} "):
        notes = [f"{ds.id}: {said_once}", f"{ds.id}: {method.removeprefix(f'{said_once} ')}"]
    else:
        notes = [f"{ds.id}: {method}"] if method else []
    notes += provenance_notes(ds, m)
    # A live read's first note (WHO's terms and attribution) is already in the method.
    notes += [f"{ds.id}: {n}" for n in other_notes(m) if n not in method]
    notes += finding_notes(ds, m, conditions=conditions, series=series)
    # Every general caveat, and those of the conditions these rows are about, beside the rows they qualify.
    said = {str(n).removeprefix(CAVEAT_NOTE) for n in getattr(m, "notes", None) or ()}
    notes += [f"{ds.id}: {c}" for c in ds.entry.caveats_for(conditions) if c not in said]
    notes += [f"{ds.id}: {n}" for n in data_notes(ds, conditions)]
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
                f"reported, so a count flagged '{zero}' has no number "
                "and is never counted as 0: a sum leaves it out and says how many had no number, and no rate or "
                "trend point is worked out from it."
                if zero
                else ""
            )
        )
    return notes


def failure_note(ds: Dataset, e: Exception) -> str:
    """One source that couldn't be read, in plain words, with its own next step, never a bare error."""
    step = getattr(e, "next_step", None) or (next_step_for(e.code) if isinstance(e, QueryRefused) else None)
    text = plain(e)
    tail = f" {NEXT_STEP_HEADING} {step}" if step and step != DEFAULT_NEXT_STEP and step not in text else ""
    if isinstance(e, QueryRefused) and e.code == "not_loaded":  # nothing went wrong to speak of
        return f"{ds.id}: {ds.entry.title} also reports this. {text}{tail}"
    return f"{ds.id}: {ds.entry.title} also reports this, but couldn't be read: {text}{tail}"


# An age band's open end, in words, before punctuation is dropped: "18+ yr" and "<18 yr" are different bands and must
# never both read "18". Each pattern maps one way a publisher or a clinician writes the end to one word.
_AGE_BOUNDS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:≥|>=)\s*(\d+)"), r" \1 plus "),
    (re.compile(r"(\d+)\s*\+"), r" \1 plus "),
    (
        re.compile(r"(\d+)\s*(?:years?|yrs?)?(?:\s+old)?\s*(?:and|or)\s+(?:over|older|above|up)\b", re.I),
        r" \1 plus ",
    ),
    (re.compile(r"\b(?:over|above)\s+(\d+)", re.I), r" over \1 "),
    (re.compile(r"(?:≤|<=)\s*(\d+)"), r" \1 or under "),
    (re.compile(r"(?:<|\bunder\b|\byounger than\b|\bless than\b)\s*(\d+)", re.I), r" under \1 "),
    (re.compile(r">\s*(\d+)"), r" over \1 "),
)


def _subgroup_text(kind: str, text: str) -> str:
    """A subgroup value with an age band's open end in words, so the comparison keeps it."""
    if kind == BREAKDOWN_AGE_GROUP:
        for pattern, words in _AGE_BOUNDS:
            text = pattern.sub(words, text)
    return text


def _subgroup_keys(registry: Registry, kind: str, text: str) -> set[str]:
    """The keys a subgroup asked in plain words matches: the asked words, and the declared synonyms of them."""
    noise = set(registry.words.subgroup_value_noise.get(kind, []))
    key = " ".join(w for w in norm_label(_subgroup_text(kind, text)).split() if w not in noise)
    keys = {key}
    for value, ws in registry.words.subgroup_words.get(kind, {}).items():
        if key in {norm_label(w) for w in [value, *ws]}:
            keys |= {norm_label(w) for w in [value, *ws]}
    return keys


def _label_keys(registry: Registry, kind: str, b: Breakdown, value: str) -> set[str]:
    """The keys a publisher's subgroup label is matched by: the label itself, or, where the breakdown declares the
    label's group (label_groups), that group's words, plus the label as written only when no other declared group
    uses those words (CDC's non-Hispanic "White" is never read as White of any origin). The label's declared words
    (value_labels) are matched the same way as the label itself."""
    own = {_value_key(registry, kind, v) for v in dict.fromkeys([value, b.said(value)])}
    group = b.label_groups.get(value)
    if group is None:
        return own
    groups = registry.words.subgroup_words.get(kind, {})
    mine = {norm_label(w) for w in [group, *groups.get(group, [])]}
    others = {norm_label(w) for g, ws in groups.items() if g != group for w in [g, *ws]}
    return mine | (own - others)


def _value_key(registry: Registry, kind: str, value: str) -> str:
    noise = set(registry.words.subgroup_value_noise.get(kind, []))
    return " ".join(w for w in norm_label(_subgroup_text(kind, value)).split() if w not in noise)


# How many of a source's subgroup labels a note lists before saying how many more there are.
SUBGROUP_LABELS_SHOWN = 60

# Subgroup values that ask for no subgroup at all (get_series sex="both", age_group="all ages").
NO_SUBGROUP = frozenset({"", "both", "both sexes", "all", "all sexes", "all ages", "any", "overall", "total"})


def _subgroup_phrase(kind: str, value: str) -> str:
    """A subgroup asked, in a sentence: "sex 'women'", "the race and ethnicity group 'Black'"."""
    said = breakdown_words(kind)
    return f"the {said} group '{value}'" if kind == BREAKDOWN_RACE_ETHNICITY else f"{said} '{value}'"


def _listed_labels(values: Sequence[str], cap: int = SUBGROUP_LABELS_SHOWN) -> str:
    """A publisher's labels, each quoted (labels hold commas: 'Black, NH'), saying how many more there are."""
    shown = ", ".join(f"'{v}'" for v in values[:cap])
    return shown + (f", and {len(values) - cap} more" if len(values) > cap else "")


def _all_groups_labels(ds: Dataset, b: Breakdown) -> set[str]:
    """The labels a breakdown's all-groups rows carry (CDC's 'Total cases'): the value its all-groups series pin on
    its dimension. Never one group, so never listed, matched or bound as one.

    Only a series the breakdown re-reads through another metric (CDC's TB 'Total cases', read by group through
    tb_cases_by_group) is an all-groups row. A series read through its own metric (metrics maps it to itself, as
    cdc_sti_annual's stage files do) or pinned with no metrics at all (NCHS's '65+ years') is one group's own rows:
    the value it pins is one of the groups the breakdown binds, so it is never counted here."""
    return {
        str(v)
        for x in ds.semantic.series
        if b.applies_to(x)
        and b.metrics.get(x.metric, x.metric) != x.metric
        and (v := x.filters.get(b.dimension)) is not None
        and not isinstance(v, list)
    }


def _own_group(ds: Dataset, s: Series, kind: str) -> tuple[Breakdown, str] | None:
    """The breakdown and group a series is already one group's own figure for (it pins a breakdown's dimension to
    one group, not to the all-groups label), else None."""
    for o in ds.semantic.breakdowns:
        v = s.filters.get(o.dimension) if o.by == kind else None
        if v is not None and not isinstance(v, list) and str(v) not in _all_groups_labels(ds, o):
            return o, str(v)
    return None


class _OwnGroups:
    """Series that are each one group's own figure (own_groups): per source and kind asked, the groups held, and
    whether any of them is the group asked."""

    def __init__(self) -> None:
        self.held: dict[tuple[str, str], list[str]] = {}
        self.read: dict[tuple[str, str], tuple[Dataset, Breakdown, str]] = {}
        self.found: set[tuple[str, str]] = set()

    def record(self, ds: Dataset, s: Series, kind: str, b: Breakdown, value: str, matched: bool) -> None:
        if matched:
            self.found.add((ds.id, kind))
        if b.own_groups:
            self.read[(ds.id, kind)] = (ds, b, s.metric)
            groups = self.held.setdefault((ds.id, kind), [])
            if b.said(value) not in groups:
                groups.append(b.said(value))

    def notes(self, registry: Registry, engine: Engine, asked: Mapping[str, str], tool: str) -> list[str]:
        """For each source with series for other groups of this kind but none for the one asked: the groups its
        series cover, and, where the table itself holds the group asked, how to read those rows."""
        return [
            self._note(registry, engine, source, kind, asked[kind], tool)
            for source, kind in self.held
            if (source, kind) not in self.found
        ]

    def _note(self, registry: Registry, engine: Engine, source: str, kind: str, text: str, tool: str) -> str:
        said = breakdown_words(kind)
        no_series = f"{source}: {tool} has no series for {said} '{text}' here"
        ds, b, metric = self.read[(source, kind)]
        column = ds.semantic.dimension(b.dimension).column
        if labels := _table_labels(registry, engine, ds, kind, b, metric, text):
            where = " OR ".join(f"{column} = '{v}'" for v in labels)
            return (
                f"{no_series}, but the table holds rows labelled {_listed_labels(labels)}. What to do next: read "
                f"them with query_sql on {source} where {where}; describe_dataset lists the other columns to fix."
            )
        return (
            f"{no_series}; its series by {said} are for {_listed_labels(self.held[(source, kind)])} only. What to do "
            f"next: {_with_one_of(tool, kind)}, if it is close enough to the group you "
            "mean (it is not the same group), or use describe_dataset to see every group the table holds."
        )


def _table_labels(
    registry: Registry, engine: Engine, ds: Dataset, kind: str, b: Breakdown, metric: str, text: str
) -> list[str]:
    """The publisher's labels in the table that name the group asked; none when the table can't be read just now
    (the note then points to describe_dataset and never says the table lacks the group)."""
    try:
        values = engine.distinct_values(ds.id, ds.semantic.dimension(b.dimension).column, {}, metric=metric)
    except (QueryRefused, duckdb.Error, OSError):
        return []
    keys = _subgroup_keys(registry, kind, text)
    return [str(v) for v in values if _label_keys(registry, kind, b, str(v)) & keys]


def _other_groups_note(
    ds: Dataset, kind: str, b: Breakdown, unmatched: set[tuple[str, str, str]], tool: str
) -> list[str]:
    """Once per source and kind: it publishes other groups as series of their own (own_groups says it otherwise)."""
    if b.own_groups or (ds.id, kind, "") in unmatched:
        return []
    unmatched.add((ds.id, kind, ""))
    said = breakdown_words(kind)
    return [
        f"{ds.id}: {ds.entry.title} also publishes series of its own for other groups by {said}, read side by side, "
        f"not through {kind}, so they aren't shown here. What to do next: To see every group side by side: "
        f"{_without(tool, kind)}, with '{said}' in the question."
    ]


def _without(tool: str, kind: str) -> str:
    """The next step that drops a subgroup, in the arguments the reading tool takes (compare_rates has none)."""
    return f"Ask get_series without {kind}" if tool == "compare_rates" else f"Ask again without {kind}"


def _with_one_of(tool: str, kind: str) -> str:
    """The next step that picks from the labels listed, in the arguments the reading tool takes."""
    if tool == "compare_rates":
        return "Ask again with group and other_group set to two of these as written"
    return f"Ask again with {kind} set to one of these as written"


def _pick_from_labels(tool: str) -> str:
    """Asking again with a label listed, in the arguments the reading tool takes."""
    if tool == "compare_rates":
        return "ask again with group and other_group set to two of these labels as written"
    return "ask again with one of these labels as written"


def _cant_split(ds: Dataset, s: Series, kind: str, tool: str) -> str:
    """A series with no such split. It is never said to be everyone's: many are one age's or one group's figure."""
    return (
        f"{ds.id}: {tool} can't read {s.label} by {breakdown_words(kind)}, so it isn't shown. What to do next: "
        f"{_without(tool, kind)} to see its figures; each label says whom they cover."
    )


def _labels_held(ds: Dataset, said: str, shown: Sequence[str]) -> dict[str, str]:
    """A refusal's list of one source's labels for a kind of subgroup; nothing when its loaded copy has none."""
    return {f"{ds.id} {said} values": ", ".join(shown[:SUBGROUP_LABELS_SHOWN])} if shown else {}


def subgroups_asked(
    registry: Registry, sex: str | None, age_group: str | None, race_ethnicity: str | None
) -> dict[str, str]:
    """The subgroups a question asks for, by breakdown kind. "both", "all" or "all ages" ask for no subgroup: the
    rows for everyone, as without the argument."""
    return {
        k: str(v)
        for k, v in zip(BREAKDOWN_KIND.values(), (sex, age_group, race_ethnicity), strict=True)
        if v is not None
        and norm_label(str(v))
        not in NO_SUBGROUP | {norm_label(w) for w in registry.words.no_subgroup_words.get(k, [])}
    }


def _group_values(engine: Engine, ds: Dataset, s: Series, b: Breakdown, metric: str) -> list[str]:
    """The groups breakdown b holds for series s: the series' own rows, those of the metric the breakdown reads it
    with (Breakdown.bind swaps in its own, which keeps the subgroup rows; with a second subgroup asked, the metric
    the first already bound), so a label only another series of the table has (a diagnoses row's 'Transgender
    woman' beside a survey that publishes only 'Transgender') is never offered for it (#818)."""
    dim = ds.semantic.dimension
    own = {d: str(v) for d, v in s.filters.items() if not isinstance(v, list) and d != b.dimension}
    where = {dim(d).column: v for d, v in {**own, **b.filters}.items()}
    reads_with = b.metrics.get(metric, metric)
    everyone = _all_groups_labels(ds, b)
    values = engine.distinct_values(ds.id, dim(b.dimension).column, where, metric=reads_with)
    return [str(v) for v in values if str(v) not in everyone]  # the all-groups row is never one group


def _combined_for(ds: Dataset, s: Series, kinds: Collection[str]) -> CombinedBreakdown | None:
    """The grouping of two of these kinds at once that splits series s, if the publisher prints one."""
    return next(
        (c for c in ds.semantic.combined_breakdowns if set(c.kinds) <= set(kinds) and c.applies_to(s)), None
    )


def _combined_hits(
    registry: Registry, c: CombinedBreakdown, values: Sequence[str], asked: Mapping[str, str]
) -> list[str]:
    """The combined labels whose two parts each name the group asked of its kind."""
    wanted = [_subgroup_keys(registry, kind, asked[kind]) for kind in c.kinds]
    return [
        v
        for v in values
        if (parts := c.parts(v)) is not None
        and all(
            _label_keys(registry, k, c, part) & keys
            for k, part, keys in zip(c.kinds, parts, wanted, strict=True)
        )
    ]


# Series for the subgroups asked, the notes on those left out, and the labels that exist.
_Split = tuple[list[tuple[Dataset, Series]], list[str], dict[str, str]]


def _read_key(ds: Dataset, s: Series) -> tuple[str, str, str]:
    """What a series reads, so two names for the same rows are read once."""
    return ds.id, s.metric, repr(sorted(s.filters.items()))


def _add_once(
    out: list[tuple[Dataset, Series]], seen: set[tuple[str, str, str]], ds: Dataset, found: Iterable[Series]
) -> None:
    for x in found:
        if (key := _read_key(ds, x)) not in seen:
            seen.add(key)
            out.append((ds, x))


def with_groups(
    registry: Registry,
    engine: Engine,
    matches: Sequence[tuple[Dataset, Series]],
    asked: Mapping[str, str],
    tool: str = "get_series",
) -> _Split:
    """with_breakdowns, except that a series whose publisher prints two of the kinds asked in one grouping (sex and
    age group) is read from that grouping. A third kind asked is never crossed with those rows: the series is left
    out, with a note saying which to ask together."""
    single: list[tuple[Dataset, Series]] = []
    out: list[tuple[Dataset, Series]] = []
    notes: list[str] = []
    available: dict[str, str] = {}
    for ds, s in matches:
        c = _combined_for(ds, s, asked)
        if c is None:
            single.append((ds, s))
            continue
        if set(asked) - set(c.kinds):
            notes.append(_three_kinds(ds, s, c, asked, tool))
            continue
        bound, said, held = _read_together(registry, engine, ds, s, c, asked)
        out += bound
        notes += [n for n in said if n not in notes]
        available |= held
    got, more, others = with_breakdowns(registry, engine, single, asked, tool)
    return [*out, *got], [*notes, *more], available | others


def _three_kinds(ds: Dataset, s: Series, c: CombinedBreakdown, asked: Mapping[str, str], tool: str) -> str:
    """A kind asked beyond the two a combined grouping names: nothing reads the three together."""
    pair = " and ".join(breakdown_words(k) for k in c.kinds)
    third = " and ".join(breakdown_words(k) for k in asked if k not in c.kinds)
    return (
        f"{ds.id}: {tool} can't read {s.label} by {pair} and by {third} together, so it isn't shown. What to do "
        f"next: Ask for {pair} together, or {third} alone."
    )


def _read_together(
    registry: Registry,
    engine: Engine,
    ds: Dataset,
    s: Series,
    c: CombinedBreakdown,
    asked: Mapping[str, str],
) -> _Split:
    """Series s bound to the combined labels that name the groups asked: (series, notes, labels that exist)."""
    said = " and ".join(breakdown_words(k) for k in c.kinds)
    try:
        values = _group_values(engine, ds, s, c, s.metric)
    except (QueryRefused, duckdb.Error, OSError) as e:
        return [], [failure_note(ds, e)], {}
    hits = _combined_hits(registry, c, values, asked)
    if hits:
        return [(ds, c.bind(s, v)) for v in hits], [f"{ds.id}: {c.note}"] if c.note else [], {}
    if not values:
        note = (
            f"{ds.id}: the loaded copy of {ds.entry.title} has no rows by {said} for {s.label}. What to do next: "
            "Ask for one of them at a time."
        )
        return [], [note], {}
    note = (
        f"{ds.id}: {ds.entry.title} publishes figures by {said} under its own labels ({_listed_labels(values)}). "
        f"None of them names the groups asked, so its rows for {s.label} aren't shown. What to do next: "
        f"{_pair_example(c, values)}"
    )
    return [], [note], _labels_held(ds, said, values)


def _pair_example(c: CombinedBreakdown, values: Sequence[str]) -> str:
    """How to ask for one of the pairs listed, with the first one split into the two arguments."""
    first = next((parts for v in values if (parts := c.parts(v)) is not None), None)
    step = f"Ask again with {c.by} and {c.and_by} set to one of the pairs listed"
    if first is None:
        return f"{step}."
    return f"{step}, for example {c.by} '{first[0]}' and {c.and_by} '{first[1]}'."


def with_breakdowns(
    registry: Registry,
    engine: Engine,
    matches: Sequence[tuple[Dataset, Series]],
    asked: Mapping[str, str],
    tool: str = "get_series",
) -> tuple[list[tuple[Dataset, Series]], list[str], dict[str, str]]:
    """The matched series for the subgroups asked (sex, age group, race and ethnicity), read from each model's
    declared breakdowns and the publisher's own values in the data: (series, notes on series with no such split
    or no such group, values that exist). A group asked matches a publisher's label only when it is the same
    words or a declared synonym (_question_words.yaml subgroup_words); a source whose labels hold none of them
    says which labels it has, so its rows are never dropped without a word. The labels are read from the series'
    own rows only: its filters, with the breakdown's grouping filters in place of its own. `tool` names the tool
    that reads them in the notes (get_series, get_rate, compare_rates)."""
    out: list[tuple[Dataset, Series]] = []
    notes: list[str] = []
    available: dict[str, str] = {}
    seen: set[tuple[str, str, str]] = set()
    unmatched: set[tuple[str, str, str]] = set()
    own_groups = _OwnGroups()
    for ds, s in matches:
        bound: list[Series] = [s]
        taken: dict[str, tuple[str, str | None]] = {}  # dimension: (kind, value) an earlier breakdown pinned
        remapped: str | None = None  # the kind of an earlier breakdown that read its own subgroup metric
        said_notes: list[str] = []
        for kind, text in asked.items():
            said = breakdown_words(kind)
            b = _split_by(ds, s, kind)
            if b is None:
                group = _own_group(ds, s, kind)
                if group is not None:
                    # A series that is one group's own figure already (CDC's TB rate for one race and ethnicity
                    # group, where the table prints no all-groups rate to split) is published by that kind: it is
                    # never said not to be. The asked group's own series is kept as published; another group's
                    # is left out, with a note saying how to read the groups side by side.
                    o, value = group
                    matched = bool(
                        _label_keys(registry, kind, o, value) & _subgroup_keys(registry, kind, text)
                    )
                    own_groups.record(ds, s, kind, o, value, matched)
                    if matched:
                        taken |= {o.dimension: (kind, value)}
                        continue
                    notes += _other_groups_note(ds, kind, o, unmatched, tool)
                else:
                    notes.append(_cant_split(ds, s, kind, tool))
                bound = []
                break
            clash = next(
                (
                    k
                    for d, (k, v) in taken.items()
                    if d == b.dimension or (d in b.filters and b.filters[d] != v)
                ),
                None,
            )
            if clash is None and remapped is not None and b.metrics and bound[0].metric not in b.metrics:
                # An earlier breakdown read its own subgroup metric, which this one doesn't name: the two would pin
                # the same rows two ways (NHSN's by-sex metric holds all ages), so they are never combined.
                clash = remapped
            if clash is not None:
                # Both breakdowns pin the same column, so binding the second would undo the first. That is a fact
                # about our breakdowns, not about the publisher: it may have rows for both together that no
                # breakdown reads yet, so the note never says it hasn't.
                notes.append(
                    f"{ds.id}: {tool} can't read {s.label} by {breakdown_words(clash)} and by {said} together "
                    "yet, so it isn't shown. What to do next: Ask for one of them at a time, or open describe_dataset "
                    "for the other groups this source publishes."
                )
                bound = []
                break
            taken |= {b.dimension: (kind, None)} | {d: (kind, v) for d, v in b.filters.items()}
            if b.metrics.get(s.metric, s.metric) != s.metric:
                remapped = kind
            try:
                values = _group_values(engine, ds, s, b, bound[0].metric)
            except (
                QueryRefused,
                duckdb.Error,
                OSError,
            ) as e:  # one source failing never hides the others' rows
                notes.append(failure_note(ds, e))
                bound = []
                break
            keys = _subgroup_keys(registry, kind, text)
            hits = [v for v in values if _label_keys(registry, kind, b, v) & keys]
            if not hits:
                shown = [b.said(v) for v in values]
                available |= _labels_held(ds, said, shown)
                if (ds.id, kind, s.label) not in unmatched:
                    unmatched.add((ds.id, kind, s.label))
                    notes.append(
                        f"{ds.id}: {ds.entry.title} publishes figures by {said} under its own labels "
                        f"({_listed_labels(shown)}). None of them names the same group as '{text}', so its rows "
                        f"for {s.label} aren't shown. What to do next: To see them, "
                        f"{_pick_from_labels(tool)}."
                        if values
                        else f"{ds.id}: the loaded copy of {ds.entry.title} has no rows by {said} for {s.label}, so "
                        f"none of its rows is shown for '{text}'. What to do next: {_without(tool, kind)} to see its "
                        "figures; each label says whom they cover."
                    )
                bound = []
                break
            bound = [b.bind(x, v) for x in bound for v in hits]
            if b.note:
                said_notes.append(f"{ds.id}: {b.note}")
        if bound:
            notes += [n for n in said_notes if n not in notes]
        _add_once(out, seen, ds, bound)
    notes += own_groups.notes(registry, engine, asked, tool)
    return out, notes, available


def _grouping_pattern(registry: Registry, kind: str) -> str:
    """The words that name a grouping itself ("sex", "race"), never one of its groups ("women", "Hispanic"):
    the kind's subgroup_question_words less every group's words (_question_words.yaml)."""
    groups = registry.words.subgroup_words.get(kind, {})
    one_group = {norm_label(w) for g, ws in groups.items() for w in [g, *ws]}
    words = registry.words.subgroup_question_words.get(kind, [])
    named = [w for w in words if norm_label(w) not in one_group]
    return "|".join(re.escape(w) for w in sorted(named, key=len, reverse=True))


def groupings_named(registry: Registry, condition: str) -> tuple[list[str], str]:
    """The breakdown kinds a question names as groupings ("tuberculosis by race", "by sex and age group", "across
    age groups"), and the question's words without them. A grouping word counts only said as one (after "by", "per",
    "across", "each" or "every", or before "groups"): "sex with men" and "ages 65 and older" name no grouping, and
    neither does "age-adjusted"."""
    patterns = {k: p for k in BREAKDOWN_KIND.values() if (p := _grouping_pattern(registry, k))}
    word = rf"\b(?:{'|'.join(patterns.values())})\b(?![-\s]+(?:adjusted|standardi[sz]ed))"
    chain = rf"{word}(?:\s*(?:,\s*(?:and\b|&)|and\b|,|&|/)\s*{word})*"
    lead = r"\b(?:(?:in|for)\s+(?=each|every))?(?:by|per|across|each|every)\s+(?:each\s+)?"
    tail = r"(?:[-\s]+(?:groups?|identity)\b)?(?:\s+at\s+diagnosis\b)?"
    phrase = rf"{lead}{chain}{tail}|{chain}[-\s]+groups\b"
    said = " ".join(m.group() for m in re.finditer(phrase, condition, re.IGNORECASE))
    named = [k for k, p in patterns.items() if re.search(rf"\b(?:{p})\b", said, re.IGNORECASE)]
    core = " ".join(re.sub(phrase, " ", condition, flags=re.IGNORECASE).split())
    return named, core


def every_group(
    registry: Registry, engine: Engine, matches: Sequence[tuple[Dataset, Series]], kinds: Sequence[str]
) -> tuple[list[tuple[Dataset, Series]], list[str], set[str]]:
    """Each matched series followed by every group the publisher prints for it, for the groupings a question names
    with no one group asked: (series, notes, the labels of the groups added). Two groupings are read apart, and also
    from the publisher's combined rows where it prints them; groups are never crossed or added here. A series with
    no such split keeps its own figure, and a note says so."""
    out: list[tuple[Dataset, Series]] = []
    notes: list[str] = []
    unsplit: dict[tuple[str, str], list[str]] = {}
    groups: set[str] = set()
    seen = {_read_key(ds, s) for ds, s in matches}
    for ds, s in matches:
        out.append((ds, s))
        for kind in kinds:
            found, said, split = _groups_of(registry, engine, ds, s, kind, kinds)
            notes += said
            if not split:
                unsplit.setdefault((ds.id, kind), []).append(s.label)
            before = len(out)
            _add_once(out, seen, ds, found)
            groups.update(x.label for _, x in out[before:])
        _add_once(out, seen, ds, _combined_groups(engine, ds, s, kinds, groups, notes))
    notes += [_unsplit_note(source, kind, labels) for (source, kind), labels in unsplit.items()]
    return out, list(dict.fromkeys(notes)), groups


def _groups_of(
    registry: Registry,
    engine: Engine,
    ds: Dataset,
    s: Series,
    kind: str,
    kinds: Sequence[str],
) -> tuple[list[Series], list[str], bool]:
    """Series s bound to each group the publisher prints of this kind: (series, notes, whether s is read by this
    kind at all, as a split or as one group's own figure)."""
    b = _split_by(ds, s, kind)
    if b is None:
        return [], [], _own_group(ds, s, kind) is not None
    note = [f"{ds.id}: {b.note}"] if b.note else []
    if b.printed_within is not None:
        # printed only inside another grouping (MDHHS's sex rows are one race group's each): that grouping's own
        # rows carry it, when the question names it too
        return [], note, True
    try:
        values = _group_values(engine, ds, s, b, s.metric)
    except (QueryRefused, duckdb.Error, OSError) as e:
        return [], [failure_note(ds, e)], True
    everyone = NO_SUBGROUP | {norm_label(w) for w in registry.words.no_subgroup_words.get(kind, [])}
    found = [b.bind(s, v) for v in values if norm_label(v) not in everyone]  # "All" is never one group
    return found, note if found else [], bool(found)


def _combined_groups(
    engine: Engine, ds: Dataset, s: Series, kinds: Sequence[str], groups: set[str], notes: list[str]
) -> list[Series]:
    """The publisher's combined rows for two of these kinds, bound, their labels added to groups."""
    c = _combined_for(ds, s, kinds)
    if c is None:
        return []
    try:
        values = _group_values(engine, ds, s, c, s.metric)
    except (QueryRefused, duckdb.Error, OSError) as e:
        notes.append(failure_note(ds, e))
        return []
    found = [c.bind(s, v) for v in values]
    groups.update(x.label for x in found)
    return found


def _unsplit_note(source: str, kind: str, labels: Sequence[str]) -> str:
    """A source's series shown as published beside the groups, because they aren't split this way."""
    said = breakdown_words(kind)
    more = f" and {len(labels) - 6} more" if len(labels) > 6 else ""
    return (
        f"{source}: not split by {said} here, so shown as published: {'; '.join(labels[:6])}{more}. Each label says "
        "whom it covers. What to do next: For other sources or other splits, use describe_dataset."
    )


def _group_notes(kinds: Sequence[str], groups: set[str], labels: Sequence[str]) -> list[str]:
    """How the group rows relate to the rest, so nothing is counted twice."""
    if not groups & set(labels):
        return []
    said = (
        "Rows for a group (see the condition column) are part of the figure for everyone, where one is shown: don't "
        "add them to it."
    )
    if len(kinds) > 1:
        said += (
            f" Rows by {' and by '.join(breakdown_words(k) for k in kinds)} count the same people again; only a row "
            "whose label names both is for both together."
        )
    return [said]


def _series_asked(
    registry: Registry, condition: str, asked: Mapping[str, str], measure: str | None, source_id: str | None
) -> tuple[list[tuple[Dataset, Series]], list[str], list[str], str]:
    """The series a condition's words match, read without the groupings they name: (series, the groupings to show
    every group of, notes, the words the series were found by). A grouping is only expanded when no one group is
    asked: figures are never crossed."""
    named, core = groupings_named(registry, condition)
    matches = series_for(registry, core, measure, source_id) if named and core else []
    if matches:
        matches = matches + _groups_named(registry, matches, condition, named, measure, source_id)
        condition = core
    else:
        matches = series_for(registry, condition, measure, source_id)
    if not asked:
        return matches, named, [], condition
    return matches, [], _not_also_split(named, asked), condition


def _groups_named(
    registry: Registry,
    matches: Sequence[tuple[Dataset, Series]],
    condition: str,
    named: Sequence[str],
    measure: str | None,
    source_id: str | None,
) -> list[tuple[Dataset, Series]]:
    """One group's own series that only the grouping's words reach (CDC's TB rate for one race group, asked "by
    race"). A count of a narrower group (men who have sex with men) is not a group of the split, so never added."""
    have = {(ds.id, s.label) for ds, s in matches}
    return [
        (ds, s)
        for ds, s in series_for(registry, condition, measure, source_id)
        if (ds.id, s.label) not in have
        and s.count_of_group is None
        and any(_own_group(ds, s, kind) for kind in named)
    ]


def _not_also_split(named: Sequence[str], asked: Mapping[str, str]) -> list[str]:
    """A grouping named beside one group of another kind: the rows are that group's, not split again."""
    others = " and ".join(breakdown_words(k) for k in named if k not in asked)
    if not others:
        return []
    group = " and ".join(_subgroup_phrase(k, v) for k, v in asked.items())
    drop = " and ".join(asked)
    return [
        f"These rows are for {group} and aren't also split by {others}. What to do next: Ask again without {drop} to "
        f"see every {others} group side by side."
    ]


def condition_groups(matches: Sequence[tuple[Dataset, Series]]) -> list[int]:
    """Which condition each series is about, as a group number per series. Every series is keyed the same way, by
    its own condition name before its last comma, where publishers put a subtype or case status ("Q fever, Acute",
    "Hepatitis, A, acute"); a declared GBD crosswalk (cause and pathogen) only joins keys, so one source's
    crosswalk never splits a disease from another source's spelling of it. C. auris clinical and screening are one condition, Q fever acute and
    chronic one, hepatitis A from HepTracker and NNDSS one, hepatitis A and B two."""
    parent: dict[tuple[str, ...], tuple[str, ...]] = {}

    def find(k: tuple[str, ...]) -> tuple[str, ...]:
        parent.setdefault(k, k)
        while parent[k] != k:
            k = parent[k]
        return k

    keys = []
    for ds, s in matches:
        k = (spelling_key(s.condition.rsplit(",", 1)[0]),)
        find(k)
        xw = next((g for g in ds.entry.gbd.causes if g.condition == s.condition), None)
        if xw is not None:
            parent[find(k)] = find(("gbd", xw.cause, xw.pathogen or ""))
        keys.append(k)
    # A header printed under a group header ("Hepatitis, Viral Disease†, Hepatitis A, acute" in NNDSS's annual
    # Table 2) joins the condition another series names by its own key alone ("Hepatitis A"): the group only
    # files it, so its trailing parts are the condition's name.
    own = set(keys)
    for (_, s), k in zip(matches, keys, strict=True):
        parts = s.condition.rsplit(",", 1)[0].split(",")
        for i in range(1, len(parts)):
            tail = (spelling_key(",".join(parts[i:])),)
            if tail in own:
                parent[find(k)] = find(tail)
                break
    roots = [find(k) for k in keys]
    number = {r: i for i, r in enumerate(dict.fromkeys(roots))}
    return [number[r] for r in roots]


_ROWS_BELOW = "and the rows of each are below"


def _conditions_named(
    condition: str, matches: Sequence[tuple[Dataset, Series]], also: Sequence[str] = ()
) -> list[str]:
    """A broad term that names several conditions ("hepatitis", "fungal infections"): every condition's rows are
    returned, each labelled in the condition column (hard rule 2), and these notes, read first, name the
    conditions and how to ask for one. [] when the words name one condition."""
    if len(set(condition_groups(matches))) < 2:
        return []
    if all(norm_label(s.condition) == norm_label(condition) for _, s in matches):
        return []
    by_condition: dict[str, list[str]] = {}
    for ds, s in matches:
        by_condition.setdefault(s.condition, []).append(ds.id)
    named = "; ".join(f"{c} ({', '.join(dict.fromkeys(v))})" for c, v in list(by_condition.items())[:20])
    return [
        f"'{condition}' names {len(by_condition)} different conditions here, {_ROWS_BELOW}, "
        f"labelled in the condition column; they are different conditions, so read them apart. {named}. What "
        "to do next: To see one condition only, ask again with its name as written here.",
        *also,
    ]


# Each subgroup argument of get_series and the kind of breakdown it reads.
BREAKDOWN_KIND = {
    "sex": BREAKDOWN_SEX, "age_group": BREAKDOWN_AGE_GROUP, "race_ethnicity": BREAKDOWN_RACE_ETHNICITY,
}  # fmt: skip
# A figure no source here publishes may be a question worth studying. The server knows only its own sources, so it says
# where to look before anyone calls it a gap, and never how likely a paper is (get_publication_outlook has that).
GAP_NOTE = (
    "A possible research gap: no source read for this question publishes the figure asked for. That doesn't mean no one "
    "does. To check, ask find_unloaded_data for public data not loaded here yet, and PubMed for published work. If "
    "neither has it, a hospital system or health department may hold records that could answer it as a study of its own."
)
# Declines that mean "not that exact figure", where a nearby one may still be held: get_series then answers with the
# nearest figures it has, labelled as such, instead of a bare no (ADR 0018: show, and qualify).
_NEAREST_FOR = frozenset(
    {
        "served_as_other_measure", "no_breakdown", "filter_matched_nothing", "place_not_covered", "no_place_breakdown",
        "unknown_condition",
    }
)  # fmt: skip
_FROM_ANOTHER = "these come from"
_OPTIONAL_ASKS = (*BREAKDOWN_KIND, "measure", "source_id", "year_start", "year_end")
_OTHER_SOURCES_TRIED = 2  # a live source can take a minute to read, so only the closest few are


_NARROW_ROWS = "these are not for the group asked; the condition column says which people each one covers"


def _holds_own_groups(registry: Registry, ask: Mapping[str, Any]) -> bool:
    """Whether a source reporting the condition holds it as separate groups' own figures (own_groups), so the rows
    without the group asked (of any kind) are not everyone's."""
    return any(
        b.own_groups
        for ds, _ in series_for(registry, ask["condition"], ask["measure"], ask["source_id"])
        for b in ds.semantic.breakdowns
    )


def _none_for(
    registry: Registry, condition: str, measure: str | None, source_id: str | None, said: str
) -> str:
    """No rows for the group asked. A source with series of single groups may hold this one in its table with no
    series reading it, so then it is our series that are said to be missing, never the publisher's figure."""
    ask = _asked_of(condition, measure, source_id)
    if _holds_own_groups(registry, ask):
        return f"get_series has no series of '{condition}' for {said}"
    return f"No source that reports '{condition}' publishes it for {said}"


def _no_group_rows(
    registry: Registry,
    reporting: Sequence[tuple[Dataset, Series]],
    ask: Mapping[str, Any],
    asked: Mapping[str, str],
    available: Mapping[str, Any],
) -> str:
    """What get_series says when it has no rows for the group asked: that a source holds it and how to read it,
    else that none publishes it."""
    condition = ask["condition"]
    said = " and ".join(_subgroup_phrase(k, v) for k, v in asked.items())
    if held := _held_unread(reporting, condition, said, asked):
        return held
    listed = " (the groups each one publishes are listed below)." if any(available.values()) else "."
    return _none_for(registry, condition, ask["measure"], ask["source_id"], said) + listed


def _asked_of(condition: str, measure: str | None, source_id: str | None) -> dict[str, Any]:
    return {"condition": condition, "measure": measure, "source_id": source_id}


def _held_unread(
    matches: Sequence[tuple[Dataset, Series]], condition: str, said: str, asked: Mapping[str, str]
) -> str:
    """What the sources reporting the condition hold for a group asked but get_series can't read
    (SemanticModel.unread_groups): each group by name, with the query_sql call that reads its rows; "" when
    none holds it."""
    wanted = {norm_label(v) for v in asked.values()}
    out = []
    for ds in {ds.id: ds for ds, _ in matches}.values():
        held = [g for g in ds.semantic.unread_groups if wanted & {norm_label(w) for w in g.asked_as}]
        for dimension in dict.fromkeys(g.dimension for g in held):
            values = [g.value for g in held if g.dimension == dimension]
            listed = ", ".join(quote_literal(v) for v in values)
            sql = _sql(
                "SELECT * FROM", ds.id, "WHERE", ds.semantic.dimension(dimension).column, f"IN ({listed})"
            )
            out.append(f'{ds.id} has rows for {", ".join(repr(v) for v in values)}: query_sql("{sql}").')
    lead = f"get_series can't read '{condition}' for {said} yet, but it is held here. "
    return lead + " ".join(out) if out else ""


def _nearest_asks(registry: Registry, ask: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """The question loosened one step at a time, nearest first, each with what was changed in plain words: another
    source with that figure for that place; the source asked for everyone, then for the state a city or county is in;
    another source for that state; and last the source's other measures and its other years."""
    groups = {k: ask[k] for k in BREAKDOWN_KIND if ask[k] is not None}
    places = list(ask["locations"])
    states = _gbd_places(places)
    others: dict[str, tuple[str, Dataset]] = {}
    if ask["source_id"]:
        for name, ds, _ in _found_elsewhere(
            registry, ask["condition"], ask["source_id"], places, measure=ask["measure"],
            years=(ask["year_start"], ask["year_end"]), groups={BREAKDOWN_KIND[k]: v for k, v in groups.items()},
        ):  # fmt: skip
            others.setdefault(ds.id, (name, ds))
    closest = [
        (f"another source, {ds.entry.title}", {**ask, "source_id": source_id, "condition": name})
        for source_id, (name, ds) in list(others.items())[:_OTHER_SOURCES_TRIED]
    ]
    of_state = f"these are for {_listed(states, 'and')}, not the smaller place asked"
    if states != places:  # the source asked first: its state figure may be in the read already made
        yield of_state, {**ask, "locations": states}
    for said, other in closest:
        yield f"{_FROM_ANOTHER} {said}", other
        if states != places:
            yield f"{of_state}, and come from {said}", {**other, "locations": states}
    if groups:
        everyone = "these are for everyone, not for the group asked"
        yield (
            (_NARROW_ROWS if _holds_own_groups(registry, ask) else everyone),
            {**ask, **dict.fromkeys(groups)},
        )
    if ask["measure"]:
        yield (
            f"these are not {ask['measure']}; the measure column says what each one is",
            {**ask, **dict.fromkeys(groups), "measure": None},
        )
    if ask["year_start"] or ask["year_end"]:
        yield (
            "these are for the years held, not the years asked",
            {**ask, "year_start": None, "year_end": None},
        )


# Set while get_series looks for the nearest figures: a state's row that leaves out part of the state is then dropped,
# since it never stands in for a place in that state (New York without New York City, for Brooklyn).
_WHOLE_PLACES: ContextVar[bool] = ContextVar("whole_places_only", default=False)


def _standing_in(rows: Sequence[SeriesRow]) -> list[SeriesRow]:
    return [x for x in rows if not (x.partial and _WHOLE_PLACES.get())]


def _or_nearest(fn: Callable[..., Result | Out]) -> Callable[..., Result | Out]:
    """get_series with the nearest figures held in place of a decline for the exact ones, the first note saying what
    differs. A decline is left only for a question nothing here comes near."""

    @functools.wraps(fn)
    def inner(registry: Registry, engine: Engine, **kw: Any) -> Result | Out:
        ask = {"locations": (), **dict.fromkeys(_OPTIONAL_ASKS), **kw, "fmt": "json"}
        out = fn(registry, engine, **ask)
        if not isinstance(out, dict) or "message" not in out:
            return out
        code = declined(out)
        # A name nothing here goes by keeps its decline: the spellings and names offered are the answer.
        if code in _NEAREST_FOR and (code != "unknown_condition" or ask["source_id"]):
            token = _WHOLE_PLACES.set(True)
            try:
                if near := _nearest_series(fn, registry, engine, ask, out):
                    return near
            finally:
                _WHOLE_PLACES.reset(token)
        return message(
            str(out["message"]), kw.get("fmt", "csv"), **{k: v for k, v in out.items() if k != "message"}
        )

    return inner


def _gap_or_held(registry: Registry, ask: Mapping[str, Any], changed: str) -> list[str]:
    """What the figure asked for is to a researcher: held by other sources here (named, never called a gap), or
    published by none of them, which may be a question worth a study."""
    if changed.startswith(_FROM_ANOTHER):
        return []  # the figure itself, from another source
    held = other_sources(
        registry, ask["condition"], ask["source_id"], ask["locations"], measure=ask["measure"],
        years=(ask["year_start"], ask["year_end"]), groups={BREAKDOWN_KIND[k]: ask[k] for k in BREAKDOWN_KIND if ask[k]},
    )  # fmt: skip
    if held:
        return [
            "Other sources here have figures of the kind asked for, some for larger places: "
            + "; ".join(held)
            + "."
        ]
    return [GAP_NOTE]


def _nearest_series(
    fn: Callable[..., Result | Out],
    registry: Registry,
    engine: Engine,
    ask: Mapping[str, Any],
    decline: Mapping[str, Any],
) -> Result | None:
    # What the decline offered (the source's own groups, how to ask for a stage) is still worth knowing beside the rows.
    offered = [_part_text(decline[k]) for k in ("nearest_served", "available") if decline.get(k)]
    for changed, nearer in _nearest_asks(registry, ask):
        with asking(nearer["locations"]):
            got = fn(registry, engine, **nearer)
        if isinstance(got, Result) and got.rows:
            got.notes.insert(
                0,
                f"NOT EXACTLY WHAT WAS ASKED. {decline['message']} The rows are the nearest figures held here: {changed}. Say so "
                "first when you give them.",
            )
            got.notes[1:1] = [f"What is held, as the sources label it: {x}" for x in offered]
            got.notes += _gap_or_held(registry, ask, changed)
            if (given := _NEAREST_GIVEN.get()) is not None:
                given.append(True)
            return got
    return None


def _figure_values(got: Sequence[SeriesRow]) -> Figures:
    return {(r.place, r.year, r.observation_type): r.value for r in got}


def _rows_read_alike_note(ds: Dataset, s: Series, rows: Sequence[SeriesRow]) -> list[str]:
    """The series' declared sentence, when two of its rows read the same: place, period and the words beside them."""
    if s.shared_names is None:
        return []
    seen = Counter((r.place, r.year, r.status) for r in rows)
    return [f"{ds.id}: {s.shared_names}"] if any(n > 1 for n in seen.values()) else []


def _subgroups_read(
    registry: Registry,
    engine: Engine,
    matches: list[tuple[Dataset, Series]],
    asked: Mapping[str, str],
    group_by: str | None,
    group: str | None,
    *,
    condition: str,
    measure: str | None,
    source_id: str | None,
    locations: Sequence[str],
    years: tuple[int | None, int | None],
    hints: Sequence[str],
    fmt: Fmt,
) -> tuple[list[tuple[Dataset, Series]], list[str]] | Result | Out:
    """get_series' series read for the subgroups or the group asked, with the notes on those left out; or the
    decline when none publishes it."""
    from health_data_registry.groups import of_group  # groups imports this module

    if (group_by is None) != (group is None):
        return message(
            "To read one group, give both group_by (a dimension describe_dataset lists) and group.",
            fmt,
            refused="nothing_to_compare",
            next_step="Ask again with group_by and group.",
        )
    notes: list[str] = []
    if asked:
        reporting = matches
        matches, split_notes, available = with_groups(registry, engine, matches, asked)
        if not matches:
            return message(
                _no_group_rows(
                    registry, reporting, _asked_of(condition, measure, source_id), asked, available
                ),
                fmt,
                refused="no_breakdown",
                next_step=None if any(available.values()) else "Ask again without that subgroup.",
                available=available,
                # The figures left out for the question's words come first: one may be published for the group.
                # Lines that name a group to ask for come before "isn't shown" ones, so the cap never drops them.
                nearest_served=[*hints, *sorted(split_notes, key=lambda n: "so it isn't shown" in n)][:8],
                served_elsewhere=other_sources(
                    registry,
                    condition,
                    source_id,
                    locations,
                    measure=measure,
                    years=years,
                    groups=asked,
                ),
            )
        notes += split_notes
    if group_by is not None:
        matches, ungrouped = of_group(registry, engine, matches, group_by, str(group), "get_series")
        notes += ungrouped
        if not matches:
            return message(
                " ".join(ungrouped) or f"No series of '{condition}' can be read by {group_by}.",
                fmt,
                refused="group_not_available",
                next_step="Ask again without group_by and group, or use describe_dataset for the source's groups.",
            )
    return matches, notes


@asks_places("locations")
@paged("get_series")
@_or_nearest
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
    race_ethnicity: str | None = None,
    source_id: str | None = None,
    group_by: str | None = None,
    group: str | None = None,
    fmt: Fmt = "csv",
) -> Result | Out:
    modelled = read_question(registry, condition).modelled
    if modelled:
        return gbd_handoff(registry, condition, locations, year_end or year_start, modelled, fmt)
    if source_id and (no_series := source_without_series(registry, source_id, fmt)) is not None:
        return no_series
    asked = subgroups_asked(registry, sex, age_group, race_ethnicity)
    # A question naming a grouping and no one group ("by race") gets every group side by side. From here on
    # condition is the words without the grouping, so synonyms, gates and notes read as for the plain question.
    matches, named, unsplit, condition = _series_asked(registry, condition, asked, measure, source_id)
    if not matches:
        return unknown_condition(
            registry, condition, fmt, measure or "", source_id, places=locations, year=year_end
        )
    matches = with_linked(registry, matches, measure)
    hints = gated_hints(registry, condition, source_id, measure)
    notes: list[str] = _conditions_named(condition, matches, hints) + unsplit
    notes += age_mismatch_notes(registry, condition, matches)
    matches, grouped, groups = every_group(registry, engine, matches, named)
    notes += grouped
    narrowed = _subgroups_read(
        registry, engine, matches, asked, group_by, group, condition=condition, measure=measure,
        source_id=source_id, locations=locations, years=(year_start, year_end), hints=hints, fmt=fmt,
    )  # fmt: skip
    if not isinstance(narrowed, tuple):
        return narrowed
    matches, said = narrowed
    notes += said
    columns = ["location", "year", "value", "lower", "upper", "observation_type", "period_status", "flag",
               "measure", "condition", "case_status", "case_definition", "source_id", "retrieved_at"]  # fmt: skip
    rows: list[list[Any]] = []
    ran: list[tuple[Dataset, Series, list[str]]] = []
    answered: list[tuple[Dataset, Series]] = []
    figures: dict[tuple[str, str], Figures] = {}  # what each series gave, for figures two tables print (#882)
    placeless: list[tuple[Dataset, Series]] = []
    failed: set[str] = set()
    refused = False  # any series refused, its own source's other series included
    not_read: dict[str, str] = {}
    years_read: list[tuple[Dataset, Series, str, object]] = []
    # The live sources this question will read, read from their publishers at the same time first (bounded).
    with engine.prefetched_live([ds for ds, s in matches if _reads_for(ds, s, locations)]):
        for ds, s in matches:
            if ds.id in failed or ds.id in not_read:
                continue  # one refusal per source: its other series are never tried again in the same answer
            if not_by_place(s, locations):
                # one figure for the publisher's whole area: never shown as a place's
                placeless.append((ds, s))
                continue
            if (why := not_read_live(ds, locations)) is not None:
                not_read[ds.id] = why
                continue
            try:
                got, unmatched, method = series_rows(engine, ds, s, locations, year_start, year_end)
                got = _standing_in(got)
                m = engine.manifest(ds.id)
            except DeadlineExceeded:
                raise  # out of time: no partial answer, whose pages could not be matched up later
            except Exception as e:  # noqa: BLE001 - one source failing must not hide the others' rows
                notes.append(failure_note(ds, e))
                refused = True
                if not _series_only(e):
                    failed.add(ds.id)
                continue
            ran.append((ds, s, unmatched))
            years_read += [(ds, s, r.place, r.year) for r in got]
            if got:
                answered.append((ds, s))
                figures[(ds.id, s.label)] = _figure_values(got)
            for r in got:
                rows.append(
                    [r.place, r.year, r.value, r.lower, r.upper, r.observation_type, r.status, r.flag, s.measure, s.label, row_case_status(ds, s, r), row_case_definition(ds, s, r), ds.id, m.retrieved_at[:19]]
                )  # fmt: skip
            if unmatched and got and not _placed_beside(matches, ds, s):
                notes.append(no_rows_note(engine, ds, s, unmatched))
            notes += span_notes(ds, s, [r.year for r in got], year_start, year_end)
            for place, note in sorted({(r.place, r.partial) for r in got if r.partial}):
                notes.append(f"{ds.id}: '{place}' here is {note}.")
            if got:
                notes += _rows_read_alike_note(ds, s, got)
                notes += percent_note(ds, s, got)
                notes += case_status_change_notes(ds, s, got)
                notes += definition_change_notes(ds, s, [r.year for r in got])
                notes += _dataset_notes(ds, m, method, got, [s.condition], [s])
    notes += not_read.values()
    left_out = left_out_of(engine, (ds for ds, _, _ in ran))
    notes += [n for n in left_out if n not in notes]
    notes += _silent_region_notes(engine, ran, answered)
    notes += same_figure_notes(matches, figures)
    no_rows = {(ds.id, place) for ds, _, unmatched in ran for place in unmatched}
    notes += missing_year_notes(
        engine, years_read, locations, year_start, year_end, unmatched=no_rows, group=bool(asked)
    )
    if placeless and not rows and not ran and not refused and not not_read:
        # A place the figure may be for but whose publisher doesn't say it is (place_unconfirmed) is never told
        # "nothing is shown for" it, as if the figure were known not to be its.
        # Only when every series matched declares it: one known not to cover the place (e.g. a rate for the
        # surveillance areas alone) keeps "nothing is shown for" it.
        others, maybe = split_unconfirmed([s for _, s in placeless], locations)
        clauses = [f"nothing is shown for {_listed(others, 'or')}"] if others else []
        if maybe:
            clauses.append(unconfirmed_clause(maybe))
        return message(
            f"'{condition}' is served here only as one figure for the publisher's whole area, not by place, so "
            f"{', and '.join(clauses)}.",
            fmt,
            refused="no_place_breakdown",
            next_step="Ask again without places to see the whole-area figure.",
            nearest_served=[
                *held_for(engine, [ds for ds, _ in placeless], locations),
                *(
                    f"{s.label}: {s.place_coverage or 'the publisher areas combined'} ({ds.id})"
                    for ds, s in placeless
                ),
            ][:8],  # fmt: skip
        )
    if not rows and ran and not refused:
        others = _elsewhere_or_left_out(
            registry, condition, source_id, locations, measure=measure, years=(year_start, year_end)
        )
        return matched_nothing(
            engine,
            ran,
            condition,
            locations,
            year_start,
            year_end,
            fmt,
            [*not_read.values(), *left_out],
            others,
        )
    if not rows and not ran and not refused:
        return place_not_covered(condition, locations, not_read, fmt)
    if not rows and not ran:
        # A figure left out for the question's words may be one that can be read ("viral suppression").
        return nothing_read(
            columns, notes + offered_note(gated_hints(registry, condition, source_id, measure), source_id)
        )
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
    notes += offered_note(gated_hints(registry, condition, source_id, measure), source_id)
    # Counted over the rows returned, never over series that matched but gave none (#112).
    if len({r[columns.index("measure")] for r in rows}) > 1:
        notes.insert(
            0,
            "Rows mix measures (see the measure column): a count, a rate and an estimate are different kinds of "
            "number, so a sum or comparison across them is not a count, rate or estimate of anything.",
        )
    labels = sorted({r[columns.index("condition")] for r in rows})
    notes[0:0] = [
        *_group_notes(named, groups, labels),
        *condition_label_notes(answered, [x for x in labels if x not in groups]),
    ]
    notes[0:0] = [
        *synonym_notes(registry, condition, [ds for ds, _ in matches]),
        *spelling_notes(labels),
        *[n for ds in sources(ds for ds, _ in matches) for n in link_notes(registry, ds, labels)],
    ]
    # The contract constraints declared to travel with these series. get_series carries the general caveats, and
    # the synonym notes above, so a constraint either says is left out.
    reads = [Read(ds, s, frozenset()) for ds, s in answered]
    synonyms = {
        (ds.id, syn.name_key) for ds, _, syn in _synonyms_read(registry, condition, [d for d, _ in matches])
    }
    notes[0:0] = advice_notes(engine, reads, (), caveats_told=True, synonyms_told=synonyms)
    notes[0:0] = meaning_notes(registry, condition, answered)
    notes.append(
        "lower and upper are the publisher's own uncertainty bounds where this server returns them; observed "
        "counts have none, and a source whose published range is not returned yet says so in its notes above. An empty value is never a zero: where the publisher gives a reason, it is in the flag column."
    )
    return Result(columns, rows, notes, shown={ds.id for ds, _ in answered})


def definition_change_notes(ds: Dataset, s: Series, periods: Sequence[object]) -> list[str]:
    """Said when the years shown for a series fall on both sides of a change of its definition."""
    from health_data_registry.analysis import crossed_definition_note  # analysis imports this module

    years = [y for p in periods if (y := _plain_year(ds, s, p)) is not None]
    said = crossed_definition_note(ds, s.condition, s.label, years, "within the years shown")
    return [said] if said else []


def condition_label_notes(answered: Sequence[tuple[Dataset, Series]], labels: Sequence[str]) -> list[str]:
    """What to say when the rows carry more than one condition label. They are different things, unless every label
    is one source's figure for the same condition and the same people, measured more than one way (#234: HAICViz's
    case rate and death rate)."""
    spelled = {spelling_key(x) for x in labels}
    if len(spelled) < 2:
        return []
    shown = [(ds, s) for ds, s in answered if spelling_key(s.label) in spelled]
    same = {(ds.id, spelling_key(s.condition), repr(sorted(s.filters.items()))) for ds, s in shown}
    metrics = {s.metric for _, s in shown}
    declared = shown and any(metrics <= set(group) for group in shown[0][0].semantic.measured_two_ways)
    if declared and len(same) == 1 and {spelling_key(s.label) for _, s in shown} == spelled:
        return [
            f"{' and '.join(sorted({s.label for _, s in shown}))} are one condition measured {len(spelled)} ways "
            "(see the condition column): each row is one of them, so adding them together gives no meaningful "
            "figure."
        ]
    return [
        f"Rows cover {len(spelled)} different condition labels (see the condition column): they are different "
        "things, so a sum of them is not a count of any one of them (C. auris screening counts screening "
        "detections, not incidence)."
    ]


def _series_places(engine: Engine, ds: Dataset, s: Series) -> dict[Any, str]:
    """The places this series itself has rows for (its own filters: one network, one condition), never every
    place in the dataset; the whole dataset's places only when the series' own can't be read."""
    every = _match_places(engine, ds, s, [])[0]
    try:
        out = engine.query_metric(
            ds.id, s.metric, filters=dict(s.filters), group_by=[str(s.location_dimension), s.time_dimension]
        )
    except (QueryRefused, duckdb.Error, OSError):  # a decline still lists what the dataset holds
        return every
    col = ds.contract.column(ds.semantic.dimension(str(s.location_dimension)).column)
    own = {col.canonical_label(str(r[0])) for r in out["rows"]}  # a running total comes back by its label key
    return {raw: name for raw, name in every.items() if col.canonical_label(str(raw)) in own} or every


# Every source that reports it failed (its open data release can't be read here, or its publisher
# can't be reached): still a decline, with the table's columns and each source's own reason and next step in its
# note, never an empty table that reads as "no cases" (ADR 0018: shown and qualified, not hidden).
NOTHING_READ: dict[str, list[str]] = {
    "refused": ["source_unreadable"],
    "next_step": [
        "Follow the step in each source's note above, or read the publisher's own page instead: describe_dataset gives "
        "each source's link."
    ],
}
# What happened, said as a note of its own before that step.
NOTHING_READ_NOTE = "No figures from the sources that report it are available here, so no numbers are shown."


def nothing_read(columns: list[str], notes: list[str]) -> Result:
    """get_series's answer when every source that reports it failed (NOTHING_READ)."""
    notes = [n for n in notes if _ROWS_BELOW not in n]  # there are none
    return Result(
        columns, [], [NOTHING_READ_NOTE, *notes], extra={k: list(v) for k, v in NOTHING_READ.items()}
    )


def _series_only(e: Exception) -> bool:
    """Is a refusal about one series alone (a nationwide figure asked for by place), so the same source's other
    series (its by-state table) are still read? Any other failure is the source's, and its other series are skipped.
    """
    return isinstance(e, QueryRefused) and e.code == "no_place_breakdown"


def source_without_series(registry: Registry, source_id: str, fmt: Fmt) -> Out | None:
    """A source_id get_series can't honour, refused in plain words; None when the source has series to read."""
    if source_id not in registry.datasets:
        return message(
            f"There's no source called '{source_id}', so nothing is shown.",
            fmt,
            refused="unknown_dataset",
            next_step="Use list_sources to see each source's id, then ask again with one of them.",
        )
    ds = registry.get(source_id)
    # A generic series reads any catalogued condition label, so a source with only generic series has series too.
    if ds.semantic.series or (ds.semantic.generic_series and ds.entry.conditions.labels):
        return None
    e = ds.entry
    if e.shape == "registry":
        return message(
            f"{e.title} ({source_id}) is a list of abstracts or published reports, not counts or rates, so get_series has "
            "no numbers to show from it.",
            fmt,
            refused="source_has_no_series",
            next_step=f"{abstract_search([ds])} For published papers, {SEARCH_PUBMED}.",
        )
    return message(
        f"{e.title} ({source_id}) has no series that get_series can read yet, so nothing is shown.",
        fmt,
        refused="source_has_no_series",
        next_step="Use describe_dataset to see what this source holds.",
    )


def not_read_live(ds: Dataset, locations: Sequence[str]) -> str | None:
    """Why a live or private-store source is not read for these places, or None to read it. A live read can take
    minutes, and a private store may have to be fetched (or be out of reach, which must never refuse a question about
    a place it doesn't hold), so it is skipped only when the source's declared coverage (coverage.declared_coverage) rules out every place asked for
    that this server can name. A source that declares no places, a place it may cover (a city inside a declared
    state) and a place this server can't name (a country) are all read: unknown is never taken for "not covered".

    Only get_series and get_aligned_with_gbd call this; the analysis tools read a source whatever the places."""
    if ds.entry.tier not in ("live", "private") or not locations:
        return None
    cov = coverage.declared_coverage(ds)
    held = [cov.holds(k) for loc in locations if (k := geo.key_for(loc)) is not None]
    if not held or any(h is not False for h in held):
        return None
    return f"{ds.id} was not read for {_listed(list(locations), 'or')}: it covers {cov.place_words} only."


def _reads_for(ds: Dataset, s: Series, locations: Sequence[str]) -> bool:
    """Whether a question about these places reads series s, from declarations only: a source is fetched ahead only
    when it may hold a place asked for (six dashboard pages, say, are never opened to find no Ohio in them)."""
    return (
        not not_by_place(s, locations)
        and not_read_live(ds, locations) is None
        and may_hold_places(ds, s, locations)
    )


def _none_cover(
    condition: str,
    locations: Sequence[str],
    rows: Sequence[object],
    read_or_failed: tuple[bool, bool],
    left_unread: Collection[str],
) -> tuple[dict[str, list[str]], list[str]]:
    """get_series' place_not_covered decline, for an answer that keeps its GBD hand-off beside it (#795): without it
    an empty table reads as "no cases"."""
    if rows or any(read_or_failed) or not left_unread:
        return {}, []
    return (
        {"refused": ["place_not_covered"], "next_step": [ASK_A_COVERED_PLACE]},
        [_not_covered_said(condition, locations)],
    )


def _not_covered_said(condition: str, locations: Sequence[str]) -> str:
    return (
        f"The sources that report '{condition}' don't cover {_listed(list(locations), 'or')}, so no numbers are "
        "shown."
    )


ASK_A_COVERED_PLACE = "Ask again for a place one of these sources covers, as named above."


def place_not_covered(condition: str, locations: Sequence[str], not_read: Mapping[str, str], fmt: Fmt) -> Out:
    """Every source of the condition was left unread because each declares coverage that leaves out the places."""
    return message(
        f"{_not_covered_said(condition, locations)} " + " ".join(not_read.values()),
        fmt,
        refused="place_not_covered",
        next_step=ASK_A_COVERED_PLACE,
    )


def span_notes(
    ds: Dataset, s: Series, periods: Sequence[object], year_start: int | None, year_end: int | None
) -> list[str]:
    """When years were asked and a figure is one total for a whole span ("All Time"): say what it covers, so it is
    never read as counted from, or up to, the years asked."""
    if year_start is None and year_end is None:
        return []
    column = ds.contract.column(ds.semantic.dimension(s.time_dimension).column)
    got = {str(p) for p in periods}
    return [
        f"{ds.id}: the '{label}' figures are totals for the whole period ({covers}). They are not limited to the "
        "years you asked, so don't read one as counted from, or up to, any of them."
        for label, covers in column.period_spans
        if label in got
    ]


def _plain_year(ds: Dataset, s: Series, value: object) -> int | None:
    """The year a period is, read as published.period reads a year. None when the semantic model declares another
    grain for the series' time dimension (weeks, seasons, school years, cycles); with no grain declared, as on the
    count tables' year columns, only a plain four-digit value is one, never a date or "All Time"."""
    from health_data_registry.published import period  # published imports this module

    dim = ds.semantic.dimension(s.time_dimension)
    column = ds.contract.column(dim.column)
    if dim.grain not in (None, "year"):
        return None
    return period(column.period_value(value) if column.period_marks else value, "year").calendar_year


def _years_held(engine: Engine, ds: Dataset, s: Series) -> set[int]:
    """The years the file holds for this series anywhere; none when its periods aren't single years, or when the
    file can't be read for them just now (the figures already read are still answered)."""
    column = ds.semantic.dimension(s.time_dimension).column
    fixed = {k: v for k, v in s.filters.items() if isinstance(v, str)}
    try:
        values = engine.distinct_values(ds.id, column, fixed, metric=s.metric)
    except QueryRefused:
        return set()
    return {y for v in values if v is not None and (y := _plain_year(ds, s, v)) is not None}


def _without_any_row(
    have: dict[tuple[str, str, str], set[int]],
    locations: Sequence[str],
    unmatched: Collection[tuple[str, str]],
) -> None:
    """Add each asked state a series has rows for elsewhere but none for, in the years asked. A place the answer
    already says it has no rows for (`unmatched`) is left to that note."""
    states = {p.name: asked for asked in locations if (p := geo.place(asked)) and p.level == "state"}
    for sid, label in {(sid, label) for sid, label, _ in have}:
        for name, asked in states.items():
            if (sid, asked) not in unmatched:
                have.setdefault((sid, label, name), set())


def _gap(in_file: set[int], years: set[int], start: int | None, end: int | None) -> list[int]:
    """The years asked (else the place's own first to last) that the file holds and the place has no row for."""
    if not in_file:
        return []
    first = max(min(in_file), start if start is not None else min(years, default=0))
    last = min(max(in_file), end if end is not None else max(years, default=0))
    return sorted(set(range(first, last + 1)) - years)


def missing_year_notes(
    engine: Engine,
    got: Iterable[tuple[Dataset, Series, str, object]],
    locations: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    *,
    unmatched: Collection[tuple[str, str]] = (),
    group: bool = False,
) -> list[str]:
    """Years a series' file has no row for, for a place asked (#223), said as a fact about the file. `got` is every
    row read, as (source, series, place, period); nothing is said unless places were asked. The years looked at are
    those asked (else the place's own first to last), inside the first and last year the file holds for the series.
    `group`: only one group's rows were read, and the note says so."""
    have: dict[tuple[str, str, str], set[int]] = {}
    read: dict[tuple[str, str], tuple[Dataset, Series]] = {}
    for ds, s, place, period in got if locations else ():
        if (year := _plain_year(ds, s, period)) is not None:
            have.setdefault((ds.id, s.label, place), set()).add(year)
            read[(ds.id, s.label)] = (ds, s)
    if year_start is not None and year_end is not None:
        _without_any_row(have, locations, unmatched)
    held = {key: _years_held(engine, ds, s) for key, (ds, s) in read.items()}
    missing: dict[tuple[str, str, str], list[str]] = {}  # (source, place, years) -> the series
    for (sid, label, place), years in sorted(have.items()):
        if gap := _gap(held[(sid, label)], years, year_start, year_end):
            missing.setdefault((sid, place, _year_runs(gap)), []).append(label)
    agencies = {ds.id: ds.entry.agency for ds, _ in read.values()}
    for_group = ", for the group asked" if group else ""
    return [
        f"{agencies[sid]}'s file ({sid}) has no figure for {place} for {years} ({'; '.join(labels)}{for_group})."
        for (sid, place, years), labels in missing.items()
    ]


def years_fitted_note(ds: Dataset, label: str, place: str, years: Iterable[int | None]) -> list[str]:
    """Which years a fit used, when it skips one inside its own span."""
    used = sorted({y for y in years if y is not None})
    if not used or len(used) == used[-1] - used[0] + 1:
        return []
    return [f"{ds.id}: the trend for '{label}' in {place} uses the years {', '.join(map(str, used))}."]


def near_hospitals(engine: Engine, ds: Dataset, s: Series, asked: str) -> list[str]:
    """For a source that reports single hospitals: the ones in the city asked, else the ones whose name holds
    every word asked ("Sinai-Grace"), named so the doctor can choose. Never served in place of what was asked: a like name
    can be another hospital, and a city's hospitals are not the city."""
    if "hospital" not in ds.entry.geography or s.location_dimension is None:
        return []
    names = ds.semantic.dimension(s.location_dimension).column
    city = next((d.column for d in ds.semantic.dimensions if d.name == "city"), None)
    written = [str(c) for c in engine.distinct_values(ds.id, city) if c] if city else []
    there = next((c for c in written if c.lower() == asked.strip().lower()), None)
    if city is not None and there is not None:
        inside = sorted(str(n) for n in engine.distinct_values(ds.id, names, {city: there}))
        return [f"{n}: a hospital in {asked}, not {asked} as a whole ({ds.id})" for n in inside]
    if geo.place(asked) is not None or geo.containing_state(asked) is not None:
        return []  # a state or county asked: a hospital with its name in its own is not what was meant
    words = set(re.findall(r"[a-z0-9]+", asked.lower()))
    held = [str(n) for n in engine.distinct_values(ds.id, names)]
    like = sorted(n for n in held if words and words <= set(re.findall(r"[a-z0-9]+", n.lower())))
    return [f"{n}: ask for this hospital by its full name ({ds.id})" for n in like]


def _local_name(label: str) -> tuple[str, str]:
    """A label for a county, city or local area as (name, state it is written with): "IL-City of Chicago" is
    ("chicago", "il"), "New York-New York City" ("new york city", "new york"), "Washtenaw County" ("washtenaw", "").
    Only to find rows to point a physician to, never to read one place's figure as another's."""
    text = label.strip().casefold()
    state = ""
    head, dash, tail = text.partition("-")
    if dash and (p := geo.place(head)) is not None and p.level == "state":
        state, text = head.strip(), tail.strip()
    return re.sub(r"\s+(?:county|parish)$", "", text.removeprefix("city of ")), state


# Dimensions that name a place in words, beside a series' own location dimension (never "ethnicity").
_PLACE_DIMENSIONS = frozenset({"place", "county", "city", "geography"})
# Dimensions that can say which state a county or city label is in.
_STATE_DIMENSIONS = frozenset({"state", "place", "geography"})


def _place_columns(ds: Dataset) -> list[str]:
    """The columns a source names counties, cities and local areas in."""
    located = {s.location_dimension for s in ds.semantic.series}
    return [
        d.column
        for d in ds.semantic.dimensions
        if d.type == "categorical" and (d.name in located or d.name in _PLACE_DIMENSIONS)
    ]


_COUNTY_WORD = re.compile(r"\b(?:county|parish)\b", re.IGNORECASE)
_CITY_WORD = re.compile(r"\bcity of\b", re.IGNORECASE)


def _place_asked_name(asked: str) -> tuple[str, geo.Place | None]:
    """(the county or city's name as _local_name reads it, the state it is written in)."""
    st = geo.containing_state(asked)
    head = asked.partition(",")[0]
    if st is not None and head == asked:  # "Travis County TX": the state is the last words
        head = re.sub(rf"\s+(?:{re.escape(st.name)}|{st.postal})$", "", asked, flags=re.IGNORECASE)
    return _local_name(head)[0], st


def _labelled(values: Iterable[Any], want: str, st: geo.Place | None, county: bool) -> list[str]:
    """The labels that name the county or city asked, leaving out ones written with another state, a city's label
    when a county was asked (Baltimore County is not Baltimore City), and a state's own name unless a county was
    asked (Washington County)."""
    states = {st.name.casefold(), st.postal.casefold()} if st is not None else set()
    out = []
    for v in values:
        name, state = _local_name(str(v))
        if name != want or (state and states and state not in states):
            continue
        if county and _CITY_WORD.search(str(v)):
            continue
        if geo.place(str(v)) is None or county:
            out.append(str(v))
    return sorted(set(out))


def _state_said_by(column: str, value: str, st: geo.Place) -> bool | None:
    """Whether a value of another column of the same rows says they are in state st; None when it says nothing."""
    if column == "state_fips":
        return value.zfill(2) == st.fips
    if "fips" in column:
        # A county FIPS code (leading zero dropped by some publishers); shorter codes are the publisher's own.
        return value.zfill(5)[:2] == st.fips if len(value) in (4, 5) else None
    if geo.place(value) is None:
        return None
    return geo.place(value) == st


def _sql_is(column: str, value: str) -> str:
    quoted = value.replace("'", "''")
    return f"{column} = '{quoted}'"


def _rows_in_state(engine: Engine, ds: Dataset, column: str, label: str, st: geo.Place) -> list[str] | None:
    """The query_sql conditions that pick the label's rows in state st: [] when the table's other columns say its
    rows are all elsewhere, None when no column says which state they are in."""
    said = False
    for d in ds.semantic.dimensions:
        if d.column == column or not (d.name in _STATE_DIMENSIONS or "fips" in d.column):
            continue
        for value in engine.distinct_values(ds.id, d.column, {column: label}):
            found = _state_said_by(d.column, str(value), st)
            if found:
                return [f"{_sql_is(column, label)} AND {_sql_is(d.column, str(value))}"]
            said = said or found is False
    return [] if said else None


class _Held(NamedTuple):
    label: str
    where: str
    state_checked: bool
    asks_again: bool  # a local area in the series' own location column, which get_series can be asked for


def _held_in(engine: Engine, ds: Dataset, column: str, asked: str) -> list[_Held]:
    want, st = _place_asked_name(asked)
    located = {
        ds.semantic.dimension(s.location_dimension).column for s in ds.semantic.series if s.location_dimension
    }
    out = []
    for label in _labelled(engine.distinct_values(ds.id, column), want, st, bool(_COUNTY_WORD.search(asked))):
        written = bool(_local_name(label)[1])
        rows = [_sql_is(column, label)]
        checked = written
        if st is not None and not written:
            found = _rows_in_state(engine, ds, column, label, st)
            if found == []:
                continue  # the table's own columns put these rows in another state
            checked = found is not None
            rows = found or rows
        if geo.place(label) is not None and not (st is not None and checked):
            continue  # a state's own name is offered as a county only where the county's rows are confirmed
        out.append(_Held(label, rows[0], checked, written and column in located))
    return out


def region_note(engine: Engine, ds: Dataset, s: Series, asked: str) -> list[str]:
    """For a source whose regions are HHS regions (catalog region_scheme), which region to ask for when it has no
    figure for a state or territory: never the region's figure in the state's place."""
    member = geo.hhs_region(asked) if ds.entry.region_scheme == "hhs" and s.location_dimension else None
    if member is None or member.name in ds.entry.region_left_out:
        return []
    others = [m for m in member.others if m not in ds.entry.region_left_out]
    places = {str(p).casefold() for p in _series_places(engine, ds, s).values()}
    region = f"Region {member.region}"
    if region.casefold() not in places or places & member.spellings:
        return []
    return [
        f"{ds.id}: {ds.entry.agency} gives this by HHS region, and has no figure here for {member.name} on its own. "
        f"{member.name} is in HHS {region}, with {_listed(others, 'and')}. What to ask next: "
        f'"{s.condition} in {region}" from {ds.id}. That figure is for the whole region, not for {member.name}.'
    ]


def held_below(engine: Engine, ds: Dataset, asked: str) -> list[str]:
    """Where a source's table holds rows for a county or city asked for that this answer didn't read, so it is never
    said not to report one it does (by county, city or local area)."""
    # A hospital's city is where its building is, never where patients live: near_hospitals names those instead.
    if geo.place(asked) is not None or "hospital" in ds.entry.geography:
        return []
    st = geo.containing_state(asked)
    held: list[_Held] = []
    try:
        for column in _place_columns(ds):
            held += _held_in(engine, ds, column, asked)
    except DeadlineExceeded:
        raise  # out of time: never an answer that looks complete
    except (QueryRefused, duckdb.Error, OSError):
        return [f"{ds.id}: whether its table holds rows for {asked} couldn't be checked just now."]
    if not held:
        return []
    said = _listed_labels([h.label for h in held])
    steps = f"read them with query_sql on {ds.id} where {' OR '.join(h.where for h in held)}."
    if any(h.asks_again for h in held):
        steps = f"ask get_series again with that label as written, or {steps}"
    unchecked = (
        ""
        if st is not None and all(h.state_checked for h in held)
        else " County and city names repeat across states, and the state of these rows wasn't checked."
    )
    return [
        f"{ds.id}: {ds.entry.title} does hold rows labelled {said}, which this answer doesn't read. What to do "
        f"next: {steps}{unchecked}"
    ]


def held_for(engine: Engine, datasets: Sequence[Dataset], locations: Sequence[str]) -> list[str]:
    """held_below for each source once and each place asked, leaving out a source that isn't read for that place."""
    once = {ds.id: ds for ds in datasets}
    return [
        line
        for ds in once.values()
        for loc in locations
        if not_read_live(ds, [loc]) is None
        for line in held_below(engine, ds, loc)
    ]


def _placed_beside(matches: Sequence[tuple[Dataset, Series]], ds: Dataset, s: Series) -> bool:
    """Whether s is one whole area's figure read beside the same source's series by place: the places it isn't for
    are then that series' to answer, never said to have no rows (ILINet's national figure beside its states')."""
    return s.location_dimension is None and any(
        d.id == ds.id and x.location_dimension is not None for d, x in matches
    )


def _silent_region_notes(
    engine: Engine,
    ran: Sequence[tuple[Dataset, Series, Sequence[str]]],
    answered: Sequence[tuple[Dataset, Series]],
) -> list[str]:
    """For each source that answered nothing beside others that did, which region to ask it for. With no answer at
    all, the decline says it."""
    if not answered:
        return []
    silent = [(ds, s, unmatched) for ds, s, unmatched in ran if (ds, s) not in answered]
    return list(
        dict.fromkeys(
            note
            for ds, s, unmatched in silent
            for asked in unmatched
            for note in region_note(engine, ds, s, asked)
        )
    )


def no_rows_note(engine: Engine, ds: Dataset, s: Series, unmatched: Sequence[str]) -> str:
    """The places asked that this answer has no rows for, with the hospitals each may have meant."""
    near = [n for asked in unmatched for n in near_hospitals(engine, ds, s, asked)]
    return " ".join(
        [
            f"{ds.id} has no rows for: {', '.join(unmatched)}."
            + (f" It has {'; '.join(near)}." if near else ""),
            *held_for(engine, [ds], unmatched),
            *(note for asked in unmatched for note in region_note(engine, ds, s, asked)),
        ]
    )


def _first(places: Sequence[str]) -> str:
    """The first 80 places, comma separated, with " ..." when there are more."""
    return ", ".join(places[:80]) + (" ..." if len(places) > 80 else "")


class _SaidAs(str):
    """A part's value that reads differently in a text answer: JSON holds the string itself, text prints `said`
    (_part_text). A decline is built once and rendered either way (_or_nearest), so it carries both."""

    said: str

    def __new__(cls, value: str, said: str) -> _SaidAs:
        out = super().__new__(cls, value)
        out.said = said
        return out


def _places_said(ds: Dataset, col: Column, places: Sequence[str]) -> str:
    """The values a decline lists for a source's place column. Sampling sites known only by an anonymous ID are no
    use as a list: where the table says which counties each serves, the answer says how to find them."""
    # Sites are values no place list knows. A source keyed by state has the same county column and lists its states.
    if "counties_served" in ds.contract.column_names and not any(geo.place(p) for p in places):
        return (
            f"{len(places)} sampling sites, each known only by an ID, not by name. To find the sites serving a "
            f"county, ask query_sql for the columns {col.name}, state_territory and counties_served of the "
            f"table {ds.id}, keeping the rows whose counties_served names your county."
        )
    return _SaidAs(_first(places), _first(one_per_casing(places)))


def _file_not_read(engine: Engine, ds: Dataset, location: str) -> list[str]:
    """Says so when the publisher's file for the county asked for is one the newest read couldn't read."""
    county = location.split(",")[0].strip().casefold().removeprefix("city of ").removesuffix(" county")
    for name in engine.unread_files.get(ds.id, ()):
        if name.casefold().removeprefix("city of ").removesuffix(" county") == county:
            return [
                f"{ds.entry.publisher}'s report file for {name} was not read into this copy; it is on "
                f"{ds.entry.source.landing_url}."
            ]
    return []


def left_out_of(engine: Engine, sources: Iterable[Dataset]) -> list[str]:
    """The tables each source read for an answer left out, said whether or not it gave a row."""
    read = {ds.id: ds for ds in sources}.values()
    # Only a table already read: a note is never a reason to read one here.
    held = ((ds, engine.manifests.get(ds.id)) for ds in read)
    return [n for ds, m in held if m is not None for n in left_out_notes(ds, getattr(m, "notes", ()))]


def matched_nothing(
    engine: Engine,
    ran: Sequence[tuple[Dataset, Series, list[str]]],
    condition: str,
    locations: Sequence[str],
    year_start: int | None,
    year_end: int | None,
    fmt: Fmt,
    not_read: Sequence[str] = (),
    others: Sequence[str] = (),
) -> Out:
    """A condition that is served, filtered by places or years that match no row: decline with the values that
    exist (available), the state that contains a county or city asked for (nearest_served), the publisher's own
    page when the years asked fall outside this copy (served_elsewhere), and each source left unread (not_read)."""
    available: dict[str, str] = {}
    nearest: list[str] = []
    elsewhere: list[str] = [*others]  # other sources here come before the publisher's own page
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
            available[f"{ds.id} places"] = _places_said(ds, col, places)
        available[f"{ds.id} years"] = _years(ds)
        for loc in unmatched:
            county = loc.split(",")[0].strip().casefold().removesuffix(" county")
            not_read = [*not_read, *(said for p, said in s.absent_places.items() if p.casefold() == county)]
            nearest += near_hospitals(engine, ds, s, loc)
            nearest += held_below(engine, ds, loc)
            nearest += region_note(engine, ds, s, loc)
            st = geo.containing_state(loc)
            if st is not None and st.name in places and st.name not in partial:
                nearest.append(f"{st.name}: the state's own rows of {ds.entry.title}, not {loc}")
        if not _years_overlap(ds, year_start, year_end):
            elsewhere.append(
                f"{ds.entry.publisher}: {ds.entry.source.landing_url} (this copy covers {_years(ds)} only)"
            )
    # A county whose file wasn't read may still be a place the source holds, from another file.
    not_read = [
        *not_read,
        *(said for ds, _s, _u in ran for x in locations for said in _file_not_read(engine, ds, x)),
    ]
    asked = ", ".join(
        [*(f"'{x}'" for x in locations), *dict.fromkeys(str(y) for y in (year_start, year_end) if y)]
    )
    return message(
        " ".join(
            [
                f"'{condition}' is served here, but no row matches {asked or 'what was asked'}.",
                *dict.fromkeys(not_read),
            ]
        ),
        fmt,
        refused="filter_matched_nothing",
        nearest_served=list(dict.fromkeys(nearest)),
        served_elsewhere=list(dict.fromkeys(elsewhere)),
        available=available,
    )


# The measures the IHME GBD connector's get_etiology documents.
ETIOLOGY_MEASURES = ("deaths", "dalys", "ylds", "ylls")
# The reasons a row's GBD lookup is still worth offering as background (gbd_context): another year, or a cause or
# pathogen that covers more or less. A row with any other reason (an unsupported measure, part of a place) gets none.
# An undeclared scope doesn't make a later year's lookup wrong, only unconfirmed, so it doesn't take the lookup away.
# get_aligned_with_gbd's columns for client code only: the CSV a clinician reads shows each row's plain note instead.
JSON_ONLY_COLUMNS = ("gbd_relationship", "gbd_reasons")
BACKGROUND_REASONS = frozenset(
    {
        "year_outside_coverage",
        "measure_unsupported",  # a pathogen row: GBD's pathogen lookup is offered in a measure it has (#1302)
        "period_incomplete",
        "period_provisional",
        "broader_pathogen_scope",
        "narrower_pathogen_scope",
        "scope_undeclared",
    }
)


def gbd_step(
    cause: str,
    pathogen: str | None,
    places: list[str],
    y0: int | None,
    y1: int | None,
    measure: str = "incidence",
) -> next_steps.Step:
    """The IHME GBD connector call that returns the modelled figure in the measure given
    (semantic/_question_words.yaml gbd_measure_for_series_measure). get_etiology takes only the measures it
    documents (deaths, DALYs, YLDs, YLLs)."""
    end = min(y1 or GBD_LAST_YEAR, GBD_LAST_YEAR)
    capped = _year_capped(y1 or y0)
    if pathogen:
        how = measure if measure in ETIOLOGY_MEASURES else None
        # GBD's pathogen figures have no such measure: the connector's own default stands in, and is said to (#915).
        instead = (
            ""
            if how
            else f" (GBD has no {measure} by pathogen, so this returns another measure, not {measure})"
        )
        step = next_steps.gbd_etiology(pathogen, cause, places, end, how)
        return replace(step, note=instead + capped)
    start = max(min(y0 or 1990, end), 1990)
    return replace(next_steps.gbd_trend(cause, places, start, end, measure), note=capped)


def gbd_call(
    cause: str,
    pathogen: str | None,
    places: list[str],
    y0: int | None,
    y1: int | None,
    measure: str = "incidence",
) -> str:
    step = gbd_step(cause, pathogen, places, y0, y1, measure)
    return step.call + step.note


# Said once beside background lookups for a series that counts reported cases, by its declared measure (#1302).
REPORTED_CASES_SAID = (
    "GBD's figures are modelled estimates that include people never diagnosed; a count of reported cases holds only "
    "those reported."
)
# Background says what a figure is, never that the call is skipped when GBD was asked for (#1302).
RUN_BACKGROUND = (
    "If GBD, or a comparison with it, was asked for: run the background calls listed under 'GBD lookups' and say "
    "how each figure differs from the rows. If it wasn't asked for, just offer them."
)
RUN_BACKGROUND_NO_ROWS = (
    "If GBD was asked for: run the background calls listed under 'GBD lookups' and say they are GBD's modelled "
    "estimates, not observed data. If it wasn't asked for, just offer them."
)


@dataclass
class _Background:
    """A GBD call no observed row carries: the rows it sits beside and why none of them is its counterpart."""

    step: next_steps.Step
    cause: str
    # (series label, source id) -> the years of its rows
    beside: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    because: list[str] = field(default_factory=list)
    counterpart: str = ""  # for a call with no row beside it: the series it is the declared counterpart of

    def said(self) -> str:
        if self.counterpart and not self.beside:
            late = [f"{part}." for part in self.because if part.startswith("GBD's estimates end")]
            return " ".join([self.counterpart, *late])
        named = [f"{label} {_years_said(years)} ({source})" for (label, source), years in self.beside.items()]
        if len(named) > MAX_CHOICES:
            sources = sorted({source for _, source in self.beside})
            every = set().union(*self.beside.values())
            named = [
                f"{len(named)} series, {_years_said(every)} (in {_listed(sources)}; describe_dataset says what each "
                "holds)"
            ]
        to = f" to {_listed(named)}" if named else " to the observed rows"
        why = [f"{part[0].upper()}{part[1:]}." for part in dict.fromkeys(self.because)]
        asked = dict(self.step.args)
        if self.step.tool == "get_etiology" and len({y for years in self.beside.values() for y in years}) > 1:
            why.append(f"The call reads {asked['year']}: change the year to read another")
            why[-1] += "."
        return " ".join([f"Background only: not a counterpart{to}.", *why])


def _years_said(years: set[str]) -> str:
    """A few years named one by one; a long run as its first and last."""
    ordered = sorted(years)
    return ", ".join(ordered) if len(ordered) <= 3 else f"{ordered[0]} to {ordered[-1]}"


def _part_of_period(status: str) -> bool:
    """Whether a row's status says its figure covers only part of its period, or may: a year or week still running,
    one that stops part way, or whose last day isn't stated. A provisional figure for a whole year is not one."""
    parts = ("incomplete", *(p.lower() for p in PART_COUNT_PERIODS))
    return any(said.startswith(parts) for said in status.lower().split("; "))


def _pathogen_deaths_said(measure: str) -> str:
    return f"GBD has no {measure} by pathogen, so this call returns its deaths, a different count"


def _scope_for(registry: Registry, ds: Dataset, s: Series, xw: GbdCause) -> Scope | None:
    """A series with its own declared GBD measure (gbd_counterpart) is paired with that figure; any other goes by the
    crosswalk's declared scope."""
    return "same" if s.gbd_counterpart else registry.gbd_scopes.scope(ds.id, xw.condition)


def _with_counterpart_note(s: Series, rel: Relation) -> Relation:
    return replace(rel, note=f"{rel.note} {s.gbd_counterpart.note}") if s.gbd_counterpart else rel


def _row_step(
    xw: GbdCause, scope: Scope | None, places: list[str], row_year: int | None, year_start: int | None,
    year_end: int | None, measure: str,
) -> next_steps.Step | None:  # fmt: skip
    """The GBD call for one keyed row, or None where the only call would cover more than what was observed: a
    pathogen keeps GBD's pathogen lookup, in deaths where it has no such measure, and a cause declared broader than
    the condition gets none. Scope comes from the contract's gbdScope and the crosswalk's own fields (#1302)."""
    if xw.pathogen:
        # A pathogen lookup reads one year: the row's own, or GBD's last for a later row (context only).
        y = min(row_year, GBD_LAST_YEAR) if row_year is not None else None
        how = measure if measure in ETIOLOGY_MEASURES else "deaths"
        return gbd_step(xw.cause, xw.pathogen, places, y or year_start, y or year_end, how)
    if scope == "broader":
        return None
    return gbd_step(xw.cause, None, places, year_start, year_end, measure)


def _keep_call(
    background: dict[str, _Background], step: next_steps.Step | None, rel: Relation, xw: GbdCause,
    series: tuple[str, str], year: str, measure: str,
) -> str:  # fmt: skip
    """The call a row carries: only where GBD's figure could be its counterpart. Any other lookup still worth
    offering is kept once in `background`, with this row beside it and why. A pathogen lookup reads one year, so its
    years share one entry, with the call for the latest."""
    if step is None:
        return ""
    if rel.relationship == "comparable_candidate":
        return step.call + step.note
    if set(rel.reasons) <= BACKGROUND_REASONS:
        key = str([a for a in step.args if a[0] != "year"]) if xw.pathogen else step.call
        kept = background.setdefault(key, _Background(step, xw.cause))
        if xw.pathogen and dict(step.args)["year"] > dict(kept.step.args)["year"]:
            kept.step = step
        kept.beside.setdefault(series, set()).add(year)
        kept.because += _background_why(rel, xw, year, measure)
    return ""


def _background_why(rel: Relation, xw: GbdCause, year: str, measure: str) -> list[str]:
    """A row's reasons as its background entry says them: once for all its years, and never twice the same fact."""
    instead = xw.pathogen is not None and measure not in ETIOLOGY_MEASURES
    said = []
    for code, part in zip(rel.reasons, rel.parts, strict=True):
        if code == "measure_unsupported" and instead:
            continue  # the sentence on the deaths returned says it
        if code == "period_provisional":
            part = part.replace(f" for {year}", "")
        said.append(part)
    return [*said, _pathogen_deaths_said(measure)] if instead else said


def _uncovered_gbd(
    registry: Registry, condition: str, matches: Sequence[tuple[Dataset, Series]], rows: Sequence[Sequence[Any]],
    locations: list[str], years: tuple[int | None, int | None], covered: set[str],
    background: dict[str, _Background],
) -> list[str]:  # fmt: skip
    """For a cause no row's call covers (nothing matched, no place is keyed, or the place basis is unresolved): add
    the background calls for the places asked, under the crosswalks' causes or the words asked, and return what
    the answer says about them, or why there is none."""
    crosswalks = [
        (x, s, registry.gbd_scopes.scope(ds.id, x.condition))
        for ds, s in matches
        for x in ds.entry.gbd.causes
        if x.condition == s.condition
    ]
    why_none = [] if crosswalks else no_gbd_cause(registry, condition)
    named = _gbd_cause_names(registry, condition) or _recognised(registry, condition, terms=False)
    words = [] if crosswalks or why_none else named
    targets = _uncovered_targets(crosswalks, words, covered)
    measures = _gbd_measures(registry, matches)
    added = _fallback_calls(targets, measures, rows, locations, years, background)
    _mark_counterparts(background, matches)
    if background:
        notes = _states_for_gbd(locations) + (_no_row_said(rows) if added else [])
        return notes + _unmatched_measures_said(registry, matches)
    if why_none:  # the catalog records that GBD has no cause for this condition: no call is made up
        return why_none
    causes = sorted({x.cause for x, _, _ in crosswalks})
    if not causes:
        return []
    if not measures:
        declared_none = registry.words.no_gbd_measure_for_series_measure
        undeclared = sorted({str(s.measure) for _, s in matches if not s.why_no_gbd_measure(declared_none)})
        return [_no_call_said(causes, undeclared)]
    if any(r[-1] for r in rows):
        return []
    return [
        f"No IHME GBD connector call is given: GBD's {_listed(causes)} covers more than what was observed."
    ]


def _mark_counterparts(background: dict[str, _Background], matches: Sequence[tuple[Dataset, Series]]) -> None:
    """Say of a call for a series' declared counterpart that it is one, with how the two differ."""
    declared: dict[tuple[str, str], str] = {
        (x.cause, s.gbd_counterpart.measure): f"GBD's counterpart of '{s.label}'. {s.gbd_counterpart.note}"
        for ds, s in matches
        for x in ds.entry.gbd.causes
        if s.gbd_counterpart and x.condition == s.condition
    }
    for kept in background.values():
        kept.counterpart = declared.get((kept.cause, str(dict(kept.step.args).get("measure"))), "")


def _uncovered_targets(
    crosswalks: Sequence[tuple[GbdCause, Series, Scope | None]], words: Sequence[str], covered: set[str]
) -> dict[tuple[str, str | None], set[Scope | None]]:
    """(cause, pathogen) -> the declared scopes of its crosswalks. A cause a row already has a call for, and one
    declared broader than what was observed with no pathogen lookup, is left out."""
    targets: dict[tuple[str, str | None], set[Scope | None]] = {(c, None): set() for c in words}
    for x, _, scope in crosswalks:
        if x.cause not in covered and (x.pathogen or scope != "broader"):
            targets.setdefault((x.cause, x.pathogen), set()).add(scope)
    return targets


def _gbd_measures(registry: Registry, matches: Sequence[tuple[Dataset, Series]]) -> list[str]:
    by_measure = registry.words.gbd_measure_for_series_measure
    return sorted({g for _, s in matches if (g := s.gbd_measure(by_measure))})


def _background_said(
    registry: Registry, answered: Sequence[Read], rows: Sequence[Sequence[Any]]
) -> list[str]:
    """What to do with the background lookups, and, beside rows of reported cases, how GBD's figure differs."""
    by_measure = registry.words.gbd_measure_for_series_measure
    reported = any(r.series.measure == "cases" and r.series.gbd_measure(by_measure) for r in answered)
    run = RUN_BACKGROUND if rows else RUN_BACKGROUND_NO_ROWS
    return [run, REPORTED_CASES_SAID] if reported else [run]


def _counterparts_said(
    matches: Sequence[tuple[Dataset, Series]], background: Mapping[str, Any], rows: Sequence[Sequence[Any]]
) -> list[str]:
    """How each series' own declared GBD measure still differs from it, said beside the call wherever one is offered,
    whether or not the series had rows."""
    if not background and not any(r[-1] for r in rows):
        return []
    return [f"{ds.id}: '{s.label}': {s.gbd_counterpart.note}" for ds, s in matches if s.gbd_counterpart]


def _why_no_figure(s: Series, no_gbd: str | None, xw: GbdCause | None) -> str | None:
    """Why no GBD figure counts the series: with no GBD cause listed, only the series' own reason is said."""
    return no_gbd if xw is not None else s.no_gbd_measure


def _no_figure_said(ds: Dataset, s: Series, why: str, xw: GbdCause | None) -> str:
    named = f" Its rows name the GBD cause ({xw.cause}) but suggest no call." if xw else ""
    return f"{ds.id}: '{s.label}' {why}{named}"


def _no_row_said(rows: Sequence[Sequence[Any]]) -> list[str]:
    """What a GBD call for the places asked stands beside, when no observed row has a GBD location."""
    if not rows:
        return [
            "No observed rows are shown here, so the IHME GBD connector call below is for the places you "
            "asked: it shows GBD's own estimates, not observed data from these sources."
        ]
    if any(r[0] for r in rows):
        return []
    return [
        "No row here is keyed to a GBD location, so the IHME GBD connector call below is for the places "
        "you asked: read it beside these observed rows with the cautions above."
    ]


def _unmatched_measures_said(registry: Registry, matches: Sequence[tuple[Dataset, Series]]) -> list[str]:
    """Which of the rows' measures the calls are for, when some have no GBD counterpart at all."""
    declared_none = registry.words.no_gbd_measure_for_series_measure
    unmatched = {s.measure for _, s in matches if s.why_no_gbd_measure(declared_none)}
    mapped = sorted(
        {s.measure for _, s in matches if s.gbd_measure(registry.words.gbd_measure_for_series_measure)}
    )
    only = sorted(unmatched - set(mapped))
    if not only:
        return []
    return [
        f"The calls below are for the rows whose measure is {_listed(mapped, 'or')}; rows whose measure is "
        f"{_listed(only, 'or')} have no GBD counterpart (a note above says why)."
    ]


def _fallback_calls(
    targets: Mapping[tuple[str, str | None], set[Scope | None]], measures: Sequence[str], rows: Sequence[Sequence[Any]],
    locations: list[str], years: tuple[int | None, int | None], background: dict[str, _Background],
) -> bool:  # fmt: skip
    """Add each target's call to `background` (never twice); whether any was added."""
    late = _all_late(years[0], rows)
    before = len(background)
    for (cause, pathogen), scopes in sorted(targets.items(), key=str):
        for asked in measures:
            kept = _fallback_call(cause, pathogen, scopes, asked, locations, years, late)
            background.setdefault(kept.step.call, kept)
    return len(background) > before


def _all_late(year_start: int | None, rows: Sequence[Sequence[Any]]) -> bool:
    """Whether the years asked, or every observed row, come after GBD's last year."""
    if (year_start or 0) > GBD_LAST_YEAR:
        return True
    row_years = [y for r in rows if (y := _year_of(r[3])) is not None]
    return bool(row_years) and min(row_years) > GBD_LAST_YEAR


def _fallback_call(
    cause: str, pathogen: str | None, scopes: set[Scope | None], asked: str, locations: list[str],
    years: tuple[int | None, int | None], late: bool,
) -> _Background:  # fmt: skip
    measure = asked if not pathogen or asked in ETIOLOGY_MEASURES else "deaths"
    y0, y1 = years
    if pathogen:  # a pathogen lookup reads one year
        y0 = y1 = min(y1 or y0 or GBD_LAST_YEAR, GBD_LAST_YEAR)
    step = gbd_step(cause, pathogen, _gbd_call_places(locations), y0, y1, measure)
    because = [f"GBD's estimates end in {GBD_LAST_YEAR}, before the years asked"] if late else []
    because += [_pathogen_deaths_said(asked)] if measure != asked else []
    because += [s for scope in sorted(scopes, key=str) if (s := _scope_said(pathogen or cause, scope))]
    return _Background(step, cause, because=because)


def _no_call_said(causes: list[str], undeclared: list[str]) -> str:
    if undeclared:
        return (
            f"No IHME GBD connector call is given: the figures here are {_listed(undeclared)} figures, and which GBD "
            f"measure matches them isn't declared. Ask the IHME GBD connector about {_listed(causes)} in the "
            "measure that counts what these figures count."
        )
    return (
        "No IHME GBD connector call is given: no GBD measure counts what these figures count (a note above says "
        f"why). The IHME GBD connector can still show the burden of {_listed(causes)} in its own measures, to read "
        "beside these rows, not against them."
    )


@asks_places("locations")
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
    if modelled := read_question(registry, condition).modelled:
        year = _year_asked(year_start, year_end)
        return gbd_handoff(registry, condition, locations, year, modelled, fmt)
    matches = series_for(registry, condition)
    if not matches:
        # The GBD side can still be read: the call names the words asked, which the connector matches itself.
        return unknown_condition(registry, condition, fmt, places=locations, year=year_end, gbd_fallback=True)
    columns = ["gbd_location_name", "fips", "location_as_published", "year", "condition", "observed_value",
               "lower", "upper", "observation_type", "period_status", "flag", "measure", "case_status", "source_id",
               "retrieved_at", "gbd_cause", "gbd_pathogen", "gbd_relationship", "gbd_reasons", "gbd_relationship_note",
               "suggested_gbd_call"]  # fmt: skip
    rows: list[list[Any]] = []
    notes = [
        "This server never calls GBD and never judges GBD against local data. Where a row gives a GBD call, run "
        "it with the IHME GBD connector and read GBD's figure as that row's note says.",
        "GBD values are modelled, with 95% uncertainty intervals; observed counts have none, and a publisher's own "
        "modelled estimate shows its published bounds in lower and upper. GBD's interval is not "
        "a test of observed surveillance data: before reading anything into a difference, establish how the two "
        "differ in case definition, ascertainment, geography and uncertainty model.",
        f"GBD 2023 ends in {GBD_LAST_YEAR}; later observed years have no GBD match.",
        "Don't compare age-standardised GBD rates with crude or US 2000-standardised local rates.",
    ]
    # GBD calls no row carries, each once with the rows it sits beside and why it is background (#902, #1302).
    background: dict[str, _Background] = {}
    skipped: set[str] = set()
    answered: list[Read] = []
    read_any = False  # a source was read, rows or not: an empty table is then an answer, not a failure
    failed_any = False
    with engine.prefetched_live([ds for ds, s in matches if _reads_for(ds, s, locations)]):
        for ds, s in matches:
            xw = next((g for g in ds.entry.gbd.causes if g.condition == s.condition), None)
            if ds.id in skipped:
                continue  # one refusal per source: its other series are never tried again in the same answer
            if not_by_place(s, locations):
                notes.append(
                    f"Also served, as one figure for a whole area rather than by place (ask again without places to see "
                    f"it): {s.label} ({ds.id})."
                )
                continue
            if (why := not_read_live(ds, locations)) is not None:
                notes.append(why)
                skipped.add(ds.id)
                continue
            try:
                got, unmatched, method = series_rows(engine, ds, s, locations, year_start, year_end)
                m = engine.manifest(ds.id)
            except DeadlineExceeded:
                raise  # out of time: no partial answer, whose pages could not be matched up later
            except Exception as e:  # noqa: BLE001 - one source failing must not hide the others' rows
                notes.append(failure_note(ds, e))
                failed_any = True
                if not _series_only(e):
                    skipped.add(ds.id)
                continue
            read_any = True
            notes += [n for n in left_out_of(engine, [ds]) if n not in notes]
            # Only a whole US state or the nation has a GBD location; a partial area, the publisher's pooled sites, or
            # places whose basis (facility or residence) is unresolved are left unkeyed with the reason.
            blocked = ds.contract.geography_basis_unresolved
            keyed = {
                r.place
                for r in got
                if xw is not None
                and r.partial is None
                and s.location_dimension
                and geo.place(r.place)
                and not blocked
            }
            gbd_measure = s.gbd_measure(registry.words.gbd_measure_for_series_measure)
            no_gbd = s.why_no_gbd_measure(registry.words.no_gbd_measure_for_series_measure)
            unmapped_why = _why_no_figure(s, no_gbd, xw)
            if unmapped_why and got:
                # The series, or its series measure (a count of hospitalized patients), says why no GBD measure
                # counts what it counts: the reason is shown whether or not its rows are keyed to a GBD location.
                notes.append(_no_figure_said(ds, s, unmapped_why, xw))
            elif keyed and xw is not None and not gbd_measure:
                # Which GBD measure matches a rate or a percent depends on what the source counts (a death rate, test
                # positivity, a share of isolates resistant); nothing declares it, so no call is made up (hard rule 1).
                notes.append(
                    f"{ds.id}: '{s.label}' is a {s.measure} figure, and which GBD measure matches it isn't declared, so "
                    f"its rows name the GBD cause ({xw.cause}) but suggest no call. Choose the GBD measure that "
                    "counts what this figure counts before you compare."
                )
            for r in got:
                p = geo.place(r.place) if r.place in keyed else None
                row_year = _year_of(
                    r.year
                )  # whatever type the read gives (text, Decimal, numpy), never skipped
                rel = _with_counterpart_note(s, relate(
                    RowFacts(
                        condition=s.condition,  # never the series' title
                        measure=s.measure,
                        year=row_year,
                        period_incomplete=_part_of_period(r.status),
                        period_provisional=not_final(r.status, r.observation_type),
                        mapped=xw is not None,
                        no_cause=ds.entry.gbd.no_cause,
                        cause=xw.cause if xw else None,
                        pathogen=xw.pathogen if xw else None,
                        scope=_scope_for(registry, ds, s, xw) if xw else None,
                        gbd_measure=gbd_measure,
                        no_gbd_measure=no_gbd,
                        pathogen_measures=ETIOLOGY_MEASURES,
                        partial_area=r.partial,
                        unkeyed_area=None
                        if s.location_dimension
                        else s.place_coverage or "the publisher's areas combined",
                        basis_unresolved=bool(blocked),
                        located=p is not None,
                        gbd_last_year=GBD_LAST_YEAR,
                    )
                ))  # fmt: skip
                call = ""
                if p is not None and xw is not None and gbd_measure:
                    step = _row_step(
                        xw, _scope_for(registry, ds, s, xw), sorted(keyed), row_year, year_start,
                        year_end, gbd_measure,
                    )  # fmt: skip
                    call = _keep_call(background, step, rel, xw, (s.label, ds.id), str(r.year), gbd_measure)
                rows.append(
                    [p.name if p else "", p.fips if p else "", r.place, r.year, s.label, r.value, r.lower, r.upper,
                     r.observation_type,
                     r.status, r.flag, s.measure, row_case_status(ds, s, r), ds.id, m.retrieved_at[:19],
                     xw.cause if xw else "", (xw.pathogen or "") if xw else "", rel.relationship, rel.codes, rel.note,
                     call]
                )  # fmt: skip
            notes += case_status_change_notes(ds, s, got)
            notes += definition_change_notes(ds, s, [r.year for r in got])
            if xw is None and got:
                # The observed rows are still shown: only the GBD side is missing, and the catalog says why.
                why = ds.entry.gbd.no_cause or "its catalog entry maps it to no GBD cause yet"
                notes.append(
                    f"{ds.id}: '{s.label}' has no GBD cause here ({why}), so its rows are shown without a GBD location "
                    "or call."
                )
            elif got and blocked:
                notes.append(
                    f"{ds.id}: no row is keyed to a GBD location, because it isn't settled whether places here are by "
                    "facility location or patient residence (GBD is by residence), so they aren't compared."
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
            if keyed and ds.contract.geography_basis:
                # A row is keyed to a GBD location by its place name; what the place counts is the contract's
                # geographyBasis, which may not be residence as GBD's is (#919's review): said, never assumed.
                notes.append(
                    f"{ds.id}: rows are keyed to GBD locations by place name; {ds.id} counts a place by "
                    f"{ds.contract.geography_basis}. GBD's locations are by residence: check the two count the same "
                    "people before comparing."
                )
            if xw is not None and xw.pathogen:
                notes.append(
                    f"{s.label}: GBD models {xw.pathogen} as a share of {xw.cause}; pathogen shares don't add up to "
                    "the cause total."
                )
            if unmatched:
                notes.append(no_rows_note(engine, ds, s, unmatched))
            notes += span_notes(ds, s, [r.year for r in got], year_start, year_end)
            if got:
                answered.append(Read(ds, s, frozenset()))
                notes += _dataset_notes(ds, m, method, got, [s.condition], [s])
    extra: dict[str, list[str]] = {}
    nothing = not rows and failed_any and not read_any  # every source failed: nothing observed to read beside
    covered = {kept.cause for kept in background.values()} | {
        r[columns.index("gbd_cause")] for r in rows if r[-1]
    }
    if background or not any(r[-1] for r in rows):
        notes += _uncovered_gbd(
            registry, condition, matches, rows, list(locations), (year_start, year_end), covered, background
        )
    if background:
        notes += _background_said(registry, answered, rows)
        extra["gbd_context"] = next_steps.background(k.step.because(k.said()) for k in background.values())
    notes += _counterparts_said(matches, background, rows)
    # The contract constraints declared to travel with these series, as in get_series.
    notes[0:0] = named_advice_notes(registry, engine, condition, answered, (), caveats_told=True)
    if nothing:
        # Nothing was read: the same decline get_series gives, with the GBD side above still shown beside it.
        extra |= {k: list(v) for k, v in NOTHING_READ.items()}
        if "gbd_context" not in extra:  # else the note on the GBD call says no observed rows were read
            notes.insert(0, NOTHING_READ_NOTE)
    declined, said = _none_cover(condition, locations, rows, (read_any, failed_any), skipped)
    extra |= declined
    notes[0:0] = said
    if fmt == "csv":
        # The CSV is what a clinician reads: each row's plain note, never the relationship and reason codes, which
        # stay in fmt="json" for a client that sorts or joins rows by them.
        keep = [i for i, c in enumerate(columns) if c not in JSON_ONLY_COLUMNS]
        columns = [columns[i] for i in keep]
        rows = [[r[i] for i in keep] for r in rows]
    return Result(columns, rows, notes, extra=extra, shown={r.ds.id for r in answered})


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


# Said when a snapshot's manifest names declared requests that can't be matched to its files (ADR 0021).
REQUESTS_UNPAIRED = (
    "The publisher serves this download only to a request with a body (POST), but the request behind each file "
    "couldn't be matched to it from this snapshot's record, so the rows don't name them."
)


def with_requests(method: Any, rows: list[list[Any]]) -> tuple[list[list[Any]], bool]:
    """``rows`` (one per fetch, in the manifest's order, the response sha256 fourth), each with its request's method
    and body sha256 when the source was read with a declared POST (ADR 0021): the URL alone doesn't say what was
    asked. Each request is matched to its row by the response sha256 it records, never by position alone. Returns
    the rows and whether requests were recorded but couldn't be matched (the caller says so); a GET source's rows
    come back as they are."""
    requests = method.get("requests") if isinstance(method, dict) else None
    if not requests:
        return rows, False
    if len(requests) != len(rows) or any(
        not isinstance(r, dict) or r.get("sha256") != row[3] for row, r in zip(rows, requests, strict=False)
    ):
        return rows, True
    return [
        [*row, r.get("method"), r.get("request_sha256")] for row, r in zip(rows, requests, strict=True)
    ], False


def _hub_release_note(prov: Mapping[str, Any]) -> str:
    """The hub release the served copy came from: its ref, run, contract version and file fingerprints."""
    commit = prov["release_commit"]
    if prov["release_ref"] == commit:
        ref = f"commit {commit}"  # pinned to a full commit id: no tag
    else:
        ref = f"tag {prov['release_ref']}" + (f" at commit {commit}" if commit else "")
    files = "; ".join(f"{k} {v}" for k, v in sorted(prov["release_files"].items()))
    return (
        f"Hub release {prov['release_id']} ({ref}, run {prov['run_date']}, contract version "
        f"{prov['release_contract_version']}). Release file fingerprints (sha256): {files}"
    )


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
    rows, unpaired = with_requests(m.method, rows)
    defs = [f"{s.label}: {s.case_definition}" for s in ds.semantic.series if s.case_definition]
    notes = [
        f"Case definitions: {'; '.join(defs)}" if defs else "Case definitions: see describe_dataset.",
        "Each content hash identifies the exact bytes fetched; the same hash means the same data. Hashes, snapshot "
        "ids and contract versions are kept for the record and the registry's provenance log, not for a reply.",
    ]
    if state := engine.store_notes.get(ds.id):
        notes.append(state)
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
        notes.append(_hub_release_note(prov))
    if prov["build_id"]:
        notes.append(
            f"Built by {prov['build_id']}, as the release states. Its build.json (sha256 "
            f"{prov['build_manifest_sha256']}, published with the release) lists every snapshot, contract, code "
            "version and dbt and DuckDB version the build read, and the quality checks it passed; this server "
            "downloaded it and checked that it has that fingerprint, that its build id is the hash of what it "
            "says the build read, and that it passed the release gate."
        )
    if ds.entry.copy_of:
        notes.insert(0, copy_note(ds))
    if profile := profile_text(row_profile(ds, engine), ds):
        # The whole copy, every year: never read as the count for the year asked about.
        notes.insert(1, f"The whole loaded copy these fetches made, every year in it, holds: {profile}.")
    if year is not None:
        notes.insert(0, f"Every row for {year} in this source comes from the fetches listed.")
    # A live read of some places' pages says so, and a fact about how the load was read is recorded here alone.
    notes[0:0] = [n for n in m.notes if n.startswith(SCOPE_NOTE) or n == UNCONFIRMED_NOTE]
    cols = [
        "source_id",
        "url",
        "retrieved_at",
        "audit_content_sha256",
        "audit_snapshot_id",
        "audit_contract_version",
    ]
    if rows and len(rows[0]) > len(cols):
        cols += ["audit_request_method", "audit_request_sha256"]
        notes.append(
            "The publisher serves this download only to a request with a body (POST); each row names the method and "
            "the content hash of the exact body sent, which the catalog entry declares."
        )
    if unpaired:
        notes.append(REQUESTS_UNPAIRED)
    return Result(cols, rows, notes)


@paged("list_caveats")
def list_caveats(
    registry: Registry,
    engine: Engine | None,
    *,
    source_id: str | None = None,
    condition: str | None = None,
    fmt: Fmt = "csv",
) -> Result:
    """Every caveat row, in catalog order. No row is read from any source, so a page's pin names no version and
    holds the rows themselves. Without an engine, the whole answer."""
    rows: list[list[Any]] = []
    # Each serving source's conditions the question matched, from its yearly, weekly and age-group series alike: a
    # question about one condition gets that condition's caveats and the general ones, never another condition's
    # (#811). Pinned only when the question names a source (source_id), as get_series is: else a gated series'
    # source is listed only for a question that uses its words.
    serving: dict[str, set[str]] = {}
    kinds: tuple[Literal["plain", "weekly", "age"], ...] = ("plain", "weekly", "age")
    for kind in kinds if condition else ():
        for d, s in series_for(registry, str(condition), None, source_id, kind=kind):
            serving.setdefault(d.id, set()).add(s.condition)
    for ds in registry:
        if source_id and ds.id != source_id:
            continue
        if condition and ds.id not in serving:
            continue
        rows += _catalog_caveat_rows(ds, serving[ds.id] if condition else None)
        rows += _standing_caveat_rows(ds)
    return Result(["source_id", "kind", "caveat"], rows)


def _catalog_caveat_rows(ds: Dataset, matched: set[str] | None) -> list[list[Any]]:
    """The catalog's caveats: every one, or (a question naming a condition) the general ones and the matched
    conditions' own, with one row naming the conditions whose caveats aren't listed."""
    if matched is None:
        return [[ds.id, "caveat", c] for c in ds.entry.labelled_caveats()]
    own = {k: v for k, v in ds.entry.condition_caveats.items() if k in matched}
    rows = [[ds.id, "caveat", c] for c in labelled_caveats(ds.entry.caveats, own)]
    shown = {*ds.entry.caveats, *(c for cs in own.values() for c in cs)}
    others = [k for k, cs in ds.entry.condition_caveats.items() if k not in matched and set(cs) - shown]
    if others:
        # Nothing hidden (hard rule 2): say they exist, and how to read them.
        rows.append(
            [
                ds.id,
                "other conditions",
                f"This source also has caveats about {_listed([f"'{k}'" for k in others])}. They aren't "
                "listed here; ask for this source's caveats without naming a condition to see every one.",
            ]
        )
    return rows


def _standing_caveat_rows(ds: Dataset) -> list[list[Any]]:
    """The rows from the contract: facts about how its figures read, and unreliable values."""
    rows = [[ds.id, "about the figures", n] for n in data_notes(ds)]
    rows.append([ds.id, "unreliable values", ds.contract.unreliable_rule])
    return rows


UNLOADED_LIMIT = 25


def _unloaded_inputs(where: Path, *, hosted: bool) -> tuple[Any, Any]:
    """What find_unloaded_data reads: (the discovery index, the discovery settings), or (the plain words why it
    can't be shown, the refusal's code)."""
    from health_data_registry import discovered, discovery, private, private_settings

    try:
        index = discovered.read_index(where, hosted=hosted)
    except private.PrivateRefused as err:
        return (
            "The list of public data that isn't loaded here is kept in a private store that isn't set up safely "
            "right now, so nothing was read from it.",
            "discovery_index_token_refused" if err.code == "hub_token_refused" else "discovery_index_refused",
        )
    if index is None:
        return (
            "The list of public data that isn't loaded here isn't available on this server right now.",
            "no_discovery_index",
        )
    try:
        return index, discovery.load_config()
    except (private_settings.SettingsUnavailable, discovery.DiscoveryError) as err:
        logging.getLogger(__name__).warning(
            "find_unloaded_data: %s", err
        )  # names no token and quotes no setting
        return (
            "The list of public data that isn't loaded here can't be shown here: the settings it is ranked and "
            "checked with are kept privately and can't be used here right now.",
            "no_discovery_settings",
        )


def find_unloaded_data(registry: Registry, engine: Engine | None = None, *, topic: str | None = None,
                       limit: int = UNLOADED_LIMIT, fmt: Fmt = "csv", lake: Path | None = None,
                       today: date | None = None) -> Out:  # fmt: skip
    """Public data the registry hasn't loaded yet: the weekly discovery run's datasets, the maintainer's index of
    Michigan sources, and dashboards the weekly dashboard scan found that aren't loaded, each with what it is,
    how current it is, whether it may hold one row per person and the automated screen's suggestion, labelled as
    such (ADR 0025). The index is read from the engine's lake, so the hosted server never reads a local copy
    (hosted.py). Finding a dashboard never loads it."""
    from health_data_registry import discovered
    from health_data_registry.store import lake_root

    where = lake or (engine.lake if engine is not None else lake_root())
    got = _unloaded_inputs(where, hosted=engine is not None and engine.hosted)
    if isinstance(got[0], str):
        return message(got[0], fmt, refused=got[1])
    index, config = got
    day = today or datetime.now(UTC).date()
    agencies = {ds.entry.source.host.lower(): ds.entry.agency for ds in registry}
    titles = {ds.id: ds.entry.title for ds in registry}
    rows = discovered.ranked(
        discovered.discovered_rows(index, config, topic=topic, today=day, agencies=agencies, titles=titles),
        discovered.michigan_rows(index, config, topic=topic),
        discovered.dashboard_rows(index, topic=topic),
    )
    if not rows:
        return message(
            f"No public data not yet loaded here matches '{topic}'. Try a broader topic, or ask without one."
            if topic
            else "No public data not yet loaded here is listed right now.",
            fmt,
        )
    shown = rows[: max(1, min(limit, 200))]
    one = len(rows) == 1
    count = f"{len(rows)} public data source{'' if one else 's'} not yet loaded here" + (
        f" that match{'es' if one else ''} '{topic}'" if topic else ""
    )
    if len(shown) < len(rows):
        count += f", the {len(shown)} most relevant shown first"
    elif not one:
        count += ", most relevant first"
    notes = [
        f"{count}. The tools here can't answer from them yet: each would have to be loaded first.",
        "The automated screen's ratings are suggestions only. How current each source is "
        "comes from the publisher's own dates.",
        "A source that may hold one row per person is listed by name and columns only, with no description or "
        "link, and is never loaded.",
    ]
    checked = discovered.day_words(str(index.run.get("started_at", ""))[:10])
    failed = index.run.get("listings_failed") or {}
    failed = failed if isinstance(failed, Mapping) else {}
    for portal in config.portals:
        who = agencies.get(portal.lower(), portal)
        if portal in failed:
            notes.append(
                f"{who}'s data portal couldn't be listed on the last check"
                + (f" ({checked})" if checked else "")
                + ", so its sources are from an earlier check, and some have no description."
            )
        elif checked:
            notes.append(f"{who}'s data portal was last checked on {checked}.")
    columns = list(discovered.COLUMNS) + (list(discovered.CODE_COLUMNS) if fmt == "json" else [])
    table = [
        [r.plain[c] for c in discovered.COLUMNS] + ([r.codes.get(c) for c in discovered.CODE_COLUMNS] if fmt == "json" else [])
        for r in shown
    ]  # fmt: skip
    return Result(columns, table, notes).render(fmt)


PRIOR_WORK_COUNT_BY = ("conference", "year", "tag")
_TAG_KINDS = (
    ("condition", "condition_tags"),
    ("design", "design_tags"),
    ("data_source", "data_source_tags"),
    ("geography", "geography_tags"),
)
NO_TAG = "(none)"  # count_by tag: abstracts with no word-rule tag of that kind
_YEARS = re.compile(r"^\s*(\d{4})\s*(?:(?:-|–|to|through)\s*(\d{4}))?\s*$")


def _norm_words(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def _prior_years(years: str | None) -> tuple[int, int] | None | str:
    """(first, last) from '2023', '2023-2025' or '2023 to 2025'; None when not asked; the text back when unread."""
    if years is None or not str(years).strip():
        return None
    found = _YEARS.match(str(years))
    if not found:
        return str(years)
    lo, hi = int(found.group(1)), int(found.group(2) or found.group(1))
    return (min(lo, hi), max(lo, hi))


def _declared_years(ds: Dataset) -> list[int]:
    """The years the catalog says a source's index covers: its supplements, or the years its listing crawls, else
    its catalog span."""
    sups = sorted({s.year for s in ds.entry.source.supplements})
    if sups:
        return sups
    cfg = ds.entry.source.config()
    listing = getattr(cfg, "listing", None)
    if listing is not None:
        return list(range(listing.years.first, listing.years.last + 1))
    if first := getattr(cfg, "first_year", None):
        return list(range(first, datetime.now(UTC).year + 1))
    end = ds.entry.years.end or ds.entry.years.start
    return list(range(ds.entry.years.start, end + 1))


def _year_runs(years: Sequence[int]) -> str:
    """Years as runs, e.g. 2014-2019, 2021."""
    runs: list[list[int]] = []
    for y in sorted(set(years)):
        if runs and y == runs[-1][-1] + 1:
            runs[-1].append(y)
        else:
            runs.append([y])
    return ", ".join(str(r[0]) if len(r) == 1 else f"{r[0]}-{r[-1]}" for r in runs) or "none"


def _conference_name(ds: Dataset) -> str:
    return str(ds.entry.source.conference_name or ds.entry.title)


def _conference_names(ds: Dataset) -> set[str]:
    """Every name a conference is asked by, normalised: its code, its name with and without '(...)' or a trailing
    '(annual) conference', and its source id. Matched whole, never as part of a word ('ID' is no conference)."""
    name = _conference_name(ds)
    bare = re.sub(r"\s*\([^)]*\)", "", name)
    names = {str(ds.entry.source.conference or ""), name, bare, ds.id, ds.entry.title}
    names |= {re.sub(r"\s+(annual\s+)?conference$", "", n, flags=re.I) for n in (name, bare)}
    names |= set(re.findall(r"\(([^)]*)\)", name))
    names |= set(getattr(ds.entry.source.config(), "also_known_as", []))
    if meeting := _meeting_of(ds):  # the publication outlook's names for this meeting
        from health_data_registry.publication import find_conference  # publication imports this module

        if found := find_conference(meeting):
            names |= {found.name, found.full_name, *found.aliases}
    return {_norm_words(n) for n in names if _norm_words(n)}


def _sql(*parts: str) -> str:
    """Trusted SQL from parts this module built: quoted contract identifiers and bound values only."""
    return " ".join(parts)


def _abstract_col(ds: Dataset, name: str, otherwise: str = "NULL") -> str:
    """An abstract table's column by name, or ``otherwise`` when the source's contract has none: a conference read
    from its own site (CROI) has no DOI, journal or held text, and its rows give those as empty."""
    return _q(name) if name in ds.contract.column_names else otherwise


def _record_type(ds: Dataset) -> str:
    cols = ds.entry.research_columns
    return cols.record_type if cols is not None else "meeting_abstract"


def _noun(ds: Dataset, n: int = 2) -> str:
    """What one row of a research-index source is called."""
    word = "case report" if _record_type(ds) == "published_paper" else "abstract"
    return word if n == 1 else f"{word}s"


def _collection_col(ds: Dataset) -> str:
    """The column naming the collection a row belongs to: the conference, or a paper collection's own."""
    return _abstract_col(ds, "conference", _abstract_col(ds, "collection"))


def _key_sql(ds: Dataset) -> str:
    """The source's contract key as one text value, its parts joined with '/' (e.g. abstract 1739 of 2025)."""
    from health_data_registry import private

    return " || '/' || ".join(f"CAST({_q(k)} AS VARCHAR)" for k in private.primary_key(ds))


def _searched(text: str, extra: Sequence[str] = (), *, store: bool = False) -> str:
    """The SQL of what a search reads for one row: the title (a text store has none), the text, and the source's own
    extra columns (research_columns.search, a paper's subject headings), each on its own line and the last one ended
    too, as tagging reads them (research_tags.words_read)."""
    cols = [*([] if store else ["title"]), text, *(_q(c) for c in extra)]
    return " || ".join(f"coalesce({c}, '') || '\n'" for c in cols)


# The most words a condition is loosened into: a longer one is matched as written only, so a huge value can't make
# a huge query. A fixed safety limit, like the size caps on fetches.
MAX_LOOSE_WORDS = 12
# A word, with hyphens or apostrophes inside it. Each part starts with a letter or digit, so a long run of hyphens
# is scanned once, never backtracked over.
_WORD = re.compile(r"\w+(?:-+\w+)*")


def _general(term: str) -> tuple[tuple[str, ...], str] | None:
    """(the condition tags, the kinds in words) a general word covers; None for any other term."""
    asked = " ".join(term.casefold().split())
    return next(((tags, kinds) for names, tags, kinds in _VOCAB.general_words if asked in names), None)


def _words_of(term: str) -> list[str]:
    """The words of a search term that each have to be found when the term itself isn't: filler and connecting words
    ("due to") are left out. Fewer than two words leaves nothing to loosen, and too many are not loosened."""
    text = term.casefold()
    names = sorted(
        {n.casefold() for group, _, _ in _VOCAB.search_names for n in group}
        | {n for group, _, _ in _VOCAB.general_words for n in group},
        key=len,
        reverse=True,
    )
    # Not after a hyphen either: "non-viral infection" is not "viral infection".
    units = rf"(?<![\w-])(?:{'|'.join(map(re.escape, names))}|[a-z]\. ?\w+)(?!\w)"
    found = re.findall(rf"{units}|{_WORD.pattern}", text)
    kept = list(dict.fromkeys(w for w in found if w not in _VOCAB.search_filler))
    # One name alone still has something to loosen when its words may be found apart (words_between).
    fewest = 1 if kept and (kept[0] in _VOCAB.spread_names or _general(kept[0])) else 2
    return kept if fewest <= len(kept) <= MAX_LOOSE_WORDS else []


# The most renamed names in one condition that are each searched under their others: a fixed safety limit, like
# MAX_LOOSE_WORDS, so a long value can't multiply into a huge query.
MAX_RENAMED = 2


def _renamed_spans(term: str) -> list[tuple[int, int, tuple[str, ...], str]]:
    """Where the term holds a name of a search_names group: (start, end, the group's names, how they relate). Groups
    are read in order and the longest name first, and a stretch already taken is not taken again. A plural is
    the name too."""
    spans: list[tuple[int, int, tuple[str, ...], str]] = []
    for names, relation, source in _VOCAB.search_names:
        for name in sorted(names, key=len, reverse=True):
            found = re.search(rf"(?i)(?<!\w){re.escape(name)}s?(?!\w)", term)
            if found and all(found.end() <= s or found.start() >= e for s, e, _, _ in spans):
                spans.append((found.start(), found.end(), names, f"{relation}; {source}"))
                break
    return sorted(spans)


def _renamed(term: str) -> tuple[list[str], str]:
    """The term under every other combination of its names, with how the names relate and the sources."""
    spans = _renamed_spans(term)[:MAX_RENAMED]
    variants = [term]
    for start, end, names, _ in reversed(spans):  # from the end, so earlier positions stay true
        variants = [v[:start] + n + v[end:] for v in variants for n in (v[start:end], *names)]
    others = list({v.casefold(): v for v in variants if v.casefold() != term.casefold()}.values())
    return others, ". ".join(relation for *_, relation in spans)


def _all_names(term: str) -> list[str]:
    return [term, *_renamed(term)[0]]


def _word_pattern(word: str) -> str:
    """One word, or one name kept whole, in any case, also in the plural. A name with words_between is also found
    with its words hyphenated or with that many words between them, never across punctuation."""
    pattern = re.escape(word)
    if between := _VOCAB.spread_names.get(word):
        pattern = rf"(?:[-\s]+\w+){{0,{between}}}[-\s]+".join(map(re.escape, word.split()))
    return rf"(?i)\b{pattern}(?:e?s)?\b"


def _term_sql(
    term: str, text: str = "abstract_text", *, store: bool = False, extra: Sequence[str] = ()
) -> tuple[str, list[Any], bool]:
    """One search term as SQL over an abstract table: the tag it names (stored tag, and the same fixed word rule
    read over the title and the text we hold, ``text``: its column, or NULL where the table holds none), or else the
    words themselves. Returns (predicate, params, whether a word rule named it). ``store``: the table is a text
    store, which holds the text and no title or tags."""
    from health_data_registry.research_tags import rules_for, title_only

    words = _searched(text, extra, store=store)
    parts: list[str] = []
    params: list[Any] = []
    named = rules_for(term)
    if general := _general(term):
        named = [rule for tag in general[0] for rule in rules_for(tag) if rule[1] == tag]
    for column, tag, patterns, sensitive in named:
        if column is not None and not store:
            parts.append(f"list_contains(string_split(coalesce({_q(column)}, ''), '; '), ?)")
            params.append(tag)
        # A text store holds no title, so a title-only rule would read the start of the abstract instead.
        if read := [p for p in patterns if not (store and title_only(p))]:
            parts.append(f"regexp_matches({words}, ?)")
            params.append(("" if sensitive else "(?i)") + "|".join(f"(?:{p})" for p in read))
    text = term.strip()
    if general:  # the kinds only add: the general word's own words, apart, still count
        apart = text.split()
        parts.append(" AND ".join([f"regexp_matches({words}, ?)"] * len(apart)).join("()"))
        params += [_word_pattern(word.casefold()) for word in apart]
    lead = r"\b" if text[:1].isalnum() else ""
    tail = r"\b" if text[-1:].isalnum() else ""
    parts.append(f"regexp_matches({words}, ?)")
    params.append(f"(?i){lead}{re.escape(text)}{tail}")
    return "(" + " OR ".join(parts) + ")", params, bool(named)


# The status of one conference year in find_prior_work's search record (search_years, JSON only): every abstract
# the source lists for it is held; only part of them is (a sample harvest, never a whole year); or none is (not yet
# read, or outside what the catalog declares). A list with no match is refused (index_incomplete), never "no
# match", when a year asked that the catalog lists is held only in part or not at all; a year asked that the catalog
# doesn't list is named in the search record as not in the index.
INDEXED, INDEX_INCOMPLETE, NOT_INDEXED = "indexed", "index_incomplete", "not_indexed"


def _year_coverage(
    ds: Dataset, engine: Engine, held: Sequence[int], span: tuple[int, int] | None
) -> list[tuple[int, str]]:
    """Each year a question covers for one abstract source, with its status: the years asked, or with none asked
    the years the catalog declares and the store holds. A year is indexed only when the store holds it and its
    partition was read in full (private.partition_year, the manifest's complete flag)."""
    from health_data_registry.private import partition_year

    partial = {
        y for p, whole in engine.private_partitions(ds.id).items() if not whole and (y := partition_year(p))
    } | set(engine.private_missing(ds.id))
    years = range(span[0], span[1] + 1) if span is not None else sorted({*_declared_years(ds), *held})
    return [
        (y, NOT_INDEXED if y not in held else INDEX_INCOMPLETE if y in partial else INDEXED) for y in years
    ]


def _text_column(ds: Dataset) -> str:
    """The column of a source that holds abstract text: the catalog's (research_columns), else one named
    abstract_text; empty when it has neither."""
    cols = ds.entry.research_columns
    name = cols.text if cols is not None else "abstract_text"
    return name if name in ds.contract.column_names else ""


def _joined_key(columns: Sequence[str]) -> str:
    """An entity's columns as one text value, parts joined with '/', the same in an index and its text store."""
    return " || '/' || ".join(f"CAST({_q(c)} AS VARCHAR)" for c in columns)


def _store_text(
    engine: Engine, store: Dataset, columns: Sequence[str], terms: Sequence[str], words: Sequence[str]
) -> tuple[dict[str, str], list[list[str]], dict[str, list[str]]]:
    """From a text store that may be read whole: every abstract's text by its joined key, for each search term the
    keys whose text matches it, and for each loose word the keys whose text holds it."""
    text = _q(_text_column(store))
    key, table = _joined_key(columns), _q(store.id)
    _, got = engine.select(store.id, _sql("SELECT", key + ",", text, "FROM", table))
    matched: list[list[str]] = []
    for term in terms:
        under: list[str] = []
        for one in _all_names(term):
            pred, ps, _ = _term_sql(one, text, store=True)
            _, hits = engine.select(store.id, _sql("SELECT", key, "FROM", table, "WHERE", pred), ps)
            under += [str(r[0]) for r in hits]
        matched.append(list(dict.fromkeys(under)))
    by_word: dict[str, list[str]] = {}
    for word in words:
        pred, ps = f"regexp_matches(coalesce({text}, ''), ?)", [_word_pattern(word)]
        if _general(word):  # any of its kinds counts, as in the index's own text
            pred, ps, _ = _term_sql(word, text, store=True)
        _, hits = engine.select(store.id, _sql("SELECT", key, "FROM", table, "WHERE", pred), ps)
        by_word[word] = [str(r[0]) for r in hits]
    return {str(k): str(v) for k, v in got if v}, matched, by_word


def _text_store(registry: Registry, ds: Dataset) -> tuple[Dataset, list[str]] | None:
    """The private text store whose semantic model points at this source's abstracts (a foreign entity naming its
    primary entity) and holds their text, with the entity's columns in this source; or None."""
    own = ds.semantic.primary_entity()
    if own is None:
        return None
    for other in registry:
        for e in other.semantic.entities:
            if e.type == "foreign" and e.name == own.name and _text_column(other):
                return other, list(own.columns)
    return None


def _attribution(store: Dataset) -> list[str]:
    """The attribution line a text store's contract declares (customProperties.attribution), if it declares one."""
    props = store.contract.raw.get("customProperties") or []
    return [str(p["value"]) for p in props if p.get("property") == "attribution"]


def _linked_text(
    registry: Registry,
    engine: Engine,
    ds: Dataset,
    terms: Sequence[str],
    words: Sequence[str],
    notes: list[str],
) -> tuple[tuple[Dataset, list[str]] | None, dict[str, str] | None, list[list[str]], dict[str, list[str]]]:
    """An index read from its own site (CROI) holds no text: a second store does, named by the same entity, read and
    searched with the index. Returns that store (_text_store, or None when the source has none), its text by joined
    key (None when it has none or can't be read, which notes then say) and, per search term, the keys whose text
    matches it."""
    linked = _text_store(registry, ds)
    if linked is None:
        return None, None, [], {}
    name = _conference_name(ds)
    try:
        held = _store_text(engine, linked[0], linked[1], terms, words)
        notes += _attribution(linked[0])  # the line the text is always given with
        return linked, *held
    except DeadlineExceeded:
        raise  # out of time: the call's own plain message (DeadlineExceeded is an OSError)
    except QueryRefused as unsearched:
        notes.append(f"{name}'s abstract text was not searched or shown: {unsearched}")
    except Exception:  # a corrupt or half-written store: one store's failure is never the whole answer's
        notes.append(
            f"{name}'s abstract text was not searched or shown, because the store holding it could not be read "
            "now. Read each abstract at its link."
        )
    return linked, None, [], {}


def _unread_note(engine: Engine, ds: Dataset, name: str, lo: int, hi: int) -> list[str]:
    """Where a source reads abstracts from its own pages, how many of the years searched didn't parse in full."""
    if "parse_problems" not in ds.contract.column_names:
        return []
    sql = _sql("SELECT count(*) FROM", _q(ds.id), "WHERE parse_problems IS NOT NULL AND year BETWEEN ? AND ?")
    unread = int(engine.select(ds.id, sql, [lo, hi])[1][0][0])
    if not unread:
        return []
    return [
        f"{name}: {unread} abstract(s) in the years searched couldn't be read in full from the conference's page (a "
        "title, number or text may be blank), so a search can miss them; read them at the link."
    ]


class _Asked(NamedTuple):
    """The search of one source: its conditions and values, the same for "found as written", and which terms a word
    rule named."""

    where: list[str]
    params: list[Any]
    exact: list[str]
    exact_params: list[Any]
    ruled: dict[str, bool]


def _asked_sql(
    asked: Sequence[tuple[str, str]],
    held_text: str,
    extra: Sequence[str],
    store_text: dict[str, str] | None,
    linked: tuple[Dataset, list[str]] | None,
    in_text: list[list[str]],
    word_keys: dict[str, list[str]],
) -> _Asked:
    out = _Asked([], [], [], [], {})
    store = _joined_key(linked[1]) if store_text is not None and linked is not None else None
    for i, (kind, term) in enumerate(asked):
        pred, ps, out.ruled[term] = _term_sql(term, held_text, extra=extra)
        if store is not None:
            pred, ps = f"({pred} OR list_contains(?, {store}))", [*ps, in_text[i]]
        exact, exact_params = [pred], list(ps)
        for other in _renamed(term)[0] if kind == "condition" else []:
            other_pred, other_ps, _ = _term_sql(other, held_text, extra=extra)
            exact.append(other_pred)
            exact_params += other_ps
        pred, ps = f"({' OR '.join(exact)})", list(exact_params)
        out.exact.append(pred)
        out.exact_params.extend(exact_params)
        # A condition of several words that no word rule names is also found when all its words are there, apart
        # or in another order ("endocarditis due to X").
        if kind == "condition" and not out.ruled[term]:
            loose, loose_params = _loose_sql(term, held_text, extra, store, word_keys)
            pred, ps = f"({' OR '.join([pred, *loose])})", [*ps, *loose_params]
        out.where.append(pred)
        out.params.extend(ps)
    return out


def _loose_sql(
    term: str,
    held_text: str,
    extra: Sequence[str],
    store: str | None,
    word_keys: dict[str, list[str]],
) -> tuple[list[str], list[Any]]:
    """The words-apart match of a condition and of each other name of it."""
    preds: list[str] = []
    params: list[Any] = []
    for one in _all_names(term):
        if words := _words_of(one):
            pred, ps = _all_words_sql(words, held_text, extra, store, word_keys)
            preds.append(f"({pred})")
            params += ps
    return preds, params


def _all_words_sql(
    words: Sequence[str],
    held_text: str,
    extra: Sequence[str],
    store: str | None,
    word_keys: dict[str, list[str]],
) -> tuple[str, list[Any]]:
    """Every word found, each in the row's own title and text or in the text store's."""
    found: list[str] = []
    params: list[Any] = []
    for word in words:
        one = f"regexp_matches({_searched(held_text, extra)}, ?)"
        if _general(word):
            one, general_params, _ = _term_sql(word, held_text, extra=extra)
            params += general_params
        else:
            params.append(_word_pattern(word))
        if store is not None:
            one = f"({one} OR list_contains(?, {store}))"
            params.append(word_keys[word])
        found.append(one)
    return " AND ".join(found), params


def _selection_note(ds: Dataset, name: str) -> list[str]:
    """For a meeting served by infection tag: the answer lists and counts a selection, never the whole meeting."""
    return [f"{name}: {INFECTION_ONLY_CAVEAT}"] if ds.entry.served_by_infection_tag else []


def _counted_over(ds: Dataset) -> str:
    """What a coverage line's count is over, where that is not every abstract of the meeting."""
    return (
        " among those our word rules read as about an infection (the only ones searched)"
        if ds.entry.served_by_infection_tag
        else ""
    )


def _held_years(engine: Engine, ds: Dataset, got: Sequence[Sequence[Any]]) -> list[int]:
    """The years a source's store holds. For published papers, and for a meeting served by infection tag, a year read
    in full that serves nothing is held too: it was searched, and had no record."""
    from health_data_registry.private import partition_year

    held = {int(r[1]) for r in got if r[1] is not None}
    if _record_type(ds) == "published_paper" or ds.entry.served_by_infection_tag:
        partitions = engine.private_partitions(ds.id).items()
        held |= {y for p, whole in partitions if whole and (y := partition_year(p))}
    return sorted(held)


RETRACTED = "RETRACTED"


# What PubMed's linked notices say about a paper, by their RefType (the retraction is its own column).
_NOTICES: Final = {
    "ExpressionOfConcernIn": "the journal has published an expression of concern about this paper",
    "ErratumIn": "the journal has published a correction (erratum) to this paper",
}


def _record_label(ds: Dataset, retracted: object, corrections: object = None) -> str:
    """What a row is, a retraction said first and any other notice after."""
    label = "published case report" if _record_type(ds) == "published_paper" else "meeting abstract"
    label = f"{RETRACTED} {label}" if retracted else label
    said = [words for kind, words in _NOTICES.items() if f"{kind}: " in str(corrections or "")]
    return "; ".join([label, *said])


def _match_notes(
    asked: Sequence[tuple[str, str]], ruled: Mapping[str, bool], exact: Sequence[bool], *, counting: bool
) -> list[str]:
    """How each term was matched, and for a loosened condition how many rows matched each way."""
    notes = [
        f"'{term}' was matched by our word rule for it, in each record's word-rule tags, its title and the text we "
        "hold, and as the words themselves."
        if is_ruled
        else f"'{term}' was matched as written in each record's title and the text we hold; no word rule names it, "
        "so word-rule tags weren't used."
        for term, is_ruled in ruled.items()
    ]
    for kind, term in asked:
        notes += _general_notes(term, ruled.get(term, False)) if kind == "condition" else []
        others, relation = _renamed(term) if kind == "condition" else ([], "")
        if others:
            names = _listed([f"'{n}'" for n in others])
            notes.append(f"'{term}' was also searched as {names} ({relation}).")
        if kind == "condition" and (left := _renamed_spans(term)[MAX_RENAMED:]):
            kept = _listed([f"'{term[start:end]}'" for start, end, _, _ in left])
            notes.append(
                f"In '{term}', {kept} was searched only as written: at most {MAX_RENAMED} names in one question "
                "are also searched under their others. Ask about it on its own to search its other names."
            )
        if kind == "condition" and not ruled.get(term, True) and (words := _words_of(term)):
            notes += _loose_note(term, words, bool(others), exact, counting=counting)
    return notes


def _general_notes(term: str, ruled: bool) -> list[str]:
    """Say which general words in a condition were also matched by their kinds: the condition itself, or a word of
    it that the words-apart match reads."""
    if _general(term):
        found = [term.strip()]
    else:
        found = [] if ruled else [w for one in _all_names(term) for w in _words_of(one)]
    return [
        f"'{word}' also matched records that name only a kind of it ({general[1]})."
        for word in dict.fromkeys(found)
        if (general := _general(word))
    ]


def _loose_note(
    term: str, words: Sequence[str], renamed: bool, exact: Sequence[bool], *, counting: bool
) -> list[str]:
    """How many rows hold a condition as written and how many only its words apart, under any of its names."""
    named = [f"'{w}' (or a kind of it)" if _general(w) else f"'{w}'" for w in words]
    said = "all the words of one of these names" if renamed else f"all of {_listed(named)}"
    held = f"'{term}' or one of those names" if renamed else f"'{term}'"
    whole, loose = sum(exact), len(exact) - sum(exact)
    if counting:
        return [f"A record also counts when it holds {said} somewhere in its title or text, not together."]
    if not loose:
        return []
    return [
        f"{whole} listed here hold {held} as written; {loose} more hold {said} somewhere in the title or text, not "
        "together, so check that they are about it. Those as written are listed first."
    ]


def _pubmed_query(registry: Registry, asked: Sequence[tuple[str, str]], span: tuple[int, int] | None) -> str:
    """The case-report search on PubMed for what was asked: the recognised conditions and clinical words, and the
    years. Empty when nothing asked is recognised."""
    query = _search_query(registry, "; ".join(v for _, v in asked))
    if not query:
        return ""
    years = [f"{span[0]}:{span[1]}[dp]"] if span is not None else []
    return " AND ".join([query, *years, "Case Reports[pt]"])


def _pubmed_link(
    registry: Registry, asked: Sequence[tuple[str, str]], span: tuple[int, int] | None
) -> list[str]:
    """A search of the recognised names and the years on PubMed, so a short list can be checked against everything
    published. PubMed matches words its own way, so it is a similar search, not the same one."""
    query = _pubmed_query(registry, asked, span)
    if not query:
        return []
    address = "https://pubmed.ncbi.nlm.nih.gov/?" + urlencode({"term": query})
    return [f"A similar search on PubMed, which holds more than this collection: {address}"]


def _paper_notes(
    registry: Registry,
    searched: Sequence[Dataset],
    asked: Sequence[tuple[str, str]],
    rows: Sequence[Sequence[Any]],
    span: tuple[int, int] | None,
) -> list[str]:
    """What an answer that searched published papers says of them: what is held, the publisher's acknowledgment,
    and any retracted one listed."""
    notes: list[str] = []
    for ds in searched:
        if _record_type(ds) != "published_paper":
            continue
        cols = ds.entry.research_columns
        if asked and cols is not None and cols.search:
            notes.append(f"For {_conference_name(ds)}, subject headings and keywords were searched too.")
        notes.append(f"{_conference_name(ds)} holds only: {ds.entry.summary or ds.entry.title}")
        notes += _attribution(ds)
        notes += _pubmed_link(registry, asked, span)
    if retracted := sum(str(row[1]).startswith(RETRACTED) for row in rows):
        notes.append(
            f"{retracted} listed here {'is' if retracted == 1 else 'are'} RETRACTED (see record_type and "
            "corrections): say so wherever you mention one, and don't rely on it."
        )
    return notes


def _follow_up_note(sources: Sequence[Dataset], rows: Sequence[Sequence[Any]]) -> list[str]:
    """The hand-off for "did this abstract become a paper?" (#119), when a listed row is a meeting abstract."""
    meetings = {ds.id for ds in sources if _record_type(ds) != "published_paper"}
    if not any(row[0] in meetings for row in rows):
        return []
    return [
        f"To see whether an abstract became a paper, {SEARCH_PUBMED} for its title and first author, from the "
        "conference year on; papers are often retitled, so try the authors and topic words too. A result with the "
        "abstract's own DOI, or in a meeting supplement, is the abstract itself, not a later paper. Finding none "
        "doesn't show it was never published."
    ]


# What an OpenAlex step says (#1300): what this collection holds, that OpenAlex covers the rest, and that the words
# leave this chat.
NO_PATIENT_IN_SEARCH = "Search words go to OpenAlex: leave out patient details."
BEYOND_INDEX = (
    "This collection holds selected conference abstracts and case reports; OpenAlex also covers papers and "
    "preprints beyond it."
)


def _search_names(registry: Registry, *, terms: bool = True) -> set[str]:
    """Every name a hand-off may carry: the conditions and organisms the infectious-disease sources declare, their
    synonyms, the renamed and general names, and config's search_organisms (question words); with ``terms``, its
    clinical words (search_terms) too."""
    names = {n for group in (*_VOCAB.search_names, *_VOCAB.general_words) for n in group[0]}
    for ds in registry:
        if "infectious_disease" not in ds.entry.research_areas:
            continue
        names |= {_base_name(s.condition) for s in ds.semantic.series}
        names |= {s.synonym for s in ds.semantic.condition_synonyms}
        names |= {n for c in ds.entry.gbd.causes for n in (c.cause, c.pathogen) if n}
    names |= set(registry.words.search_organisms) | set(registry.words.search_terms if terms else ())
    # A publisher's code ("TB_1", "313 vaccination series") is no search word.
    return {n for n in names if len(n) > 1 and "_" not in n and not n[0].isdigit()}


def _recognised(registry: Registry, text: str, *, terms: bool = True) -> list[str]:
    """The only words of a question any outside call or link may carry (hard rule 4)."""
    return search_words.recognised(text, _search_names(registry, terms=terms))


def _search_query(registry: Registry, text: str, joined: str = " AND ") -> str:
    """The search for what is recognised in ``text``, each with its other names; empty when nothing is. Never
    ``text`` itself. ``joined`` is " OR " where every name is for one condition."""
    parts = [list(dict.fromkeys(_all_names(n))) for n in _recognised(registry, text)]
    several = joined != " OR " and sum(map(len, parts)) > 1
    quoted = [[f'"{w}"' if several and " " in w else w for w in names] for names in parts]
    grouped = [f"({' OR '.join(q)})" if len(q) > 1 and joined != " OR " else " OR ".join(q) for q in quoted]
    query = joined.join(dict.fromkeys(grouped))
    return f"({query})" if joined == " OR " and " OR " in query else query


def _left_out(registry: Registry, text: str) -> bool:
    """Whether ``text`` holds a word, beyond the filler of a question, that the search doesn't."""
    for name in _recognised(registry, text):
        text = re.sub(rf"(?i)(?<![\w-]){re.escape(name)}(?:e?s)?(?![\w-])", " ", text)
    return bool(_literature_search(text, []))


# Said where a word asked about is not in the search, so nothing is lost without the clinician knowing.
NOT_ADDED = (
    "A word asked about wasn't added to the search: add the organism or drug yourself if one is missing."
)


def _openalex_beyond(
    query: str, why: str, years: tuple[int | None, int | None] = (None, None), left_out: bool = False
) -> next_steps.Step:
    """The OpenAlex search for papers beyond those held here, with a link for someone without the connector. With
    nothing recognised there is no query: the line says what to put in."""
    step = next_steps.openalex_search(query, *years)
    add = f"{NOT_ADDED} " if query and left_out else ""
    limited = ", a broader search with no year limit" if query and any(years) else ""
    link = next_steps.openalex_link(query)
    return step.because(f"{why} {add}{NO_PATIENT_IN_SEARCH} Without the connector{limited}: {link}")


def _papers_call(registry: Registry, question: str) -> list[str]:
    """suggest_datasets' OpenAlex call for a question no source here fits."""
    why = "This collection holds figures; OpenAlex also covers published papers and preprints beyond it."
    step = _openalex_beyond(
        _search_query(registry, question), why, search_words.years(question), _left_out(registry, question)
    )
    return next_steps.plan([step])


def _add_papers_call(
    registry: Registry, extra: dict[str, Any], question: str, low: str, rows: Sequence[Sequence[Any]],
    settled: Sequence[object],
) -> None:  # fmt: skip
    """Add the paper search to suggest_datasets' hand-off where a paper may answer: the question asks what no count
    does (risk factors, a regimen), or no source fits and none of ``settled`` holds: a source lists the condition, or
    the question is one for a denominator or a modelled figure. A plain count or rate never gets one."""
    words = registry.words
    if words.count_phrases and coverage.phrase_pattern(words.count_phrases).search(low):
        return
    asks_paper = (
        bool(words.paper_phrases) and coverage.phrase_pattern(words.paper_phrases).search(low) is not None
    )
    fits = any(r[1] == "yes" for r in rows) or any(settled)
    if asks_paper or not fits:
        _add_steps(extra, _papers_call(registry, question))


def _add_steps(extra: dict[str, Any], lines: Sequence[str]) -> None:
    """Add calls to the answer's one "Outside this registry" list, numbered together."""
    held = extra.get("outside_registry", [])
    every = [*held, *lines]
    if held:
        every = [f"{n}. " + re.sub(r"^\d+\. ", "", line) for n, line in enumerate(every, 1)]
    extra["outside_registry"] = every


def _follow_on_step(topic: str, row: Mapping[str, Any]) -> next_steps.Step | None:
    """Whether one meeting abstract became a paper, by its title and, where its surname is clear, its first author;
    None without a title."""
    title = re.sub(r"^\s*(?:P-)?\d+[A-Za-z]?\.\s*", "", str(row["title"] or ""))  # the meeting's own number
    words = " ".join(w.lower() if w in ("AND", "OR", "NOT") else w for w in re.findall(r"[\w\-]+", title))
    if not words:
        return None
    author = search_words.surname(str(row["authors"] or ""))
    shorter = f"query={topic!r}" if topic else "the organism and main subject as the query"
    step = next_steps.openalex_follow_on(
        words, author, int(row["year"]), f"the paper may have a new title, so run it again with {shorter}."
    )
    matched = (
        "The search matches that surname in any author position, so check the first author, and "
        if author
        else ""
    )
    said = f"{matched}call a match a likely follow-on paper."
    return step.because(
        f"Whether the abstract '{row['title']}' became a paper; for another abstract here, use its title and first "
        f"author. {said[0].upper()}{said[1:]} Without the connector, a broader search (any author or year): "
        f"{next_steps.openalex_link(words)}"
    )


def _openalex_next(
    registry: Registry, asked: Sequence[tuple[str, str]], span: tuple[int, int] | None | str,
    cols: Sequence[str] = (), rows: Sequence[Sequence[Any]] = (),
) -> dict[str, list[str]]:  # fmt: skip
    """find_prior_work's hand-off to the OpenAlex connector: the search beyond this collection for what was asked,
    and whether the first meeting abstract listed became a paper. Empty when nothing was asked and none is listed.
    ``span``: the years asked, or what couldn't be read as years."""
    steps = []
    if asked:
        said = "; ".join(v for _, v in asked)
        years = span if isinstance(span, tuple) else search_words.years(span or "")
        query = _search_query(registry, said)
        steps.append(_openalex_beyond(query, BEYOND_INDEX, years, _left_out(registry, said)))
    topic = _search_query(registry, "; ".join(v for k, v in asked if k == "condition"))
    listed = (dict(zip(cols, row, strict=True)) for row in rows)
    abstract = next((r for r in listed if r["record_type"] == "meeting abstract"), None)
    if abstract and (followed := _follow_on_step(topic, abstract)):
        if not steps:
            followed = followed.because(f"{followed.why} {NO_PATIENT_IN_SEARCH}")
        steps.append(followed)
    return {"outside_registry": next_steps.plan(steps)} if steps else {}


def _count_next(
    beyond: dict[str, list[str]], partial: bool, counted: Sequence[object]
) -> dict[str, list[str]]:
    """A count answers itself: only one that found nothing, or missed part of the index, goes wider."""
    return beyond if partial or not counted else {}


def _reports_missing(
    registry: Registry,
    sources: Sequence[Dataset],
    scope: Mapping[str, dict[str, Any]],
    asked: Sequence[tuple[str, str]],
    span: tuple[int, int] | None,
) -> list[str]:
    """What an answer says first when published case reports aren't loaded, or only some years are, and the PubMed
    search that covers the rest. With matches: how many, and that more may exist in the years it names. With none:
    that the answer can't say whether any exist. Never read as "none found"."""
    query = _pubmed_query(registry, asked, span) or "Case Reports[pt] AND Infections[mh]"
    search = f"Search PubMed for '{query}'."
    for ds in sources:
        if _record_type(ds) != "published_paper":
            continue
        seen = scope[_conference_name(ds)]
        gap = seen["asked"] - seen["held"]
        if not seen["read"]:
            said = "aren't loaded here yet, so none were searched"
        elif not gap and not seen["narrower"]:
            continue
        elif found := len(seen["hit"]):
            return [
                f"{found} matching {_noun(ds, found)} found. More may exist: {_short_years(seen, gap)}. {search}"
            ]
        elif gap:
            said = (
                f"are only partly loaded here ({_year_runs(sorted(gap))} not yet), so not all were searched"
            )
        else:
            said = (
                f"are only partly loaded here ({_narrower_words(seen['narrower'])}), so not all were searched"
            )
        return [f"Published case reports {said}. This answer can't say whether any exist. {search}"]
    return []


def _short_years(seen: Mapping[str, Any], gap: set[int]) -> str:
    """Every year of a case-report search that wasn't searched in full, each with why."""
    narrower = seen["narrower"]
    reasons = (
        (gap, "is not loaded yet", "are not loaded yet"),
        (
            narrower,
            "was read before this collection was widened",
            "were read before this collection was widened",
        ),
        (seen["part"] - narrower - gap, "is only partly loaded", "are only partly loaded"),
    )
    return "; ".join(
        f"{_year_runs(sorted(years))} {one if len(years) == 1 else many}"
        for years, one, many in reasons
        if years
    )


def _nothing_read(
    unread: Sequence[tuple[Dataset, QueryRefused]], missing: list[str], pubmed: str, fmt: Fmt,
    beyond: Mapping[str, list[str]],
) -> Out:  # fmt: skip
    """The refusal when no source asked for could be read."""
    abstracts = [str(why) for ds, why in unread if _record_type(ds) != "published_paper"]
    said = [*missing]
    if abstracts:
        said.append(
            "No conference abstracts could be read for this question: " + " ".join(dict.fromkeys(abstracts))
        )
    return message(
        " ".join(said),
        fmt,
        refused=unread[0][1].code,
        next_step=f"Open the pages listed. {pubmed}",
        served_elsewhere=[f"{_conference_name(ds)}: {ds.entry.source.landing_url}" for ds, _ in unread],
        **beyond,
    )


# An empty text cell in find_prior_work, in plain words: the store that holds it couldn't be read, or none is held.
NO_TEXT_SHOWN = "none shown (read it at the link)"
NO_TEXT_HELD = "none held (read it at the link)"


@paged("find_prior_work")
def find_prior_work(
    registry: Registry,
    engine: Engine,
    *,
    condition: str | None = None,
    dataset: str | None = None,
    geography: str | None = None,
    years: str | None = None,
    conference: str | None = None,
    count_by: Sequence[str] | None = None,
    with_text: bool = True,
    fmt: Fmt = "csv",
) -> Result | Out:
    """Conference abstracts and published case reports in the research index (every catalog source in the
    research_landscape area, each read from its own private store), found by condition or topic or tag, the data set used, place, conference and
    years; or counted by conference, year or tag. Every matching abstract comes with the text held for it, whatever
    its abstract_tier, unless with_text is false, and always with its authors, journal, licence and link (the
    maintainer's decision of 23 Dec 2026: the abstracts are on public websites, and researchers cite and paraphrase
    them; ADR 0027). Text held in a second store (CROI) is read and searched through the entity the two share. Every
    answer says, per conference, which years were searched in full, in part and not
    at all (the search record, #907), and never answers "no match" for a catalogued year that isn't fully indexed
    (index_incomplete)."""
    from health_data_registry import research_tags

    # The catalog research area that selects the abstract sources: control-plane config (research_tags.yaml).
    area = research_tags.tables()["PRIOR_WORK_AREA"]
    sources = [ds for ds in registry if area in ds.entry.research_areas]
    asked = [(k, v.strip()) for k, v in (("condition", condition), ("dataset", dataset), ("geography", geography))
             if v and v.strip()]  # fmt: skip
    span = _prior_years(years)
    pubmed_words = _search_query(registry, "; ".join(v for _, v in asked))
    pubmed = (
        "Search PubMed for "
        + (f"'{pubmed_words}'" if pubmed_words else "the condition by name")
        + (f", {_year_span(list(span))}" if isinstance(span, tuple) else "")
        + "."
    )
    beyond = _openalex_next(registry, asked, span)
    if not sources:
        return message(
            "Prior work isn't searched here yet: this registry holds no conference abstract index, so nothing is "
            "listed rather than a partial list.",
            fmt,
            refused="index_not_built",
            next_step=pubmed,
            **beyond,
        )
    by = [str(b).strip().casefold() for b in (count_by or [])]
    if bad := [b for b in by if b not in PRIOR_WORK_COUNT_BY]:
        return message(
            f"Abstracts can be counted by conference, year or tag, not by {', '.join(bad)}.",
            fmt,
            refused="bad_count_by",
            next_step=next_step_for("bad_count_by"),
            available=list(PRIOR_WORK_COUNT_BY),
        )
    if conference and conference.strip():
        want = _norm_words(conference)
        catalogued = [
            f"{_conference_name(ds)}: catalogued for {_year_runs(_declared_years(ds))}" for ds in sources
        ]
        sources = [ds for ds in sources if want in _conference_names(ds)]
        if not sources:
            return message(
                f"The abstract index doesn't hold {conference.strip()}'s abstracts, so none are listed. It holds "
                "the conferences below, with the years the catalog lists for each.",
                fmt,
                refused="conference_not_indexed",
                next_step=f"Ask again with one of the conferences below, or search that conference's own abstract "
                f"site. {pubmed}",
                available=catalogued,
                **beyond,
            )
    if isinstance(span, str):
        return message(
            f"'{span}' isn't a year or a span of years, so no abstracts were searched.",
            fmt,
            refused="bad_years",
            next_step=next_step_for("bad_years"),
        )
    rows: list[list[Any]] = []
    counted: list[tuple[str, int, str, str, str]] = []  # (conference, year, doi, tag kind, tag) for count_by
    searched: set[tuple[str, int]] = set()  # (conference, year) held and searched: a group with no match is 0
    notes: list[str] = []
    unread: list[tuple[Dataset, QueryRefused]] = []
    held_by: dict[str, list[int]] = {}
    ruled: dict[str, bool] = {}
    # The search record (#907): per conference, across its sources, the years asked for (the span, else the years
    # the catalog lists), the years held and searched, the years held only in part (a sample harvest), and the
    # abstracts that matched; so a failed or partial search never passes for "nothing has been studied".
    scope: dict[str, dict[str, Any]] = {}
    years_status: list[dict[str, Any]] = []  # per source and year asked: its index status (JSON only)
    exact_flags: list[bool] = []  # per row: whether every term was found as written (never loosened)
    loose_words = list(
        dict.fromkeys(
            w for k, term in asked if k == "condition" for one in _all_names(term) for w in _words_of(one)
        )
    )
    gaps: list[str] = []  # conferences with a year asked, and catalogued, that the index doesn't hold in full
    titles_only: list[str] = []  # conferences whose text we don't hold, so words were matched in titles alone
    for ds in sources:
        name = _conference_name(ds)
        seen = scope.setdefault(
            name,
            {
                "of": _counted_over(ds),
                "read": False,
                "asked": set(),
                "held": set(),
                "searched": set(),
                "part": set(),
                "gone": set(),
                "so_far": set(),
                "narrower": set(),
                "hit": set(),
            },
        )
        seen["noun"] = partial_noun(ds)
        table = _q(ds.id)
        try:
            _, got = engine.select(ds.id, _sql("SELECT DISTINCT", _collection_col(ds) + ", year FROM", table))
        except QueryRefused as err:
            unread.append((ds, err))
            seen["empty"] = err.code == "private_store_empty"
            continue
        notes += _selection_note(ds, name)
        held = _held_years(engine, ds, got)
        held_by[ds.id] = held
        lo, hi = span if span is not None else (min(held, default=0), max(held, default=0))
        missing = [y for y in range(lo, hi + 1) if y not in held] if span is not None else []
        if missing:
            notes.append(
                f"{name}: the index holds no abstracts for {_year_runs(missing)} (it holds {_year_runs(held)}), so "
                "those years were not searched; that is not the same as no matching abstract."
            )
        cover = _year_coverage(ds, engine, held, span)
        years_status += [{"source_id": ds.id, "conference": name, "year": y, "status": st} for y, st in cover]
        _note_shortfall(seen, cover, engine.private_missing(ds.id), engine.private_so_far(ds.id))
        seen["narrower"] |= {y for y, _ in cover} & engine.private_narrower(ds.id)
        # A year asked that the catalog says the index covers, but the store holds only in part or not at all: the
        # index is incomplete there (a year the catalog doesn't list is only named as not in the index).
        declared = set(_declared_years(ds))
        if span is not None and any(
            st == INDEX_INCOMPLETE or (st == NOT_INDEXED and y in declared) for y, st in cover
        ):
            gaps.append(name)
        searched |= {(str(r[0]), int(r[1])) for r in got if r[1] is not None and lo <= int(r[1]) <= hi}
        rowless = set(held) - {int(r[1]) for r in got if r[1] is not None}
        searched |= {(name, y) for y in rowless if lo <= y <= hi}
        seen["read"] = True
        seen["asked"] |= set(range(lo, hi + 1) if span is not None else _declared_years(ds))
        seen["held"] |= set(held)
        seen["searched"] |= {y for y in held if lo <= y <= hi}
        if not any(lo <= y <= hi for y in held):
            continue
        where = ["year BETWEEN ? AND ?"]
        params: list[Any] = [lo, hi]
        held_text = _abstract_col(ds, "abstract_text")
        declared_columns = ds.entry.research_columns
        extra = declared_columns.search if declared_columns is not None else []
        linked, store_text, in_text, word_keys = _linked_text(
            registry, engine, ds, [term for _, term in asked], loose_words, notes
        )
        if asked and held_text == "NULL" and store_text is None:
            titles_only.append(name)
        notes += _unread_note(engine, ds, name, lo, hi)
        matched = _asked_sql(asked, held_text, extra, store_text, linked, in_text, word_keys)
        where += matched.where
        params += matched.params
        exact, exact_params = matched.exact, matched.exact_params
        ruled.update(matched.ruled)
        entity = ", ".join(_q(c) for c in linked[1]) if linked else "NULL"  # the key into the text store
        # One abstract: its DOI, or its contract's key where it has none (CROI: its page's address), so the
        # count follows the declared grain whatever page the abstract was read from; its link is its page.
        abstract = f"coalesce({_abstract_col(ds, 'doi')}, {_key_sql(ds)})"
        papers_source = _record_type(ds) == "published_paper"
        licence_col = (declared_columns.text_licence if declared_columns else None) or "abstract_licence"
        sql = _sql(
            "SELECT", _collection_col(ds) + ", year, title,", _abstract_col(ds, "doi") + ",",
            _abstract_col(ds, "doi_url", _q("page_url")) + ",",
            "condition_tags, design_tags, data_source_tags, geography_tags,",
            (held_text if with_text and not by else "NULL") + ",",
            _abstract_col(ds, "authors") + ",", _abstract_col(ds, "journal") + ",",
            _abstract_col(ds, licence_col) + ",",
            _abstract_col(ds, "metadata_sources", f"'{ds.entry.source.dataset}'" if papers_source else "NULL") + ",",
            "retrieved_at,", _record_url_col(ds) + ", raw_sha256,", abstract + ",",
            _abstract_col(ds, "pmid", _abstract_col(ds, "pubmed_pmid")) + ",",
            _abstract_col(ds, "publication_types") + ",",
            _abstract_col(ds, "corrections") + ",",
            _abstract_col(ds, "retracted") + ",",
            ("CASE WHEN " + " AND ".join(exact) + " THEN 1 ELSE 0 END" if exact else "1") + ",", entity,
            "FROM", table, "WHERE", " AND ".join(where), "ORDER BY year DESC,", abstract,
        )  # fmt: skip
        _, found = engine.select(ds.id, sql, [*exact_params, *params])
        # An empty text cell says why, in plain words (a gap is data, hard rule 2): no text is held for the
        # abstract, or the store that holds it could not be read for this answer.
        unread_store = linked is not None and store_text is None
        no_text = NO_TEXT_SHOWN if unread_store else NO_TEXT_HELD
        for r in found:
            (conf, y, title, doi, link, c_tags, d_tags, s_tags, g_tags, text, authors, journal, licence,
             apis, when, src, sha, one, pmid, types, fixes, retracted, as_written, *key) = r  # fmt: skip
            seen["hit"].add(str(one))
            if by:
                for (kind, _), tags in zip(_TAG_KINDS, (c_tags, d_tags, s_tags, g_tags), strict=True):
                    for t in [x for x in str(tags or "").split("; ") if x] or [NO_TAG]:
                        counted.append((str(conf), int(y), str(one), kind, t))
                continue
            if store_text is not None:
                text = store_text.get("/".join(str(k) for k in key))
            if linked is not None and not licence:
                licence = linked[0].entry.licence.id
            row = [
                ds.id,
                _record_label(ds, retracted, fixes),
                conf,
                y,
                title,
                doi,
                pmid,
                link,
                c_tags,
                d_tags,
                s_tags,
                g_tags,
                authors,
                journal,
                licence,
                types,
                fixes,
            ]
            if with_text:
                row.append(text or no_text)
            rows.append([*row, apis, when, src, sha])
            exact_flags.append(bool(as_written))
    unloaded = _reports_missing(registry, sources, scope, asked, span)
    if unread and len(unread) == len(sources):
        return _nothing_read(unread, unloaded, pubmed, fmt, beyond)
    for ds, why in unread:
        notes.append(f"{_conference_name(ds)} was not searched: {why}")
    lines, partial = _search_coverage(scope)
    if not searched:
        which = f" from {conference.strip()}" if conference and conference.strip() else ""
        if span is None:
            return message(
                f"The abstract index holds no abstracts{which} yet, so none were searched.",
                fmt,
                refused="years_not_indexed",
                next_step=f"Open the conference's abstracts at its own page. {pubmed}",
                served_elsewhere=[f"{_conference_name(ds)}: {ds.entry.source.landing_url}" for ds in sources],
                **beyond,
            )
        return message(
            f"The abstract index holds no abstracts for {years}{which}, so none were searched. The years it holds "
            "for each conference are below.",
            fmt,
            refused="years_not_indexed",
            next_step=f"Ask again for years the index holds. {pubmed}",
            available=[
                f"{_conference_name(ds)}: holds {_year_runs(held_by[ds.id])}"
                if ds.id in held_by
                else f"{_conference_name(ds)}: catalogued for {_year_runs(_declared_years(ds))} (its store could "
                "not be read now)"
                for ds in sources
            ],
            **beyond,
        )
    notes += _match_notes(asked, ruled, exact_flags, counting=bool(by))
    notes += _paper_notes(registry, [ds for ds in sources if ds.id in held_by], asked, rows, span)
    if titles_only:
        notes.append(
            f"For {_listed(titles_only)}, the search index holds only titles, not abstract text, so search words "
            "were matched in titles only (and in word-rule tags, which our word rules set from each abstract's full "
            "text): an abstract that names them only in its text may be missing."
        )
    notes.append(
        "Word-rule tags are our own fixed word rules over the title and, where we hold it, the text (never a model): "
        "a missing tag doesn't mean the topic is absent, and a tag doesn't mean the study used it."
    )
    notes.append(
        "Cite any abstract or paper you use (authors, title, journal or conference, year and link) and put its "
        "findings in your own words. record_type says which is which: meeting abstracts are usually preliminary and "
        "not peer-reviewed; a published case report describes one or a few patients."
    )
    notes += _follow_up_note(sources, rows)
    none_matched = (
        "No abstract in the index matched in the years searched. That doesn't show the topic is unstudied: only the "
        "conferences and years this answer lists were searched, and only in each abstract's title, the text we hold "
        "and its word-rule tags. Try fewer filters or a broader term, or " + pubmed[0].lower() + pubmed[1:]
    )
    # What was searched, in plain words for every reader; the codes go only in JSON, for a client's search log.
    notes += lines
    if partial:
        notes.append(
            "Part of the index wasn't searched for this question, so a study that isn't listed here may still exist."
        )

    def record(found_any: bool) -> dict[str, list[Any]]:
        if fmt != "json":
            return {}
        outcome = ("found" if found_any else "none_matched") + ("_coverage_partial" if partial else "")
        # search_years: each conference year asked, per source, as indexed, index_incomplete or not_indexed.
        return {"search_outcome": [outcome], "search_coverage": lines, "search_years": years_status}

    if by:
        keys = [b for b in PRIOR_WORK_COUNT_BY if b in by]
        plain = [k for k in keys if k != "tag"]
        groups: dict[tuple[Any, ...], set[str]] = {}
        if "tag" not in keys:  # a searched group with no match is a 0, never a missing row
            for conf, y in searched - _unfinished(scope):  # part of a year never counts 0
                groups.setdefault(tuple({"conference": conf, "year": y}[k] for k in plain), set())
        for conf, y, doi, kind, t in counted:
            key = tuple({"conference": conf, "year": y}[k] for k in plain)
            if "tag" in keys:
                key = (*key, kind, t)
            groups.setdefault(key, set()).add(doi)
        cols = [*plain, *(["tag_kind", "tag"] if "tag" in keys else []), "abstracts"]
        out = [[*k, len(v)] for k, v in sorted(groups.items(), key=lambda kv: tuple(str(x) for x in kv[0]))]
        notes.insert(
            0,
            "Counts of abstracts, each counted once (by its DOI, or by its page's address where it has "
            "none), worked out here from the abstracts that matched. A year the "
            "index holds with no match counts 0; a year it doesn't hold has no row, never 0."
            + (
                f" By tag, one abstract counts once under each of its tags, so tag rows are never added up; "
                f"'{NO_TAG}' counts the abstracts with no tag of that kind."
                if "tag" in keys
                else ""
            ),
        )
        if not counted:
            notes.insert(0, none_matched)
        notes[:0] = _counts_incomplete(scope)
        parts = record(bool(counted)) | _count_next(beyond, partial, counted)
        return Result(cols, out, [*unloaded, *notes], extra=parts)
    # Those found as written first; the order within each set stays as read.
    rows = [r for _, r in sorted(zip(exact_flags, rows, strict=True), key=lambda pair: not pair[0])]
    cols = ["source_id", "record_type", "conference", "year", "title", "doi", "pmid", "link", "condition_tags",
            "design_tags", "data_source_tags", "geography_tags", "authors", "journal", "abstract_licence",
            "publication_types", "corrections", *(["abstract_text"] if with_text else []),
            "metadata_from", "retrieved_at", "metadata_url", "metadata_sha256"]  # fmt: skip
    notes.append(_metadata_note(rows, cols))
    notes += _raised_text_note([dict(zip(cols, r, strict=True)) for r in rows])
    if not rows and gaps:
        # Never "no match" for a year the index doesn't hold in full: say which years were searched, and how, for
        # every conference searched (each line once), with the same search record a found answer carries.
        short = list(dict.fromkeys(gaps))  # a conference with two sources is named once
        return message(
            f"No abstract matched in the years the index holds in full. {_listed(short)} "
            f"{'is' if len(short) == 1 else 'are'} not fully indexed for {years}, so this doesn't show that nothing "
            "was presented. Each conference's years are below.",
            fmt,
            refused=INDEX_INCOMPLETE,
            next_step=f"Search the conference's own abstract site for the years not fully indexed. {pubmed}",
            available=[n for n in dict.fromkeys(notes) if any(n.startswith(f"{name}:") for name in scope)],
            served_elsewhere=list(dict.fromkeys(f"{_conference_name(ds)}: {ds.entry.source.landing_url}"
                                                for ds in sources if _conference_name(ds) in short)),
            **record(False),
            **beyond,
        )  # fmt: skip
    if not rows:
        notes.insert(0, none_matched)
    listed = {str(r[0]) for r in rows}
    listed |= {linked[0].id for i in listed if (linked := _text_store(registry, registry.get(i)))}
    parts = record(bool(rows)) | _openalex_next(registry, asked, span, cols, rows)
    return Result(cols, rows, [*unloaded, *notes], extra=parts, shown=listed)


def _record_url_col(ds: Dataset) -> str:
    """The address metadata_sha256 is the hash of. None for a row that names its request apart from its own page:
    one address of up to 1,900 characters covers up to 200 rows, and get_provenance pairs it with the hash."""
    return "NULL" if "request_url" in ds.contract.column_names else _q("source_url")


def _metadata_note(rows: Sequence[Sequence[Any]], cols: Sequence[str]) -> str:
    """What the metadata columns are. Where a row's request is longer than a row should carry (a PubMed record, one
    of up to 200 in a request), the one line that says where it is."""
    said = "metadata_from names the services an abstract's record and text came from; "
    at = cols.index("metadata_url")
    if all(r[at] for r in rows):
        return said + "metadata_url and metadata_sha256 are the record's."
    return said + (
        "metadata_url and metadata_sha256 are the record's. A PubMed row's metadata_url is empty: its link is the "
        "record's own page, and get_provenance gives the address of the request behind its metadata_sha256."
    )


def _raised_text_note(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """One sentence when an answer shows abstract text from OpenAlex, which drops raised and lowered characters, so
    10 to the 5th can read 105; the value is never guessed. A row doesn't record which service gave its text, but the
    text and its licence come from the same one (doi_abstracts.merge): Crossref's licence is a web address,
    OpenAlex's and Europe PMC's a short code. With no licence, or with Europe PMC among the services, the text may be
    another's, and the sentence says "may"."""
    held = [
        r
        for r in rows
        if r.get("abstract_text") not in (None, NO_TEXT_SHOWN, NO_TEXT_HELD)
        and "openalex" in str(r.get("metadata_from") or "").split("; ")
        and not str(r.get("abstract_licence") or "").startswith("http")
    ]
    if not held:
        return []
    unsure = any(
        not r.get("abstract_licence") or "europepmc" in str(r.get("metadata_from")).split("; ") for r in held
    )
    named = [str(r["doi"]) for r in held[:3]] + ([f"{len(held) - 3:,} more"] if len(held) > 3 else [])
    return [
        f"The text of {len(held):,} {_abstracts(len(held))} here {'may come' if unsure else 'comes'} from a copy that "
        "loses raised and lowered characters, so 10\u2075 can appear as 105: check such numbers in the linked "
        f"original ({_listed(named)})."
    ]


def _abstracts(n: int) -> str:
    return "abstract" if n == 1 else "abstracts"


def partial_noun(ds: Dataset) -> Callable[[int], str]:
    return lambda n: _noun(ds, n)


def _note_shortfall(
    seen: dict[str, Any],
    cover: list[tuple[int, str]],
    gone: Mapping[int, int],
    so_far: Mapping[int, tuple[int, int | None]],
) -> None:
    """A conference's years held only in part: a sample, a year still being read (how much of it), or (by year, how
    many) listed pages that are gone."""
    seen["gone"] |= {(y, gone[y]) for y, _ in cover if y in gone}
    seen["so_far"] |= {(y, *so_far[y]) for y, _ in cover if y in so_far}
    seen["part"] |= {y for y, st in cover if st == INDEX_INCOMPLETE and y not in gone and y not in so_far}


def _unfinished(scope: dict[str, dict[str, Any]]) -> set[tuple[str, int]]:
    """The conference years that never count 0: still being read, or read before the collection was widened."""
    return {(name, y) for name, c in scope.items() for y, _, _ in c["so_far"]} | {
        (name, y) for name, c in scope.items() for y in c["narrower"]
    }


def _narrower_words(years: Iterable[int]) -> str:
    runs = _year_runs(sorted(years))
    return (
        f"{runs} {'was' if len(set(years)) == 1 else 'were'} read before this collection was widened, so a report "
        "only the wider selection covers may be missing there"
    )


def _read_so_far(year: int, n: int, total: int | None) -> str:
    return f"{n}{'' if total is None else f' of the {total}'} abstracts listed for {year} so far"


def _counts_incomplete(scope: dict[str, dict[str, Any]]) -> list[str]:
    said = [f"{name}: {_read_so_far(*year)}" for name, c in scope.items() for year in sorted(c["so_far"])]
    narrower = [f"{name}: {_narrower_words(c['narrower'])}" for name, c in scope.items() if c["narrower"]]
    out = []
    if said:
        out.append(f"A year still being read counts only what is in: {'; '.join(said)}.")
    if narrower:
        out.append(f"{'; '.join(narrower)}, and its count is a lower bound.")
    return ["These counts are not complete. " + " ".join(out)] if out else []


def _gone_words(gone: Iterable[tuple[int, int]]) -> str:
    return "".join(
        f"; {n} listed abstract{f' of {y} is' if n == 1 else f's of {y} are'} not in the index (no longer on the "
        "conference's site)"
        for y, n in sorted(gone)
    )


def _so_far_words(years: Iterable[tuple[int, int, int | None]]) -> str:
    return "".join(
        f"; {_read_so_far(*year)}, so an abstract not listed here may still have been presented"
        for year in sorted(years)
    )


def _lacks(c: Mapping[str, Any]) -> tuple[list[int], str]:
    """The years asked that the index doesn't hold, and the words for everything it lacks of one conference."""
    gap = sorted(c["asked"] - c["held"])
    narrower = c.get("narrower", set()) & c["searched"]
    part = sorted((c.get("part", set()) - narrower) & c["searched"])
    lacks = (
        f"; only part of {_year_runs(part)} is in the index (a sample, not every abstract of the year), so an "
        "abstract not listed there may still have been presented"
        if part
        else ""
    ) + (f"; {_narrower_words(narrower)}" if narrower else "")
    lacks += f"; {_year_runs(gap)} {'is' if len(gap) == 1 else 'are'} not in the index" if gap else ""
    lacks += _gone_words(c.get("gone", ())) + _so_far_words(c.get("so_far", ()))
    return gap, lacks


def _search_coverage(scope: dict[str, dict[str, Any]]) -> tuple[list[str], bool]:
    """One plain sentence per conference saying what was searched and what matched, and whether any part of what
    was asked for went unsearched (a store that couldn't be read, or a year the index doesn't hold, or holds only in
    part)."""
    lines: list[str] = []
    partial = False
    for name, c in scope.items():
        gap, lacks = _lacks(c)
        if not c["read"]:
            why = "nothing is stored for it yet" if c.get("empty") else "its store could not be read now"
            lines.append(f"{name}: not searched, because {why}.")
        elif not c["searched"]:
            lines.append(f"{name}: not searched{lacks or '; the index holds no abstracts for it yet'}.")
        else:
            n = len(c["hit"])
            lines.append(
                f"{name}: {n} matching {c.get('noun', _abstracts)(n)}{c.get('of', '')} in "
                f"{_year_runs(sorted(c['searched']))}{lacks}."
            )
        short = any(c.get(k) for k in ("part", "gone", "so_far", "narrower", "of"))  # "of": only a selection
        partial = partial or not c["read"] or not c["searched"] or bool(gap) or bool(short)
    return lines, partial


def unlisted_condition_labels(registry: Registry, engine: Engine) -> dict[str, list[str] | str | None]:
    """For each source with a condition dimension: the labels its loaded copy holds that its catalog entry doesn't
    list (Dataset.unlisted_labels; validate fails on any, or only warns in the release build), None when there is
    no copy to check, or, when the copy can't be read (a corrupt or half-written snapshot), why in plain words; one
    unreadable source never stops the others being checked."""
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
        out[ds.id] = ds.unlisted_labels(values)
    return out


SQL_OTHER_TOOLS = "The other tools (get_series, describe_dataset) can usually answer the same question."


def query_sql(
    engine: Engine, sql: str, *, page: int | None = None, pin: str | None = None, fmt: Fmt = "csv"
) -> Out:
    return respond(
        "query_sql", {"sql": sql, "fmt": fmt}, engine, lambda eng: _query_sql(eng, sql, fmt), page=page, pin=pin,
        fmt=fmt,
    )  # fmt: skip


_SUM_RULE_CODES = frozenset({"sum_over_subquery"})


def _names_a_column(code: str, text: str) -> bool:
    """Is a query_sql refusal about a column the tables don't have? The guard's unknown_column, or the engine's
    binder error, which names a column at fault only when it found no column of that name (sql_guard)."""
    return code == "unknown_column" or (code == "query_failed" and "column at fault" in text)


def _columns_named(registry: Registry, sql: str) -> dict[str, list[str]]:
    """The real column names of every source a query reads as a table, in the contract's order, so a refused
    query can be written again with one of them. A source id inside a string or a comment is not a table."""
    try:
        tables = {t.name.casefold() for t in sqlglot.parse_one(sql, read="duckdb").find_all(exp.Table)}
    except sqlglot.errors.ParseError:
        return {}
    return {ds.id: [c.name for c in ds.contract.columns] for ds in registry if ds.id.casefold() in tables}


def _bounds_read(ds: Dataset, sql: str) -> list[str]:
    """What each interval bound a query reads is, in the semantic model's words: a column's name ('count_lower_95')
    doesn't say which figure it bounds, or that it is a 95% limit."""
    said: dict[str, list[str]] = {}
    for m in ds.semantic.measures:
        if m.kind in ("lower_bound", "upper_bound") and re.search(rf"\b{re.escape(m.column)}\b", sql):
            said.setdefault(m.column, []).append(m.description.rstrip("."))
    return [f"{ds.id}: {column} is: {'; or '.join(words)}." for column, words in said.items()]


def _definitions_read(
    ds: Dataset, sql: str, names: Sequence[str], rows: Sequence[Sequence[Any]]
) -> list[str]:
    """The definition changes between the years a query reads, for each condition label it names (a string or a LIKE
    pattern in it) or shows (a value in its result), in the publisher's words, so a breakdown read by SQL carries
    what get_series would say."""
    from health_data_registry.analysis import case_definition_years, definition_change_words

    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError:
        return []
    named = {str(x.this) for x in tree.find_all(exp.Literal) if x.is_string and not _named_to_exclude(x)}
    named |= {v for row in rows for v in row if isinstance(v, str)}
    named |= _labels_like(ds, tree)
    columns = {d.column.lower() for d in ds.semantic.dimensions if d.type == "time"}
    first, last = _years_queried(tree, columns, names, rows)
    changed = {
        label: crossed
        for label in sorted(named)
        if (crossed := [c for c in case_definition_years(ds, label) if first < c[0] <= last])
    }
    return [
        f"{ds.id}: the definition of '{label}' changed between the years read, so figures from before and after are "
        f"not counted the same way. In the publisher's words: {definition_change_words(found)}"
        for label, found in changed.items()
    ]


def _labels_like(ds: Dataset, tree: Any) -> set[str]:
    """The labels with a dated definition that a LIKE or ILIKE pattern in the query matches."""
    from health_data_registry.analysis import CASE_DEFINITIONS, contract_property

    patterns = [
        re.compile(
            "".join({"%": ".*", "_": "."}.get(c, re.escape(c)) for c in str(x.expression.this)),
            re.IGNORECASE if isinstance(x, exp.ILike) else 0,
        )
        for x in tree.find_all(exp.Like, exp.ILike)
        if isinstance(x.expression, exp.Literal) and not _named_to_exclude(x)
    ]
    declared = contract_property(ds, CASE_DEFINITIONS) or [] if patterns else []
    labels = {str(i["condition"]) for i in declared}
    return {label for label in labels if any(p.fullmatch(label) for p in patterns)}


def _named_to_exclude(node: Any) -> bool:
    """Whether the query names this value to leave it out (under NOT or <>)."""
    negated = (exp.Like, exp.ILike)
    return node.find_ancestor(exp.Not, exp.NEQ) is not None or any(
        x.args.get("negate") for x in (node, node.parent) if isinstance(x, negated)
    )


def _reads_row_by_row(tree: Any) -> bool:
    """One SELECT over one table with no aggregate: only then do its result and its WHERE say which years it reads
    together. A pivot, a UNION, a subquery or a join sets years apart that no one bound describes."""
    return (
        isinstance(tree, exp.Select)
        and len(list(tree.find_all(exp.Select))) == 1
        and not tree.args.get("joins")
        and tree.find(exp.AggFunc) is None
    )


def _anded(node: Any) -> Iterable[Any]:
    """The terms a WHERE requires together."""
    if isinstance(node, exp.Paren):
        yield from _anded(node.this)
    elif isinstance(node, exp.And):
        yield from _anded(node.this)
        yield from _anded(node.expression)
    else:
        yield node


def _years_queried(
    tree: Any, columns: set[str], names: Sequence[str], rows: Sequence[Sequence[Any]]
) -> tuple[float, float]:
    """The first and last year a query reads: for a query read row by row, the years its result shows, else the
    bounds its WHERE puts on the year column. Otherwise every year."""
    first, last = float("-inf"), float("inf")
    if not _reads_row_by_row(tree):
        return first, last
    as_read = {p.alias_or_name.lower() for p in tree.expressions if isinstance(p, exp.Column | exp.Star)}
    shown = [
        int(str(row[i]))
        for i, name in enumerate(names)
        if name.lower() in columns and (name.lower() in as_read or "*" in as_read)
        for row in rows
        if str(row[i]).isdigit()
    ]
    if shown:
        return min(shown), max(shown)
    where = tree.args.get("where")
    for node in _anded(where.this) if where else ():
        compares = isinstance(node, exp.EQ | exp.In | exp.Between | exp.GT | exp.GTE | exp.LT | exp.LTE)
        if compares and isinstance(node.this, exp.Column) and node.this.name.lower() in columns:
            low, high = _year_bounds(node)
            first, last = max(first, low), min(last, high)
    return first, last


def _year_bounds(node: Any) -> tuple[float, float]:
    """The years one comparison of the year column lets through."""
    given = {
        exp.Between: [node.args.get("low"), node.args.get("high")],
        exp.In: list(node.expressions),
    }.get(type(node), [node.args.get("expression")])
    years = [int(x.this) for x in given if isinstance(x, exp.Literal) and str(x.this).isdigit()]
    if not years:
        return float("-inf"), float("inf")
    low, high = min(years), max(years)
    if isinstance(node, exp.GT | exp.GTE):
        return low + isinstance(node, exp.GT), float("inf")
    if isinstance(node, exp.LT | exp.LTE):
        return float("-inf"), high - isinstance(node, exp.LT)
    return low, high


def _retracted_in(engine: Engine, ds: Dataset, rows: Sequence[Sequence[Any]]) -> list[str]:
    """A note naming the retracted records a query's result shows: a query picks its own columns, so a row is known
    by its id, DOI, link, title or abstract."""
    if "retracted" not in ds.contract.column_names:
        return []
    known = ("pmid", "doi", "page_url", "title", "article_title", "abstract_text")
    sql = _sql("SELECT", ", ".join(_q(c) for c in known), "FROM", _q(ds.id), "WHERE retracted")
    _, held = engine.select(ds.id, sql)
    shown = {str(v) for row in rows for v in row if v is not None}
    named = [str(r[0]) for r in held if shown & {str(v) for v in r if v is not None}]
    if not held:
        return []
    said = f"RETRACTED in this result: PMID {_listed(named)}. Say so wherever you show one. " if named else ""
    return [
        f"{said}{ds.id} holds {len(held)} retracted records, and a row without its id, title or abstract can't be "
        "checked: select the retracted column, and say so of any you show."
    ]


def _query_sql(engine: Engine, sql: str, fmt: Fmt) -> Result | Out:
    from health_data_registry.sql_guard import SqlRefused

    try:
        out = engine.query_sql(sql)
    except (SqlRefused, QueryRefused) as e:
        code = e.code
        private = [
            ds
            for ds in engine.registry
            if ds.entry.tier == "private"
            and not ds.entry.models_in_memory  # the abstract stores; a store of tables is read by every tool
            and re.search(rf"\b{re.escape(ds.id)}\b", sql, re.I)
        ]
        if private and code in (
            "private_store_unavailable",
            "private_store_empty",
            "private_store_refused",
            "private_store_token_refused",
        ):
            # A store that can't be read here can't be read by another tool either, so none is offered as a way round.
            return message(
                f"That query can't run: {e}",
                fmt,
                refused=code,
                next_step="Browse the abstracts at "
                + _listed([ds.entry.source.landing_url for ds in private], "or")
                + f". For published papers, {SEARCH_PUBMED}.",
            )
        # A refusal with a next step of its own (too_large, slow_function, lake_unverified, a sum rule's, ...) keeps
        # it; the others point to the tools that answer most questions without SQL.
        if code in _SUM_RULE_CODES:
            step = next_step_for(code)
        elif isinstance(e, SqlRefused):
            step = SQL_NEXT_STEPS.get(code, SQL_NEXT_STEP)
        else:
            step = SQL_NEXT_STEP if e.next_step == DEFAULT_NEXT_STEP else e.next_step
        # A private store's refusal already names where to read the abstracts; no other tool can answer for them.
        own = code in (
            "lake_unverified",
            "private_store_unavailable",
            "private_store_empty",
            "private_store_refused",
            "private_store_token_refused",
            "private_store_left_out",
        )
        tail = "" if own else " " + SQL_OTHER_TOOLS
        if code.startswith("private_store"):
            step = e.next_step if isinstance(e, QueryRefused) else next_step_for(code)
        columns = _columns_named(engine.registry, sql) if _names_a_column(code, str(e)) else {}
        if columns:
            step = "Ask again with one of the columns listed below."
        return message(
            f"That query can't run: {e}{tail}",
            fmt,
            refused=code,
            next_step=step,
            available_columns={i: ", ".join(cols) for i, cols in columns.items()},
        )
    sources = [out["source"]] if out.get("source") else list(out.get("sources") or [])
    notes = [f"SQL run: {out['sql']}", f"Method: {out['method']}"]
    for src in sources:  # every table the query read, never only the first
        ds = engine.registry.get(src["dataset"])
        notes += provenance_notes(ds, engine.manifest(src["dataset"]))
        notes += _retracted_in(engine, ds, out["rows"])
        # Why the source gives no interval, where its semantic model declares it, so a reply never implies one.
        notes += list(
            dict.fromkeys(
                f"{ds.id}: {m.uncertainty_reason}" for m in ds.semantic.metrics if m.uncertainty_reason
            )
        )
        notes += _bounds_read(ds, out["sql"])
        notes += _definitions_read(ds, out["sql"], out["columns"], out["rows"])
    return Result(out["columns"], out["rows"], notes + list(out.get("caveats", [])), raw_headers=True)
