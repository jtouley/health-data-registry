"""The call log: full provenance of every answer, for the operators, never in the clinician's reply.

One structured record per tool call: the tool, each dataset the answer read (hub release, snapshot id, raw
sha256s, contract version and contract sha256), the outcome kind and the time. Nothing from the request is ever in
it: no argument, place, condition or question, no session id and no address. Every value is a catalogue, release
or snapshot identifier, checked against a plain-token pattern before it is written, and hosted.PrivacyFilter
checks the record again before it reaches the log.

Where it goes: the hosted server always writes it to its own log (logger CALL_LOGGER). The stdio server writes
it only when HDR_CALL_LOG names a file (off by default), so a clinician's own computer keeps nothing unless they
ask for it.

The fields are declared here once (FIELDS and DATASET_FIELDS, each with where its value comes from); the record is
built from those declarations and from nothing else.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from typing import Any

CALL_LOGGER = "health_data_registry.calls"
SINK_ENV = "HDR_CALL_LOG"  # stdio: a file to append the call log to; unset (the default) logs nothing
TOKEN = re.compile(r"^[A-Za-z0-9_.:@/+-]{1,100}$")
NOT_RECORDED = "not-recorded"
OUTCOMES = ("answered", "declined", "refused", "error")

# Per dataset the answer read: the field, and how it is read from the dataset's manifest (store.Manifest).
DATASET_FIELDS: dict[str, Callable[[Any], Any]] = {
    "dataset": lambda m: m.dataset,
    "origin": lambda m: m.origin,
    "hub_release": lambda m: m.release_ref or NOT_RECORDED,
    "release_id": lambda m: m.release_id or NOT_RECORDED,
    "snapshot_id": lambda m: m.snapshot_id,
    "raw_sha256": lambda m: list(m.raw_sha256 or []),
    "contract_version": lambda m: m.contract_version,
    "contract_sha256": lambda m: m.contract_sha256 or NOT_RECORDED,
}
# The record's top-level fields, in order.
FIELDS = ("time", "tool", "outcome", "datasets")

log = logging.getLogger(CALL_LOGGER)

# The decline a tool answered with in this call (tools.message sets it), so the outcome can tell a decline from an
# answer without reading the answer's text.
DECLINED: ContextVar[str | None] = ContextVar("hdr_declined", default=None)


def outcome_of(status: str, declined: str | None) -> str:
    """The outcome kind from the guard's status and whether the tool declined."""
    if status == "ok":
        return "declined" if declined else "answered"
    return "error" if status == "error" else "refused"


def _tokens(value: Any) -> bool:
    if isinstance(value, list):
        return all(_tokens(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and TOKEN.fullmatch(k) and _tokens(v) for k, v in value.items())
    return isinstance(value, str) and bool(TOKEN.fullmatch(value))


def is_plain(record: Any) -> bool:
    """Every key and value is a plain identifier token: nothing a person typed can be in it."""
    return isinstance(record, dict) and list(record) == list(FIELDS) and _tokens(record)


def build(
    tool: str, outcome: str, manifests: Iterable[Any], *, now: dt.datetime | None = None
) -> dict[str, Any]:
    """The record for one call, from the declared fields; a value that isn't a plain token is NOT_RECORDED."""
    datasets = []
    for m in manifests:
        row = {}
        for name, read in DATASET_FIELDS.items():
            try:
                value = read(m)
            except AttributeError:
                value = NOT_RECORDED
            if isinstance(value, list):
                value = [str(v) for v in value if TOKEN.fullmatch(str(v))]
            else:
                value = str(value) if value is not None and TOKEN.fullmatch(str(value)) else NOT_RECORDED
            row[name] = value
        datasets.append(row)
    values = {
        "time": (now or dt.datetime.now(dt.UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool": tool if TOKEN.fullmatch(tool) else "other",
        "outcome": outcome if outcome in OUTCOMES else "error",
        "datasets": datasets,
    }
    return {k: values[k] for k in FIELDS}


def served(engine: Any) -> list[Any]:
    """The manifests of the datasets this call read: the engine's, and any pinned engine's (a later page)."""
    engines = getattr(engine, "engines", None)
    out: dict[str, Any] = {}
    for eng in engines() if callable(engines) else [engine]:
        manifests = getattr(eng, "manifests", {}) or {}
        for ds_id in list(getattr(eng, "touched", {}) or {}):
            if ds_id in manifests:
                out.setdefault(ds_id, manifests[ds_id])
    return list(out.values())


def forget(engine: Any) -> None:
    """Start a call with no datasets recorded (tools that page clear it too)."""
    engines = getattr(engine, "engines", None)
    for eng in engines() if callable(engines) else [engine]:
        touched = getattr(eng, "touched", None)
        if isinstance(touched, dict):
            touched.clear()


def write(record: dict[str, Any], *, level: int = logging.INFO) -> None:
    """Log one record, as one line of JSON; a record that isn't plain is never written."""
    if is_plain(record):
        log.log(level, "%s", json.dumps(record, sort_keys=False, separators=(",", ":")))


_SINK: logging.Handler | None = None


def stdio_sink() -> bool:
    """For the stdio server: send the call log to HDR_CALL_LOG when it names a file (once); False when unset."""
    global _SINK
    path = os.environ.get(SINK_ENV, "").strip()
    if not path:
        return False
    if _SINK is None:
        _SINK = logging.FileHandler(path, encoding="utf-8")
        _SINK.setFormatter(logging.Formatter("%(message)s"))
        _SINK.addFilter(lambda r: r.name == CALL_LOGGER and is_plain(_parsed(r)))
        log.addHandler(_SINK)
        log.setLevel(logging.INFO)
    return True


def _parsed(record: logging.LogRecord) -> Any:
    args = record.args if isinstance(record.args, tuple) else ()
    if record.msg != "%s" or len(args) != 1 or not isinstance(args[0], str):
        return None
    try:
        return json.loads(args[0])
    except ValueError:
        return None


def plain_record(record: logging.LogRecord) -> bool:
    """For hosted.PrivacyFilter: a call-log record whose JSON is plain, with no exception attached."""
    return not record.exc_info and is_plain(_parsed(record))
