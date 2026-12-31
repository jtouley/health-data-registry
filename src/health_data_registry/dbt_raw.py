"""The dbt-duckdb plugin that hands dbt each stored source's pinned full load (transform/profiles.yml).

Each staging model reads `source('raw', <id>)`. When dbt builds, this plugin resolves that source to one file, kept
at raw_records/<id>/<snapshot id>.ndjson. With a build pin (HDR_BUILD_PIN, written by `pin-build` before dbt runs;
build_manifest.py), it reads only the load the pin names. It copies that file once into a private folder of its
own, hashing the bytes as it copies them, refuses a copy whose sha256 differs from the pinned one, and points dbt
at the copy: dbt never resolves LATEST, and the bytes dbt reads are the bytes that were hashed, so what a build read
is exactly what its build manifest says. The run's build id (DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID, which dbt writes
into its run record) must be the pin's, or the plugin refuses to run; the release gate holds a run record that
names no build id or another one. Without a pin (a quick local run), it reads the load the dataset's LATEST pointer
names (datasets/<id>/LATEST, the pointer the MCP server reads too), with a warning that such a run can't be
released. Every field comes as published text. Every row also carries its snapshot
id and the sha256 of the raw bytes it was parsed from (hard rule 8), so marts and metrics built on staging can
name their source. Older loads are never read.

Each source is loaded once per dbt run. dbt-duckdb asks the plugin for a source again every time it compiles a
model or test whose SQL has `source(...)`, so this module wraps its `LocalEnvironment.load_source` (load_once): the
first caller loads, others wait for it, and later ones use the table it made. The record of what is loaded is in
this process's plugin, never in the database file, so another run loads again; a load that raised isn't recorded.

The control_plane sources are the owner-decision exports (decisions.py, ADR 0017): `source('control_plane',
'owner_decisions')` reads the export every other reader reads (decisions.export_dir beside the registry, or under
HDR_CONTROL_PLANE), with the same checks the server runs, and with a pin only when its sha256 is the pinned one (decisions.validate_export: the sha256 its manifest names,
the numbering, the count and every rule, with contracts/_change_classes.yaml). An export that fails stops the build,
since a decision dbt can't vouch for is never read. dbt then reads the rows it checked, not the file again: the
parsed events go into the SQL as literals, so the file can't change between the check and the read. Every row
carries the manifest's sha256 as _export_sha256.

Unlike a publisher's raw source (hard rule 15: text as sent, typed in staging), this source arrives typed: it is
the project's own record, checked field by field in Python before dbt sees it, so it skips staging. Its types are
the physicalType its ODCS contract (contracts/control_plane/owner_decisions.odcs.yaml) declares for each field.

The private_raw sources are the private-tier sources (catalog `private_store: rows`, e.g. the conference abstract
indexes): `source('private_raw', <id>)` reads the source's own private store on this machine
(private.py: lake/private/<id>/<partition>.jsonl), never the public lake or the hub. Only partitions whose manifest
says they were read in full are read (private.complete_partitions). With a build pin, only the partitions the pin
names (`pin-build --private-tier`), each copied and hashed as for a raw source and refused when its sha256 is not
the pinned one; a pin made without --private-tier names none of them, so the source fails. Without a pin, each
complete partition is checked against the sha256 its own manifest records and the build stops when one differs.
A source whose catalog entry names infection_tags is read from a copy holding only the rows the tools serve
(served_files). Each row carries the store's version ('private-' and a digest of the partitions read) as its
snapshot id and its partition file's sha256. A store this machine doesn't hold is empty, with a warning. dbt_project.yml's
private_tier var (off by default) enables every model that reads these sources, so a build that leaves it off
never reads a private row; the release gate holds any build run with --vars, so a private-tier build is never
released.

A live-only source (meta.live_only, read live and never stored: ADR 0009) is read only from a load that is a
synthetic fixture by every marker (build_manifest.is_synthetic_fixture), with a pin or without one; any other load
of it fails the build, so the check sits on the read as well as on `pin-build` and the release gate.

When the lake has no load dbt can read, the source is empty and a plain warning says why and what to run, so
`dbt build` still builds every other model. That happens when the source was never refreshed, when LATEST names a
partial sample (only full loads are kept for dbt), or when the load predates kept records.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb
from dbt.adapters.duckdb.environments.local import LocalEnvironment
from dbt.adapters.duckdb.plugins import BasePlugin
from dbt.adapters.duckdb.utils import SourceConfig
from dbt_common.invocation import get_invocation_id

from health_data_registry.build_manifest import (
    BUILD_ID_ENV,
    SNAPSHOT_ID,
    BuildManifestError,
    build_id_of,
    is_synthetic_fixture,
    read_pin,
    records_path,
)
from health_data_registry.registry import load_yaml
from health_data_registry.sql_quoting import quote_ident as _q
from health_data_registry.store import Manifest, latest_snapshot, sha256_file, snapshot_dir

if TYPE_CHECKING:
    from health_data_registry.registry import CatalogEntry

# The provenance columns on every raw and staging row, after the publisher's fields.
SNAPSHOT_COLUMN = "_snapshot_id"
SHA256_COLUMN = "_raw_sha256"
PROVENANCE = (SNAPSHOT_COLUMN, SHA256_COLUMN)


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def empty_sql(fields: Sequence[str]) -> str:
    """No rows, with every raw field and provenance column as text."""
    cols = ", ".join(f"CAST(NULL AS VARCHAR) AS {_q(f)}" for f in [*fields, *PROVENANCE])
    return f"SELECT {cols} WHERE false"


class LiveOnlyLoadRefused(RuntimeError):
    """A live-only source's load in the lake is not a synthetic fixture: dbt never reads a restricted source."""


