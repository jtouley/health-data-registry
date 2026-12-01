"""Owner decisions: an append-only event log, written only by `health-data-registry decide`, and its export.

An owner decision is a choice the maintainer records with `decide`; agents never run it. The control plane
(ADR 0017: state the maintainer decides, kept outside the code, exported and checked by sha256) holds them. Its
safety rules stay in code (this module refuses what may never be decided); the decisions themselves are data, in
three places:

    the log      one JSON file per event under the lake's ops folder (<lake>/ops/decisions/<seq>.json, or --ops;
                 the private ops dataset <owner>/health-data-registry-ops-control keeps it between machines). Each file
                 is written once, read-only, through a temporary file linked into place, so a crash never leaves
                 half an event and a second writer of the same sequence number is refused. Nothing is updated or
                 deleted: an undo is a new event, and the latest event for a subject wins. Every write attempt,
                 refused or failed ones included, is also recorded in ops/decisions_audit.jsonl.
    the export   control_plane/owner_decisions/events.ndjson: every event of the log, in order, with
                 manifest.json naming its sha256 and its contract
                 (contracts/control_plane/owner_decisions.odcs.yaml). It is written by `decide` beside the log,
                 committed through a pull request that changes nothing else, and shipped in the package, so every
                 reader has it. It is rebuilt only from a log that holds every event it already has (append only).
    the readers  registry.py (each dataset's review state and the earlier contract versions it may read),
                 hub.py through the registry, `validate`, the contract-version check (contract_check.py) and dbt
                 (the control_plane source, resolved by dbt_raw.py). Readers never write. Every reader checks the
                 export the same way (validate_export): its sha256 against its manifest, the numbering, the count
                 and every rule below. The server falls back to no decisions when that fails (every contract a
                 draft, nothing compatible); `validate`, the CI check and dbt refuse.

Every event names the exact contract text it is about by its sha256 (contract_sha256, and from_contract_sha256 for
compatibility), so a version string that once named more than one text can never stand in for another.

Decision kinds (KINDS):

    contract_compatibility  a reader of contract version `to` may read a release or snapshot built with version
                            `from` (an earlier one), because the change between them is of a compatible class in
                            contracts/_change_classes.yaml. State `compatible`, or `withdrawn` to undo it. Never
                            across a change to what the raw layer holds (hard rule 15): `decide` classifies the
                            change from the contract's own history and refuses, and the CI check reclassifies every
                            new decision from git history on the pull request. Readers follow a chain of decisions (0.1.0 -> 0.1.1 -> 0.1.2), since each
                            link is a compatible change.
    contract_review         a maintainer reviewed (or withdrew the review of) one version of a contract (hard rule
                            3). A contract with no `reviewed` event for its current text is a draft, whatever any
                            other file says; list_caveats and every answer read it from here.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

EXPORT_DIR = Path("control_plane/owner_decisions")
EVENTS_FILE = "events.ndjson"
MANIFEST_FILE = "manifest.json"
EXPORT_CONTRACT = Path("contracts/control_plane/owner_decisions.odcs.yaml")
EXPORT_ID = "owner_decisions"
LOG_DIR = "decisions"
AUDIT_FILE = "decisions_audit.jsonl"
OPS_DATASET = "health-data-registry-ops-control"
_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_EVENT_FILE = re.compile(r"^(\d{8})\.json$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
RESTORE_LOG = f"Restore the decisions/ folder from the private ops dataset <owner>/{OPS_DATASET}"
REWRITE_EXPORT = "Write it again from the ops log with `health-data-registry decide export`"


class DecisionError(ValueError):
    """A decision or the log can't be used; the message says why in plain words. Nothing is read or written."""


@dataclass(frozen=True)
class Kind:
    """One kind of owner decision: its states, and the fields it needs beyond the common ones."""

    name: str
    states: tuple[str, ...]
    # from_version, from_contract_sha256 and change_class are set (compatibility) or all empty (everything else)
    needs_from: bool
    summary: str


KINDS: Mapping[str, Kind] = {
    "contract_compatibility": Kind(
        "contract_compatibility",
        ("compatible", "withdrawn"),
        needs_from=True,
        summary="a reader of contract version `to` may read a release built with the earlier version `from`",
    ),
    "contract_review": Kind(
        "contract_review",
        ("reviewed", "draft"),
        needs_from=False,
        summary="a maintainer reviewed one version of a contract (hard rule 3)",
    ),
}


