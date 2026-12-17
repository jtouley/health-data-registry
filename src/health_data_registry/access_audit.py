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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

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
# The fetch log's refusal codes (fetch.FetchRefused.code) that name an outcome; any other failure is fetch_failed.
FETCH_CODES: Final[Mapping[str, str]] = {
    "robots_disallowed": "policy_exclusion",
    "timeout": "timeout",
    "blocked": "access_denied",
}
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
            if a.outcome == SUCCESS and a.scope not in ("whole", "partial"):
                raise AuditError(
                    f"attempt {a.attempt_id}: a success says whether it covers the whole place or part"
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


# ------------------------------------------------------------------------------------------------- load


def _read(path: Path, kind: type[Any]) -> list[Any]:
    names = [f.name for f in fields(kind)]
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if missing := [n for n in names if n not in (reader.fieldnames or [])]:
            raise AuditError(f"{path.name} lacks the columns {', '.join(missing)} (docs/dev/access-audit.md)")
        # Only the dictionary's columns are read; any other column is dropped here and never stored.
        rows = [{n: (row.get(n) or "").strip() for n in names} for row in reader]
    for row in rows:
        for key in ("locator", "evidence_locator"):
            if row.get(key):
                row[key] = redact_url(row[key])
    return [kind(**row) for row in rows]


def load(folder: Path) -> Audit:
    """The five tables of one audit: agencies.csv, coverage.csv, resources.csv, tasks.csv and attempts.csv."""
    return Audit(*(tuple(_read(folder / f"{name}.csv", kind)) for name, kind in TABLES))


def fetch_outcome(row: Mapping[str, Any]) -> tuple[str, list[str]]:
    """The outcome and flags of one fetch-log row. A row logged before codes were recorded is read only by its
    status: 401 or 403 is a refusal, anything else a failed request flagged ``no_code``."""
    status = row.get("http_status")
    flags = [f"http_{status}"] if isinstance(status, int) else []
    if str(row.get("note") or "").startswith("robots_overridden"):
        flags.append("robots_overridden")
    if row.get("status") == "ok":
        return "downloaded", flags
    code = row.get("code")
    if code is None:
        flags.append("no_code")
    if code in FETCH_CODES:
        return FETCH_CODES[str(code)], flags
    return ("access_denied" if status in (401, 403) else "fetch_failed"), flags


def attempts_from_fetch_log(rows: Iterable[Mapping[str, Any]], audit: Audit) -> list[Attempt]:
    """Automated observations from fetch-log rows whose address is a resource's (its locator, or one an attempt
    used). A row counts for every task a reviewer already tried that resource for, else for the resource alone."""
    by_locator = {r.locator: r.resource_id for r in audit.resources if r.locator}
    by_locator |= {a.locator: a.resource_id for a in audit.attempts if a.locator}
    tasks_for: dict[str, set[str]] = defaultdict(set)
    for a in audit.attempts:
        if a.task_id:
            tasks_for[a.resource_id].add(a.task_id)
    out: list[Attempt] = []
    for i, row in enumerate(rows):
        url = redact_url(str(row.get("url") or ""))
        resource = by_locator.get(url)
        if resource is None or row.get("status") == "redirected":
            continue  # not a resource in this audit, or a hop whose next request has its own row
        outcome, flags = fetch_outcome(row)
        stamp = str(row.get("attempted_at") or "")  # a row without one is refused when the attempt is checked
        for task in sorted(tasks_for[resource]) or [""]:
            out.append(
                replace(
                    FETCHED,
                    attempt_id=f"fetch_log:{row.get('source')}:{stamp}:{i}:{task}",
                    resource_id=resource,
                    task_id=task,
                    attempted_at=stamp,
                    locator=url,
                    outcome=outcome,
                    flags=";".join(flags),
                )  # fmt: skip
            )
    return out


# ------------------------------------------------------------------------------------------------- report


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


def _latest(attempts: Iterable[Attempt]) -> dict[tuple[str, str, str], Attempt]:
    """The latest observation per task, resource and method: a retirement after a success ends that success. A
    download (not judged yet) and a policy exclusion (our rule, not the publisher's answer) say nothing about the
    resource, so neither hides an earlier observation; both stay in the record."""
    out: dict[tuple[str, str, str], Attempt] = {}
    for a in sorted(attempts, key=lambda a: when(a.attempted_at)):
        if a.outcome not in SILENT:
            out[(a.task_id, a.resource_id, a.method)] = a
    return out


def report(audit: Audit, as_of: datetime | None = None) -> dict[str, Any]:
    """The counts #908 asks for, from the observations made up to ``as_of`` (all of them by default)."""
    seen = [a for a in audit.attempts if as_of is None or when(a.attempted_at) <= as_of]
    eligible = {a.agency_id for a in audit.agencies if a.eligible == "yes"}
    tasks = sorted((t for t in audit.tasks if t.agency_id in eligible), key=lambda t: t.task_id)
    latest: dict[str, list[Attempt]] = defaultdict(list)
    for (task, _, _), a in _latest(seen).items():
        latest[task].append(a)
    tried = {a.task_id for a in seen if a.method == "automated"}  # silent observations included
    rows = []
    for t in tasks:
        mine = latest[t.task_id]
        manual = status(a for a in mine if a.method == "manual")
        automated = [a for a in mine if a.method == "automated"]
        rows.append({
            "task_id": t.task_id, "agency_id": t.agency_id, "geography_id": t.geography_id,
            "status": status(mine), "manual": manual,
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


def _count(values: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        out[v] += 1
    return dict(sorted(out.items()))


def recovery(attempts: Iterable[Attempt]) -> dict[str, Any]:
    """Resources whose first observation (per method) failed: recovery among those observed again, kept apart
    from the transition rate over all of them, where a resource never observed again is an unknown."""
    series: dict[tuple[str, str], list[Attempt]] = defaultdict(list)
    for a in sorted(attempts, key=lambda a: when(a.attempted_at)):
        if a.outcome != "downloaded":
            series[(a.resource_id, a.method)].append(a)
    failed = [s for s in series.values() if s[0].outcome != SUCCESS]
    rechecked = [s for s in failed if any(when(a.attempted_at) > when(s[0].attempted_at) for a in s[1:])]
    recovered = [s for s in rechecked if any(a.outcome == SUCCESS for a in s[1:])]
    return {
        "recovery_among_rechecked": {"rechecked": len(rechecked), "recovered": len(recovered)},
        "full_cohort_transition": {
            "failed_first": len(failed),
            "recovered": len(recovered),
            "not_rechecked": len(failed) - len(rechecked),
        },
        "success_after_policy_exclusion": sum(s[0].outcome == "policy_exclusion" for s in recovered),
    }


# ------------------------------------------------------------------------------------------------- export


def export(audit: Audit, as_of: datetime | None = None) -> dict[str, Any]:
    """The report and the records it was built from, for the maintainer's workspace. Records carry only the
    dictionary's fields; an evidence locator is kept only as an https address for a resource whose terms are not
    restricted (a path into the reviewer's workspace, or evidence about a restricted source, stays there)."""
    restricted = {
        r.resource_id
        for r in audit.resources
        if r.publisher_terms == "restricts_reuse" or r.actual_storage == "live_only"
    }

    def attempt(a: Attempt) -> dict[str, str]:
        keep = a.evidence_locator.startswith("https://") and a.resource_id not in restricted
        return asdict(replace(a, evidence_locator=a.evidence_locator if keep else ""))

    return {
        "report": report(audit, as_of),
        "agencies": [asdict(r) for r in audit.agencies],
        "coverage": [asdict(r) for r in audit.coverage],
        "resources": [asdict(r) for r in audit.resources],
        "tasks": [asdict(r) for r in audit.tasks],
        "attempts": [attempt(a) for a in audit.attempts],
    }


def run(folder: Path, lake: Path | None = None, as_of: datetime | None = None) -> int:
    """`health-data-registry access-audit`: the export as JSON on standard output, with the automated observations
    in ``lake``'s fetch log when one is given."""
    try:
        audit = load(folder)
        for source in sorted((lake / "fetch_log").glob("source=*")) if lake else []:
            rows = read_fetch_log(source.parent.parent, source.name.removeprefix("source="))
            audit = audit.with_attempts(attempts_from_fetch_log(rows, audit))
    except (ValueError, OSError, csv.Error) as e:  # AuditError, and a damaged table or fetch-log line
        print(f"The access audit could not be read: {e}", file=sys.stderr)
        return 1
    print(json.dumps(export(audit, as_of), indent=2))
    return 0
