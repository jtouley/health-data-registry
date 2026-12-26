"""Access audit (#908): what a failed automated read tells us about whether a clinician can find and reuse a table.

Offline and maintainer-only. It reads a reviewer's CSV records from an approved workspace outside the repository and
the fetch log the registry already keeps (store.FetchLog), and writes a report. It fetches nothing, changes no
access policy, is not a tool on the MCP server, and decides no publisher permission: those stay the maintainer's.
The data dictionary and the reviewer worksheet are in docs/dev/access-audit.md.

Five record types, each in its own table, so one is never rewritten to change another:

- **Agency**: one public-health department. A dashboard or a second website is a Resource of its agency, never
  another agency, so it never adds to the count of eligible agencies.
- **Coverage**: the places an agency serves, whole or in part, and the ones it excludes (a city with its own
  health department inside a county).
- **Resource**: one thing an agency publishes (homepage, page, report, dashboard, data file, API). Publisher terms,
  the institution's interpretation of them, the application's policy and what is actually stored are four fields:
  "no reuse language located" is an unknown, never a prohibition.
- **Task**: one question asked about one agency's place. A referral to another agency's table (a state-hosted
  county table) can answer it.
- **Attempt**: one dated observation of a resource, by a reviewer (manual) or the crawler (automated), for one task
  or, with no task, for the resource as a whole. Attempts are only ever added: a later success is a new observation
  beside the earlier failure, and says nothing about a change in the publisher's policy.

Every CSV column outside the dictionary (a reviewer's name, notes, copied data rows) is dropped on load and never
stored, and every locator loses any credential it carried (access.redact_url).
"""

from __future__ import annotations

import csv
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from health_data_registry.access import redact_url
from health_data_registry.store import read_fetch_log

SUCCESS: Final = "success"
# The attempt outcomes. Each means something different for a clinician, so none is folded into another.
OUTCOMES: Final = frozenset(
    {
        "policy_exclusion",  # our access policy (robots.txt, terms) kept the program out: not a failed request
        "timeout",
        "access_denied",  # the publisher refused the request (401, 403, a block)
        "browser_only",  # the table opens in a browser but not to a program
        "parse_failed",  # bytes arrived but could not be read as a table
        "suppressed",  # the publisher withholds the figure on purpose
        "wrong_geography",  # a table, but for another place or level
        "no_qualifying_result",  # nothing that answers the task (also a retired resource)
        SUCCESS,
        "downloaded",  # bytes arrived (a fetch-log row); whether they answer a task is not judged yet
        "fetch_failed",  # any other failed request: unreachable, a server error, a row logged without a code
    }
)
# Outcomes that say nothing about the resource itself (access_audit._latest).
SILENT: Final = frozenset({"downloaded", "policy_exclusion"})
# The program or reviewer did not reach the resource. Every other outcome reached it (recovery).
NOT_REACHED: Final = frozenset(
    {"policy_exclusion", "timeout", "access_denied", "browser_only", "parse_failed", "fetch_failed"}
)
# What a row with no task may say: about the resource as a whole, never a judgement about one task.
RESOURCE_LEVEL: Final = NOT_REACHED | {"downloaded"}
# Manual outcomes that settle a task as not available there, short of a success.
NOT_FOUND: Final = frozenset({"no_qualifying_result", "wrong_geography"})
# Allowed values per field; a blank is allowed wherever a field is optional (see REQUIRED).
CHOICES: Final[Mapping[str, frozenset[str]]] = {
    "eligible": frozenset({"yes", "no"}),
    "level": frozenset({"federal", "state", "regional", "county", "city", "tribal", "other"}),
    "extent": frozenset({"whole", "partial", "excluded"}),
    "resource_type": frozenset({"homepage", "page", "report", "dashboard", "data_file", "api"}),
    "publisher_terms": frozenset({"permits_reuse", "restricts_reuse", "no_language_located", "not_checked"}),
    "institutional_interpretation": frozenset(
        {"not_reviewed", "reuse_allowed", "reuse_not_allowed", "unclear"}
    ),
    "application_policy": frozenset(
        {"snapshot", "live_only", "metadata_only", "not_fetched", "maintainer_decision_pending"}
    ),
    "actual_storage": frozenset({"none", "metadata_only", "live_only", "snapshot"}),
    "method": frozenset({"manual", "automated"}),
    "outcome": OUTCOMES,
    "scope": frozenset({"whole", "partial", "unknown"}),
    "resource_state": frozenset({"current", "relocated", "retired", "unknown"}),
}
# Required besides each record's own id (its first field); an attempt's task_id is optional.
REQUIRED: Final = frozenset(
    {"agency_id", "geography_id", "resource_id", "method", "attempted_at", "outcome", "eligible", "extent",
     "resource_type", "publisher_terms", "institutional_interpretation", "application_policy", "actual_storage"}
)  # fmt: skip
_CODE: Final = re.compile(r"^[a-z0-9_]+$")
# The fetch log's refusal codes (fetch.FetchRefused.code), each classified on purpose (a test checks every code
# raised in the package is in one of these). Our own access policy kept the request from being sent:
POLICY_CODES: Final = frozenset(
    {"robots_disallowed", "crawl_delay_budget", "host_not_allowed", "redirect_refused", "blocked_address",
     "insecure_scheme", "undeclared_request", "invalid_url", "out_of_scope", "only_host_unavailable",
     "host_stopped"}
)  # fmt: skip
# The request failed on the way, or the answer was unusable: fetch_failed.
FAILED_CODES: Final = frozenset(
    {"connect_failed", "dns_failed", "tls_error", "http_error", "too_large", "disk_full", "damaged", "bad_header",
     "bad_encoding", "no_data", "proxy_config", "proxy_error", "browser_unavailable", "too_many_redirects",
     "rate_limited"}
)  # fmt: skip
RATE_LIMITED: Final = 429
NO_POLICY_INFERENCE: Final = (
    "A later success is a new observation beside the earlier one; it says nothing about a change in the "
    "publisher's policy."
)