def refuse_unless_synthetic(
    lake: Path, dataset_id: str, snapshot_id: str, manifest: Manifest | None = None
) -> None:
    """Raise LiveOnlyLoadRefused unless the load of a live-only source that dbt is about to read is a synthetic
    fixture by every marker (build_manifest.is_synthetic_fixture). A live-only source is read live and never
    stored (ADR 0009, hard rule 10), so a lake holds one only as CI's synthetic fixture; `pin-build` and the
    release gate refuse any other load, and this refuses it on the read as well, pin or no pin."""
    if manifest is None:
        try:
            manifest = Manifest.read(snapshot_dir(lake, dataset_id, snapshot_id) / "manifest.json")
        except (OSError, ValueError, TypeError) as e:
            raise LiveOnlyLoadRefused(
                f"{dataset_id} is read live and never stored, and the manifest of its load {snapshot_id} can't be "
                f"read ({e}), so nothing shows it is a synthetic fixture; the build fails without reading it"
            ) from e
    if manifest.snapshot_id != snapshot_id or not is_synthetic_fixture(manifest):
        raise LiveOnlyLoadRefused(
            f"{dataset_id} is read live and never stored (ADR 0009), but the lake holds a load of it "
            f"({snapshot_id}) that is not a synthetic fixture, so dbt does not read it and the build fails. Delete "
            "that load; only CI's fixture lake holds one."
        )


