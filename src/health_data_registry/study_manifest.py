"""The study manifest (#905): a versioned record of a small study, so a second researcher can recreate its table in
a fresh session and check that every input is the same.

A manifest is composed in the client's own workspace from answers the read-only tools already give. The server
never stores one: there is no study storage, upload, transcript, credential, private URL or user code here. This
first slice is the schema, its canonical serialization and its checks; how a client builds one, and the replay
that verifies it, come later in #905.

A manifest holds:

- `protocol`: what the study is, in a few short fields (title, version, population, inclusion criteria), each
  length-bounded (200 characters, 50 criteria) to keep free prose and pasted records out;
- `steps`: in order, each a tool the server registers and only that tool's own arguments. Never `query_sql`
  (unreviewed SQL is no part of a portable study), and never a transport argument (`page`, `pin`, `fmt`): a paging
  pin is a temporary, per-process signature, not a long-term identifier, and the result is assembled across pages;
- `inputs`: one per source read, with what identifies the copy read (publisher, retrieval time, snapshot, hub
  release tag and commit (#6), raw sha256, contract and semantic versions, the app's revision and its lock file),
  whether it can be replayed exactly, must be re-queried or is unavailable, and, kept apart, whether its licence
  allows redistribution;
- `result`: the answer in key order: typed columns, the key columns, the row count, the rows, the
  caveats and a hash of them all. A number is an exact decimal string at its declared scale, never a float, and a
  missing figure is null, never zero. An input whose licence forbids redistribution is never exact replay, and the
  result then carries no rows, only their count and hash.

Canonical form is the build manifest's: keys sorted, no spaces, ASCII (`build_manifest.canonical`), so the same
study always gives the same bytes and the same digest, whatever page size or page order its rows were read in.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from health_data_registry.build_manifest import canonical as _canonical

SCHEMA = "hdr.study-manifest"
# major.minor.patch. Within one major version a reader accepts any manifest whose fields it knows; a newer minor
# version can add optional fields, and an older reader refuses a manifest that uses one, naming the field.
SCHEMA_VERSION = "0.2.0"  # 0.2.0 adds the optional revision_of

# Tools a portable study never holds, each with the reason in plain words.
EXCLUDED_TOOLS = {"query_sql": "query_sql runs unreviewed SQL, which is no part of a portable study"}
# Arguments that say how an answer is delivered, not what it is: never part of a study's steps.
TRANSPORT_ARGUMENTS = {
    "page": "a page number is how an answer is delivered, not part of the study",
    "pin": "a paging pin is a temporary signature, not a long-term identifier",
    "fmt": "the format is how an answer is delivered, not part of the study",
}
REPLAY = ("exact_replay", "re_query_required", "unavailable")
COLUMN_TYPES = ("text", "integer", "number", "boolean", "date")

# The schema's own size bounds: short fields that can't carry free prose, a pasted record or a whole dataset.
_SHORT = 200
_LIST = 50

_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ID = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_LICENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$")  # the catalog's own ids, e.g. WHO-dataset-terms
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_LOCK = re.compile(r"^uv\.lock:[0-9a-f]{64}$")
# ISO 8601 with an offset, as the store writes retrieved_at (isoformat: "+00:00", sometimes microseconds), or Z.
_INSTANT = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:[0-9]{2})$"
)
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_DECIMAL = re.compile(r"^-?(0|[1-9][0-9]*)(\.([0-9]+))?$")

_TOP = ("schema", "schema_version", "protocol", "steps", "inputs", "result", "revision_of")
_TOP_OPTIONAL = ("revision_of",)  # a refreshed study: the digest of the manifest it revises (0.2.0)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_PROTOCOL = ("title", "version", "population", "inclusion")
_STEP = ("tool", "arguments")
_INPUT = (
    "source_id", "publisher", "retrieved_at", "snapshot_id", "release_ref", "release_commit", "raw_sha256",
    "contract_version", "semantic_version", "app_revision", "dependency_ref", "replay", "redistribution", "licence",
)  # fmt: skip
_INPUT_OPTIONAL = ("snapshot_id", "release_ref", "release_commit", "semantic_version")
_RESULT = ("columns", "row_keys", "row_count", "rows", "caveats", "output_sha256")
_COLUMN = ("name", "type", "nullable", "scale")


class StudyManifestError(ValueError):
    """A manifest that doesn't meet the schema, in plain words, naming the field."""


def canonical(doc: Any) -> bytes:
    """The one byte form of a manifest or any part of it: keys sorted, no spaces, ASCII."""
    return _canonical(doc)