class AuditError(ValueError):
    """The audit records don't follow the data dictionary (docs/dev/access-audit.md)."""


@dataclass(frozen=True)
class Agency:
    agency_id: str
    name: str
    level: str
    eligible: str


@dataclass(frozen=True)
class Coverage:
    agency_id: str
    geography_id: str
    extent: str


@dataclass(frozen=True)
class Resource:
    resource_id: str
    agency_id: str
    resource_type: str
    locator: str
    discovery_path: str
    publisher_terms: str
    institutional_interpretation: str
    application_policy: str
    actual_storage: str


@dataclass(frozen=True)
class Task:
    task_id: str
    agency_id: str
    geography_id: str
    question: str
    period: str


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    resource_id: str
    task_id: str  # blank: about the resource as a whole
    method: str
    attempted_at: str
    locator: str
    discovery_path: str
    outcome: str
    format: str
    period: str
    scope: str
    flags: str  # codes separated by ";"
    evidence_locator: str
    resource_state: str


TABLES: Final = (
    ("agencies", Agency), ("coverage", Coverage), ("resources", Resource), ("tasks", Task), ("attempts", Attempt)
)  # fmt: skip
# What every observation read from the fetch log shares: the crawler's, of the catalogued address.
FETCHED: Final = Attempt("", "", "", "automated", "", "", "catalog", "", "", "", "", "", "", "unknown")


def cutoff(stamp: str) -> datetime:
    """``--as-of``: a date counts the whole of that day (to its last moment, UTC); a time counts up to it."""
    at = when(stamp)
    return at + timedelta(days=1, microseconds=-1) if len(stamp) <= len("2026-03-01") else at