def load_sql(
    lake: Path, dataset_id: str, fields: Sequence[str], *, live_only: bool
) -> tuple[str, str | None]:
    """The SQL that reads the load LATEST names, and a plain warning when there is none to read. A live-only
    source's load is read only when it is a synthetic fixture (refuse_unless_synthetic)."""
    model = f"stg_{dataset_id}"
    try:
        found = latest_snapshot(lake, dataset_id)
    except (OSError, ValueError) as e:
        return empty_sql(fields), (
            f"{dataset_id}: the lake's LATEST pointer or its snapshot can't be read ({e}), so {model} is empty. "
            f"Run `health-data-registry refresh {dataset_id}` to rebuild it."
        )
    if found is None:
        return empty_sql(fields), (
            f"{dataset_id} has no load in the lake at {lake} yet, so {model} is empty. "
            f"Run `health-data-registry refresh {dataset_id}` to fill it."
        )
    manifest = found[1]
    sid = manifest.snapshot_id
    if live_only:
        refuse_unless_synthetic(lake, dataset_id, sid, manifest)
    if manifest.partial:
        return empty_sql(fields), (
            f"{dataset_id}: LATEST names {sid}, a partial sample, and dbt reads only full loads, so {model} is "
            f"empty. Run `health-data-registry refresh {dataset_id}` without --max-rows to fill it."
        )
    path = lake / "raw_records" / dataset_id / f"{sid}.ndjson"
    if not path.is_file():
        return empty_sql(fields), (
            f"{dataset_id}: LATEST names {sid}, whose records were not kept for dbt, so {model} is empty. "
            f"Run `health-data-registry refresh {dataset_id}` to keep them."
        )
    return read_sql(path, sid, manifest.raw_sha256, fields), None


def read_sql(path: Path, snapshot_id: str, raw_sha256: Sequence[str], fields: Sequence[str]) -> str:
    """Every field of one records file as text, with its snapshot id and raw sha256s on each row."""
    columns = "{" + ", ".join(f"{_lit(f)}: 'VARCHAR'" for f in fields) + "}"
    select = ", ".join([*(_q(f) for f in fields), f"{_lit(snapshot_id)} AS {_q(SNAPSHOT_COLUMN)}"])
    sha = " ".join(raw_sha256)
    return (
        f"SELECT {select}, {_lit(sha)} AS {_q(SHA256_COLUMN)} "  # noqa: S608 - quoted identifiers and literals
        f"FROM read_json({_lit(str(path))}, format='newline_delimited', columns={columns})"
    )


class PinnedLoadRefused(RuntimeError):
    """The pinned load is missing or no longer has the bytes the build pinned; dbt fails the source."""


def copy_hashed(src: Path, dst: Path) -> str:
    """Copy `src` to `dst`, hashing the bytes as they are written; the sha256 of exactly what `dst` holds."""
    h = hashlib.sha256()
    with src.open("rb") as fin, dst.open("wb") as fout:
        for block in iter(lambda: fin.read(1 << 20), b""):
            h.update(block)
            fout.write(block)
    return h.hexdigest()


def pinned_sql(
    lake: Path,
    dataset_id: str,
    fields: Sequence[str],
    inputs: dict[str, Any],
    *,
    copies: Path,
    live_only: bool,
) -> tuple[str, str | None]:
    """The SQL that reads the load the build pin names, from a private copy in `copies` whose sha256 was checked
    as it was written (so nothing can change between the check and dbt's read); a plain warning when the pin names
    none. Raises PinnedLoadRefused when the source isn't pinned or its file is gone or changed, and
    LiveOnlyLoadRefused when a live-only source's pinned load is not a synthetic fixture."""
    model = f"stg_{dataset_id}"
    entry = inputs.get(dataset_id)
    if not isinstance(entry, dict):
        raise PinnedLoadRefused(
            f"{dataset_id} is not in the build's pin, so {model} was not built; run `health-data-registry "
            "pin-build` again before dbt"
        )
    sid, records = entry.get("snapshot_id"), entry.get("records")
    if records is None:
        what = f"snapshot {sid}, which has no full load kept for dbt" if sid else "no load"
        return empty_sql(fields), (
            f"{dataset_id}: the build's pin names {what}, so {model} is empty. Run `health-data-registry refresh "
            f"{dataset_id}` (without --max-rows), then pin the build again."
        )
    if not (isinstance(sid, str) and SNAPSHOT_ID.fullmatch(sid)):
        raise PinnedLoadRefused(f"{dataset_id}: the build's pin names {sid!r}, which is not a snapshot id")
    if live_only:  # the pin was checked when it was made; this checks the load again as it is read
        refuse_unless_synthetic(lake, dataset_id, sid)
    rel = records_path(dataset_id, sid)
    copy = copies / f"{dataset_id}.{sid}.ndjson"
    try:
        got = copy_hashed(lake / rel, copy)
    except OSError:
        got = None
    if got != records.get("sha256"):
        copy.unlink(missing_ok=True)
        raise PinnedLoadRefused(
            f"{rel} is missing or no longer holds the bytes the build pinned (snapshot {sid}), so nothing was "
            "read and the build fails. Restore the file from the private raw archive, or pin the build again."
        )
    return read_sql(copy, sid, entry.get("raw_sha256") or [], fields), None