def _fields(obj: Any, allowed: Sequence[str], where: str, optional: Sequence[str] = ()) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise StudyManifestError(f"{where} must be an object")
    if unknown := sorted(set(obj) - set(allowed)):
        raise StudyManifestError(
            f"{where} has a field this version of the server doesn't know: {', '.join(unknown)}. It may come from a "
            "newer schema version: read the manifest with a newer version of the server, or remove the field"
        )
    if missing := [k for k in allowed if k not in obj and k not in optional]:
        raise StudyManifestError(f"{where} is missing {', '.join(missing)}")
    return obj


def _text(value: Any, where: str, most: int = _SHORT) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > most:
        raise StudyManifestError(f"{where} must be short text (1 to {most} characters)")
    return value


def _match(value: Any, pattern: re.Pattern[str], where: str, what: str, *, null: bool = False) -> Any:
    if value is None and null:
        return None
    if not isinstance(value, str) or not pattern.match(value):
        raise StudyManifestError(f"{where} must be {what}")
    return value


def _major(version: str) -> int:
    return int(version.split(".", 1)[0])


def _check_version(doc: Mapping[str, Any]) -> None:
    if doc.get("schema") != SCHEMA:
        raise StudyManifestError(f"this isn't a study manifest: schema must be {SCHEMA!r}")
    version = _match(doc.get("schema_version"), _SEMVER, "schema_version", "a version such as 0.1.0")
    if _major(version) > _major(SCHEMA_VERSION):
        raise StudyManifestError(
            f"this manifest uses schema version {version}, newer than this server reads ({SCHEMA_VERSION}); "
            "read it with a newer version of the server"
        )


def _check_protocol(obj: Any) -> None:
    p = _fields(obj, _PROTOCOL, "protocol")
    for k in ("title", "version", "population"):
        _text(p[k], f"protocol.{k}")
    if not isinstance(p["inclusion"], list) or len(p["inclusion"]) > _LIST:
        raise StudyManifestError(f"protocol.inclusion must be a list of at most {_LIST} short criteria")
    for i, x in enumerate(p["inclusion"]):
        _text(x, f"protocol.inclusion[{i}]")


def _check_argument(value: Any, where: str) -> None:
    scalar = (str, int, bool, type(None))
    if isinstance(value, list):
        if len(value) > _LIST or not all(
            isinstance(x, (str, int)) and not isinstance(x, bool) for x in value
        ):
            raise StudyManifestError(f"{where} must be a value or a short list of names or numbers")
        for x in value:
            if isinstance(x, str):
                _text(x, where)
    elif not isinstance(value, scalar) or isinstance(value, float):
        raise StudyManifestError(f"{where} must be a value or a short list of names or numbers")
    elif isinstance(value, str):
        _text(value, where)


def _check_steps(obj: Any) -> None:
    if not isinstance(obj, list) or not obj or len(obj) > _LIST:
        raise StudyManifestError(f"steps must be a list of 1 to {_LIST} tool calls, in the order they ran")
    for i, raw in enumerate(obj):
        step = _fields(raw, _STEP, f"steps[{i}]")
        tool = _match(step["tool"], _NAME, f"steps[{i}].tool", "a tool's name, such as get_series")
        if tool in EXCLUDED_TOOLS:
            raise StudyManifestError(f"steps[{i}]: {EXCLUDED_TOOLS[tool]}")
        args = step["arguments"]
        if not isinstance(args, Mapping):
            raise StudyManifestError(f"steps[{i}].arguments must be an object")
        for key, value in args.items():
            if not isinstance(key, str) or not _NAME.match(key):
                raise StudyManifestError(
                    f"steps[{i}].arguments: {key!r} isn't an argument name (lower-case letters, digits and _)"
                )
            if key in TRANSPORT_ARGUMENTS:
                raise StudyManifestError(f"steps[{i}].arguments.{key}: {TRANSPORT_ARGUMENTS[key]}")
            _check_argument(value, f"steps[{i}].arguments.{key}")