def when(stamp: str) -> datetime:
    """An ISO date or time; a date or a time without a zone is read as UTC."""
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        raise AuditError(
            f"{stamp!r} is not an ISO date or time (e.g. 2026-03-01 or 2026-03-01T14:00:00Z)"
        ) from None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Audit:
    agencies: tuple[Agency, ...]
    coverage: tuple[Coverage, ...]
    resources: tuple[Resource, ...]
    tasks: tuple[Task, ...]
    attempts: tuple[Attempt, ...]

    def __post_init__(self) -> None:
        for name in ("agencies", "resources", "tasks", "attempts"):
            rows: Sequence[Any] = getattr(self, name)
            ids = [getattr(r, fields(r)[0].name) for r in rows]
            if dupes := sorted({i for i in ids if ids.count(i) > 1}):
                raise AuditError(f"{name}: each id appears once; repeated: {', '.join(dupes)}")
        places = [(c.agency_id, c.geography_id) for c in self.coverage]
        if len(set(places)) != len(places):
            raise AuditError("coverage: each agency and place appears once")
        locators = [r.locator for r in self.resources if r.locator]
        if len(set(locators)) != len(locators):
            raise AuditError("resources: each locator belongs to one resource")
        agencies = {a.agency_id for a in self.agencies}
        resources = {r.resource_id for r in self.resources}
        tasks = {t.task_id for t in self.tasks}
        for record in (*self.agencies, *self.coverage, *self.resources, *self.tasks, *self.attempts):
            _check_fields(record)
        for ref, known, records in (
            ("agency_id", agencies, (*self.coverage, *self.resources, *self.tasks)),
            ("resource_id", resources, self.attempts),
            ("task_id", tasks | {""}, self.attempts),
        ):
            if missing := sorted({getattr(r, ref) for r in records} - known):
                raise AuditError(f"{ref} not in its own table: {', '.join(missing)}")
        served = {(c.agency_id, c.geography_id): c.extent for c in self.coverage}
        for t in self.tasks:
            if served.get((t.agency_id, t.geography_id), "excluded") == "excluded":
                raise AuditError(
                    f"task {t.task_id} asks about {t.geography_id}, outside {t.agency_id}'s service area"
                )
        for a in self.attempts:
            if a.outcome == SUCCESS and (
                a.scope not in ("whole", "partial") or a.resource_state == "retired"
            ):
                raise AuditError(
                    f"attempt {a.attempt_id}: a success says whether it covers the whole place or part, and is "
                    "never of a retired resource"
                )
            retired = a.outcome == "no_qualifying_result" and a.resource_state == "retired"
            if not a.task_id and a.outcome not in RESOURCE_LEVEL and not retired:
                raise AuditError(
                    f"attempt {a.attempt_id}: an attempt with no task says only whether the resource was reached, "
                    f"or that it was retired; {a.outcome} needs a task"
                )

    def with_attempts(self, more: Iterable[Attempt]) -> Audit:
        """The same audit with more observations beside the ones it holds; nothing already held changes."""
        return replace(self, attempts=(*self.attempts, *more))


def _check_fields(record: Any) -> None:
    own_id = fields(record)[0].name
    for f in fields(record):
        value = getattr(record, f.name)
        label = f"{type(record).__name__.lower()} {getattr(record, own_id)!r}: {f.name}"
        if not value:
            if f.name in REQUIRED or f.name == own_id:
                raise AuditError(f"{label} is required")
            continue
        if f.name in CHOICES and value not in CHOICES[f.name]:
            raise AuditError(f"{label} is {value!r}, not one of {', '.join(sorted(CHOICES[f.name]))}")
        if f.name == "flags" and not all(_CODE.match(code) for code in value.split(";")):
            raise AuditError(f"{label} holds codes in lower case, digits and _ only, separated by ';'")
        if f.name == "attempted_at":
            when(value)
        address = f.name in URL_FIELDS or (f.name == "discovery_path" and "://" in value)
        if address and not _is_url(value, workspace=f.name == "evidence_locator"):
            raise AuditError(
                f"{label} is an absolute http(s) address"
                + (
                    ", or workspace:<path> for evidence kept in the workspace"
                    if f.name == "evidence_locator"
                    else ""
                )
            )


