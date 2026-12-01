"""Owner decisions: an append-only event log, written only by `health-data-registry decide`, and its export.

The control plane (ADR 0017) holds what only the project's owner decides. Its safety rules stay in code (this
module refuses what may never be decided); the decisions themselves are data, in three places:

    the log      one JSON file per event under the ops folder ($HDR_LAKE/ops/decisions/<seq>.json by default; the
                 private ops dataset <owner>/health-data-registry-ops-control keeps it between machines). Each file
                 is written once, read-only, through a temporary file linked into place, so a crash never leaves
                 half an event and a second writer of the same sequence number is refused. Nothing is updated or
                 deleted: an undo is a new event, and the latest event for a subject wins. Every write attempt,
                 refused or failed ones included, is also recorded in ops/decisions_audit.jsonl.
    the export   control_plane/owner_decisions/events.ndjson: every event of the log, in order, with
                 manifest.json naming its sha256 and its contract
                 (contracts/control_plane/owner_decisions.odcs.yaml). It is written by `decide` beside the log,
                 committed through a pull request, and shipped in the package, so every reader has it.
    the readers  registry.py (each dataset's review state and the earlier contract versions it may read),
                 hub.py through the registry, `validate`, the contract-version check (contract_changes.py) and dbt
                 (the control_plane source, resolved by dbt_raw.py). Readers never write. A damaged export (its
                 sha256 differs from its manifest, or an event breaks a rule below) is refused, never read.

Decision kinds (KINDS):

    contract_compatibility  a reader of contract version `to` may read a release or snapshot built with version
                            `from` (an earlier one), because the change between them is of a compatible class in
                            contracts/_change_classes.yaml. State `compatible`, or `withdrawn` to undo it. Never
                            across a change to what the raw layer holds (hard rule 15): `decide` classifies the
                            change from the contract's own history and refuses, and the CI check refuses it on the
                            pull request. Readers follow a chain of decisions (0.1.0 -> 0.1.1 -> 0.1.2), since each
                            link is a compatible change.
    contract_review         a maintainer reviewed (or withdrew the review of) one version of a contract: hard rule
                            3. A contract with no `reviewed` event for its current version is a draft, whatever any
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
from datetime import UTC, datetime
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


class DecisionError(ValueError):
    """A decision or the log can't be used; the message says why in plain words. Nothing is read or written."""


@dataclass(frozen=True)
class Kind:
    """One kind of owner decision: its states, and the fields it needs beyond the common ones."""

    name: str
    states: tuple[str, ...]
    needs_from: bool  # from_version and change_class are set (compatibility) or both empty (everything else)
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
    from_version: str | None
    change_class: str | None
    state: str
    reason: str
    actor: str
    decided_at: str
    idempotency_key: str

    @property
    def subject(self) -> str:
        """What the decision is about; the latest event for a subject is the one in force."""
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
        out.append(f"{where}: every decision gives its reason in plain words")
    if not e.actor.strip():
        out.append(f"{where}: every decision names who made it")
    try:
        when = datetime.fromisoformat(e.decided_at)
        if when.tzinfo is None:
            raise ValueError
    except ValueError:
        out.append(f"{where}: its time {e.decided_at!r} is not an ISO 8601 time with a zone")
    if not re.fullmatch(r"[0-9a-f]{64}", e.idempotency_key):
        out.append(f"{where}: its idempotency key is not a sha256")
    if not kind.needs_from:
        if e.from_version is not None or e.change_class is not None:
            out.append(f"{where}: a {e.kind} decision names no earlier version and no change class")
        return out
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
                f"{where}: a {e.change_class} change is never compatible: it changes what the raw layer holds or "
                "what staging reads (hard rule 15), so it needs a bump and a re-pull, not a decision"
            )
    return out


def append_only(before: Sequence[Event], after: Sequence[Event]) -> list[str]:
    """The log only grows: every earlier event is still there, unchanged and in its place."""
    if len(after) < len(before):
        return [f"the owner-decision export lost events: it had {len(before)}, now {len(after)}"]
    return [
        f"the owner-decision export changed decision {a.seq}; decisions are never edited, only followed by a new one"
        for a, b in zip(before, after, strict=False)
        if a != b
    ]