def _check_inputs(obj: Any) -> list[Mapping[str, Any]]:
    if not isinstance(obj, list) or not obj or len(obj) > _LIST:
        raise StudyManifestError(f"inputs must list 1 to {_LIST} sources read")
    seen: set[str] = set()
    out = []
    for i, raw in enumerate(obj):
        w = f"inputs[{i}]"
        x = _fields(raw, _INPUT, w, optional=_INPUT_OPTIONAL)
        sid = _match(x["source_id"], _NAME, f"{w}.source_id", "a source id, such as cdc_nndss_weekly")
        if sid in seen:
            raise StudyManifestError(f"{w}: {sid} is listed twice")
        seen.add(sid)
        _text(x["publisher"], f"{w}.publisher")
        _match(
            x["retrieved_at"], _INSTANT, f"{w}.retrieved_at",
            "a time with its offset, as get_provenance gives it, such as 2026-12-01T00:00:00+00:00",
        )  # fmt: skip
        for k in ("snapshot_id", "release_ref"):
            _match(x.get(k), _ID, f"{w}.{k}", "an identifier or null", null=True)
        _match(
            x.get("release_commit"),
            _COMMIT,
            f"{w}.release_commit",
            "a full 40-character commit or null",
            null=True,
        )
        hashes = x["raw_sha256"]
        if not isinstance(hashes, list) or len(hashes) > _LIST:
            raise StudyManifestError(f"{w}.raw_sha256 must be a list of sha256 digests")
        for h in hashes:
            _match(h, _SHA256, f"{w}.raw_sha256", "64 lower-case hex characters each")
        _match(x["contract_version"], _SEMVER, f"{w}.contract_version", "a version such as 0.1.0")
        if x.get("semantic_version") is not None:
            _text(x["semantic_version"], f"{w}.semantic_version", 40)
        _match(x["app_revision"], _COMMIT, f"{w}.app_revision", "the app's full 40-character commit")
        _match(
            x["dependency_ref"], _LOCK, f"{w}.dependency_ref",
            "uv.lock: followed by the lock file's sha256 (64 hex characters), such as uv.lock:3f2a…",
        )  # fmt: skip
        if x["replay"] not in REPLAY:
            raise StudyManifestError(f"{w}.replay must be one of {', '.join(REPLAY)}")
        if not isinstance(x["redistribution"], bool):
            raise StudyManifestError(f"{w}.redistribution must be true or false")
        _match(x["licence"], _LICENCE, f"{w}.licence", "the catalog's licence id")
        if not x["redistribution"] and x["replay"] == "exact_replay":
            raise StudyManifestError(
                f"{w}: {sid}'s licence doesn't allow redistribution, so it can't be replayed exactly: set replay to "
                "re_query_required or unavailable"
            )
        out.append(x)
    return out


def _check_columns(columns: Any) -> list[Mapping[str, Any]]:
    if not isinstance(columns, list) or not columns or len(columns) > _LIST:
        raise StudyManifestError(f"result.columns must list 1 to {_LIST} columns")
    names: set[str] = set()
    out = []
    for i, raw in enumerate(columns):
        c = _fields(raw, _COLUMN, f"result.columns[{i}]", optional=("nullable", "scale"))
        name = _match(c["name"], _NAME, f"result.columns[{i}].name", "a column name")
        if name in names:
            raise StudyManifestError(f"result.columns: {name} is listed twice")
        names.add(name)
        if c["type"] not in COLUMN_TYPES:
            raise StudyManifestError(f"result.columns[{i}].type must be one of {', '.join(COLUMN_TYPES)}")
        if "nullable" in c and not isinstance(c["nullable"], bool):
            raise StudyManifestError(f"result.columns[{i}].nullable must be true or false")
        if "scale" in c and (
            c["type"] != "number" or not isinstance(c["scale"], int) or not 0 <= c["scale"] <= 12
        ):
            raise StudyManifestError(
                f"result.columns[{i}].scale is for a number column: 0 to 12 decimal places"
            )
        out.append(c)
    return out


def _check_cell(value: Any, column: Mapping[str, Any], where: str) -> None:
    name, kind = column["name"], column["type"]
    if value is None:
        if not column.get("nullable", False):
            raise StudyManifestError(f"{where}: {name} has no value: give one, or mark the column nullable")
        return
    ok = {
        "text": isinstance(value, str) and len(value) <= 10 * _SHORT,
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "date": isinstance(value, str) and bool(_DATE.match(value)),
        "number": isinstance(value, str) and bool(m := _DECIMAL.match(value)),
    }[kind]
    if not ok:
        what = (
            "an exact decimal written as text (never a float)"
            if kind == "number"
            else f"{'an' if kind == 'integer' else 'a'} {kind}"
        )
        raise StudyManifestError(f"{where}: {name} must be {what}")
    if kind == "number" and "scale" in column:
        places = len(m.group(3) or "") if (m := _DECIMAL.match(value)) else 0
        if places != column["scale"]:
            raise StudyManifestError(f"{where}: {name} must have exactly {column['scale']} decimal places")


def _key_of(row: Sequence[Any], keys: Sequence[int]) -> tuple[Any, ...]:
    return tuple(row[k] for k in keys)


def _result_hash(result: Mapping[str, Any]) -> str:
    body = {k: result[k] for k in _RESULT if k != "output_sha256"}
    return hashlib.sha256(canonical(body)).hexdigest()