PRIVATE_SCHEMA = "private_raw"
FILE_COLUMN = "_hdr_partition_file"  # the file a row was read from; read only to name its sha256


def private_read_sql(
    files: Sequence[tuple[Path, str]],
    version: str,
    fields: Sequence[str],
    stored_as: Mapping[str, str] | None = None,
) -> str:
    """Every field of a private store's partition files as text, with the store's version as each row's snapshot
    id and each row's own partition file's sha256. A store writes each row under its contract's column names
    (private.write_rows), so each field is read from the column ``stored_as`` names for it (the transform_gen raw
    source's meta), and handed on under the field's own name, as staging reads it; a field it doesn't name is
    stored under its own name."""
    stored = {f: str((stored_as or {}).get(f, f)) for f in fields}
    names = list(dict.fromkeys(stored.values()))
    columns = "{" + ", ".join(f"{_lit(n)}: 'VARCHAR'" for n in names) + "}"
    paths = "[" + ", ".join(_lit(str(p)) for p, _s in files) + "]"
    by_file = " ".join(f"WHEN {_lit(str(p))} THEN {_lit(sha)}" for p, sha in files)
    read = [_q(f) if stored[f] == f else f"{_q(stored[f])} AS {_q(f)}" for f in fields]
    select = ", ".join([*read, f"{_lit(version)} AS {_q(SNAPSHOT_COLUMN)}"])
    # Built from quoted identifiers and literals only, as read_sql's.
    parts = (
        "SELECT",
        f"{select},",
        f"CASE {_q(FILE_COLUMN)} {by_file} END AS {_q(SHA256_COLUMN)}",
        "FROM",
        f"read_json({paths}, format='newline_delimited', columns={columns}, filename={_lit(FILE_COLUMN)})",
    )
    return " ".join(parts)


def served_files(entry: CatalogEntry, files: list[tuple[Path, str]], copies: Path) -> list[tuple[Path, str]]:
    """The partition files dbt reads for one private-tier source: the store's own, or, for a source served by
    infection tag, copies in `copies` holding only the rows served (private.served_rows, the rule the tools read
    by). Each keeps its partition's sha256, which names the stored bytes the rows came from."""
    from health_data_registry import private

    if entry.infection_tags is None:
        return files
    out = []
    for path, sha in files:
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != sha:
            raise PinnedLoadRefused(
                f"{entry.id}: {path.name} in its private store changed while it was read, so nothing was read and "
                "the build fails. Run it again."
            )
        rows = private.served_rows(entry, private._records(body))
        copy = copies / f"served.{entry.id}.{path.name}"
        copy.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        out.append((copy, sha))
    return out