URL_FIELDS: Final = frozenset({"locator", "evidence_locator"})


def _is_url(value: str, *, workspace: bool) -> bool:
    if workspace and value.startswith("workspace:"):
        return True
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc


# ------------------------------------------------------------------------------------------------- load


def _read(path: Path, kind: type[Any]) -> list[Any]:
    names = [f.name for f in fields(kind)]
    with path.open(newline="", encoding="utf-8-sig") as fh:  # a spreadsheet's byte-order mark is not a header
        reader = csv.DictReader(fh)
        if missing := [n for n in names if n not in (reader.fieldnames or [])]:
            raise AuditError(f"{path.name} lacks the columns {', '.join(missing)} (docs/dev/access-audit.md)")
        # Only the dictionary's columns are read; any other column is dropped here and never stored.
        rows = [{n: (row.get(n) or "").strip() for n in names} for row in reader]
    for row in rows:
        for key in ("locator", "evidence_locator", "discovery_path"):
            if "://" in row.get(key, ""):
                row[key] = redact_url(row[key])  # an address that can't be parsed is refused when checked
    return [kind(**row) for row in rows]


def load(folder: Path) -> Audit:
    """The five tables of one audit: agencies.csv, coverage.csv, resources.csv, tasks.csv and attempts.csv."""
    return Audit(*(tuple(_read(folder / f"{name}.csv", kind)) for name, kind in TABLES))


def fetch_outcome(row: Mapping[str, Any]) -> tuple[str, list[str]]:
    """The outcome and flags of one fetch-log row.

    - A row with no refusal code (logged before codes were kept, a non-200 answer, a redirect not followed) is read
      by its status only and flagged ``no_code``: 401 or 403 is a refusal, anything else a failed request.
    - Our own policy's codes are a policy exclusion, never a failed request.
    - A ``blocked`` row with no status was never sent (the host refused earlier in the run): a policy exclusion
      flagged ``host_blocked_this_run``. A 429 is a busy publisher, never a refusal: ``fetch_failed``, flagged
      ``rate_limited``.
    """
    status = row.get("http_status")
    flags = [f"http_{status}"] if isinstance(status, int) else []
    if str(row.get("note") or "").startswith("robots_overridden"):
        flags.append("robots_overridden")
    code = row.get("code")
    if row.get("status") == "ok":
        return "downloaded", flags
    if code is None:
        return ("access_denied" if status in (401, 403) else "fetch_failed"), [*flags, "no_code"]
    if code in POLICY_CODES:
        return "policy_exclusion", flags
    if code == "timeout":
        return "timeout", flags
    if status == RATE_LIMITED:
        return "fetch_failed", [*flags, "rate_limited"]
    if code == "blocked":
        return ("access_denied", flags) if status else ("policy_exclusion", [*flags, "host_blocked_this_run"])
    return "fetch_failed", flags