@dataclass(frozen=True)
class Event:
    """One owner decision, exactly as the log and the export hold it (the export's contract names each field)."""

    seq: int
    kind: str
    contract_id: str
    contract_version: str
    contract_sha256: str  # the exact text of contract_version the decision is about
    from_version: str | None
    from_contract_sha256: str | None  # the exact text of from_version (compatibility only)
    change_class: str | None
    state: str
    reason: str
    actor: str
    decided_at: str
    idempotency_key: str

    @property
    def subject(self) -> str:
        """What the decision is about; the latest event for a subject is the one in force. The dbt model
        owner_decisions_current builds the same string in SQL; tests/test_contract_compatibility.py runs that SQL
        on events of every kind and compares, so change both together."""
        if self.from_version is not None:
            return f"{self.kind}:{self.contract_id}:{self.from_version}->{self.contract_version}"
        return f"{self.kind}:{self.contract_id}@{self.contract_version}"

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


FIELDS = tuple(f.name for f in fields(Event))


def _version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def check_event(e: Event, classes: Mapping[str, bool] | None) -> list[str]:
    """Why an event may not be in the log ([] when it may). classes: change class -> compatible (the config)."""
    where = f"decision {e.seq} ({e.kind} on {e.contract_id})"
    kind = KINDS.get(e.kind)
    if kind is None:
        return [f"{where}: unknown kind; known: {', '.join(KINDS)}"]
    out: list[str] = []
    if not _ID.fullmatch(e.contract_id):
        out.append(f"{where}: the contract id must be a lower-case identifier")
    if not _SEMVER.fullmatch(e.contract_version):
        out.append(f"{where}: version {e.contract_version!r} is not MAJOR.MINOR.PATCH")
    if e.state not in kind.states:
        out.append(f"{where}: state {e.state!r} is not one of {', '.join(kind.states)}")
    if not e.reason.strip():
        out.append(f"{where}: it has no reason; give one in plain words with --reason")
    if not e.actor.strip():
        out.append(f"{where}: it names no one; name the maintainer who decided with --by")
    try:
        when = datetime.fromisoformat(e.decided_at)
        if when.utcoffset() != timedelta(0):
            raise ValueError
    except (ValueError, TypeError):
        out.append(f"{where}: its time {e.decided_at!r} is not an ISO 8601 time in UTC")
    if not _SHA256.fullmatch(e.idempotency_key):
        out.append(f"{where}: its idempotency key is not a sha256")
    if not _SHA256.fullmatch(e.contract_sha256):
        out.append(f"{where}: it doesn't name the contract text it is about by its sha256")
    if not kind.needs_from:
        if e.from_version is not None or e.from_contract_sha256 is not None or e.change_class is not None:
            out.append(f"{where}: a {e.kind} decision names no earlier version and no change class")
        return out
    if e.from_contract_sha256 is None or not _SHA256.fullmatch(e.from_contract_sha256):
        out.append(f"{where}: it doesn't name the earlier contract text it reads by its sha256")
    if e.from_version is None or not _SEMVER.fullmatch(e.from_version):
        out.append(f"{where}: it needs the earlier version it reads, as MAJOR.MINOR.PATCH")
    elif _SEMVER.fullmatch(e.contract_version) and _version_key(e.from_version) >= _version_key(
        e.contract_version
    ):
        out.append(
            f"{where}: version {e.from_version} is not earlier than {e.contract_version}; a reader only ever "
            "reads releases built with an earlier version"
        )
    if classes is not None:
        if e.change_class not in classes:
            out.append(
                f"{where}: change class {e.change_class!r} is not declared in contracts/_change_classes.yaml "
                f"({', '.join(classes)})"
            )
        elif e.change_class is not None and not classes[e.change_class] and e.state == "compatible":
            out.append(
                f"{where}: a {e.change_class} change is never compatible (contracts/_change_classes.yaml): a release "
                "built with the old version was made under other rules, terms or fields (hard rules 2, 10 and "
                "15), so it needs a bump and a rebuilt release, not a decision"
            )
    return out