def private_load_sql(
    lake: Path,
    dataset_id: str,
    fields: Sequence[str],
    stored_as: Mapping[str, str] | None = None,
    *,
    kind: str,
    entry: CatalogEntry,
    copies: Path | None = None,
) -> tuple[str, str | None]:
    """Without a pin: the SQL that reads a private-tier source's complete partitions from its local private store,
    and a plain warning when there is nothing to read or a partition was left out. Raises
    private.PrivateStoreChanged when a partition's bytes don't match its manifest."""
    from health_data_registry import private

    model = f"stg_{dataset_id}"
    if entry.infection_tags is not None and copies is None:
        raise ValueError(
            f"{dataset_id} is served by infection tag, so its read needs a folder for the copies"
        )
    found = private.complete_partitions(lake, dataset_id, kind=kind)
    folder = private.area(lake, dataset_id)
    unread = [p for p in found.left_out if p not in found.other_kind]
    warnings = [
        f"{dataset_id}: partitions {', '.join(unread)} were not read in full (a sample, a year still being crawled, or no manifest), so "
        f"{model} leaves them out. Run the full harvest, or let the crawl finish, to include them."
        if unread
        else "",
        f"{dataset_id}: partitions {', '.join(found.other_kind)} hold another kind than its private store holds "
        f"({kind}), so {model} leaves them out. Harvest them again to include them."
        if found.other_kind
        else "",
    ]
    warning = " ".join(w for w in warnings if w) or None
    if not found.read:
        return empty_sql(fields), warning or (
            f"{dataset_id} has no private store on this machine at {folder}, so {model} is empty. Run its "
            "harvest to fill it."
        )
    files = [(folder / str(p["file"]), str(p["sha256"])) for p in found.read]
    if copies is not None:
        files = served_files(entry, files, copies)
    bare = found.version.removeprefix("private-")
    version = "private-" + private.selected_version(bare, private.selection_digest(entry))
    return private_read_sql(files, version, fields, stored_as), warning


def private_pinned_sql(
    lake: Path,
    dataset_id: str,
    fields: Sequence[str],
    inputs: dict[str, Any],
    *,
    copies: Path,
    stored_as: Mapping[str, str] | None = None,
    entry: CatalogEntry,
) -> tuple[str, str | None]:
    """With a pin: the SQL that reads the private partitions the pin names, each from a private copy whose sha256
    was checked as it was written. Raises PinnedLoadRefused when the pin names no private store for the source
    (it was pinned without --private-tier) or a partition is gone or changed."""
    from health_data_registry import private

    model = f"stg_{dataset_id}"
    pinned = inputs.get(dataset_id)
    store = pinned.get("private_store") if isinstance(pinned, dict) else None
    if not isinstance(store, dict):
        raise PinnedLoadRefused(
            f"{dataset_id} is a private-tier source and the build's pin names no private store for it, so {model} "
            "was not built; pin the build with `health-data-registry pin-build --private-tier` before a build "
            "that turns the private tier on"
        )
    if store.get("selection") != private.selection_digest(entry):
        raise PinnedLoadRefused(
            f"{dataset_id}: its infection_tags or the word rules changed since the build was pinned, so {model} was "
            "not built; pin the build again"
        )
    partitions = store.get("partitions") or []
    if not partitions:
        return empty_sql(fields), (
            f"{dataset_id}: the build's pin names no complete partition of its private store, so {model} is empty. "
            "Run its full harvest, then pin the build again."
        )
    folder = private.area(lake, dataset_id)
    files: list[tuple[Path, str]] = []
    for p in partitions:
        name, want = str(p.get("file")), p.get("sha256")
        if Path(name).name != name or not name.endswith(".jsonl"):
            raise PinnedLoadRefused(
                f"{dataset_id}: the build's pin names {name!r}, which is not a partition file"
            )
        copy = copies / f"private.{dataset_id}.{name}"
        try:
            got = copy_hashed(folder / name, copy)
        except OSError:
            got = None
        if got != want:
            copy.unlink(missing_ok=True)
            raise PinnedLoadRefused(
                f"{dataset_id}: {name} in its private store is missing or no longer holds the bytes the build "
                "pinned, so nothing was read and the build fails. Restore it from the source's private hub "
                "dataset, or pin the build again."
            )
        files.append((copy, str(got)))
    files = served_files(entry, files, copies)
    return private_read_sql(files, str(store.get("version")), fields, stored_as), None


EXPORT_SHA256_COLUMN = "_export_sha256"
_TYPES = frozenset({"BIGINT", "VARCHAR"})