def _base(url: str) -> str:
    """An address without its query and fragment: the pages of one paged API or listing share it."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else ""


class _Observer:
    """Turns one automated attempt at an address into attempts per task: for every task a reviewer already tried
    that resource for, else for the resource alone. An address matches the resource whose locator (or an address an
    attempt used) it is; failing that, the one resource whose address it shares without its query, as a page of a
    paged API or listing does. An address that matches no resource, or several, is not in this audit."""

    def __init__(self, audit: Audit) -> None:
        known = [(r.locator, r.resource_id) for r in audit.resources if r.locator]
        known += [(a.locator, a.resource_id) for a in audit.attempts if a.locator]
        self.by_locator = dict(known)
        self.by_base: dict[str, set[str]] = defaultdict(set)
        for locator, resource in known:
            self.by_base[_base(locator)].add(resource)
        self.tasks_for = _tasks_for(audit.attempts)

    def resource(self, url: str) -> str | None:
        if url in self.by_locator:
            return self.by_locator[url]
        same = self.by_base.get(_base(url), set())
        return next(iter(same)) if len(same) == 1 else None

    def __call__(self, ident: str, url: str, stamp: str, outcome: str, flags: Sequence[str]) -> list[Attempt]:
        url = redact_url(url)
        resource = self.resource(url)
        if resource is None:
            return []
        return [
            replace(
                FETCHED,
                attempt_id=f"{ident}:{task}",
                resource_id=resource,
                task_id=task,
                attempted_at=stamp,
                locator=url,
                outcome=outcome,
                flags=";".join(flags),
            )  # fmt: skip
            for task in sorted(self.tasks_for[resource]) or [""]
        ]


def attempts_from_fetch_log(rows: Iterable[Mapping[str, Any]], audit: Audit) -> list[Attempt]:
    """Automated attempts from fetch-log rows whose address is a resource's; _Observer matches the address and
    picks the tasks."""
    observe = _Observer(audit)
    out: list[Attempt] = []
    for i, row in enumerate(rows):
        if row.get("status") == "redirected":
            continue  # a hop whose next request has its own row
        stamp = str(row.get("attempted_at") or "")  # a row without one is refused when the attempt is checked
        ident = f"fetch_log:{row.get('source')}:{stamp}:{i}"
        out += observe(ident, str(row.get("url") or ""), stamp, *fetch_outcome(row))
    return out


def _snapshot(path: Path) -> tuple[str, str, str, list[str], bool]:
    """A manifest's dataset, snapshot id, retrieved_at, source addresses and partial mark, each checked for its
    type: ValueError when the file is not one (damaged, or a field of the wrong kind)."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    dataset, snapshot, stamp = doc.get("dataset"), doc.get("snapshot_id"), doc.get("retrieved_at")
    urls, partial = doc.get("source_urls"), doc.get("partial", False)
    if not (
        isinstance(dataset, str)
        and isinstance(snapshot, str)
        and isinstance(stamp, str)
        and dataset
        and snapshot
    ):
        raise ValueError("its dataset, snapshot id or retrieved_at is missing or not text")
    if (
        not isinstance(urls, list)
        or not all(isinstance(u, str) for u in urls)
        or not isinstance(partial, bool)
    ):
        raise ValueError("its source addresses or partial mark are missing or of the wrong kind")
    when(stamp)
    return dataset, snapshot, stamp, urls, partial


def _fetch_times(lake: Path, dataset: str, snapshot: str) -> dict[str, str]:
    """When each address of a snapshot was fetched (its earliest fetch), from the raw load's metadata beside its
    records (store.load_metadata); empty when there is none (a partial load) or it can't be read."""
    try:
        doc = json.loads(
            (lake / "raw_records" / dataset / f"{snapshot}.meta.json").read_text(encoding="utf-8")
        )
        times: dict[str, str] = {}
        for f in doc["fetches"]:
            url, at = redact_url(f["url"]), f["retrieved_at"]
            if url not in times or when(at) < when(times[url]):
                times[url] = at
        return times
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def attempts_from_manifests(lake: Path, audit: Audit) -> tuple[list[Attempt], list[str]]:
    """Automated attempts from the lake's snapshot manifests (provenance, hard rule 8), and the manifests that
    could not be read (paths under the lake), which are left out rather than stopping the audit.

    Each address a built snapshot was read from was reached and parsed, once per snapshot whatever the number of
    requests. Whether its rows answer a task is not judged here: the outcome is ``downloaded``, flagged
    ``snapshot_built`` (and ``partial_snapshot`` for a snapshot cut short with --max-rows). It is dated by that
    address's own fetch in the raw load's metadata, else by the snapshot's last fetch, flagged
    ``dated_by_snapshot``. A snapshot kept under both lake layouts counts once."""
    observe = _Observer(audit)
    out: list[Attempt] = []
    unreadable: list[str] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted((lake / "datasets").glob("*/**/manifest.json")):
        try:
            dataset, snapshot, stamp, urls, partial = _snapshot(path)
        except (OSError, ValueError):
            unreadable.append(path.relative_to(lake).as_posix())
            continue
        if (dataset, snapshot) in seen:
            continue
        seen.add((dataset, snapshot))
        times = _fetch_times(lake, dataset, snapshot)
        for url in dict.fromkeys(redact_url(u) for u in urls):
            flags = ["snapshot_built", *(["partial_snapshot"] if partial else [])]
            flags += [] if url in times else ["dated_by_snapshot"]
            out += observe(
                f"manifest:{dataset}:{snapshot}:{url}", url, times.get(url, stamp), "downloaded", flags
            )
    return out, unreadable