def append_only(before: Sequence[Event], after: Sequence[Event]) -> list[str]:
    """The log only grows: every earlier event is still there, unchanged and in its place."""
    if len(after) < len(before):
        return [
            f"the owner-decision export lost events: it had {len(before)}, now {len(after)}. {REWRITE_EXPORT}, "
            "from an ops log that holds every event"
        ]
    return [
        f"the owner-decision export changed decision {a.seq}; decisions are never edited, only followed by a new "
        f"one. {REWRITE_EXPORT}"
        for a, b in zip(before, after, strict=False)
        if a != b
    ]


def require_prefix(exported: Sequence[Event], log: Sequence[Event], where: Path) -> None:
    """Refuse to rebuild an export from a log that lacks events the export already holds (an empty or out-of-date
    ops log on this machine would otherwise replace the committed decisions)."""
    if bad := append_only(exported, log):
        raise DecisionError(
            f"the export at {where} holds {len(exported)} decisions that this machine's ops log doesn't match "
            f"({bad[0].split('. ')[0]}); nothing was written. {RESTORE_LOG} first, then run the command again."
        )


_OPTIONAL = frozenset({"from_version", "from_contract_sha256", "change_class"})


def _event_from(doc: Any, where: str) -> Event:
    if not isinstance(doc, Mapping) or set(doc) != set(FIELDS):
        raise DecisionError(f"{where}: an event has exactly the fields {', '.join(FIELDS)}")
    if not isinstance(doc["seq"], int) or isinstance(doc["seq"], bool):
        raise DecisionError(f"{where}: seq must be a whole number")
    for k in FIELDS[1:]:
        v = doc[k]
        if not (isinstance(v, str) or (v is None and k in _OPTIONAL)):
            raise DecisionError(f"{where}: {k} must be text")
    return Event(**{k: doc[k] for k in FIELDS})


def parse_events(text: str) -> tuple[Event, ...]:
    """The export's events, in order: numbered 1, 2, 3, ... with no gap."""
    out: list[Event] = []
    for n, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except ValueError as err:
            raise DecisionError(f"owner-decision export, line {n}: not JSON. {REWRITE_EXPORT}") from err
        out.append(_event_from(doc, f"owner-decision export, line {n}"))
    for i, e in enumerate(out, start=1):
        if e.seq != i:
            raise DecisionError(
                f"owner-decision export: event {i} is numbered {e.seq}; events run 1, 2, 3, ... {REWRITE_EXPORT}"
            )
    return tuple(out)


def export_text(events: Iterable[Event]) -> str:
    return "".join(e.to_json() + "\n" for e in events)


@dataclass(frozen=True)
class DecisionLog:
    """Every owner decision, in order, and what is in force: the latest event per subject."""

    events: tuple[Event, ...] = ()
    _latest: Mapping[str, Event] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        latest: dict[str, Event] = {}
        for e in self.events:
            latest[e.subject] = e
        object.__setattr__(self, "_latest", latest)

    def in_force(self, kind: str | None = None) -> list[Event]:
        return [e for e in self._latest.values() if kind is None or e.kind == kind]

    def latest(self, subject: str) -> Event | None:
        return self._latest.get(subject)

    def check(self, classes: Mapping[str, bool] | None) -> list[str]:
        return [p for e in self.events for p in check_event(e, classes)]

    def compatible_from(self, contract_id: str, version: str, sha256: str) -> frozenset[tuple[str, str]]:
        """The earlier (version, contract sha256) pairs a reader of this exact contract text may read: the decisions
        in force, followed back in a chain. A decision about another text of the same version never counts."""
        edges: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for e in self.in_force("contract_compatibility"):
            if (
                e.contract_id == contract_id
                and e.state == "compatible"
                and e.from_version is not None
                and e.from_contract_sha256 is not None
            ):
                edges.setdefault((e.contract_version, e.contract_sha256), set()).add(
                    (e.from_version, e.from_contract_sha256)
                )
        start = (version, sha256)
        found: set[tuple[str, str]] = set()
        frontier = [start]
        while frontier:
            for older in edges.get(frontier.pop(), set()):
                if older not in found and older != start:
                    found.add(older)
                    frontier.append(older)
        return frozenset(found)

    def decided_to(self, contract_id: str, version: str) -> bool:
        """Any compatibility decision in force lets `version` read an earlier one."""
        return any(
            e.contract_id == contract_id and e.contract_version == version and e.state == "compatible"
            for e in self.in_force("contract_compatibility")
        )

    def review_state(self, contract_id: str, version: str, sha256: str | None = None) -> str:
        """'reviewed' only when the latest review decision for this version says so, and (given `sha256`) it was
        about this exact contract text; else 'draft'."""
        e = self.latest(f"contract_review:{contract_id}@{version}")
        if e is None or e.state != "reviewed":
            return "draft"
        return "reviewed" if sha256 is None or e.contract_sha256 == sha256 else "draft"