def export_types(root: Path) -> dict[str, str]:
    """Each export field's physicalType, from the export's own ODCS contract (one place declares the types)."""
    from health_data_registry import decisions
    from health_data_registry.registry import parse_contract

    doc = load_yaml((root / decisions.EXPORT_CONTRACT).read_text(encoding="utf-8"))
    contract = parse_contract(doc, expected_id=decisions.EXPORT_ID)
    types = {c.name: c.physical_type for c in contract.columns}
    if list(types) != list(decisions.FIELDS) or not set(types.values()) <= _TYPES:
        raise ValueError(
            f"{decisions.EXPORT_CONTRACT} must declare exactly the export's fields ({', '.join(decisions.FIELDS)}) "
            f"as {' or '.join(sorted(_TYPES))}"
        )
    return types


def _value(v: object, t: str) -> str:
    if v is None:
        return f"CAST(NULL AS {t})"
    if t == "BIGINT":
        return f"CAST({int(str(v))} AS BIGINT)"
    return f"CAST({_lit(str(v))} AS VARCHAR)"


def _match_settings_sql(root: Path, pinned: dict[str, Any] | None) -> str:
    """The abstract-to-paper rule's settings (openalex_match): the maintainer's file, or no row."""
    from health_data_registry import openalex_match

    config = root / openalex_match.CONFIG_PATH
    held = sha256_file(config) if config.is_file() else None
    if pinned is not None and pinned.get(openalex_match.TABLE) != held:
        raise PinnedLoadRefused(
            f"{openalex_match.CONFIG_PATH} is not the one the build pinned, so it was not read; pin the build again"
        )
    return openalex_match.sql(root)


def control_plane_sql(root: Path, table: str, pinned: dict[str, Any] | None = None) -> str:
    """The SQL for one control-plane export: the events the server's own checks passed, as literals (no file is
    read by DuckDB); no rows when the export is empty or absent. Raises DecisionError when the export fails, and
    with a pin's `pinned` exports PinnedLoadRefused when its sha256 is not the pinned one."""
    from dataclasses import asdict

    from health_data_registry import decisions, openalex_match
    from health_data_registry.contract_changes import load_config

    if table == openalex_match.TABLE:
        return _match_settings_sql(root, pinned)
    if table != decisions.EXPORT_ID:
        raise ValueError(f"control_plane.{table} is not a control-plane export this plugin knows")
    where = decisions.export_dir(root)
    found = decisions.read_export(where)
    if found is None and decisions.control_plane_env() is not None:
        decisions.load_export(root)  # raises: HDR_CONTROL_PLANE names a folder with no export
    types = export_types(root)
    classes = {c.name: c.compatible for c in load_config(root).classes}
    log = decisions.validate_export(found[0], found[1], classes) if found else decisions.DecisionLog()
    sha = str(found[1]["sha256"]) if found else ""
    if pinned is not None and pinned.get(table) != (sha or None):
        raise PinnedLoadRefused(
            f"the owner-decision export is not the one the build pinned (sha256 {pinned.get(table)}), so "
            f"control_plane.{table} was not read; pin the build again"
        )
    names = [*types, EXPORT_SHA256_COLUMN]
    if not log.events:
        if found is None:
            print(
                f"WARNING: no owner-decision export at {where}; control_plane.{table} is empty",
                file=sys.stderr,
            )
        cols = ", ".join(
            f"{_value(None, t)} AS {_q(f)}" for f, t in [*types.items(), (EXPORT_SHA256_COLUMN, "VARCHAR")]
        )
        return f"SELECT {cols} WHERE false"
    # Built from quoted identifiers and literals only: the field names come from the contract (checked against
    # decisions.FIELDS), every value is a typed literal.
    rows = ", ".join(
        "(" + ", ".join([*(_value(asdict(e)[f], t) for f, t in types.items()), _value(sha, "VARCHAR")]) + ")"
        for e in log.events
    )
    return " ".join(("SELECT * FROM", f"(VALUES {rows})", f"AS t({', '.join(_q(n) for n in names)})"))