def _check_rows(rows: list[Any], columns: Sequence[Mapping[str, Any]], keys: Sequence[int]) -> None:
    seen: set[tuple[Any, ...]] = set()
    previous: tuple[Any, ...] | None = None
    for i, row in enumerate(rows):
        where = f"result.rows[{i}]"
        if not isinstance(row, list) or len(row) != len(columns):
            raise StudyManifestError(f"{where} must have one value per column ({len(columns)})")
        for value, column in zip(row, columns, strict=True):
            _check_cell(value, column, where)
        key = _key_of(row, keys)
        if key in seen:
            raise StudyManifestError(f"{where}: the row for {list(key)} is there twice")
        if previous is not None and key < previous:
            raise StudyManifestError(f"{where}: rows must be in key order (assemble_result puts them so)")
        seen.add(key)
        previous = key


def _check_result(obj: Any, inputs: Sequence[Mapping[str, Any]]) -> None:
    r = _fields(obj, _RESULT, "result")
    columns = _check_columns(r["columns"])
    names = [c["name"] for c in columns]
    keys = r["row_keys"]
    if (
        not isinstance(keys, list)
        or not keys
        or any(k not in names for k in keys)
        or len(set(keys)) != len(keys)
    ):
        raise StudyManifestError("result.row_keys must name one or more of the result's columns, each once")
    for k in keys:
        if columns[names.index(k)].get("nullable", False):
            raise StudyManifestError(f"result.row_keys: {k} is a row key: set its column's nullable to false")
    count = r["row_count"]
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise StudyManifestError("result.row_count must be a whole number, 0 or more")
    caveats = r["caveats"]
    if not isinstance(caveats, list) or len(caveats) > _LIST:
        raise StudyManifestError(f"result.caveats must be a list of at most {_LIST} notes")
    for i, c in enumerate(caveats):
        _text(c, f"result.caveats[{i}]", 2 * _SHORT)
    _match(r["output_sha256"], _SHA256, "result.output_sha256", "64 lower-case hex characters")
    restricted = [x["source_id"] for x in inputs if not x["redistribution"]]
    rows = r["rows"]
    if rows is None:
        if restricted:
            return  # rows kept out for a restricted input: the count and hash stand for them
        raise StudyManifestError(
            "result.rows is null, but every input allows redistribution, so the rows belong in the manifest: put "
            "them back (assemble_result builds them from the answer's pages)"
        )
    if restricted:
        raise StudyManifestError(
            f"result.rows: {', '.join(restricted)} doesn't allow redistribution, so the manifest carries no rows, "
            "only their count and hash; set rows to null"
        )
    if not isinstance(rows, list):
        raise StudyManifestError("result.rows must be a list of rows, or null")
    if len(rows) != count:
        raise StudyManifestError(f"result.rows has {len(rows)} rows, but result.row_count says {count}")
    _check_rows(rows, columns, [names.index(k) for k in keys])
    if _result_hash(r) != r["output_sha256"]:
        raise StudyManifestError(
            "result.output_sha256: the output hash doesn't match the rows, so the result changed after it was made. "
            "Rebuild the result from the answer's pages with assemble_result"
        )


def load(doc: Mapping[str, Any]) -> dict[str, Any]:
    """A checked copy of a manifest, or StudyManifestError naming the first field that doesn't meet the schema."""
    top = _fields(doc, _TOP, "the manifest", optional=_TOP_OPTIONAL)
    _check_version(top)
    if "revision_of" in top:
        _match(top["revision_of"], _DIGEST, "revision_of", "the digest of the manifest it revises (sha256:…)")
    _check_protocol(top["protocol"])
    _check_steps(top["steps"])
    inputs = _check_inputs(top["inputs"])
    _check_result(top["result"], inputs)
    return copy.deepcopy(dict(top))


def dumps(manifest: Mapping[str, Any]) -> bytes:
    """A manifest's canonical bytes, after checking it."""
    return canonical(load(manifest))


def loads(data: bytes) -> dict[str, Any]:
    """A manifest read from its bytes and checked."""
    try:
        doc = json.loads(data)
    except (ValueError, UnicodeDecodeError) as e:
        raise StudyManifestError("this isn't a study manifest: it isn't JSON") from e
    return load(doc)


def digest(manifest: Mapping[str, Any]) -> str:
    """The manifest's identity: sha256 of its canonical bytes."""
    return "sha256:" + hashlib.sha256(dumps(manifest)).hexdigest()