# ---------------------------------------------------------------------------------------------- reading


def control_plane_env() -> Path | None:
    """$HDR_CONTROL_PLANE, which must be an absolute path: the registry, the release gate and dbt run from different
    folders, so a relative one would name a different export for each."""
    env = os.environ.get("HDR_CONTROL_PLANE", "").strip()
    if not env:
        return None
    path = Path(env).expanduser()
    if not path.is_absolute():
        raise DecisionError(
            f"HDR_CONTROL_PLANE is {env!r}, a relative path, which would name a different folder for dbt and for "
            "the server; set it to an absolute path"
        )
    return path


def export_dir(root: Path) -> Path:
    """The one place every reader finds the export: $HDR_CONTROL_PLANE/owner_decisions when set (ADR 0017), else
    control_plane/owner_decisions beside the registry (the repo checkout, or the copy packed in the wheel)."""
    env = control_plane_env()
    return (env / EXPORT_ID) if env is not None else (root / EXPORT_DIR).resolve()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_export(directory: Path) -> tuple[str, dict[str, Any]] | None:
    """The export's text after its sha256 check, and its manifest; None when there is no export at all."""
    manifest_path, events_path = directory / MANIFEST_FILE, directory / EVENTS_FILE
    if not manifest_path.exists() and not events_path.exists():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        text = events_path.read_bytes().decode("utf-8")
    except (OSError, ValueError) as e:
        raise DecisionError(
            "the owner-decision export can't be read, so no decision in it was used; restore "
            f"{EXPORT_DIR} from the repository"
        ) from e
    if not isinstance(manifest, dict) or manifest.get("export") != EXPORT_ID:
        raise DecisionError(
            f"the owner-decision export's {MANIFEST_FILE} is damaged; no decision in it was used. {REWRITE_EXPORT}."
        )
    if manifest.get("sha256") != sha256_text(text):
        raise DecisionError(
            "the owner-decision export does not match the fingerprint (sha256) in its manifest, so no decision "
            "in it was used. Write it again with `health-data-registry decide export` from the ops log."
        )
    return text, manifest


def validate_export(
    text: str, manifest: Mapping[str, Any], classes: Mapping[str, bool] | None
) -> DecisionLog:
    """The checks every reader runs on export text whose sha256 matched (read_export): the numbering, the count its
    manifest gives, and every rule on every event. Refused with DecisionError; nothing in it is used then."""
    events = parse_events(text)
    if manifest.get("events") != len(events):
        raise DecisionError(
            f"the owner-decision export's manifest counts {manifest.get('events')!r} events, but it holds "
            f"{len(events)}. {REWRITE_EXPORT}."
        )
    log = DecisionLog(events)
    if bad := log.check(classes):
        raise DecisionError(
            "the owner-decision export breaks a rule, so none of it was used: " + "; ".join(bad)
        )
    return log


def load_export(root: Path, classes: Mapping[str, bool] | None = None) -> DecisionLog:
    """The decisions every reader uses. No export beside the registry is an empty log: no compatibility, every
    contract a draft (fail closed). A damaged or rule-breaking export is refused (DecisionError), and so is a
    missing one under $HDR_CONTROL_PLANE, which names a folder on purpose (a mistyped path is never read as
    'nothing decided')."""
    where = export_dir(root)
    found = read_export(where)
    if found is None:
        if control_plane_env() is not None:
            raise DecisionError(
                f"HDR_CONTROL_PLANE names {where.parent}, but it holds no owner-decision export "
                f"({EXPORT_ID}/{MANIFEST_FILE}); check the path"
            )
        return DecisionLog()
    return validate_export(found[0], found[1], classes)


# ---------------------------------------------------------------------------------------------- writing


def ops_dir(lake: Path, override: Path | None = None) -> Path:
    return (override or lake / "ops").resolve()