# ------------------------------------------------------------------------------------------------- conflicts

# How far the registry may go with a resource (application_policy) or goes (actual_storage), least to most. A live
# read keeps nothing, but uses more than metadata, so it ranks above it. An undecided policy allows what is always
# kept, the fetch log's metadata, and nothing more.
HOLDS: Final[Mapping[str, int]] = {
    "none": 0, "not_fetched": 0, "metadata_only": 1, "maintainer_decision_pending": 1, "live_only": 2, "snapshot": 3
}  # fmt: skip
# A publisher's words and the institution's reading that point opposite ways.
OPPOSED: Final = frozenset({("permits_reuse", "reuse_not_allowed"), ("restricts_reuse", "reuse_allowed")})


def conflicts(r: Resource) -> list[str]:
    """Where a resource's four reuse fields disagree, for the maintainer to settle. The audit settles none, and
    terms with no reuse language located are an unknown, never a prohibition."""
    restricted = (
        r.publisher_terms == "restricts_reuse" or r.institutional_interpretation == "reuse_not_allowed"
    )
    unknown = r.publisher_terms in ("not_checked", "no_language_located") and r.institutional_interpretation in (
        "not_reviewed", "unclear")  # fmt: skip
    found = {
        "held_beyond_policy": HOLDS[r.actual_storage] > HOLDS[r.application_policy],
        "policy_beyond_reuse_terms": restricted and r.application_policy == "snapshot",
        "stored_beyond_reuse_terms": restricted and r.actual_storage == "snapshot",
        "interpretation_opposes_terms": (r.publisher_terms, r.institutional_interpretation) in OPPOSED,
        "snapshot_with_reuse_unknown": unknown and "snapshot" in (r.application_policy, r.actual_storage),
    }
    return [name for name, hit in found.items() if hit]


# ------------------------------------------------------------------------------------------------- report


def _tasks_for(attempts: Iterable[Attempt]) -> dict[str, set[str]]:
    """The tasks each resource has an attempt for."""
    out: dict[str, set[str]] = defaultdict(set)
    for a in attempts:
        if a.task_id:
            out[a.resource_id].add(a.task_id)
    return out


def status(attempts: Iterable[Attempt]) -> str:
    """One task's standing from its latest observations: answered (a success for the whole place), partial_only
    (a success for part of it, never read as the whole), suppressed, not_found (a reviewer found nothing that
    answers it) or unknown. An automated failure alone is unknown: a blocked program says nothing about whether a
    person can find the table."""
    seen = list(attempts)
    if any(a.outcome == SUCCESS and a.scope == "whole" for a in seen):
        return "answered"
    if any(a.outcome == SUCCESS for a in seen):
        return "partial_only"
    if any(a.outcome == "suppressed" for a in seen):
        return "suppressed"
    if any(a.method == "manual" and a.outcome in NOT_FOUND for a in seen):
        return "not_found"
    return "unknown"