def _event_from(doc: Any, where: str) -> Event:
    if not isinstance(doc, Mapping) or set(doc) != set(FIELDS):
        raise DecisionError(f"{where}: an event has exactly the fields {', '.join(FIELDS)}")
    if not isinstance(doc["seq"], int) or isinstance(doc["seq"], bool):
        raise DecisionError(f"{where}: seq is a whole number")
    for k in FIELDS[1:]:
        v = doc[k]
        if not (isinstance(v, str) or (v is None and k in ("from_version", "change_class"))):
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
            raise DecisionError(f"owner-decision export, line {n}: not JSON") from err
        out.append(_event_from(doc, f"owner-decision export, line {n}"))
    for i, e in enumerate(out, start=1):
        if e.seq != i:
            raise DecisionError(
                f"owner-decision export: event {i} is numbered {e.seq}; events run 1, 2, 3, ..."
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

    def compatible_from(self, contract_id: str, version: str) -> frozenset[str]:
        """The earlier versions a reader of `version` may read: the decisions in force, followed back in a chain."""
        edges: dict[str, set[str]] = {}
        for e in self.in_force("contract_compatibility"):
            if e.contract_id == contract_id and e.state == "compatible" and e.from_version is not None:
                edges.setdefault(e.contract_version, set()).add(e.from_version)
        found: set[str] = set()
        frontier = [version]
        while frontier:
            for older in edges.get(frontier.pop(), set()):
                if older not in found and older != version:
                    found.add(older)
                    frontier.append(older)
        return frozenset(found)

    def decided_to(self, contract_id: str, version: str) -> bool:
        """Any compatibility decision in force lets `version` read an earlier one."""
        return any(
            e.contract_id == contract_id and e.contract_version == version and e.state == "compatible"
            for e in self.in_force("contract_compatibility")
        )

    def review_state(self, contract_id: str, version: str) -> str:
        """'reviewed' only when the latest review decision for this exact version says so; else 'draft'."""
        e = self.latest(f"contract_review:{contract_id}@{version}")
        return "reviewed" if e is not None and e.state == "reviewed" else "draft"


# ---------------------------------------------------------------------------------------------- reading


def export_dir(root: Path) -> Path:
    """$HDR_CONTROL_PLANE/owner_decisions when set (ADR 0017), else control_plane/owner_decisions beside the
    registry (the repo checkout, or the copy packed in the wheel)."""
    env = os.environ.get("HDR_CONTROL_PLANE", "").strip()
    return (Path(env).expanduser() / EXPORT_ID) if env else root / EXPORT_DIR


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
            f"the owner-decision export's {MANIFEST_FILE} is damaged; no decision in it was used"
        )
    if manifest.get("sha256") != sha256_text(text):
        raise DecisionError(
            "the owner-decision export does not match the fingerprint (sha256) in its manifest, so no decision "
            "in it was used. Write it again with `health-data-registry decide export` from the ops log."
        )
    return text, manifest


def load_export(root: Path, classes: Mapping[str, bool] | None = None) -> DecisionLog:
    """The decisions every reader uses. No export at all is an empty log: no compatibility, every contract a
    draft (fail closed). A damaged or rule-breaking export is refused (DecisionError)."""
    found = read_export(export_dir(root))
    if found is None:
        return DecisionLog()
    text, manifest = found
    events = parse_events(text)
    if manifest.get("events") != len(events):
        raise DecisionError("the owner-decision export's manifest counts a different number of events")
    log = DecisionLog(events)
    if bad := log.check(classes):
        raise DecisionError(
            "the owner-decision export breaks a rule, so none of it was used: " + "; ".join(bad)
        )
    return log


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
                f"the decision log at {folder} holds {name} where event {i} should be; the log was changed by "
                "hand, so nothing was read or written"
            )
        try:
            doc = json.loads((folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise DecisionError(
                f"decision log event {name} can't be read; nothing was read or written"
            ) from err
        e = _event_from(doc, f"decision log event {name}")
        if e.seq != i:
            raise DecisionError(f"decision log event {name} says it is event {e.seq}")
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
    state: str,
    reason: str,
    actor: str,
    from_version: str | None = None,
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
        "from_version": from_version,
        "change_class": change_class,
        "state": state,
        "reason": reason.strip(),
        "actor": actor.strip(),
    }
    probe = Event(
        seq=len(events) + 1,
        decided_at=now().isoformat(timespec="seconds"),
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