def catalog_entry(root: Path, dataset_id: str) -> CatalogEntry:
    """One source's catalog entry, as the registry reads it."""
    from health_data_registry.registry import CatalogEntry

    return CatalogEntry.model_validate(
        load_yaml((root / "catalog" / f"{dataset_id}.yaml").read_text("utf-8"))
    )


class Plugin(BasePlugin):
    """Resolves `source('raw', <id>)` to the pinned load, or without a pin the one LATEST names, and
    `source('private_raw', <id>)` to the source's private store (module docstring)."""

    def initialize(self, plugin_config: dict[str, Any]) -> None:
        # What load_once has loaded, as (dbt invocation id, table), and one lock for each.
        self.loaded: set[tuple[str, str]] = set()
        self.load_locks: dict[tuple[str, str], threading.Lock] = {}
        self.lake = Path(str(plugin_config.get("lake") or "../lake"))
        # The registry root, as the server and the release gate find it (HDR_REGISTRY, else the checkout): the
        # export is resolved from it the one way decisions.export_dir does, so all three read the same export.
        from health_data_registry.registry import default_root

        self.root = default_root().resolve()
        self._con: duckdb.DuckDBPyConnection | None = None
        pin = str(plugin_config.get("pin") or "")
        build_id = str(plugin_config.get("build_id") or "")
        self.inputs: dict[str, Any] | None = None
        self.control_plane: dict[str, Any] | None = None
        self.copies: Path | None = None
        self._copies_lock = threading.Lock()
        if not pin:
            if build_id:
                raise PinnedLoadRefused(
                    f"the run names build {build_id} (DBT_ENV_CUSTOM_ENV_{BUILD_ID_ENV}) but has no pin "
                    "(HDR_BUILD_PIN), so it would read LATEST under that build's name"
                )
            print(
                "WARNING: no build pin (HDR_BUILD_PIN): each source is read from the load its LATEST pointer "
                "names, and the release gate holds a run like this. Run `health-data-registry pin-build` first "
                "for a build that can be released.",
                file=sys.stderr,
            )
            return
        try:
            pinned = read_pin(Path(pin))
        except BuildManifestError as e:
            raise PinnedLoadRefused(f"{e}; run `health-data-registry pin-build` before dbt") from e
        if build_id != build_id_of(pinned):
            raise PinnedLoadRefused(
                f"the run names build {build_id or '(none)'} (DBT_ENV_CUSTOM_ENV_{BUILD_ID_ENV}), but the pin "
                f"{pin} is build {build_id_of(pinned)}; set it to the id `health-data-registry pin-build "
                "--id-only` printed"
            )
        self.inputs = pinned["inputs"]
        self.control_plane = pinned["control_plane"]
        self._copies_dir()

    def _copies_dir(self) -> Path:
        """A private folder (mode 0700) for the copies dbt reads; removed when the dbt process ends."""
        with self._copies_lock:  # dbt loads sources on parallel threads
            if self.copies is None:
                self.copies = Path(tempfile.mkdtemp(prefix="hdr-pinned-"))
                atexit.register(shutil.rmtree, self.copies, True)
            return self.copies

    def configure_connection(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._con = conn  # the relation load() returns must read the database dbt writes to
        # Made once here: dbt loads sources on parallel threads, and two of them creating it at once conflict.
        conn.execute("CREATE SCHEMA IF NOT EXISTS raw")
        conn.execute("CREATE SCHEMA IF NOT EXISTS control_plane")
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {PRIVATE_SCHEMA}")

    def _load_private(
        self, con: duckdb.DuckDBPyConnection, source_config: SourceConfig, fields: list[str]
    ) -> duckdb.DuckDBPyRelation:
        """`source('private_raw', <id>)`: the pinned partitions of the source's private store, or without a pin its
        complete ones."""
        stored_as = source_config.meta.get("stored_as")
        stored = {str(k): str(v) for k, v in stored_as.items()} if isinstance(stored_as, dict) else None
        # The catalog entry says which stored rows are served (served_files); a missing or bad one fails the
        # source, never reads it whole.
        entry = catalog_entry(self.root, source_config.identifier)
        if self.inputs is not None and self.copies is not None:
            sql, warning = private_pinned_sql(
                self.lake,
                source_config.identifier,
                fields,
                self.inputs,
                copies=self.copies,
                stored_as=stored,
                entry=entry,
            )
        else:
            # transform_gen writes the store's declared kind on every private raw source (#768).
            kind = source_config.meta.get("private_store")
            sql, warning = private_load_sql(
                self.lake,
                source_config.identifier,
                fields,
                stored,
                kind=str(kind),
                entry=entry,
                copies=self._copies_dir() if entry.served_by_infection_tag else None,
            )
        if warning:
            print(f"WARNING: {warning}", file=sys.stderr)
        return con.cursor().sql(sql)

    def load(self, source_config: SourceConfig) -> duckdb.DuckDBPyRelation:
        if self._con is None:
            raise RuntimeError("the raw-records plugin has no DuckDB connection yet")
        if source_config.schema == "control_plane":
            return self._con.cursor().sql(
                control_plane_sql(self.root, source_config.identifier, self.control_plane)
            )
        fields = [str(f) for f in source_config.meta.get("source_fields") or []]
        if source_config.schema == PRIVATE_SCHEMA:
            return self._load_private(self._con, source_config, fields)
        # transform_gen writes live_only, true or false, on every raw source. A missing or non-boolean mark (a
        # misspelled key, a lost line) fails the build rather than reading the load as a stored source's, and both
        # readers take it as a required argument.
        live_only = source_config.meta.get("live_only")
        if not isinstance(live_only, bool):
            raise LiveOnlyLoadRefused(
                f"{source_config.identifier}: its raw source doesn't say whether it is read live only "
                f"(meta.live_only is {live_only!r}, not true or false), so dbt does not read it; regenerate the "
                "raw sources (make contracts)"
            )
        if self.inputs is not None and self.copies is not None:
            sql, warning = pinned_sql(
                self.lake,
                source_config.identifier,
                fields,
                self.inputs,
                copies=self.copies,
                live_only=live_only,
            )
        else:
            sql, warning = load_sql(self.lake, source_config.identifier, fields, live_only=live_only)
        if warning:
            print(f"WARNING: {warning}", file=sys.stderr)
        return self._con.cursor().sql(sql)


def load_once(
    load: Callable[[LocalEnvironment, str, SourceConfig], None],
) -> Callable[[LocalEnvironment, str, SourceConfig], None]:
    """dbt-duckdb's `load_source`, run once per source and dbt run for this module's plugin; other plugins' sources
    are loaded as before. Its `save_mode: ignore` would not do: two threads can both find no table, and a database
    file kept from an earlier run would keep that run's load."""

    def load_source(env: LocalEnvironment, plugin_name: str, source_config: SourceConfig) -> None:
        plugin = env._plugins.get(plugin_name)
        if not isinstance(plugin, Plugin):
            load(env, plugin_name, source_config)
            return
        key = (get_invocation_id(), source_config.table_name())
        with plugin.load_locks.setdefault(key, threading.Lock()):
            if key not in plugin.loaded:
                load(env, plugin_name, source_config)
                plugin.loaded.add(key)

    return load_source


# dbt-duckdb has no hook for this, so its own method is replaced, once: dbt imports this module when it builds the
# environment's plugins, before it loads a source. tests/test_dbt_raw_load_once.py fails if the method moves.
_REPLACED = "load_source"  # by name: mypy refuses an assignment to a method
setattr(LocalEnvironment, _REPLACED, load_once(getattr(LocalEnvironment, _REPLACED)))