def _latest(attempts: Iterable[Attempt], *, by_method: bool) -> dict[str, list[Attempt]]:
    """Per task, the latest observation of each resource.

    - ``by_method``: of each method apart. A download (not judged yet) and a policy exclusion (our rule, not the
      publisher's answer) say nothing about the resource, so neither hides an earlier observation.
    - Otherwise, of either method, but only a judgement (success, suppressed, wrong place, nothing found or
      retired): a program that was refused or timed out says nothing about what a reviewer found. A reviewer's
      retirement after the program's success ends that success.

    Every observation stays in the record either way.
    """
    skip = SILENT if by_method else RESOURCE_LEVEL
    last: dict[tuple[str, str, str], Attempt] = {}
    for a in sorted(attempts, key=lambda a: when(a.attempted_at)):
        if a.outcome not in skip:
            last[(a.task_id, a.resource_id, a.method if by_method else "")] = a
    out: dict[str, list[Attempt]] = defaultdict(list)
    for (task, _, _), a in last.items():
        out[task].append(a)
    return out


def report(audit: Audit, as_of: datetime | None = None) -> dict[str, Any]:
    """The counts #908 asks for, from the observations made up to ``as_of`` (all of them by default)."""
    seen = _seen(audit, as_of)
    eligible = {a.agency_id for a in audit.agencies if a.eligible == "yes"}
    tasks = sorted((t for t in audit.tasks if t.agency_id in eligible), key=lambda t: t.task_id)
    # A row with no task is about the resource, so it counts for every task that resource has an attempt for.
    tasks_for = _tasks_for(audit.attempts)
    judged = [
        replace(a, task_id=t) for a in seen for t in ([a.task_id] if a.task_id else tasks_for[a.resource_id])
    ]
    combined, apart = _latest(judged, by_method=False), _latest(judged, by_method=True)
    tried = {a.task_id for a in judged if a.method == "automated"}  # silent observations included
    rows = []
    for t in tasks:
        manual = status(a for a in apart[t.task_id] if a.method == "manual")
        automated = [a for a in apart[t.task_id] if a.method == "automated"]
        rows.append({
            "task_id": t.task_id, "agency_id": t.agency_id, "geography_id": t.geography_id,
            "status": status(combined[t.task_id]), "manual": manual,
            "machine": status(automated) if automated else ("unknown" if t.task_id in tried else "not_attempted"),
        })  # fmt: skip
    verified = [r for r in rows if r["manual"] == "answered"]
    served = {(c.agency_id, c.geography_id): c.extent for c in audit.coverage}
    publisher = {r.resource_id: r.agency_id for r in audit.resources}
    return {
        "as_of": as_of.isoformat() if as_of else None,
        "eligible_agencies": len(eligible),
        "resources_of_eligible_agencies": _count(
            r.resource_type for r in audit.resources if r.agency_id in eligible
        ),
        "service_area_exclusions": sum(c.extent == "excluded" for c in audit.coverage),
        "tasks_in_part_served_places": sum(served[(t.agency_id, t.geography_id)] == "partial" for t in tasks),
        "tasks": len(tasks),
        "attempted_tasks": len({a.task_id for a in seen} & {t.task_id for t in tasks}),
        "manual_success": len(verified),
        "machine_given_verified_manual": _count(r["machine"] for r in verified),
        "full_cohort": _count(r["status"] for r in rows),
        "full_cohort_yield": (sum(r["status"] == "answered" for r in rows) / len(rows)) if rows else None,
        **recovery(a for a in seen if publisher[a.resource_id] in eligible),
        "per_task": rows,
        "note": NO_POLICY_INFERENCE,
    }


def policy_conflicts(audit: Audit) -> list[dict[str, Any]]:
    """Every resource whose reuse fields disagree (conflicts), listed first in the report for the maintainer."""
    return [
        {"resource_id": r.resource_id, "agency_id": r.agency_id, "conflicts": found}
        for r in sorted(audit.resources, key=lambda r: r.resource_id)
        if (found := conflicts(r))
    ]


def _seen(audit: Audit, as_of: datetime | None) -> list[Attempt]:
    return [a for a in audit.attempts if as_of is None or when(a.attempted_at) <= as_of]