def assemble_result(
    *,
    columns: Sequence[Mapping[str, Any]],
    row_keys: Sequence[str],
    pages: Sequence[Sequence[Sequence[Any]]],
    row_count: int,
    caveats: Sequence[str] = (),
) -> dict[str, Any]:
    """A study's result from the pages of an answer, in any page size or order: its rows in key order, checked
    against the answer's own row count (a missing page is refused, never a shorter result) and for repeated keys
    (a duplicated page is refused), with its output hash."""
    cols = _check_columns([dict(c) for c in columns])
    names = [c["name"] for c in cols]
    if not row_keys or any(k not in names for k in row_keys) or len(set(row_keys)) != len(row_keys):
        raise StudyManifestError("row_keys must name one or more of the result's columns, each once")
    for k in row_keys:
        if cols[names.index(k)].get("nullable", False):
            raise StudyManifestError(f"row_keys: {k} is a row key: set its column's nullable to false")
    keys = [names.index(k) for k in row_keys]
    rows = [list(r) for page in pages for r in page]
    seen: set[tuple[Any, ...]] = set()
    for i, r in enumerate(rows):
        if len(r) != len(cols):
            raise StudyManifestError(f"row {i + 1} has {len(r)} values, but there are {len(cols)} columns")
        for value, column in zip(r, cols, strict=True):  # every cell typed before any key is compared
            _check_cell(value, column, f"row {i + 1}")
        key = _key_of(r, keys)
        if key in seen:
            raise StudyManifestError(
                f"the row for {list(key)} came twice: a page was read twice. Read the answer's pages again, each once"
            )
        seen.add(key)
    if len(rows) != row_count:
        raise StudyManifestError(
            f"the pages hold {len(rows)} rows, but the answer has {row_count}: a page is missing. Read every page "
            "of the answer again"
        )
    rows.sort(key=lambda r: _key_of(r, keys))
    result: dict[str, Any] = {
        "columns": [dict(c) for c in cols],
        "row_keys": list(row_keys),
        "row_count": row_count,
        "rows": rows,
        "caveats": list(caveats),
    }
    result["output_sha256"] = _result_hash(result)
    _check_result(result, [])
    return result


def step_problems(manifest: Mapping[str, Any], registered: Mapping[str, set[str]]) -> list[str]:
    """Each step's tool and arguments against the tools a server registers (name -> its argument names): a tool
    it doesn't have, or an argument that tool doesn't take, in plain words. Empty when every step fits."""
    out: list[str] = []
    for step in load(manifest)["steps"]:
        tool = step["tool"]
        if tool not in registered:
            out.append(f"this server has no tool {tool}")
            continue
        out += [f"{tool} has no argument {a!r}" for a in step["arguments"] if a not in registered[tool]]
    return out


# Replay and verification (#905, second slice). Why a replay differs from the recorded study, each reason a code
# for programs and a plain sentence for the physician; the sentences never carry a code or a source id.
REPLAY_FINDINGS = (
    "source_not_read",  # a recorded source the replay didn't read: the study can't be checked
    "release_missing",  # a recorded copy can't be read any more: the study can't be checked, never silently replaced
    "source_added",  # a source the replay read that the recorded study didn't
    "source_changed",  # a source was read from another copy than the one recorded
    "definitions_changed",  # how a source's figures are read changed (contract or semantic version)
    "population_changed",  # the protocol's population or inclusion criteria, or the places or subgroup asked, changed
    "analysis_changed",  # the steps, the app or its dependencies changed
    "formatting_only",  # the table's layout or notes changed, its numbers didn't
    "values_changed",  # the numbers changed, with one of the reasons above
    "values_changed_same_inputs",  # the numbers changed though nothing above did: a file may have been changed
    "rows_not_compared",  # the tables differ but their rows can't be compared one by one (kept out, or other columns)
)
# The verdicts: the same table and inputs; the same table, but something it was made from changed; a different
# table; or not checkable (a recorded source not read, or its copy gone).
REPLAY_VERDICTS = ("same", "same_table", "different", "cannot_check")
_SAME = "The replay gives exactly the recorded table."
_SAME_NUMBERS = "The numbers are the same as in the recorded table."
_EXAMPLES = 3  # rows named as examples of a change, so the sentence stays short


def _finding(code: str, detail: str, source_id: str | None = None) -> dict[str, str]:
    out = {"code": code, "detail": detail}
    if source_id is not None:
        out["source_id"] = source_id
    return out


def _age(a: str, b: str) -> str:
    """Whether copy b was fetched after copy a, as words: "a newer", "an older" or "a different"."""
    from datetime import datetime

    try:
        ta = datetime.fromisoformat(a.replace("Z", "+00:00"))
        tb = datetime.fromisoformat(b.replace("Z", "+00:00"))
    except ValueError:
        return "a different"
    return "a newer" if tb > ta else "an older" if tb < ta else "a different"


def _plain_column(name: str) -> str:
    return name.replace("_", " ")


def _cell(value: Any) -> str:
    return "no figure" if value is None else str(value)


def _by_name(result: Mapping[str, Any]) -> tuple[list[str], dict[tuple[Any, ...], dict[str, Any]]]:
    """A result's rows keyed by their key values (in the order of the sorted key names), each as name -> value."""
    names = [c["name"] for c in result["columns"]]
    keys = sorted(result["row_keys"])
    rows = {}
    for r in result["rows"]:
        row = dict(zip(names, r, strict=True))
        rows[tuple(row[k] for k in keys)] = row
    return keys, rows


def _row_changes(a: Mapping[str, Any], b: Mapping[str, Any]) -> tuple[list[str], list[str]] | None:
    """How the rows differ, as (counts, examples) in plain words, matched by column name so a reorder is no change;
    None when they can't be compared row by row (rows kept out, or other columns or keys)."""
    if a["rows"] is None or b["rows"] is None:
        return None
    if {c["name"] for c in a["columns"]} != {c["name"] for c in b["columns"]}:
        return None
    if set(a["row_keys"]) != set(b["row_keys"]):
        return None
    keys, ra = _by_name(a)
    _, rb = _by_name(b)
    added = [k for k in rb if k not in ra]
    removed = [k for k in ra if k not in rb]
    changed = [k for k in ra if k in rb and ra[k] != rb[k]]

    def n(count: int, what: str) -> str:
        return f"{count} row{'' if count == 1 else 's'} {what}"

    counts = [n(len(x), w) for x, w in ((changed, "changed"), (added, "added"), (removed, "removed")) if x]
    examples = []
    for k in changed[:_EXAMPLES]:
        diffs = [
            f"{_plain_column(c)} {_cell(ra[k][c])} → {_cell(rb[k][c])}" for c in ra[k] if ra[k][c] != rb[k][c]
        ]
        examples.append(f"{', '.join(str(x) for x in k)}: {'; '.join(diffs)}")
    examples += [
        f"{', '.join(str(x) for x in k)} (added)" for k in added[: max(0, _EXAMPLES - len(examples))]
    ]
    examples += [
        f"{', '.join(str(x) for x in k)} (removed)" for k in removed[: max(0, _EXAMPLES - len(examples))]
    ]
    return counts, examples


# What sets the population a study's figures describe: the protocol's own fields, and the step arguments that pick
# the places or the subgroup, each with the words a physician reads. A period (years, weeks) is not a population.
_POPULATION_PROTOCOL = ("population", "inclusion")
_POPULATION_ARGUMENTS = {
    "locations": "the places",
    "location": "the main place",
    "other_location": "the place compared against",
    "sex": "the sex subgroup",
    "age_group": "the age group",
    "race_ethnicity": "the race and ethnicity subgroup",
    "group_by": "how the groups are split",
    "group": "the first group",
    "other_group": "the group compared against",
}


def _same_meaning(value: Any) -> Any:
    """A value as compared for a population: a list as a set (the same places in another order are the same
    places), text without case or extra spaces (Michigan and michigan are one place)."""
    if isinstance(value, list):
        return frozenset(_same_meaning(v) for v in value)
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    return value


def _population_changes(a: Mapping[str, Any], b: Mapping[str, Any]) -> tuple[list[str], list[str], bool]:
    """What changed the study population, and whether the steps changed in any other way, as (protocol fields,
    step arguments, other). Each population argument is compared over all the steps together, as the set of values
    asked, so swapped or added steps that ask about the same places and groups are no population change, and a
    changed place is named even when the steps changed too."""
    protocol = [
        k
        for k in _POPULATION_PROTOCOL
        if _same_meaning(a["protocol"].get(k)) != _same_meaning(b["protocol"].get(k))
    ]

    def asked(steps: Sequence[Mapping[str, Any]], k: str) -> frozenset[Any]:
        return frozenset(_same_meaning(x["arguments"][k]) for x in steps if k in x["arguments"])

    def rest(steps: Sequence[Mapping[str, Any]]) -> list[Any]:
        return [
            (x["tool"], {k: v for k, v in x["arguments"].items() if k not in _POPULATION_ARGUMENTS})
            for x in steps
        ]

    sa, sb = a["steps"], b["steps"]
    arguments = [k for k in _POPULATION_ARGUMENTS if asked(sa, k) != asked(sb, k)]

    def meant(steps: Sequence[Mapping[str, Any]]) -> list[Any]:
        return [(x["tool"], {k: _same_meaning(v) for k, v in x["arguments"].items()}) for x in steps]

    # Steps that only ask in another order are still a change of steps; the same steps in another case are not.
    other = rest(sa) != rest(sb) or (not arguments and meant(sa) != meant(sb))
    return protocol, arguments, other


