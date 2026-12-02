"""The dbt-duckdb plugin that hands dbt each stored source's latest full load (transform/profiles.yml).

Each staging model reads `source('raw', <id>)`. When dbt builds, this plugin resolves that source to one file: the
load the dataset's LATEST pointer names (datasets/<id>/LATEST, the pointer the MCP server reads too), kept at
raw_records/<id>/<snapshot id>.ndjson. Every field comes as published text. Every row also carries its snapshot
id and the sha256 of the raw bytes it was parsed from (hard rule 8), so marts and metrics built on staging can
name their source. Older loads are never read.

The control_plane sources are the owner-decision exports (decisions.py, ADR 0017): `source('control_plane',
'owner_decisions')` reads the export every other reader reads (decisions.export_dir beside the registry, or under
HDR_CONTROL_PLANE), with the same checks the server runs (decisions.validate_export: the sha256 its manifest names,
the numbering, the count and every rule, with contracts/_change_classes.yaml). An export that fails stops the build,
since a decision dbt can't vouch for is never read. dbt then reads the rows it checked, not the file again: the
parsed events go into the SQL as literals, so the file can't change between the check and the read. Every row
carries the manifest's sha256 as _export_sha256.

Unlike a publisher's raw source (hard rule 15: text as sent, typed in staging), this source arrives typed: it is
the project's own record, checked field by field in Python before dbt sees it, so it skips staging. Its types are
the physicalType its ODCS contract (contracts/control_plane/owner_decisions.odcs.yaml) declares for each field.

When the lake has no load dbt can read, the source is empty and a plain warning says why and what to run, so
`dbt build` still builds every other model. That happens when the source was never refreshed, when LATEST names a
partial sample (only full loads are kept for dbt), or when the load predates kept records.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

import duckdb
import yaml
from dbt.adapters.duckdb.plugins import BasePlugin
from dbt.adapters.duckdb.utils import SourceConfig

from health_data_registry.store import latest_snapshot

# The provenance columns on every raw and staging row, after the publisher's fields.
SNAPSHOT_COLUMN = "_snapshot_id"
SHA256_COLUMN = "_raw_sha256"
PROVENANCE = (SNAPSHOT_COLUMN, SHA256_COLUMN)


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def empty_sql(fields: Sequence[str]) -> str:
    """No rows, with every raw field and provenance column as text."""
    cols = ", ".join(f"CAST(NULL AS VARCHAR) AS {_q(f)}" for f in [*fields, *PROVENANCE])
    return f"SELECT {cols} WHERE false"


def load_sql(lake: Path, dataset_id: str, fields: Sequence[str]) -> tuple[str, str | None]:
    """The SQL that reads the load LATEST names, and a plain warning when there is none to read."""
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
    columns = "{" + ", ".join(f"{_lit(f)}: 'VARCHAR'" for f in fields) + "}"
    select = ", ".join([*(_q(f) for f in fields), f"{_lit(sid)} AS {_q(SNAPSHOT_COLUMN)}"])
    sha = " ".join(manifest.raw_sha256)
    return (
        f"SELECT {select}, {_lit(sha)} AS {_q(SHA256_COLUMN)} "  # noqa: S608 - quoted identifiers and literals
        f"FROM read_json({_lit(str(path))}, format='newline_delimited', columns={columns})",
        None,
    )


EXPORT_SHA256_COLUMN = "_export_sha256"
_TYPES = frozenset({"BIGINT", "DOUBLE", "VARCHAR"})


def export_types(root: Path, table: str | None = None) -> dict[str, str]:
    """Each export field's physicalType, from the export's own ODCS contract (one place declares the types)."""
    from health_data_registry import decisions, golive
    from health_data_registry.registry import parse_contract

    path, export_id, names = (
        (golive.EXPORT_CONTRACT, golive.EXPORT_ID, golive.FIELDS)
        if table == golive.EXPORT_ID
        else (decisions.EXPORT_CONTRACT, decisions.EXPORT_ID, decisions.FIELDS)
    )
    doc = yaml.safe_load((root / path).read_text(encoding="utf-8"))
    contract = parse_contract(doc, expected_id=export_id)
    types = {c.name: c.physical_type for c in contract.columns}
    if list(types) != list(names) or not set(types.values()) <= _TYPES:
        raise ValueError(
            f"{path} must declare exactly the export's fields ({', '.join(names)}) as {' or '.join(sorted(_TYPES))}"
        )
    return types


def _value(v: object, t: str) -> str:
    if v is None:
        return f"CAST(NULL AS {t})"
    if t == "BIGINT":
        return f"CAST({int(str(v))} AS BIGINT)"
    if t == "DOUBLE":
        return f"CAST({float(str(v))!r} AS DOUBLE)"
    return f"CAST({_lit(str(v))} AS VARCHAR)"


def control_plane_sql(root: Path, table: str) -> str:
    """The SQL for one control-plane export: the events the server's own checks passed, as literals (no file is
    read by DuckDB); no rows when the export is empty or absent. Raises DecisionError when the export fails."""
    from dataclasses import asdict

    from health_data_registry import decisions, golive
    from health_data_registry.contract_changes import load_config

    if table == golive.EXPORT_ID:
        return _golive_sql(root)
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


class Plugin(BasePlugin):
    """Resolves `source('raw', <id>)` to the load LATEST names (see the module docstring)."""

    def initialize(self, plugin_config: dict[str, Any]) -> None:
        self.lake = Path(str(plugin_config.get("lake") or "../lake"))
        # The registry root, as the server and the release gate find it (HDR_REGISTRY, else the checkout): the
        # export is resolved from it the one way decisions.export_dir does, so all three read the same export.
        from health_data_registry.registry import default_root

        self.root = default_root().resolve()
        self._con: duckdb.DuckDBPyConnection | None = None

    def configure_connection(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._con = conn  # the relation load() returns must read the database dbt writes to
        # Made once here: dbt loads sources on parallel threads, and two of them creating it at once conflict.
        conn.execute("CREATE SCHEMA IF NOT EXISTS raw")
        conn.execute("CREATE SCHEMA IF NOT EXISTS control_plane")

    def load(self, source_config: SourceConfig) -> duckdb.DuckDBPyRelation:
        if self._con is None:
            raise RuntimeError("the raw-records plugin has no DuckDB connection yet")
        if source_config.schema == "control_plane":
            return self._con.cursor().sql(control_plane_sql(self.root, source_config.identifier))
        fields = [str(f) for f in source_config.meta.get("source_fields") or []]
        sql, warning = load_sql(self.lake, source_config.identifier, fields)
        if warning:
            print(f"WARNING: {warning}", file=sys.stderr)
        return self._con.cursor().sql(sql)


def _golive_sql(root: Path) -> str:
    """control_plane.readiness_runs: the go-live runs after the server's own checks (golive.validate_export)."""
    from health_data_registry import golive

    types = export_types(root, golive.EXPORT_ID)
    found = golive.read_export(golive.export_dir(root))
    if found is None and decisions_env() is not None:
        golive.load_export(root)  # raises: HDR_CONTROL_PLANE names a folder with no export
    log = golive.validate_export(*found) if found else golive.RunLog()
    sha = str(found[1]["sha256"]) if found else ""
    names = [*types, EXPORT_SHA256_COLUMN]
    if not log.runs:
        cols = ", ".join(
            f"{_value(None, t)} AS {_q(f)}" for f, t in [*types.items(), (EXPORT_SHA256_COLUMN, "VARCHAR")]
        )
        return f"SELECT {cols} WHERE false"
    rows = ", ".join(
        "(" + ", ".join([*(_value(asdict(r)[f], t) for f, t in types.items()), _value(sha, "VARCHAR")]) + ")"
        for r in log.runs
    )
    return " ".join(("SELECT * FROM", f"(VALUES {rows})", f"AS t({', '.join(_q(n) for n in names)})"))


def decisions_env() -> Path | None:
    from health_data_registry import decisions

    return decisions.control_plane_env()