def _count(values: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        out[v] += 1
    return dict(sorted(out.items()))


def recovery(attempts: Iterable[Attempt]) -> dict[str, Any]:
    """Access recovery, per resource and method across its tasks: of the resources whose first observation did
    not reach them (NOT_REACHED), how many a later observation reached (a download or any judgement), among those
    observed again, kept apart from the transition over all of them, where one never observed again is an unknown.
    Judgements about a task (suppressed, wrong place, nothing found) reach the resource, so they are not failures."""
    series: dict[tuple[str, str], list[Attempt]] = defaultdict(list)
    for a in sorted(attempts, key=lambda a: when(a.attempted_at)):
        series[(a.resource_id, a.method)].append(a)
    failed = [s for s in series.values() if s[0].outcome in NOT_REACHED]
    rechecked = [s for s in failed if any(when(a.attempted_at) > when(s[0].attempted_at) for a in s[1:])]
    recovered = [s for s in rechecked if any(a.outcome not in NOT_REACHED for a in s[1:])]
    return {
        "recovery_among_rechecked": {"rechecked": len(rechecked), "recovered": len(recovered)},
        "full_cohort_transition": {
            "failed_first": len(failed),
            "recovered": len(recovered),
            "not_rechecked": len(failed) - len(rechecked),
        },
        "reached_after_policy_exclusion": sum(s[0].outcome == "policy_exclusion" for s in recovered),
    }


# ------------------------------------------------------------------------------------------------- export


def export(
    audit: Audit, as_of: datetime | None = None, unreadable_manifests: Sequence[str] = ()
) -> dict[str, Any]:
    """The report and the records it was built from (those made by ``as_of``), for the maintainer's workspace.
    Records carry only the dictionary's fields. An evidence locator leaves the workspace only as an https address
    for a resource whose publisher permits reuse and that nothing else marks restricted or live only: unknown terms
    keep it in the workspace."""
    shareable = {
        r.resource_id
        for r in audit.resources
        if r.publisher_terms == "permits_reuse"
        and r.institutional_interpretation != "reuse_not_allowed"
        and "live_only" not in (r.application_policy, r.actual_storage)
    }

    def attempt(a: Attempt) -> dict[str, str]:
        keep = a.evidence_locator.startswith("https://") and a.resource_id in shareable
        return asdict(replace(a, evidence_locator=a.evidence_locator if keep else ""))

    return {
        "policy_conflicts": policy_conflicts(audit),
        "unreadable_manifests": list(unreadable_manifests),
        "report": report(audit, as_of),
        "agencies": [asdict(r) for r in audit.agencies],
        "coverage": [asdict(r) for r in audit.coverage],
        "resources": [asdict(r) for r in audit.resources],
        "tasks": [asdict(r) for r in audit.tasks],
        "attempts": [attempt(a) for a in _seen(audit, as_of)],
    }


def run(folder: Path, lake: Path | None = None, as_of: datetime | None = None) -> int:
    """`health-data-registry access-audit`: the export as JSON on standard output, with the automated attempts
    in ``lake``'s fetch log and snapshot manifests when one is given."""
    unreadable: list[str] = []
    try:
        audit = load(folder)
        if lake is not None:
            for source in sorted((lake / "fetch_log").glob("source=*")):
                rows = read_fetch_log(lake, source.name.removeprefix("source="))
                audit = audit.with_attempts(attempts_from_fetch_log(rows, audit))
            found, unreadable = attempts_from_manifests(lake, audit)
            audit = audit.with_attempts(found)
    except (ValueError, OSError, csv.Error) as e:  # AuditError, a damaged table, fetch-log line or manifest
        print(f"The access audit could not be read: {e}", file=sys.stderr)
        return 1
    if unreadable:
        print(
            f"{len(unreadable)} snapshot manifest(s) under {lake} could not be read and were left out (listed under "
            "unreadable_manifests). Rebuild a snapshot you still need (health-data-registry refresh <dataset>); "
            "the rest of the audit is complete.",
            file=sys.stderr,
        )
    print(json.dumps(export(audit, as_of, unreadable), indent=2))
    return 0