def _and(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _namer(inputs: Sequence[Mapping[str, Any]], names: Mapping[str, str]) -> dict[str, str]:
    """Each source's plain name: the caller's, else its publisher, told apart when two share one ("Centers for
    Disease Control and Prevention (the study's source 2 of 3)"); never its id."""
    out: dict[str, str] = {}
    publishers = [x["publisher"] for x in inputs]
    for i, x in enumerate(inputs):
        if x["source_id"] in names:
            out[x["source_id"]] = names[x["source_id"]]
        elif publishers.count(x["publisher"]) > 1:
            out[x["source_id"]] = f"{x['publisher']} (the study's source {i + 1} of {len(inputs)})"
        else:
            out[x["source_id"]] = x["publisher"]
    return out


def verify(
    recorded: Mapping[str, Any], replayed: Mapping[str, Any], *, names: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """A replay checked against the recorded study: `verdict` (REPLAY_VERDICTS), `findings` (each a REPLAY_FINDINGS
    code with its detail, for programs) and `said` (the same in plain sentences a physician can read: sources by
    their plain names, from `names`, else their publisher; never a code or an id). Each sentence claims only what
    was compared.

    A recorded source the replay didn't read, or whose recorded copy can't be read any more, is reported and nothing
    else is compared: the replay can't check the study, and a newer copy is never used in its place."""
    a, b = load(recorded), load(replayed)
    ia = {x["source_id"]: x for x in a["inputs"]}
    ib = {x["source_id"]: x for x in b["inputs"]}
    called = _namer([*a["inputs"], *(y for sid, y in ib.items() if sid not in ia)], dict(names or {}))
    findings: list[dict[str, str]] = []
    said: list[str] = []
    for sid in ia:
        y = ib.get(sid)
        if y is None:
            findings.append(
                _finding("source_not_read", "the recorded source is not among the replay's inputs", sid)
            )
            said.append(
                f"The replay didn't read {called[sid]}, which the recorded study used, so this table can't be "
                "checked against the recorded one. Check the replay's steps."
            )
        elif y["replay"] == "unavailable":
            findings.append(
                _finding("release_missing", "the recorded copy could not be read in the replay", sid)
            )
            said.append(
                f"The copy of {called[sid]} that the study recorded can't be read any more (its release is gone, or "
                "the paging pin that read it expired), so this table can't be checked against the recorded one; a "
                "newer copy was not used in its place. To use the current copy, rerun the study and save it as a "
                "new revision; the recorded study stays as it was."
            )
    if findings:
        return {"verdict": "cannot_check", "findings": findings, "said": said}
    for sid in ib:
        if sid not in ia:
            findings.append(_finding("source_added", "a source not among the recorded inputs", sid))
            said.append(f"The replay also read {called[sid]}, which the recorded study didn't.")
    identity = ("snapshot_id", "release_ref", "release_commit", "raw_sha256", "retrieved_at")
    for sid, x in ia.items():
        y = ib[sid]
        if any(x.get(k) != y.get(k) for k in identity):
            age = _age(x["retrieved_at"], y["retrieved_at"])
            findings.append(
                _finding("source_changed", f"{age.split()[-1]} copy: {y.get('snapshot_id')}", sid)
            )
            said.append(
                f"{called[sid]} was read from {age} copy"
                + (
                    f" (fetched {y['retrieved_at'][:10]} instead of {x['retrieved_at'][:10]})."
                    if age != "a different"
                    else "."
                )
            )
    for sid, x in ia.items():
        y = ib[sid]
        if (x["contract_version"], x.get("semantic_version")) != (
            y["contract_version"],
            y.get("semantic_version"),
        ):
            findings.append(
                _finding(
                    "definitions_changed", f"contract {x['contract_version']} → {y['contract_version']}", sid
                )
            )
            said.append(
                f"Since the study was recorded, {called[sid]}'s definitions (how its figures are read) were updated, "
                "so a difference can come from that."
            )
    protocol, arguments, steps_changed = _population_changes(a, b)
    if protocol or arguments:
        findings.append(_finding("population_changed", "; ".join([*protocol, *arguments])))
    if arguments:
        said.append(
            "The replay asked about a different population than the recorded study "
            f"({_and([_POPULATION_ARGUMENTS[k] for k in arguments])} changed), so a difference can come from that."
        )
    if protocol:
        what = _and(["its population" if k == "population" else "its inclusion criteria" for k in protocol])
        said.append(
            f"The replay's protocol describes {what} differently from the recorded study's, so it may be about a "
            "different population, and a difference can come from that."
        )
    software = {(x["app_revision"], x["dependency_ref"]) for x in a["inputs"]} != {
        (y["app_revision"], y["dependency_ref"]) for y in b["inputs"]
    }
    if steps_changed or software:
        findings.append(
            _finding("analysis_changed", "steps changed" if steps_changed else "app or dependencies changed")
        )
        said.append(
            "The replay ran a different version of the analysis (its steps or the software changed), so a "
            "difference can come from that."
        )
    ra, rb = a["result"], b["result"]
    if ra["output_sha256"] == rb["output_sha256"]:
        if not findings:
            return {"verdict": "same", "findings": [], "said": [_SAME]}
        return {"verdict": "same_table", "findings": findings, "said": [*said, _SAME_NUMBERS]}
    explained = bool(findings)
    rows = _row_changes(ra, rb)
    if rows is None:
        kept_out = ra["rows"] is None or rb["rows"] is None
        counts = (
            f" ({ra['row_count']} rows then, {rb['row_count']} now)"
            if ra["row_count"] != rb["row_count"]
            else ""
        )
        findings.append(
            _finding("rows_not_compared", "rows kept out" if kept_out else "columns or keys differ")
        )
        said.append(
            "The table differs from the recorded one. Its rows aren't kept in the study (the source's licence "
            f"doesn't allow it), so only their number{counts} and a fingerprint could be compared."
            if kept_out
            else "The table's columns differ from the recorded one, so its rows can't be compared one by one."
        )
    elif not rows[0]:
        findings.append(_finding("formatting_only", "same rows; columns or caveats differ"))
        said.append("Only the layout or notes of the table changed; the numbers are the same.")
    elif explained:
        findings.append(_finding("values_changed", "; ".join(rows[0])))
        said.append(
            f"The numbers changed: {', '.join(rows[0])}"
            + (f" (for example {'; '.join(rows[1])})." if rows[1] else ".")
        )
    else:
        findings.append(_finding("values_changed_same_inputs", "; ".join(rows[0])))
        said.append(
            "The same copy of the data, read the same way, gave different numbers, which shouldn't happen, so one of "
            "the two study files may have been changed after it was made. Compare each with the copy you saved or "
            "were sent, or ask the person who shared it."
        )
    return {"verdict": "different", "findings": findings, "said": said}


def new_revision(original: Mapping[str, Any], replayed: Mapping[str, Any]) -> dict[str, Any]:
    """A refreshed study as a new revision: the replay, pointing to the original's digest. The original is never
    changed, so both stay citable."""
    revised = copy.deepcopy(dict(load(replayed)))
    revised["schema_version"] = SCHEMA_VERSION
    revised["revision_of"] = digest(original)
    return load(revised)


# How an older manifest is brought to SCHEMA_VERSION: each (major, minor) version names the next and the step that
# gets there; a patch version migrates as its minor version does. A step never changes the study (protocol, steps,
# inputs, result): it only fills in what the newer version adds. A new minor version adds its step here in the same
# change; a new major version adds a step from the previous major's last version (for 1.0.0, from the last 0.x).
def _to_0_2_0(doc: dict[str, Any]) -> dict[str, Any]:
    return doc  # 0.2.0 only added the optional revision_of: nothing to fill in


_MIGRATIONS: dict[tuple[int, int], tuple[str, Any]] = {(0, 1): ("0.2.0", _to_0_2_0)}


def _parts(version: str) -> tuple[int, int, int]:
    major, minor, patch = (int(x) for x in version.split("."))
    return major, minor, patch


def migrate(doc: Mapping[str, Any]) -> dict[str, Any]:
    """A checked copy of a manifest at SCHEMA_VERSION, brought there one step at a time without changing the study;
    the manifest given is never changed. A manifest newer than this server reads, or older than it can bring up to
    date, is refused in plain words with what to do."""
    if not isinstance(doc, Mapping):
        raise StudyManifestError("the manifest must be an object: a study manifest is a JSON object")
    out = copy.deepcopy(dict(doc))
    _check_version(out)
    version = out["schema_version"]
    if _parts(version) > _parts(SCHEMA_VERSION):
        raise StudyManifestError(
            f"this manifest uses schema version {version}, newer than this server reads ({SCHEMA_VERSION}); "
            "read it with a newer version of the server"
        )
    while _parts(version)[:2] != _parts(SCHEMA_VERSION)[:2]:
        if _parts(version)[:2] not in _MIGRATIONS:
            raise StudyManifestError(
                f"schema version {version} is older than this server can bring up to date ({SCHEMA_VERSION}); "
                "read the manifest with an earlier version of the server"
            )
        version, step = _MIGRATIONS[_parts(version)[:2]]
        out = step(out)
    out["schema_version"] = SCHEMA_VERSION
    return load(out)