def read_log(ops: Path) -> tuple[Event, ...]:
    """The log as written: <ops>/decisions/<seq>.json, numbered from 1 with no gap."""
    folder = ops / LOG_DIR
    if not folder.is_dir():
        return ()
    found: list[Event] = []
    names = sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))
    for i, name in enumerate(names, start=1):
        m = _EVENT_FILE.fullmatch(name)
        if not m or int(m[1]) != i:
            raise DecisionError(
                f"the decision log at {folder} holds {name} where event {i} should be, so nothing was read or "
                f"written. {RESTORE_LOG}; never renumber events by hand."
            )
        try:
            doc = json.loads((folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise DecisionError(
                f"decision log event {name} can't be read, so nothing was read or written. {RESTORE_LOG}."
            ) from err
        e = _event_from(doc, f"decision log event {name}")
        if e.seq != i:
            raise DecisionError(
                f"decision log event {name} says it is event {e.seq}, so nothing was read or written. "
                f"{RESTORE_LOG}."
            )
        found.append(e)
    return tuple(found)


def _put_once(path: Path, text: str) -> None:
    """Write a new read-only file: a temporary file, fsynced, linked into place (os.link refuses an existing name),
    then the folder fsynced. The final name never exists half-written or writable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o400)  # read-only, and private: the ops log is never world-readable
        os.link(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    with contextlib.suppress(OSError):  # not every platform can fsync a folder
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def _replace(path: Path, text: str) -> None:
    """Swap a whole file in one step (the export is a derived copy, rewritten complete each time)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def audit(ops: Path, record: Mapping[str, Any]) -> None:
    """One line per write attempt, whatever its outcome (ok, unchanged, refused, failed)."""
    ops.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n"
    fd = os.open(ops / AUDIT_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def idempotency_key(fields_: Mapping[str, Any], prior_seq: int) -> str:
    """A sha256 of the decision and the event before it on the same subject: the same decision, written again while
    the same event is in force, is the same key (append() then adds nothing)."""
    body = json.dumps({**fields_, "prior_seq": prior_seq}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def append(
    ops: Path,
    *,
    kind: str,
    contract_id: str,
    contract_version: str,
    contract_sha256: str,
    state: str,
    reason: str,
    actor: str,
    from_version: str | None = None,
    from_contract_sha256: str | None = None,
    change_class: str | None = None,
    classes: Mapping[str, bool] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[Event, bool]:
    """Add one decision to the log; (event, True) when written, (the decision in force, False) when it already says
    exactly this (a retry adds nothing). Raises DecisionError, writing nothing, when the decision breaks a rule."""
    events = read_log(ops)
    content: dict[str, Any] = {
        "kind": kind,
        "contract_id": contract_id,
        "contract_version": contract_version,
        "contract_sha256": contract_sha256,
        "from_version": from_version,
        "from_contract_sha256": from_contract_sha256,
        "change_class": change_class,
        "state": state,
        "reason": reason.strip(),
        "actor": actor.strip(),
    }
    probe = Event(
        seq=len(events) + 1,
        decided_at=now().astimezone(UTC).isoformat(timespec="seconds"),
        idempotency_key="0" * 64,
        **content,
    )
    prior = DecisionLog(events).latest(probe.subject)
    if prior is not None and all(getattr(prior, k) == v for k, v in content.items()):
        return prior, False  # a retry: the decision in force already says exactly this
    key = idempotency_key(content, prior.seq if prior else 0)
    event = Event(**{**asdict(probe), "idempotency_key": key})
    if bad := check_event(event, classes):
        raise DecisionError("; ".join(bad))
    try:
        _put_once(ops / LOG_DIR / f"{event.seq:08d}.json", event.to_json() + "\n")
    except FileExistsError as e:
        raise DecisionError(
            f"another decision was written as event {event.seq} at the same moment; nothing was written. Run the "
            "command again."
        ) from e
    return event, True


def write_export(directory: Path, events: Sequence[Event], contract_version: str) -> dict[str, Any]:
    """Write the complete export (events, then the manifest that names their sha256) and return the manifest."""
    text = export_text(events)
    manifest = {
        "export": EXPORT_ID,
        "contract": str(EXPORT_CONTRACT),
        "contract_version": contract_version,
        "events": len(events),
        "last_seq": events[-1].seq if events else 0,
        "sha256": sha256_text(text),
    }
    _replace(directory / EVENTS_FILE, text)
    _replace(directory / MANIFEST_FILE, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest
