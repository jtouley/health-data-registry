"""Generate the dbt project's raw sources, staging models and model schemas from contracts/ (`make contracts`).

Nothing in transform/models/staging/ is written by hand. For each catalogued source this writes:

    transform/models/staging/_raw_sources.yml   the versioned raw contract of every stored source: the
                                                publisher fields the fetcher hands on, all text, with the
                                                contract version. Changing a field without bumping the contract
                                                version is refused here, so a fetcher can't change a column
                                                quietly. The dbt_raw plugin resolves each source to the one load
                                                the dataset's LATEST pointer names.
    transform/models/staging/stg_<id>.sql       the typed projection (staging.typed_select, the same one the lake
                                                and the live read use) over that load, with each row's snapshot id
                                                and raw sha256. No row is dropped or deduplicated.
    transform/models/staging/stg_<id>.yml       an enforced dbt model contract: each column's data type, its
                                                description in clinical words, its meta (logical type, source
                                                field, unit, codes, missing codes), not_null for required
                                                columns, a fill-rate test for every other column that isn't a
                                                flag (flagFor: empty where nothing is flagged), isn't marked
                                                mayBeEmpty and isn't already checked by int_<id>'s fill-rate
                                                rules, the flag code list as an accepted_values
                                                test, and a one-row-per-key test when the contract declares a key

For each contract in contracts/models/ (a model computed in dbt, such as the MMWR calendar) it writes
transform/models/<layer>/<id>.yml (layer: reference, intermediate or marts), the same enforced dbt contract. A mart
whose contract names its `source` dataset is generated whole: its SQL (every row of int_<source>, each column
renamed or derived as its contract declares; see MART_SOURCE) and its tests. A data product view, whose contract
names the mart it reads as its `view`, is generated whole too: the mart's rows its declared labels keep, every column
passed through (see VIEW), with its product tests. A generated mart or view gives no fill-rate test to a column
that carries its source's flag or that flag's meaning (mart_flag_columns, view_flag_columns), as staging gives none
to a flag, nor to a plain copy of a column int_<source>'s fill-rate rules already check. Four models' rows come from the registry itself, and their SQL is generated too:

    marts/dim_place.sql                     one row per place: existing keys from dim_place's contract (geo.py
                                            still reads that list), names and codes from Census ANSI and WHO
                                            COUNTRY staging when those loads are present, counties from the
                                            Census population file and the ANSI county list
    reference/coverage_declarations.sql     every contract's coverage block, one row per declared place and interval
    intermediate/int_observed_places.sql    the places and years each stored source's rows name (coverage.observed)
    flag/flag_unmapped_labels.sql           labels missing from each source's catalog list
    intermediate/int_<id>_place_keys.sql    each source's distinct place labels, matched to dim_place once
    flag/flag_unmapped_places.sql           the labels int_<id>_place_keys gives no key

A mart whose source declares a place carries place_key: a key dim_place has, or empty. The generator writes the
column into the mart's contract (keyed_contract_text); a mart that derives its own key keeps it where dim_place
has it (place_key_kind). The live read has no dim_place, so it runs each mart without the join.

In contracts/ it writes only what repeats another file, inside files otherwise written by hand: each view's columns,
from its mart's contract (view_contract_text), and the data products' ports (product.product_files).

Any other model's SQL is hand-written beside its schema.
So every column of every model has its type, description and constraints from an ODCS contract, and dbt has
no seeds and no data files (owner decision, 25 Nov).

Sources read live only (licence.redistribution: false and no private store, e.g. WHO GHO) get the same staging and
intermediate models, and a generated mart, fct_<id> (the maintainer's decision of 2 Dec 2026; ADR 0009's note).
They are never stored, so these models never run on the lake: each is disabled unless the dbt var
live_only_models is true (only `make transform`, on the synthetic fixture lake, sets it), and each carries the
live_only tag. The server runs them in memory on each live read instead (live.py), from
src/health_data_registry/live_models.yml: each model's SQL compiled here, once, with its relations named for the
in-memory read, so the hosted server never runs dbt.

Private-tier sources (`private_store: rows`, e.g. the conference abstract indexes) are stored only in their own
private store (private.py), never in the lake or a release. They get the same staging and intermediate models, read
from the `private_raw` source (dbt_raw.py), and their marts are generated from model contracts that declare
`tier: private` with `stacks` or `unnests` (see STACKS). Each such model starts with PRIVATE_CONFIG: off unless the
build sets the private_tier var (`make transform`, on CI's synthetic fixtures, and the maintainer's own build), and
built into its own `private` schema. The release gate expects none of them (private_model_names), and since a build
that sets the var runs with --vars, the gate never releases it.

A source with no hand-written mart gets a plain one, contract and all (mart_contract.py).

`make contracts` writes the files; `check` (and tests/test_transform_gen.py in CI) fails when the committed
files differ from what the contracts generate. It deletes only files it generated (they start with the generated
header) in staging/ and tests/, and plain marts no longer made, and refuses, naming them, rather than delete or
overwrite anything else: hand-written intermediate, flag and mart models and their schemas are never touched.
"""

from __future__ import annotations

import argparse
import re
import sys
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, cast

import yaml

from health_data_registry import geo
from health_data_registry.adapters.extensions import mmwr_week_ending
from health_data_registry.dbt_raw import PROVENANCE, SHA256_COLUMN, SNAPSHOT_COLUMN
from health_data_registry.dq_checks import dbt_test
from health_data_registry.period_status import PERIOD_STATUS, period_status_sql
from health_data_registry.product import product_files
from health_data_registry.quality import condition_sql, fill_rate_rules, measure_sql, rules_for
from health_data_registry.registry import (
    Column,
    ConformedDimensions,
    Contract,
    Dataset,
    PrintedUnder,
    Registry,
    RegistryError,
    label_key,
    label_key_sql,
    load_registry,
    load_yaml,
    parse_contract,
    spelling_key,
    visible_text,
    visible_text_sql,
)
from health_data_registry.source_config import DOCUMENT_FIELDS, FORMAT_SUFFIX, HttpsFileConfig
from health_data_registry.staging import (
    period_mark_sql,
    problem_select,
    raw_fields,
    raw_rows_where,
    silver_schema,
    staged_source,
    typed_select,
)

MODELS_DIR = Path("transform/models")
STAGING_DIR = MODELS_DIR / "staging"
TESTS_DIR = MODELS_DIR.parent / "tests"  # the generated review-queue tests, beside the hand-written ones
INTERMEDIATE_DIR = MODELS_DIR / "intermediate"
# The live read's compiled models (live.py): written here, read by the server, never by dbt.
LIVE_MODELS_FILE = Path("src/health_data_registry/live_models.yml")
TOTAL_ROW = "is_total_row"
SOURCES_FILE = STAGING_DIR / "_raw_sources.yml"
CONTRACTS_DIR = "contracts"
MODEL_CONTRACTS = Path("contracts/models")
GENERATED_MARK = "Generated by `make contracts`"
HEADER = GENERATED_MARK + " from {src}. Do not edit: change the contract and regenerate."
LAYERS = ("reference", "intermediate", "flag", "marts")
PROVENANCE_DOCS = {
    SNAPSHOT_COLUMN: "The lake snapshot this row was read from (the dataset's LATEST load). Its manifest gives the "
    "source address, retrieval time and dataset version that go with every answer built on this row.",
    SHA256_COLUMN: "The sha256 fingerprint of each raw file the row was parsed from, space-separated in fetch "
    "order: the exact bytes the publisher sent.",
}

# What the adapter itself adds to a row (never a publisher value; hard rule 15), described as what it is, so the
# raw source never calls it a publisher field.
ADDED_DOCS = {
    "document_url": "Added by the adapter: the address of the document this row was read from, with any access "
    "key removed.",
    "document_sha256": "Added by the adapter: the sha256 fingerprint of that document's raw bytes, as kept in the "
    "lake's raw store.",
    "document_retrieved_at": "Added by the adapter: when that document was fetched (ISO 8601, UTC).",
    "failed_checks": "Added by the adapter: each check of the table against its own printed totals that this row "
    "(or, in the long layout, this cell) failed, as a JSON array of plain sentences; [] when it failed none or none "
    "applied. No value is changed by a check.",
    "column_header": "Built by the adapter (long layout): the printed header of the column this cell sits in.",
    "cell_text": "Built by the adapter (long layout): the cell's text exactly as printed.",
}

DBT_TYPES = {
    "VARCHAR": "varchar",
    "BIGINT": "bigint",
    "INTEGER": "integer",
    "DOUBLE": "double",
    "DATE": "date",
    "TIMESTAMP": "timestamp",
    "BOOLEAN": "boolean",
}


class RawContractChanged(ValueError):
    """A source's raw fields changed while its contract version stayed the same."""


class NotGenerated(ValueError):
    """`make contracts` found files in its place that it didn't generate, and won't delete or overwrite them."""


def stored(registry: Registry) -> list[Dataset]:
    """The sources dbt reads from the lake: those whose licence lets them be stored."""
    return [ds for ds in registry if ds.entry.licence.redistribution]


def live_only(registry: Registry) -> list[Dataset]:
    """The sources whose models run in memory on each read (CatalogEntry.models_in_memory): those read live from the
    publisher on each question and never stored (ADR 0009), and private stores of records (`private_store: records`),
    read from their own private store (private.py). dbt runs their models only on CI's synthetic fixture lake."""
    return [ds for ds in registry if ds.entry.models_in_memory]


def private_tier(registry: Registry) -> list[Dataset]:
    """The private-tier sources (`private_store: rows`, e.g. the conference abstract indexes): stored only in their
    own private store (private.py), never in the lake or a release. Their models are built only when a build turns
    the private tier on (PRIVATE_VAR)."""
    return [ds for ds in registry if ds.entry.private_tier_models]


def modelled(registry: Registry) -> list[Dataset]:
    """Every source with generated dbt models, stored, run in memory or private-tier, in registry order."""
    return [
        ds
        for ds in registry
        if ds.entry.licence.redistribution or ds.entry.models_in_memory or ds.entry.private_tier_models
    ]


def is_live_only(ds: Dataset) -> bool:
    return ds.entry.models_in_memory


def is_private(ds: Dataset) -> bool:
    return ds.entry.private_tier_models


def live_model_names(registry: Registry, models: Sequence[tuple[Path, Contract]] | None = None) -> set[str]:
    """The dbt models that are disabled on the lake: every live-only source's staging, intermediate and mart, its
    period models (int_<id>_by_<period>), which read its intermediate, and every hand-written mart over a live-only
    source's stored reads."""
    # Read once: parsing them all for every source took most of generate(). The functions below take them so.
    models = model_contracts(registry.root) if models is None else models
    names = {
        path.stem
        for ds in live_only(registry)
        for path in [
            *(p for p, _m in live_model_files(registry, ds, models)),
            *period_models(ds),
            *pair_models(ds),
        ]
        if path.suffix == ".sql"
    }
    ids = {ds.id for ds in live_only(registry)}
    names |= {place_key_model_name(ds) for ds in _place_key_sources(registry, models) if is_live_only(ds)}
    return names | {c.id for _p, c in models if ids & set(stored_read_sources(c))}


def stored_read_sources(contract: Contract) -> list[str]:
    """The sources a hand-written mart declares it computes from stored reads (OVER_STORED_READS), else none."""
    declared = _schema_props(contract).get(OVER_STORED_READS)
    return [] if declared is None else list(declared["sources"])


def source_fields(contract: Contract) -> list[str]:
    return sorted({c.source_field for c in contract.columns})


def number_format_fields(ds: Dataset) -> list[str]:
    """The fields the https_file adapter writes beside each sheet column of an xlsx source: the cell's number format,
    under '<column> (number format)' (adapters/https_file.py), so the raw source holds every field the load hands on
    (hard rule 15, #517). One per sheet column the load hands on; none for the adapter's own fields."""

    cfg = ds.entry.source.config()
    if not isinstance(cfg, HttpsFileConfig) or cfg.format != "xlsx":
        return []
    own = {*DOCUMENT_FIELDS, *cfg.added_fields()}
    raw = raw_fields(
        ds.entry, source_fields(ds.contract)
    )  # the sheet's own columns, before any staging reshape
    return sorted(f + FORMAT_SUFFIX for f in raw if f not in own)


def primary_key(contract: Contract) -> list[str]:
    """The contract's own primary key (ODCS primaryKey: true, in primaryKeyPosition order); empty if undeclared."""
    props = ((contract.raw.get("schema") or [{}])[0]).get("properties") or []
    keyed = [p for p in props if p.get("primaryKey") is True]
    return [str(p["name"]) for p in sorted(keyed, key=lambda p: int(p.get("primaryKeyPosition") or 0))]


# libyaml's safe dumper, several times faster than PyYAML's Python one. The committed files are libyaml's text: the
# two can write some text differently (e.g. a character outside the Basic Multilingual Plane), so on a PyYAML built
# without libyaml, which falls back to the Python one, `make contracts` could write files CI then rejects.
_DUMPER: type[yaml.SafeDumper] | type[yaml.CSafeDumper] = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


def _dump(header: str, doc: Mapping[str, Any]) -> str:
    body = yaml.dump(dict(doc), Dumper=_DUMPER, sort_keys=False, allow_unicode=True, width=110)
    return f"# {header}\n{body}"


def _staging_steps(ds: Dataset) -> list[tuple[Any, Any]]:
    from health_data_registry.adapters.extensions import resolved

    return resolved(ds.entry.source.extensions, "staging")


def _raw_description(ds: Dataset, f: str, read_into: Mapping[str, list[str]]) -> str:
    """What one raw field holds: the adapter's own metadata as such; a publisher field and the contract column it
    is read into, or, for a field a staging step reads, which value it holds and the column it lands in."""
    into = "; read into " + "; ".join(read_into[f]) if f in read_into else ""
    if f in number_format_fields(ds):
        column = f.removesuffix(FORMAT_SUFFIX)
        return (
            f"The adapter's record of the number format of the sheet cell {column} was read from (for example "
            "'General', '0.0%'); metadata, never read into a column"
        )
    if f in ADDED_DOCS:
        return ADDED_DOCS[f] + into
    if into:
        return f"Publisher field {f}, as text{into}"
    for ext, args in _staging_steps(ds):
        explained = ext.explain_input(args, f) if ext.explain_input is not None else None
        if explained is not None:
            lands, what = explained
            column = "; ".join(read_into.get(lands, [])) or lands
            return f"Publisher field {f}, as text: {what} ({ext.name}), into {column}"
    names = ", ".join(ext.name for ext, _a in _staging_steps(ds))
    return f"Publisher field {f}, as text; read by staging ({names}) and kept as it is"


def stored_as(ds: Dataset) -> dict[str, str]:
    """For a private-tier source: each field read from a column of another name, and that column (the rule every
    reader follows, Contract.stored_columns: the column named as the field, else the first in contract order that
    reads it). A field read from its own name is left out: the raw source reads it under that name."""
    return {f: c for f, c in ds.contract.stored_columns.items() if f != c}


def raw_sources(registry: Registry) -> str:
    tables: list[dict[str, Any]] = []
    private_tables: list[dict[str, Any]] = []
    for ds in modelled(registry):
        fields = [*raw_fields(ds.entry, source_fields(ds.contract)), *number_format_fields(ds)]
        read_into: dict[str, list[str]] = {}
        for c in ds.contract.columns:
            read_into.setdefault(c.source_field, []).append(f"{c.name} ({c.description})")
        columns = [
            {"name": f, "data_type": "varchar", "description": _raw_description(ds, f, read_into)}
            for f in fields
        ]
        columns += [
            {"name": p, "data_type": "varchar", "description": _provenance_docs(ds)[p]} for p in PROVENANCE
        ]
        steps = _staging_steps(ds)
        held = (
            "the file exactly as the publisher laid it out; staging reshapes it ("
            + ", ".join(ext.name for ext, _a in steps)
            + ")"
            if steps
            else "the publisher's own fields, or for a wide table the adapter's structural reshaping of them (see "
            "the staging model)"
        )
        where = (
            (PRIVATE_RAW_NOTE if ds.entry.tier == "private" else LIVE_RAW_NOTE)
            if is_live_only(ds)
            else PRIVATE_TIER_RAW_NOTE
            if is_private(ds)
            else "Only the full load the dataset's LATEST pointer names is read."
        )
        handed = "as its harvester stored them" if is_private(ds) else "as the adapter hands them on"
        meta: dict[str, Any] = {
            "raw_contract_version": ds.contract.version,
            "contract": ds.entry.contract,
            "load": ds.contract.raw_load.mode,
            "load_key": list(ds.contract.raw_load.key),
            "updated_field": ds.contract.raw_load.updated_field,
            "plugin": "hdr_raw",
            "source_fields": fields,
            # On every raw source, true or false: dbt_raw's plugin refuses a source without it, so a mark lost or
            # misspelled fails closed rather than reading a restricted source's load as a stored one's.
            "live_only": is_live_only(ds),
        }
        if is_private(ds):
            # The private store writes rows under the contract's column names (private.write_rows), so a field a
            # column renames (CROI's printed "Abstract Number") is read from that column and handed on under the
            # field's own name (dbt_raw.private_read_sql), as the read path does (query.Engine._read_private).
            meta["stored_as"] = stored_as(ds)
            meta["private_store"] = ds.entry.private_store  # what the store holds (#768), read by dbt_raw
        (private_tables if is_private(ds) else tables).append(
            {
                "name": ds.id,
                "description": f"Raw records of {ds.entry.title} {handed}, every value as text: {held}. {where}",
                "meta": meta,
                "columns": columns,
            }
        )
    sources: list[dict[str, Any]] = [
        {
            "name": "raw",
            "description": "Parsed publisher records in the lake (raw_records/<id>/<snapshot id>.ndjson), "
            "resolved to the dataset's LATEST full load by the dbt_raw plugin (profiles.yml).",
            "schema": "raw",
            "tables": tables,
        }
    ]
    if private_tables:
        sources.append(
            {
                "name": PRIVATE_SOURCE,
                "description": "Rows of the private-tier sources (private_store: rows) as their harvester stored "
                "them, every value as text, read by the dbt_raw plugin from each source's own private store on this "
                "machine (lake/private/<id>/<partition>.jsonl, complete partitions only, each checked against its "
                "sha256), never from the lake or a release. Only models built with the private_tier var read it.",
                "schema": PRIVATE_SOURCE,
                "tables": private_tables,
            }
        )
    return _dump(HEADER.format(src="contracts/"), {"version": 2, "sources": sources})


LIVE_RAW_NOTE = (
    "Live-only (ADR 0009): never in the lake. The server reads it from the publisher on each question and runs these "
    "models in memory; dbt reads it only from CI's synthetic fixture lake, with the var live_only_models set."
)
PRIVATE_RAW_NOTE = (
    "Private store (ADR 0009, the maintainer's decision): never in the lake or a public release. The server reads "
    "the publisher's records from this source's own private copy, or from the publisher for a place the copy "
    "doesn't hold, and runs these models in memory; dbt reads it only from CI's synthetic fixture lake, with the "
    "var live_only_models set (the var and the live_only tag cover every source whose models run in memory)."
)
LIVE_TAG = "live_only"
LIVE_VAR = "live_only_models"
# The first line of every live-only model's body: off on the lake, on where the var says so (make transform).
LIVE_CONFIG = f"{{{{ config(enabled=var('{LIVE_VAR}', false)) }}}}"


PRIVATE_TIER_RAW_NOTE = (
    "Private tier: never in the lake or a release. Read from the source's own private store on this machine, complete "
    "partitions only, and only by a build that turns the private tier on (the private_tier var)."
)
PRIVATE_SOURCE = "private_raw"
PRIVATE_TAG = "private"
PRIVATE_VAR = "private_tier"
# The schema every private-tier model builds into, apart from the public staging, intermediate and marts schemas.
PRIVATE_SCHEMA = "private"
# The first line of every private-tier model's body: off unless the build turns the private tier on.
PRIVATE_CONFIG = f"{{{{ config(enabled=var('{PRIVATE_VAR}', false), schema='{PRIVATE_SCHEMA}') }}}}"
PRIVATE_PROVENANCE_DOCS = {
    SNAPSHOT_COLUMN: "The version of the source's private store this row was read from: 'private-' and a digest of "
    "the sha256 of every complete partition read, in partition order.",
    SHA256_COLUMN: "The sha256 fingerprint of the private partition file this row was read from, checked against the "
    "build's pin (or, without a pin, the partition's own manifest) before any row was read.",
}


CONTROL_PLANE_CONTRACTS = Path("contracts/control_plane")
CONTROL_PLANE_SOURCES = MODELS_DIR / "reference" / "_control_plane_sources.yml"
EXPORT_SHA256_DOC = (
    "The sha256 the export's manifest names, which the dbt_raw plugin checked the file against (with the numbering, "
    "the count and every rule, decisions.validate_export) before any row was read."
)


def control_plane_contracts(root: Path) -> list[tuple[Path, Contract]]:
    """The contracts of the control-plane exports (contracts/control_plane/<id>.odcs.yaml)."""
    out = []
    for path in sorted((root / CONTROL_PLANE_CONTRACTS).glob("*.odcs.yaml")):
        doc = load_yaml(path.read_text(encoding="utf-8"))
        out.append(
            (path.relative_to(root), parse_contract(doc, expected_id=path.name.removesuffix(".odcs.yaml")))
        )
    return out


_CONTROL_PLANE_SOURCE = re.compile(r"""source\(\s*['"]control_plane['"]\s*,\s*['"](\w+)['"]\s*\)""")


def control_plane_read(root: Path) -> set[str]:
    """The control-plane exports some dbt model or data test reads (`source('control_plane', '<id>')`). dbt-duckdb
    loads a plugin source only for a node that reads it, so an export nothing reads is not declared as a source: its
    pin check and the plugin's checks would never run in a build (the go-live run export today, which golive.py
    reads and checks for every reader)."""
    found: set[str] = set()
    for folder in (root / MODELS_DIR, root / MODELS_DIR.parent / "tests"):
        for path in sorted(folder.rglob("*.sql")) if folder.is_dir() else ():
            found.update(_CONTROL_PLANE_SOURCE.findall(path.read_text(encoding="utf-8")))
    return found


def control_plane_sources(root: Path) -> str:
    """The control_plane source, from the ODCS contract of each export a model reads (control_plane_read): every
    column with its type, description and code list. No dbt test reads the source itself: each would make the plugin load it again, at the same time as
    the model, and DuckDB refuses two concurrent loads of one source table. The plugin has already run every check
    the server runs (decisions.validate_export: seq unique and gap-free, required fields, kinds and states) before
    dbt sees a row, and the model's own tests (codes, not null, one row per subject) check what dbt builds."""
    tables = []
    read = control_plane_read(root)
    for path, contract in control_plane_contracts(root):
        if contract.id not in read:
            continue
        pk = set(primary_key(contract))
        columns = []
        for col in _columns(contract, f"src_{contract.id}"):
            col.pop("data_tests", None)
            col.pop("constraints", None)
            columns.append(col)
        columns.append({"name": "_export_sha256", "data_type": "varchar", "description": EXPORT_SHA256_DOC})
        schema = (contract.raw.get("schema") or [{}])[0]
        tables.append(
            {
                "name": contract.id,
                "description": str(schema.get("description") or contract.id).strip(),
                "meta": {
                    "contract": path.as_posix(),
                    "contract_version": contract.version,
                    "plugin": "hdr_raw",
                    "primary_key": sorted(pk),
                },
                "columns": columns,
            }
        )
    doc = {
        "version": 2,
        "sources": [
            {
                "name": "control_plane",
                "description": "Control-plane exports (ADR 0017): records only the maintainer decides, each with its "
                "own ODCS contract. The dbt_raw plugin resolves each table to the export the server reads, after "
                "the server's own checks (profiles.yml).",
                "schema": "control_plane",
                "tables": tables,
            }
        ],
    }
    return _dump(HEADER.format(src=f"{CONTROL_PLANE_CONTRACTS.as_posix()}/"), doc)


def staging_sql(ds: Dataset) -> str:
    provenance = ",\n  ".join(f'"{p}"' for p in PROVENANCE)
    # The source's staging extensions (if any) wrap the raw relation: the same SQL the lake and the live read run.
    raw = f"{{{{ source('{PRIVATE_SOURCE if is_private(ds) else 'raw'}', '{ds.id}') }}}}"
    sql, _fields, rows_per_row = staged_source(ds.entry, raw, None)
    steps = _staging_steps(ds)
    checked = (
        " The live read checks\n-- the pages' layout and this row count before it answers (staging.stage_entry).\n"
        if is_live_only(ds)
        else " The load checks the\n-- file's layout and this row count before LATEST moves (staging.stage_entry); dbt reads only that load.\n"
    )
    where = raw_rows_where(ds.entry)
    picked = (
        f"-- They stage only the raw records where {where} (the others, such as the codebook that decodes\n"
        "-- them, stay in the raw layer). They reshape or add a declared field; they never change a published value."
        if where
        else "-- They reshape or add a declared field; they never change a published value or filter a row."
    )
    reshape = (
        "-- Staging steps: "
        + ", ".join(ext.name for ext, _a in steps)
        + f" (one {'such ' if where else ''}raw row makes {rows_per_row} row{'' if rows_per_row == 1 else 's'}).\n"
        + picked
        + checked
        if steps
        else ""
    )
    reads = (
        "-- Types the live read's records (live-only: never stored; see live.py); every business rule lives in\n"
        "-- intermediate models.\n"
        if is_live_only(ds)
        else "-- Private tier: types the complete partitions of the source's own private store; built only when the\n"
        "-- build turns the private tier on. Every business rule lives in intermediate models.\n"
        if is_private(ds)
        else "-- Types the load the dataset's LATEST pointer names; every business rule lives in intermediate models.\n"
    )
    rows = "No data row" if where else "No row"
    kept = (
        f"-- {rows} is dropped or deduplicated: a duplicate key fails the model's one-row-per-key test.\n"
        if primary_key(ds.contract)
        else f"-- {rows} is dropped or deduplicated. The contract declares no key, so no test checks the grain.\n"
    )
    return (
        f"-- {HEADER.format(src=ds.entry.contract)}\n"  # noqa: S608 - generated from quoted contract identifiers
        f"{reads}"
        f"{reshape}"
        f"{kept}"
        f"{_live_config(ds)}"
        f"select\n  {typed_select(ds.contract)},\n  {provenance}\n"
        f"from {sql}\n"
    )


def review_tests(ds: Dataset) -> dict[Path, str]:
    """The dbt side of the review queue (staging.problem_select): a warning test listing every value of the pinned
    load that staging left empty. It warns, never fails the build. A live-only or private-tier source has none."""
    if is_live_only(ds) or is_private(ds):
        return {}
    sql, _fields, _rows = staged_source(ds.entry, f"{{{{ source('raw', '{ds.id}') }}}}", None)
    select = problem_select(ds.contract, sql)
    if select is None:
        return {}
    path = TESTS_DIR / f"{ds.id}_values_are_read.sql"
    head = f"-- {HEADER.format(src=ds.entry.contract)}\n{{{{ config(severity='warn') }}}}\n"
    return {path: f"{head}{select}\n"}


def _live_config(ds: Dataset) -> str:
    """The config line a live-only model starts with (disabled on the lake), or a private-tier model (disabled
    unless the private tier is on, in its own schema); nothing for a stored source."""
    if is_private(ds):
        return PRIVATE_CONFIG + "\n"
    return LIVE_CONFIG + "\n" if is_live_only(ds) else ""


def _provenance_docs(ds: Dataset) -> Mapping[str, str]:
    return PRIVATE_PROVENANCE_DOCS if is_private(ds) else PROVENANCE_DOCS


def _tags(ds: Dataset, layer: str) -> list[str]:
    if is_private(ds):
        return [layer, PRIVATE_TAG]
    return [layer, LIVE_TAG] if is_live_only(ds) else [layer]


def _counts_deaths_description(column: Any) -> str:
    if not column.counts_deaths:
        return ""
    reasons = "; ".join(f"'{label}' counts {why}" for label, why in column.counts_deaths)
    return f" Labels whose counts are deaths, not cases: {reasons}."


def _counts_deaths_meta(column: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if column.counts_deaths:
        out["counts_deaths"] = dict(column.counts_deaths)
    if column.counts_deaths_ages:
        out["counts_deaths_ages"] = {label: ages.key for label, ages in column.counts_deaths_ages}
    return out


def _columns(
    contract: Contract,
    model: str,
    made: Mapping[str, str] | None = None,
    flags: frozenset[str] = frozenset(),
    may_be_empty: frozenset[str] = frozenset(),
    int_checked: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """The dbt columns of a model: every type, description, constraint and code list from its contract. ``made``
    names the staging step that makes a source field the publisher never sent (wide_to_long's key). ``flags`` names
    the columns that carry a publisher's flag or its meaning (a mart's, from its source contract), which take no
    fill-rate test: a flag is empty wherever the publisher flags nothing, which is a clean release.
    ``may_be_empty`` names columns a mart passes through from a source column declared mayBeEmpty
    (mart_may_be_empty), which get no not-all-empty warning, as the source's own fill-rate check gives none.
    ``int_checked`` names columns whose values int_<source>'s fill-rate rule already checks (int_fill_checked),
    so the same all-empty column is reported once."""
    columns = []
    derived = {str(p.get("name")): _custom_props(p).get(DERIVED_BY) for p in _mart_properties(contract)}
    for c in silver_schema(contract):
        column = contract.column(c.name)
        description = c.description
        if column.flag_codes:
            meanings = "; ".join(f"{code} = {meaning}" for code, meaning in column.flag_codes)
            description = f"{description} Codes (publisher's codebook): {meanings}."
        if column.code_list:
            meanings = "; ".join(f"{code} = {meaning}" for code, meaning in column.code_list)
            description = f"{description} Values: {meanings}."
        if column.not_incidence:
            words = dict(column.not_incidence_label)
            reasons = "; ".join(
                f"'{label}' counts {why} (a rate per 100,000 people from them is labelled "
                f"'{words.get(label, 'not incidence')}')"
                for label, why in column.not_incidence
            )
            description = f"{description} Labels whose counts are not new cases of disease: {reasons}."
        description += _counts_deaths_description(column)
        col: dict[str, Any] = {
            "name": c.name,
            "data_type": DBT_TYPES[c.physical_type],
            "description": description,
            "meta": {
                "logical_type": c.logical_type,
                "physical_type": c.physical_type,
                "source_field": c.source_field,
                "unit": c.unit,
                "codes": list(c.codes),
                "missing_codes": list(c.missing_codes),
                **({"not_incidence": dict(column.not_incidence)} if column.not_incidence else {}),
                **_counts_deaths_meta(column),
                **(
                    {"not_incidence_label": dict(column.not_incidence_label)}
                    if column.not_incidence_label
                    else {}
                ),
                **(
                    {"incidence_counterpart": dict(column.incidence_counterpart)}
                    if column.incidence_counterpart
                    else {}
                ),
            },
        }
        if derived.get(c.name) is not None:
            # A derived column reads no single upstream field: its lineage is the derivation, never its own name.
            col["meta"]["source_field"] = None
            col["meta"]["derived_by"] = derived[c.name]
        if made and c.source_field in made:
            col["meta"]["made_by"] = made[c.source_field]
        tests: list[dict[str, Any]] = []
        if column.required:
            # A test, never an enforced constraint: a constraint fails the model's build on one unreadable value,
            # which staging keeps (ADR 0029). The test reports it, and the release build qualifies it.
            tests.append({"not_null": {"name": f"{model}_{c.name}_not_null"}})
        elif (
            not column.may_be_empty
            and column.flag_for is None
            and c.name not in flags | may_be_empty | int_checked
        ):
            # An all-empty column passes every value check: a renamed publisher field would load that way.
            # Warn here: a declared field that never appears is reported by the load (staging.stage). Not on a
            # flag column or its meaning, as quality.fill_rate_rules: empty there means nothing was flagged.
            tests.append(
                {"not_all_empty": {"name": f"{model}_{c.name}_filled", "config": {"severity": "warn"}}}
            )
        if c.codes:
            tests.append(
                {
                    "accepted_values": {
                        "name": f"{model}_{c.name}_codes",
                        "arguments": {"values": list(c.codes)},
                        "config": {"severity": "warn", "where": f"nullif(trim({c.name}), '') is not null"},
                    }
                }
            )
        if tests:
            col["data_tests"] = tests
        columns.append(col)
    return columns


def _with_key_test(
    contract: Contract, model: str, column_tests: Mapping[str, list[dict[str, Any]]] | None
) -> dict[str, list[dict[str, Any]]]:
    """A model's column tests, with the one every place_key takes: the key exists in dim_place."""
    tests = dict(column_tests or {})
    prop = _mart_prop(contract, PLACE_KEY)
    if model != DIM_PLACE_MODEL and prop is not None and model_layer(contract) == "marts":
        if [r.get("to") for r in prop.get("relationships") or []] != [DIM_PLACE_JOIN]:
            raise ValueError(
                f"{model}.{PLACE_KEY} declares its join: relationships: [{{to: {DIM_PLACE_JOIN}}}]"
            )
        tests[PLACE_KEY] = [*tests.get(PLACE_KEY, []), _key_exists_test(model)]
    return tests


# The live-only models run only on the fixture build (make transform), so this is an error there and a warning on a
# build of real data, where an empty column is a finding for a maintainer, not a reason to stop.
_ERROR_ON_FIXTURES = "{{ 'error' if var('" + LIVE_VAR + "', false) else 'warn' }}"


def _key_fill_checked(contract: Contract, columns: list[dict[str, Any]]) -> None:
    """Make a mart's all-empty place_key check an error on the fixtures."""
    if _custom_props((contract.raw.get("schema") or [{}])[0]).get("layer") != "marts":
        return  # a source's own layers declare none
    for column in columns:
        for test in column.get("data_tests") or []:
            if column["name"] == PLACE_KEY and "not_all_empty" in test:
                test["not_all_empty"]["config"] = {"severity": _ERROR_ON_FIXTURES}


def _model_yml(
    contract: Contract,
    model: str,
    contract_path: str,
    tags: list[str],
    *,
    provenance: bool = False,
    extra_tests: list[dict[str, Any]] | None = None,
    column_tests: Mapping[str, list[dict[str, Any]]] | None = None,
    steps: list[dict[str, Any]] | None = None,
    meta: Mapping[str, Any] | None = None,
    flags: frozenset[str] = frozenset(),
    may_be_empty: frozenset[str] = frozenset(),
    provenance_docs: Mapping[str, str] = PROVENANCE_DOCS,
    int_checked: frozenset[str] = frozenset(),
) -> str:
    schema = (contract.raw.get("schema") or [{}])[0]
    pk = primary_key(contract)
    description = str(schema.get("description") or contract.id).strip()
    if steps:
        grain = " and ".join(k for s in steps for k in s["adds_to_grain"])
        description = description if description.endswith(".") else description + "."
        description += (
            f" Staging reshapes the raw load ({', '.join(s['name'] for s in steps)}): one row per raw row"
            + (f" and {grain}" if grain else "")
            + "; no row is dropped."
        )
    entry: dict[str, Any] = {
        "name": model,
        "description": description,
        "config": {"materialized": "table", "contract": {"enforced": True}, "tags": tags},
        "meta": {
            "contract": contract_path,
            "contract_id": contract.id,
            "contract_version": contract.version,
            "primary_key": pk,
        },
    }
    if steps:
        entry["meta"]["staging_extensions"] = steps
    entry["meta"].update(meta or {})
    if pk:
        # A test, not a dedupe: two rows with one key in a load are a data finding, never resolved in SQL.
        entry["data_tests"] = [
            {"one_row_per_key": {"name": f"{model}_one_row_per_{'_'.join(pk)}", "arguments": {"columns": pk}}}
        ]
    if extra_tests:
        entry["data_tests"] = entry.get("data_tests", []) + extra_tests
    made = {k: s["name"] for s in steps or [] for k in s["adds_to_grain"]}
    column_tests = _with_key_test(contract, model, column_tests)
    entry["columns"] = _with_column_tests(
        _columns(contract, model, made, flags, may_be_empty, int_checked),
        column_tests,
    )
    _key_fill_checked(contract, entry["columns"])
    if provenance:
        entry["columns"] += [
            {
                "name": p,
                "data_type": "varchar",
                "description": provenance_docs[p],
                "constraints": [{"type": "not_null"}],
            }
            for p in PROVENANCE
        ]
    return _dump(HEADER.format(src=contract_path), {"version": 2, "models": [entry]})


def staging_yml(ds: Dataset) -> str:
    steps = []
    for ext, args in _staging_steps(ds):
        step = ext.run(args, "raw", list(ext.input_fields(args)))
        steps.append({"name": ext.name, "hook": "staging", "rows_per_row": step.rows_per_row,
                      "adds_to_grain": list(step.key_fields)})  # fmt: skip
    return _model_yml(
        ds.contract,
        f"stg_{ds.id}",
        ds.entry.contract,
        _tags(ds, "staging"),
        provenance=True,
        extra_tests=dq_tests(ds, "staging") + week_ending_tests(ds),
        column_tests=dq_column_tests(ds, "staging"),
        steps=steps or None,
        provenance_docs=_provenance_docs(ds),
        int_checked=int_fill_checked(ds),
    )


def int_fill_checked(ds: Dataset) -> frozenset[str]:
    """The source columns int_<source> checks for being empty in every row: its contract's fill-rate rules
    (quality.fill_rate_rules), which reach answers. Staging and a plain copy in a mart repeat none of them."""
    return frozenset(str(r.column) for r in fill_rate_rules(ds.contract.columns))


def mart_int_checked(contract: Contract, registry: Registry) -> frozenset[str]:
    """A generated mart's columns that are a plain copy of an int_<source> column int_fill_checked names: every
    row of int_<source> (the row-count test), so all empty there exactly when all empty here. A derived column, a
    calendar's, a period model's, the place_key, and a hand-written, stacked or unnested model's keep their own."""
    source = _pass_through(contract)
    if source is None:
        return frozenset()
    return _reading(contract, int_fill_checked(registry.get(source))) - {PLACE_KEY}


def view_int_checked(contract: Contract, mart: Contract, registry: Registry) -> frozenset[str]:
    """A view's columns int_<source> already checks: those of its mart (mart_int_checked), for a view with no
    where, which is every row of the mart. A where keeps a subset, which may be all empty on its own."""
    if (mart_view(contract) or {}).get("where"):
        return frozenset()
    return _reading(contract, mart_int_checked(mart, registry))


def model_contracts(root: Path) -> list[tuple[Path, Contract]]:
    """The contracts of models computed in dbt (contracts/models/<id>.odcs.yaml), each parsed like a dataset's.

    A model contract may not declare dbt-expectations checks yet: they compare a source's layers, which a model
    computed in dbt doesn't have. Refused here, where the contract is parsed, so `validate` says so plainly."""
    out = []
    for path in sorted((root / MODEL_CONTRACTS).glob("*.odcs.yaml")):
        try:
            doc = load_yaml(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise RegistryError(f"{path}: not valid YAML: {e}") from e
        contract = parse_contract(doc, expected_id=path.name.removesuffix(".odcs.yaml"))
        if contract.checks:
            raise RegistryError(
                f"{contract.id}: dbt-expectations checks are declared on source contracts only, so far; "
                "declare a library or sql quality rule on a model contract"
            )
        out.append((path.relative_to(root), contract))
    return out


def model_layer(contract: Contract) -> str:
    schema = (contract.raw.get("schema") or [{}])[0]
    layers = [p.get("value") for p in schema.get("customProperties") or [] if p.get("property") == "layer"]
    if len(layers) != 1 or layers[0] not in LAYERS:
        raise ValueError(
            f"{contract.id}: a model contract declares its layer once, as one of {', '.join(LAYERS)}"
        )
    return str(layers[0])


# A mart whose model contract names its `source` (a catalogued dataset) is generated whole from the contract: one
# row per row of int_<source>, none removed or added. Each column is the intermediate column its sourceField names
# (or its own name), or, when it declares `derivedBy`, an expression built from that declaration:
#   {value: <value>}                                      one value on every row
#   {concat: [<part>, ...]}                               the parts joined as text: a column name, or {text: ...}
#   {visibleText: <column>}                               the column's text without characters nobody can see
#                                                         (registry.ZERO_WIDTH), otherwise unchanged: a key for a
#                                                         label printed with them. A required text column of the
#                                                         source contract
#   {cases: [{when: <condition>, then: <value>}, ...], otherwise: <value>[, otherwiseWarns: true]}
#   {newestOver: {column: c, within: [c1, ...]}}          true on a row whose c is the newest (largest) of the rows
#                                                         sharing its within columns, false on the others: a window
#                                                         over the source's rows that marks a row and removes none
#                                                         (for a table that republishes every period in each
#                                                         release, it says whether a row is from its period's newest
#                                                         release). c is a date, timestamp or number; the within
#                                                         columns are compared as the source sent them. Only on a
#                                                         stored source's mart that reads int_<source>
# A condition is {column: c, <test>: <value>}, one test of: filled (true: c is not null; false: c is null), blank
# (true: c is null or only spaces), equals (c, edge spaces trimmed, is the value), oneOf (c, edge spaces trimmed, is
# one of a list of text values, written here or declared by the source contract as
# {sourceContract: <property>}), below (c < value), atMost (c <= value), matches (c,
# exactly as sent and untrimmed, matches the whole regular expression: stricter than equals, so a value that passes
# can go into a concat as it is), or {all: [<condition>, ...]} (every one holds). A value is a
# literal from the contract, a {concat: ...}, {sourceContract: <property>.<key>} for a fact the source's own
# contract declares (its document-level customProperties), or {catalog: <field>.<field>} for one the source's
# catalog entry declares (a one-item list reads as its item). Nothing about any source is written in this code.
# `otherwiseWarns: true` says the otherwise value is a fallback the publisher's labels should never reach (a Measure
# ID with a suffix the contract doesn't list): its literal text then gets a warning test that no row takes it, so
# a new label shows up instead of passing as a declared value. Every case and the otherwise must then be literal
# text, with no case giving the otherwise's text. The row is kept, with its fallback (hard rule 2).
#
# The mart also declares how it will key to the conformed dimensions (ADR 0020): `conformedDimensions` names, for
# each of place, condition and time, the mart column that holds it, or {none: <reason>} where the source has none.
# Place and condition say how the column keys ({column: c, keyedBy: key|name|label}, place optionally with
# `level`, the mart column giving the place's kind); time gives its grain ({column: c, grain: <text>}). Generated
# into the model's meta, and required of every stored dataset's mart by tests/test_model_completeness.py. Every
# place_key column has a relationships test against dim_place (_model_yml). Where place declares
# `level`, a generated warning test checks each place is read at one level (one_level_per_place).
#
# Two more schema properties: `sourceModel`, a generated model of the source to read instead of int_<source> (its
# period model, int_<source>_by_<period>); and `calendar`, {model: <a reference model>, joinOn: {<its column>: <the
# source model's column>}}, a left join on the reference model's key whose columns a property reads as
# sourceField `calendar.<column>` (the row-count test still holds every row to one).
MART_SOURCE = "source"
SOURCE_MODEL = "sourceModel"
CALENDAR = "calendar"
DERIVED_BY = "derivedBy"
OTHERWISE_WARNS = "otherwiseWarns"
CANDIDATE_KEY = "candidateKey"
CONFORMED = "conformedDimensions"
CONFORMED_DIMENSIONS = ("place", "condition", "time")
KEYED_BY = ("key", "name", "label")
# The fields each dimension's binding declares (beside `column`), required first, then optional.
CONFORMED_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "place": (("keyedBy",), ("level",)),
    "condition": (("keyedBy",), ()),
    "time": (("grain",), ()),
}


def _custom_props(item: Mapping[str, Any]) -> dict[str, Any]:
    return {str(p.get("property")): p.get("value") for p in item.get("customProperties") or []}


def mart_source(contract: Contract) -> str | None:
    """The catalogued dataset a generated mart reads (its schema's `source`), or None for a hand-written model."""
    value = _custom_props((contract.raw.get("schema") or [{}])[0]).get(MART_SOURCE)
    return None if value is None else str(value)


def conformed_dimensions(contract: Contract) -> dict[str, dict[str, Any]] | None:
    """How a mart is keyed to each conformed dimension, as its contract declares it (None when it declares none).
    Refuses a declaration that leaves a dimension out, names a column the mart doesn't have, or gives no reason."""
    declared = _custom_props((contract.raw.get("schema") or [{}])[0]).get(CONFORMED)
    if declared is None:
        return None
    columns = {str(p["name"]) for p in _mart_properties(contract)}
    out: dict[str, dict[str, Any]] = {}
    for dim in CONFORMED_DIMENSIONS:
        binding = declared.get(dim) if isinstance(declared, Mapping) else None
        if not isinstance(binding, Mapping):
            raise ValueError(
                f"{contract.id}: conformedDimensions declares {dim} as {{column: ...}} or {{none: why}}"
            )
        if "none" in binding:
            if set(binding) != {"none"} or not str(binding["none"]).strip():
                raise ValueError(f"{contract.id}: conformedDimensions.{dim} none gives its reason, alone")
        else:
            _check_binding(contract.id, dim, binding, columns)
        out[dim] = dict(binding)
    extra = sorted(set(declared) - set(CONFORMED_DIMENSIONS))
    if extra:
        raise ValueError(f"{contract.id}: conformedDimensions has no dimension {extra[0]!r}")
    return out


def _check_binding(model: str, dim: str, binding: Mapping[str, Any], columns: set[str]) -> None:
    required, optional = CONFORMED_FIELDS[dim]
    where = f"{model}: conformedDimensions.{dim}"
    if str(binding.get("column")) not in columns:
        raise ValueError(f"{where} names a column the mart doesn't have")
    missing = [f for f in required if f not in binding]
    unknown = sorted(set(binding) - {"column", *required, *optional})
    if missing or unknown:
        raise ValueError(
            f"{where} declares column and {', '.join(required)} (optional: {', '.join(optional) or 'none'})"
        )
    if "keyedBy" in binding and binding["keyedBy"] not in KEYED_BY:
        raise ValueError(f"{where} keyedBy is one of {', '.join(KEYED_BY)}")
    if "level" in binding and str(binding["level"]) not in columns:
        raise ValueError(f"{where} level names a column the mart doesn't have")
    if "grain" in binding and not (isinstance(binding["grain"], str) and binding["grain"].strip()):
        raise ValueError(f"{where} grain is named in words")


def _declared(value: Any, path: str) -> Any:
    """What sits at a dotted path of declared properties, or None."""
    for key in [k for k in path.split(".") if k]:
        value = value.get(key) if isinstance(value, Mapping) else None
    return value


def _fact(value: Any, path: str, owner: str) -> Any:
    value = _declared(value, path)
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if value is None or isinstance(value, Mapping | list):
        raise ValueError(f"{owner} declares no single {path} for a mart to read")
    return value


def _resolve(value: Any, ds: Dataset) -> Any:
    """A derivedBy value with any sourceContract or catalog fact read from where it is declared."""
    if isinstance(value, Mapping) and set(value) == {"sourceContract"}:
        return _fact(_custom_props(ds.contract.raw), str(value["sourceContract"]), ds.contract.id)
    if isinstance(value, Mapping) and set(value) == {"catalog"}:
        return _fact(ds.entry.model_dump(), str(value["catalog"]), f"catalog/{ds.id}")
    return value


def _value_sql(value: Any, ds: Dataset, known: frozenset[str] = frozenset()) -> str:
    value = _resolve(value, ds)
    if isinstance(value, Mapping) and set(value) == {"concat"}:
        return _derived_sql(value, ds, known)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return _lit(value)
    raise ValueError(
        "a derivedBy value must be text, a number, true or false, a concat, or a sourceContract or catalog "
        f"fact: {value!r}"
    )


def _one_of_sql(col: str, cond: Mapping[str, Any], ds: Dataset) -> str:
    """Text compared trimmed, as equals: the row's value is one of a list the model contract quotes, or one its
    source contract declares, so a publisher's list is written once."""
    value = cond["oneOf"]
    if isinstance(value, Mapping) and set(value) == {"sourceContract"}:
        value = _declared(_custom_props(ds.contract.raw), str(value["sourceContract"]))
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise ValueError(
            "a derivedBy oneOf lists the text values it matches, or names a non-empty list of texts the source "
            f"contract declares, as {{sourceContract: <property>}}: {dict(cond)!r}"
        )
    return f"trim(cast({col} as varchar)) in ({', '.join(_lit(v) for v in value)})"


# The numeric tests: below leaves the cut point itself out, atMost takes it in.
_CUT_POINTS = {"below": "<", "atMost": "<="}


def _condition_sql(cond: Mapping[str, Any], ds: Dataset) -> str:
    if "all" in cond:
        if set(cond) != {"all"}:
            raise ValueError(f"a derivedBy all stands alone, with its conditions inside it: {dict(cond)!r}")
        parts = cond["all"]
        if not isinstance(parts, list) or len(parts) < 2:
            raise ValueError(f"a derivedBy all lists two or more conditions: {dict(cond)!r}")
        return "(" + " and ".join(_condition_sql(c, ds) for c in parts) + ")"
    tests = sorted(set(cond) - {"column"})
    if "column" not in cond or len(tests) != 1:
        raise ValueError(f"a derivedBy condition names its column and one test: {dict(cond)!r}")
    col, test, value = _q(str(cond["column"])), tests[0], cond[tests[0]]
    if test == "filled" and isinstance(value, bool):
        return f"{col} is {'not ' if value else ''}null"
    if test == "blank" and value is True:
        return f"nullif(trim(cast({col} as varchar)), '') is null"
    if test == "equals":
        # Text is compared trimmed whether the contract writes it or reads it from a declared fact.
        value = _resolve(value, ds)
        target = f"trim(cast({col} as varchar))" if isinstance(value, str) else col
        return f"{target} = {_value_sql(value, ds)}"
    if test == "oneOf":
        return _one_of_sql(col, cond, ds)
    if test in _CUT_POINTS:
        return f"{col} {_CUT_POINTS[test]} {_value_sql(value, ds)}"
    if test == "matches":
        if not isinstance(value, str):
            raise ValueError(f"a derivedBy matches gives its regular expression as text: {dict(cond)!r}")
        return f"regexp_full_match(cast({col} as varchar), {_lit(value)})"
    raise ValueError(
        f"unknown derivedBy test {test!r} (filled, blank, equals, oneOf, below, atMost, matches, all)"
    )


def _part_sql(part: Any, ds: Dataset, known: frozenset[str] = frozenset()) -> str:
    if isinstance(part, Mapping) and set(part) == {"text"}:
        return _lit(str(part["text"]))
    if isinstance(part, str):
        # `||` gives null when any part is null, which would fail the mart's not-null constraint at build time:
        # refused here instead, so a concat reads only columns the source contract requires on every row, or,
        # inside a cases branch, a column that branch's conditions have already shown is filled (`known`).
        required = part in ds.contract.column_names and ds.contract.column(part).required
        if not required and part not in known:
            raise ValueError(
                f"a concat part reads a column the source contract {ds.contract.id} declares required, or one "
                f"its cases branch has shown is filled: {part!r}"
            )
        return _q(part)
    raise ValueError(f"a concat part is a column name or {{text: ...}}: {part!r}")


def _filled_when_true(cond: Mapping[str, Any]) -> set[str]:
    """The columns a condition shows are filled when it holds (filled: true, equals, oneOf or matches a value, or
    each part of an all)."""
    if set(cond) == {"all"} and isinstance(cond["all"], list):
        return set().union(*(_filled_when_true(c) for c in cond["all"] if isinstance(c, Mapping)))
    if cond.get("filled") is True or "equals" in cond or "oneOf" in cond or "matches" in cond:
        return {str(cond.get("column"))}
    return set()


def _filled_when_false(cond: Mapping[str, Any]) -> set[str]:
    """The columns a condition shows are filled when it fails (filled: false, or blank: true)."""
    if cond.get("filled") is False or cond.get("blank") is True:
        return {str(cond.get("column"))}
    return set()


NEWEST_OVER = "newestOver"


# The logical types whose largest value is the newest: a date, a timestamp or a number, never text (a date written
# as text, such as 11/20/2026, sorts by its characters).
NEWEST_OVER_TYPES = frozenset({"date", "timestamp", "integer", "number"})


def _newest_over_sql(spec: Any, ds: Dataset) -> str:
    """A newestOver window: is this row's column the largest among the rows that share its `within` columns? Each
    column must be a required column of the source contract, so no row's answer is left empty by a null, and the
    column must sort as its values do (a date, timestamp or number). A live-only source is refused: a live read
    fetches only the rows a question needs, so the window would see only some of the source's releases."""
    if not isinstance(spec, Mapping) or set(spec) != {"column", "within"}:
        raise ValueError(f"a derivedBy {NEWEST_OVER} takes exactly two keys, column and within: {spec!r}")
    column, within = str(spec["column"]), spec["within"]
    if (
        not isinstance(within, list)
        or not within
        or not all(isinstance(w, str) for w in within)
        or len(set(within)) != len(within)
        or column in within
    ):
        raise ValueError(
            f"a derivedBy {NEWEST_OVER}'s within lists one or more other columns, each once: {dict(spec)!r}"
        )
    if is_live_only(ds):
        raise ValueError(
            f"a derivedBy {NEWEST_OVER} needs every row of the source, and {ds.id} is read live, a question's rows "
            "at a time; use it only on a stored source"
        )
    for c in [column, *within]:
        if c not in ds.contract.column_names:
            raise ValueError(
                f"a derivedBy {NEWEST_OVER} names {c!r}, which the source contract {ds.contract.id} doesn't "
                "declare; check the column name"
            )
        if not ds.contract.column(c).required:
            raise ValueError(
                f"a derivedBy {NEWEST_OVER} reads only columns the source contract declares required; {c!r} is "
                f"optional in {ds.contract.id}"
            )
    kind = ds.contract.column(column).logical_type
    if kind not in NEWEST_OVER_TYPES:
        raise ValueError(
            f"a derivedBy {NEWEST_OVER} picks the largest {column!r}, so it must be a date, timestamp or number; "
            f"{ds.contract.id} declares it {kind}"
        )
    over = ", ".join(_q(w) for w in within)
    return f"{_q(column)} = max({_q(column)}) over (partition by {over})"


VISIBLE_TEXT = "visibleText"


def _visible_text_column_sql(column: Any, ds: Dataset) -> str:
    """A visibleText: only a required text column of the source contract, so the result is never empty or cast."""
    declared = ds.contract.column(column) if column in ds.contract.column_names else None
    if declared is None or not declared.required or declared.logical_type != "string":
        raise ValueError(
            f"a derivedBy {VISIBLE_TEXT} names a text column the source contract {ds.contract.id} declares "
            f"required: {column!r} is not one"
        )
    return visible_text_sql(_q(column))


def _derived_sql(spec: Mapping[str, Any], ds: Dataset, known: frozenset[str] = frozenset()) -> str:
    if set(spec) == {VISIBLE_TEXT}:
        return _visible_text_column_sql(spec[VISIBLE_TEXT], ds)
    if set(spec) == {NEWEST_OVER}:
        return _newest_over_sql(spec[NEWEST_OVER], ds)
    if set(spec) == {"value"}:
        return _value_sql(spec["value"], ds, known)
    if set(spec) == {"concat"}:
        return " || ".join(_part_sql(c, ds, known) for c in spec["concat"])
    if set(spec) in ({"cases", "otherwise"}, {"cases", "otherwise", OTHERWISE_WARNS}):
        _check_otherwise_warns(spec)
        # A branch is reached only when every earlier condition failed, so a column an earlier condition tests as
        # empty (filled: false, blank: true) is filled in every later branch, as is one its own condition tests
        # as filled.
        whens, seen = [], set(known)
        for c in spec["cases"]:
            when = c["when"]
            then = _value_sql(c["then"], ds, frozenset(seen | _filled_when_true(when)))
            whens.append((_condition_sql(when, ds), then))
            seen |= _filled_when_false(when)
        otherwise = _value_sql(spec["otherwise"], ds, frozenset(seen))
        if all(then == otherwise for _, then in whens):
            # Every branch gives the same value: it is that value, on every row, whatever the column holds.
            return otherwise
        branches = "".join(f" when {when} then {then}" for when, then in whens)
        return f"case{branches} else {otherwise} end"
    raise ValueError(
        "a derivedBy declares value, concat, visibleText, newestOver, or cases and otherwise (optionally "
        f"otherwiseWarns): {dict(spec)!r}"
    )


def _uses_newest_over(value: Any) -> bool:
    """Whether a derivedBy is a newestOver, which no other form can hold."""
    return isinstance(value, Mapping) and NEWEST_OVER in value


def _reads_a_source(value: Any) -> bool:
    """Whether a derivedBy reads anything from a source: a sourceContract or catalog fact, a concat, a
    visibleText or a newestOver."""
    if isinstance(value, Mapping):
        return bool({"sourceContract", "catalog", "concat", VISIBLE_TEXT, NEWEST_OVER} & set(value)) or any(
            _reads_a_source(v) for v in value.values()
        )
    if isinstance(value, list):
        return any(_reads_a_source(v) for v in value)
    return False


def hand_written_derived_sql(spec: Mapping[str, Any]) -> str:
    """The SQL expression a hand-written model's derivedBy declares, which its SQL must write exactly: compiled as a
    generated mart's is. A hand-written model has no one source, so its derivedBy gives only literal values and
    tests its own columns; one that reads a source's fact or a source's column (concat, visibleText) is
    refused."""
    if _reads_a_source(spec):
        raise ValueError(
            f"a hand-written model's derivedBy gives literal values only, reading no source fact: {dict(spec)!r}"
        )
    return _derived_sql(spec, cast(Dataset, None))


def _check_otherwise_warns(spec: Mapping[str, Any]) -> None:
    """Refuse an otherwiseWarns whose warning test could misfire or could not name the value: it must be true, on a
    cases derivation with an otherwise, every outcome literal text (so the declared-values test reads the same list
    and no case resolves later to the otherwise's text), and an otherwise no case gives."""
    if OTHERWISE_WARNS not in spec:
        return
    if set(spec) != {"cases", "otherwise", OTHERWISE_WARNS}:
        raise ValueError(
            f"a derivedBy's {OTHERWISE_WARNS} goes only on cases with an otherwise: {dict(spec)!r}"
        )
    if spec[OTHERWISE_WARNS] is not True:
        raise ValueError(
            f"a derivedBy's {OTHERWISE_WARNS} must be true (leave it out for no warning): {dict(spec)!r}"
        )
    cases = spec["cases"]
    if not isinstance(cases, list) or not all(isinstance(c, Mapping) and "then" in c for c in cases):
        raise ValueError(f"a derivedBy's cases are a list of {{when, then}}: {dict(spec)!r}")
    if _labels(spec) is None or spec["otherwise"] in [c["then"] for c in cases]:
        raise ValueError(
            f"a derivedBy with {OTHERWISE_WARNS} gives literal text in every case and its otherwise, and an "
            f"otherwise that no case gives: {dict(spec)!r}"
        )


def _labels(spec: Mapping[str, Any]) -> list[str] | None:
    """Every text a cases derivation can give, in declared order, or None when any outcome isn't literal text."""
    if "cases" not in spec:
        return None
    outcomes = [c["then"] for c in spec["cases"]] + [spec["otherwise"]]
    return list(dict.fromkeys(outcomes)) if all(isinstance(o, str) for o in outcomes) else None


def _mart_properties(contract: Contract) -> list[Mapping[str, Any]]:
    return list((contract.raw.get("schema") or [{}])[0].get("properties") or [])


def mart_flag_columns(contract: Contract, registry: Registry) -> frozenset[str]:
    """A generated mart's columns that carry its source's flag or that flag's meaning: each column whose sourceField
    is a source-contract column with flagFor, or the <flag>_meaning the intermediate model adds for one."""
    source = mart_source(contract)
    if source is None:
        return frozenset()
    flags = [c for c in registry.get(source).contract.columns if c.flag_for is not None]
    # The intermediate model adds <flag>_meaning only where the contract lists the flag's codes (derived_columns).
    fields = {c.name for c in flags} | {f"{c.name}_meaning" for c in flags if c.flag_codes}
    # A mart reading a period model names that model's copies of them (period_lineage).
    lineage = period_lineage(registry.get(source)).get(mart_input(contract), {})
    fields |= {n for col, read in lineage.items() if read in fields for n in (col, f"{col}_meaning")}
    return _reading(contract, frozenset(fields))


def view_flag_columns(contract: Contract, mart: Contract, registry: Registry) -> frozenset[str]:
    """A view's columns that pass through its mart's flag or flag meaning (mart_flag_columns), under the view's
    own names."""
    return _reading(contract, mart_flag_columns(mart, registry))


def _reading(contract: Contract, fields: frozenset[str]) -> frozenset[str]:
    """The model's columns that read one of ``fields`` (their sourceField, else their own name); a column the
    model derives reads none."""
    return frozenset(
        str(p["name"])
        for p in _mart_properties(contract)
        if DERIVED_BY not in _custom_props(p)
        and str(_custom_props(p).get("sourceField") or p["name"]) in fields
    )


def mart_may_be_empty(contract: Contract, registry: Registry) -> frozenset[str]:
    """The mart's columns that pass through, unchanged and under the same name, a column its source's contract
    expects to be empty in a clean read: one declared mayBeEmpty (a note the publisher rarely writes) or a flag
    column (flagFor: empty wherever its count is published), or the meaning intermediate derives from such a flag.
    Empty
    there is expected, so the mart's not-all-empty warning would only repeat a declared fact; the source's own
    fill-rate check (quality.fill_rate_rules) skips it for the same reason."""
    source = mart_source(contract)
    if source is None or source not in {ds.id for ds in registry}:
        return frozenset()
    ds = registry.get(source)
    columns = ds.contract.columns
    # Exactly the columns quality.fill_rate_rules skips: mayBeEmpty, and a flag column (flagFor), which is empty
    # wherever its count is published.
    expected_empty = [c for c in columns if c.may_be_empty or c.flag_for is not None]
    declared = {c.name for c in expected_empty}
    # A flag's meaning (derived_columns: <flag>_meaning) is empty wherever the flag is, so it inherits the flag's.
    declared |= {f"{c.name}_meaning" for c in expected_empty if c.flag_codes}
    out = {PLACE_KEY} if _key_may_be_empty(contract, ds) else set()
    for p in _mart_properties(contract):
        custom = _custom_props(p)  # sourceField and derivedBy are custom properties, as mart_sql reads them
        name = str(p.get("name") or "")
        # Only a pass-through under the same name: a column the mart derives, or fills from another input
        # column, keeps its warning even when it shares a declared flag's name.
        if DERIVED_BY not in custom and str(custom.get("sourceField") or name) == name and name in declared:
            out.add(name)
    return frozenset(out)


def _key_may_be_empty(contract: Contract, ds: Dataset) -> bool:
    """True where every row of a mart may rightly have no place_key: its source's labels are not places (no match
    declared, a network's sites, every label only part of a place). A live-only mart too: dbt builds it on fixtures
    alone, and the live read runs no check on a key it doesn't have."""
    every_label_partial = any("*" in dict(c.partial_places or ()) for c in ds.contract.columns)
    sites_only = list(ds.entry.geography) == ["surveillance_sites"]
    return (
        is_live_only(ds)
        or every_label_partial
        or sites_only
        or place_key_kind(contract, ds) in (None, "unmatched")
    )


def _pass_through(contract: Contract) -> str | None:
    """The source a generated mart reads row for row (its intermediate model, renamed only), else None (a
    hand-written, stacked, unnested, view or period model)."""
    src = mart_source(contract)
    props = _schema_props(contract)
    if src is None or mart_view(contract) is not None or STACKS in props or UNNESTS in props:
        return None
    return src if mart_input(contract) == f"int_{src}" else None


def entity_tests(
    contract: Contract, registry: Registry, by_id: Mapping[str, Contract]
) -> list[dict[str, Any]]:
    """A warning for each key a generated mart shares with another source's mart: where its source's semantic
    model declares a foreign entity naming the other source's primary entity (CROI's text store and its index,
    croi_abstract), every key in this mart exists in the other's (keys_exist_in). Two stores may hold different
    years, so a key with no partner is a warning that names it, never an error and never a row removed."""
    src = _pass_through(contract)
    if src is None:
        return []

    def columns_for(mart: Contract, read: Sequence[str]) -> list[str] | None:
        found = [next((c.name for c in mart.columns if c.source_field == r), None) for r in read]
        return None if None in found else [str(c) for c in found]

    out: list[dict[str, Any]] = []
    for entity in registry.get(src).semantic.entities:
        if entity.type != "foreign":
            continue
        for other in registry:
            own = other.semantic.primary_entity()
            if own is None or own.name != entity.name:
                continue
            for target in sorted(by_id.values(), key=lambda c: c.id):
                mine, theirs = columns_for(contract, entity.columns), columns_for(target, own.columns)
                if _pass_through(target) != other.id or mine is None or theirs is None:
                    continue
                out.append(
                    {
                        "keys_exist_in": {
                            "name": f"{contract.id}_{entity.name}_in_{target.id}",
                            "arguments": {"to": f"ref('{target.id}')", "columns": mine, "to_columns": theirs},
                            "config": {"severity": "warn"},
                        }
                    }
                )
    return out


def mart_input(contract: Contract) -> str:
    """The model a generated mart reads: its declared sourceModel, else int_<source>."""
    schema = _custom_props((contract.raw.get("schema") or [{}])[0])
    return str(schema.get(SOURCE_MODEL) or f"int_{mart_source(contract)}")


def mart_sql(contract: Contract, contract_path: str, registry: Registry, *, keyed: bool = True) -> str:
    """A generated mart's SQL: every row of its input model, each column renamed or derived as its contract says.
    ``keyed`` False is the live read's text, which has no dim_place: it leaves out a generated place_key and keeps
    a contract-derived one as derived."""
    source_id = str(mart_source(contract))
    ds = registry.get(source_id)
    model = mart_input(contract)
    if model != f"int_{source_id}" and model not in period_model_names(ds):
        raise ValueError(f"{contract.id}: sourceModel {model} is not a generated model of {source_id}")
    calendar = _custom_props((contract.raw.get("schema") or [{}])[0]).get(CALENDAR)
    columns, used = [], []
    kind = place_key_kind(contract, ds)
    for prop in _mart_properties(contract):
        custom = _custom_props(prop)
        if custom.get(GENERATED_KEY) == "conformed":
            expr = _generated_key_sql(contract, ds, kind)
            if not keyed:
                continue
        elif DERIVED_BY in custom:
            if model != f"int_{source_id}" and _uses_newest_over(custom[DERIVED_BY]):
                # The window's columns are checked against the source contract, which describes int_<source>, not
                # a period model.
                raise ValueError(
                    f"{contract.id}: a derivedBy {NEWEST_OVER} reads int_{source_id}, and this mart reads {model}"
                )
            expr = _derived_column(ds, custom[DERIVED_BY], str(prop["name"]), keyed)
        else:
            field = str(custom.get("sourceField") or prop["name"])
            if field.startswith(f"{CALENDAR}."):
                used.append(field.removeprefix(f"{CALENDAR}."))
            expr = _q(field)
        columns.append(f"  {expr} as {_q(str(prop['name']))}")
    picked, joins = _calendar_join(contract, calendar, used)
    if keyed and kind == "join":
        picked += f", pk.{_q(PLACE_KEY)} as {_q('_place_key')}"
        joins.append(_place_key_join(contract, ds, model))
    frm = (
        "(" + _select("src.*" + picked, " ".join([f"{_ref(model)} as src", *joins])) + ") as base"
        if joins
        else _ref(model)
    )
    body = "select\n" + ",\n".join(columns) + f"\nfrom {frm}"
    if keyed and kind == "derived":
        body = _kept_where_dim_place_has_it(body)
    return (
        f"-- {HEADER.format(src=contract_path)}\n"
        f"-- Every row of {model}, none removed, added or summed: each column is renamed from its contract's\n"
        "-- sourceField, or written from its derivedBy declaration, which qualifies a row and decides nothing.\n"
        f"{body}\n"
    )


def _derived_column(ds: Dataset, spec: Any, name: str, keyed: bool) -> str:
    """A derived column's expression; the dbt mart's place_key is empty on a part of a place."""
    expr = _derived_sql(spec, ds)
    return _only_where_whole(ds, expr) if keyed and name == PLACE_KEY else expr


def _generated_key_sql(contract: Contract, ds: Dataset, kind: str | None) -> str:
    """The expression of the place_key column `make contracts` wrote into a mart's contract."""
    if kind == "join":
        return _q("_place_key")
    if kind == "fixed":
        key = _lit(str(_fixed_place_key(ds)))
        only = _schema_props(contract).get(PLACE_KEY_WHERE)
        # A key is the row's own place: a row about a part of the fixed place (a ZIP code) takes none.
        return key if only is None else f"case when {_condition_sql(only, ds)} then {key} end"
    if kind == "unmatched":
        return "cast(null as varchar)"
    raise ValueError(f"{contract.id}: {ds.id} no longer gives it a {PLACE_KEY}; delete the column")


def _calendar_join(contract: Contract, calendar: Any, used: Sequence[str]) -> tuple[str, list[str]]:
    """The columns a mart picks from its calendar and the join that reads them; neither where it declares none."""
    if used and not calendar:
        raise ValueError(f"{contract.id} reads {CALENDAR}.{used[0]} but declares no {CALENDAR}")
    if not calendar:
        return "", []
    if not isinstance(calendar, Mapping) or not str(calendar.get("model") or "").strip():
        raise ValueError(
            f"{contract.id}: a {CALENDAR} names its reference model ({{model: ..., joinOn: ...}})"
        )
    join_on = calendar.get("joinOn")
    on = " and ".join(
        f"cal.{_q(str(k))} = src.{_q(str(v))}"
        for k, v in (dict(join_on) if isinstance(join_on, Mapping) else {}).items()
    )
    if not on:
        raise ValueError(f"{contract.id}: a {CALENDAR} names the columns it joins on")
    # A left join: a row the calendar has no match for (a publisher's week_end that isn't a Saturday, a year
    # outside the calendar's range) is kept with empty calendar columns. Those columns are declared not
    # required, so their tests are fill-rate warnings, never not-null errors: the row stays (ADR 0018) and its
    # empty MMWR year says the date didn't match. The row-count test still fails a join that adds rows.
    picked = "".join(f", cal.{_q(c)} as {_q(f'{CALENDAR}.{c}')}" for c in dict.fromkeys(used))
    return picked, [f"left join {_ref(str(calendar['model']))} as cal on {on}"]


def _kept_where_dim_place_has_it(body: str) -> str:
    """A mart's SELECT with its derived place_key kept only where dim_place has that key."""
    key = _q(PLACE_KEY)
    return "\n".join(
        [
            f"with facts as (\n{body}\n)",
            "",
            "-- The derived key is kept only where dim_place has it.",
            _select(f"facts.* replace (dim.{key} as {key})", "facts"),
            f"left join {_ref(DIM_PLACE_MODEL)} as dim on dim.{key} = facts.{key}",
        ]
    )


def unique_tests(contract: Contract) -> list[dict[str, Any]]:
    """A reference model's columns its contract declares unique, each tested: our own SQL computes them, so a
    repeat is an error (the one_row_per_key name the release gate holds on). generate refuses one on any
    other model, where nothing would test it."""
    unique = [str(p["name"]) for p in _mart_properties(contract) if p.get("unique")]
    if unique and model_layer(contract) != "reference":
        raise ValueError(
            f"{contract.id}: {unique[0]} is declared unique, which is tested only on a reference model; declare "
            "a candidateKey instead"
        )
    return [
        {
            "one_row_per_key": {
                "name": f"{contract.id}_one_row_per_{name}",
                "arguments": {"columns": [name]},
            }
        }
        for name in unique
    ]


# How a mart's condition column starts the text of a row that names no condition ("none: a blank footer row").
NO_CONDITION = "none: "


def check_condition_literals(contract: Contract, ds: Dataset) -> None:
    """Refuse a mart keyed to its condition by label whose column is written from the contract or catalog with a
    text that names no condition of its source: one the catalog's condition labels don't list or, where the catalog
    lists none, that no series of the semantic model reads. A text starting NO_CONDITION, and a cases column's
    otherwise, are for rows that name no condition, so they aren't checked. A column that passes the publisher's
    label through is queued by flag_unmapped_labels instead."""
    binding = (conformed_dimensions(contract) or {}).get("condition") or {}
    if binding.get("keyedBy") != "label":
        return
    spec = _custom_props(_mart_prop(contract, str(binding["column"])) or {}).get(DERIVED_BY) or {}
    given = [_resolve(spec["value"], ds)] if "value" in spec else [c["then"] for c in spec.get("cases", [])]
    listed = ds.condition_labels
    known = listed or [s.condition for s in ds.semantic.series]
    for text in given:
        if isinstance(text, str) and not text.startswith(NO_CONDITION) and text not in known:
            where = (
                f"condition label catalog/{ds.id} lists" if listed else f"condition semantic/{ds.id} names"
            )
            raise ValueError(
                f"{contract.id}: its condition column {binding['column']} gives {text!r}, which is not a {where}"
            )


def gbd_scope_tests(contract: Contract) -> list[dict[str, Any]]:
    """dim_gbd_scope's join, as its contract states it: every (dataset, condition) is a label of that dataset in
    dim_condition. Both are built from our own declarations, so a miss is an error (a rows_match name)."""
    if contract.id != DIM_GBD_SCOPE.stem:
        return []
    return [
        {
            "keys_exist_in": {
                "name": f"{contract.id}_condition_rows_match_{DIM_CONDITION.stem}",
                "arguments": {
                    "to": f"ref('{DIM_CONDITION.stem}')",
                    "columns": ["dataset", "condition"],
                    "to_columns": ["dataset", "label"],
                },
            }
        }
    ]


def calendar_tests(contract: Contract, by_id: Mapping[str, Contract], live: bool) -> list[dict[str, Any]]:
    """For a mart that joins a calendar: refuse a joinOn that could match two of its rows (the reference model's
    primary key, or a column its contract declares unique, is covered), and warn on the rows whose join columns
    are filled but that match none, which the left join keeps with empty calendar columns. No test on a live
    mart, whose tests are the live read's too."""
    calendar = _schema_props(contract).get(CALENDAR)
    if not calendar:
        return []
    model, join_on = str(calendar["model"]), {str(k): str(v) for k, v in calendar["joinOn"].items()}
    reference = by_id.get(model)
    if reference is None:
        raise ValueError(f"{contract.id}: its {CALENDAR} model {model} has no model contract")
    key = set(primary_key(reference))
    unique = {str(p["name"]) for p in _mart_properties(reference) if p.get("unique")}
    if not ((key and key <= set(join_on)) or unique & set(join_on)):
        raise ValueError(
            f"{contract.id}: its {CALENDAR} joinOn covers neither {model}'s primary key "
            f"({', '.join(sorted(key))}) nor a column it declares unique, so one row could match many"
        )
    if live:
        return []
    named = _view_names(contract)
    missing = sorted(set(join_on.values()) - set(named))
    if missing:
        raise ValueError(
            f"{contract.id}: a mart carries the columns it joins its {CALENDAR} on ({missing[0]})"
        )
    columns = [named[v] for v in join_on.values()]
    return [
        {
            "keys_exist_in": {
                "name": f"{contract.id}_weeks_in_{model}",
                "arguments": {"to": f"ref('{model}')", "columns": columns, "to_columns": list(join_on)},
                "config": {
                    "severity": "warn",
                    "where": " and ".join(f"{_q(c)} is not null" for c in columns),
                },
            }
        }
    ]


def week_ending_tests(ds: Dataset) -> list[dict[str, Any]]:
    """For a source whose staging computes week-ending dates (mmwr_week_ending): every staged year, week and date
    is a row of mmwr_calendar. Both are our own SQL's copy of CDC's week rule, so a difference is an error (a
    rows_match name, which the release gate holds on). Years the calendar doesn't cover are left to the mart's
    warning."""
    columns = {c.source_field: c.name for c in ds.contract.columns}
    tests = []
    for _ext, args in _staging_steps(ds):
        if isinstance(args, mmwr_week_ending.Args):
            year, week, date = (columns[f] for f in (args.year_field, args.week_field, args.into))
            where = (
                f"{_q(date)} is not null and {_q(year)} between "
                "{{ var('mmwr_first_year') }} and {{ var('mmwr_last_year') }}"
            )
            tests.append(
                {
                    "keys_exist_in": {
                        "name": f"stg_{ds.id}_{date}_rows_match_mmwr_calendar",
                        "arguments": {
                            "to": "ref('mmwr_calendar')",
                            "columns": [year, week, date],
                            "to_columns": ["mmwr_year", "mmwr_week", "week_end"],
                        },
                        "config": {"where": where},
                    }
                }
            )
    return tests


def mart_tests(contract: Contract) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """A generated mart's own tests: its row count equals int_<source>'s; each cases column gives only the labels
    its contract declares, and never its otherwise where the contract marks that otherwiseWarns (a warning); a
    declared candidate key (not yet confirmed as the key) holds, as a warning; and, where
    its conformed place declares a level, each place has one level, as a warning."""
    source_model, model = mart_input(contract), contract.id
    tests: list[dict[str, Any]] = [
        {
            "dbt_expectations.expect_table_row_count_to_equal_other_table": {
                "name": f"{model}_rows_match_{source_model}",
                "arguments": {"compare_model": f"ref('{source_model}')"},
            }
        }
    ]
    candidate = _custom_props((contract.raw.get("schema") or [{}])[0]).get(CANDIDATE_KEY)
    if candidate:
        tests.append(
            {
                "one_row_per_key": {
                    "name": f"{model}_candidate_key_holds",
                    "arguments": {"columns": [str(c) for c in candidate]},
                    "config": {"severity": "warn"},
                }
            }
        )
    place = (conformed_dimensions(contract) or {}).get("place") or {}
    if "level" in place:
        # A mart whose places are of mixed kinds names the column giving each row's kind (conformedDimensions
        # place.level). A place read at two levels (a state row and a national row under one key) would mix kinds
        # in one comparison, so it warns: the rows are kept and the warning names the place (hard rule 2).
        tests.append(
            {
                "one_level_per_place": {
                    "name": f"{model}_one_level_per_place",
                    "arguments": {"place": str(place["column"]), "level": str(place["level"])},
                    "config": {"severity": "warn"},
                }
            }
        )
    return tests, derived_by_tests(contract)


def derived_by_tests(contract: Contract) -> dict[str, list[dict[str, Any]]]:
    """Each cases column's tests, from its derivedBy: it gives only the labels its contract declares, and never its
    otherwise where the contract marks that otherwiseWarns (a warning). For a generated mart and for a hand-written
    one alike: a hand-written model's SQL writes the declared expression itself (tests/test_transform_gen.py
    checks it does), so its contract still decides the labels."""
    model = contract.id
    column_tests: dict[str, list[dict[str, Any]]] = {}
    for prop in _mart_properties(contract):
        spec = _custom_props(prop).get(DERIVED_BY) or {}
        if not isinstance(spec, Mapping):
            raise ValueError(f"{model}.{prop['name']}: a derivedBy is a mapping: {spec!r}")
        _check_otherwise_warns(spec)
        labels = _labels(spec)
        if labels:
            column_tests[str(prop["name"])] = [
                {
                    "accepted_values": {
                        "name": f"{model}_{prop['name']}_declared",
                        # Written as SQL literals: dbt's accepted_values doesn't escape a quote in a label.
                        "arguments": {"values": [_lit(label) for label in labels], "quote": False},
                    }
                }
            ]
        if OTHERWISE_WARNS in spec:
            # The fallback passes the declared-values test above, so a label the contract never listed would pass
            # every test: warn when any row takes it (#643). Nothing is removed; the row keeps its fallback.
            column_tests.setdefault(str(prop["name"]), []).append(
                {
                    "dbt_expectations.expect_column_values_to_not_be_in_set": {
                        "name": f"{model}_{prop['name']}_never_otherwise",
                        "arguments": {"value_set": [_lit(spec["otherwise"])], "quote_values": False},
                        "config": {"severity": "warn"},
                    }
                }
            )
    return column_tests


# A data product's view (ADR 0020, proposed: one curated view per ODPS output port) declares `view` in place of
# `source`: {model: <a generated mart>, where: {column: <a column of that mart>, in: [<value>, ...]}}, the where
# optional. Its rows are the mart's rows whose column holds one of the values, compared exactly as stored; none is
# changed, summed or added, so every flag, its meaning, its status and the row's provenance pass through. Each
# column is the mart column its sourceField names (or its own name), with the same physical type; derivedBy may
# give only {value: ...}, one value on every row (such as the source id), because a view curates and never
# computes. Where the where column holds the source's condition labels (the mart's condition column keyed by
# label, or a column passing through the source column the catalog and semantic model name as the condition's),
# each value must be one of the labels the catalog entry lists; where it passes through a source column that
# declares an enum, one of the enum's values. So a misspelt value fails here, not as an empty port. A view
# keeps every column of its mart, each carrying the mart column's declaration unchanged (type, unit, required,
# codes, description; only the where column may describe itself), so no flag, status or provenance column can be
# left behind and no description can drift from the mart's. Where the where makes part of a description untrue of
# the port, the column declares a viewNote, one short text the generator writes after the mart's description, which
# stays first and unchanged; never on the where column or a derivedBy one, which the view describes itself. A
# derivedBy value goes only on a column the mart
# lacks, and a source_id value must name the mart's own source. A view also declares its own conformedDimensions.
# Views over live-only marts are refused until the live read runs them (live.py runs only fct_<id>).
# "View" names the data product's port, not dbt's materialization: each is materialized as a table like every
# mart, so its contract is enforced (dbt doesn't enforce one on a view) and a release can ship the
# port as its own file.
VIEW = "view"
# The custom property of a view's column whose text follows its mart's description (see VIEW).
COLUMN_NOTE = "viewNote"
# The physical types a view's one literal value may be declared as, by the value's YAML type.
_LITERAL_TYPES: dict[type, tuple[str, ...]] = {
    str: ("VARCHAR",),
    int: ("BIGINT", "INTEGER"),
    float: ("DOUBLE", "DECIMAL"),
}
# The dbt tag on every data product view, so `dbt build -s tag:data_product` builds the ports alone.
PRODUCT_TAG = "data_product"


def mart_view(contract: Contract) -> Mapping[str, Any] | None:
    """A data product view's declaration (its schema's `view`), or None when the model is not a view."""
    value = _custom_props((contract.raw.get("schema") or [{}])[0]).get(VIEW)
    if value is None:
        return None
    if not isinstance(value, Mapping) or not str(value.get("model") or "").strip():
        raise ValueError(f"{contract.id}: a {VIEW} names the mart it reads ({{model: ..., where: ...}})")
    unknown = sorted(set(value) - {"model", "where"})
    if mart_source(contract) is not None:
        raise ValueError(f"{contract.id}: a model declares a {VIEW} or a {MART_SOURCE}, not both")
    if unknown:
        raise ValueError(f"{contract.id}: a {VIEW} declares model and where only, not {unknown[0]}")
    return value


def _view_where(contract: Contract, view: Mapping[str, Any]) -> tuple[str, list[str]] | None:
    where = view.get("where")
    if where is None:
        return None
    values = where.get("in") if isinstance(where, Mapping) else None
    if (
        not isinstance(where, Mapping)
        or set(where) != {"column", "in"}
        or not isinstance(where["column"], str)
        or not where["column"].strip()
        or not isinstance(values, list)
        or not values
        or not all(isinstance(v, str) and v for v in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError(f"{contract.id}: a {VIEW} where is {{column: c, in: [<distinct text>, ...]}}")
    return where["column"], [str(v) for v in values]


def _view_where_sql(where: tuple[str, list[str]] | None) -> str:
    if where is None:
        return ""
    column, values = where
    return f"{_q(column)} in ({', '.join(_lit(v) for v in values)})"


def ports_of(models: Sequence[tuple[Path, Contract]]) -> dict[str, tuple[str, str | None]]:
    """Each model contract's version and the mart it views, or None: what a topic product's ports are read from."""
    return {c.id: (c.version, (mart_view(c) or {}).get("model")) for _p, c in models}


def view_mart(
    contract: Contract, models: Mapping[str, Contract], registry: Registry
) -> tuple[Contract, Dataset]:
    """The generated mart a view reads and that mart's source dataset, after checking the view against both."""
    view = mart_view(contract) or {}
    mart = models.get(str(view.get("model")))
    if mart is None or mart_source(mart) is None or mart_view(mart) is not None:
        raise ValueError(f"{contract.id}: {VIEW} model {view.get('model')} is not a generated mart")
    ds = registry.get(str(mart_source(mart)))
    if is_private(ds):
        raise ValueError(
            f"{contract.id}: {mart.id} is private-tier, and a data product view is never built on one"
        )
    if is_live_only(ds):
        raise ValueError(
            f"{contract.id}: {mart.id} is read live, and the live read runs only fct_{ds.id}; a view over it waits "
            "for the live read to run views"
        )
    columns = {str(p["name"]): p for p in _mart_properties(mart)}
    types = {name: p.get("physicalType") for name, p in columns.items()}
    where_column = (_view_where(contract, view) or ("", []))[0]
    if where_column and where_column not in columns:
        raise ValueError(f"{contract.id}: {VIEW} where reads {where_column}, which {mart.id} doesn't have")
    _check_column_notes(contract, where_column)
    for prop in _mart_properties(contract):
        custom = _custom_props(prop)
        if DERIVED_BY in custom:
            spec = custom[DERIVED_BY]
            value = spec.get("value") if isinstance(spec, Mapping) else None
            if (
                not isinstance(spec, Mapping)
                or set(spec) != {"value"}
                or isinstance(value, bool)
                or not isinstance(value, (str, int, float))
            ):
                raise ValueError(
                    f"{contract.id}: a view's derivedBy gives one literal value only ({prop['name']})"
                )
            if prop["name"] in columns:
                raise ValueError(
                    f"{contract.id}: {prop['name']} is a column of {mart.id}, so the view passes it through "
                    "and never gives it a value"
                )
            if prop["name"] == "source_id" and value != ds.id:
                raise ValueError(f"{contract.id}: source_id names {value!r}, but {mart.id} reads {ds.id}")
            literal_types = _LITERAL_TYPES.get(type(value), ())
            if str(prop.get("physicalType") or "").upper() not in literal_types:
                raise ValueError(
                    f"{contract.id}: {prop['name']}'s value {value!r} is {' or '.join(literal_types) or 'no literal type'}, "
                    f"not {prop.get('physicalType')}"
                )
            continue
        field = str(custom.get("sourceField") or prop["name"])
        if field not in columns:
            raise ValueError(f"{contract.id}: {prop['name']} reads {field}, which {mart.id} doesn't have")
        if prop.get("physicalType") != types[field]:
            raise ValueError(
                f"{contract.id}: {prop['name']} must have {mart.id}'s {field} type, {types[field]}"
            )
        # The column is the mart's, so it carries the mart's declaration: type, unit, required, codes, missing
        # codes and description. Only the where column may describe itself, since the view narrows its values.
        differs = _view_column_differs(prop, columns[field], describe=field == where_column)
        if differs:
            raise ValueError(
                f"{contract.id}: {prop['name']} must carry {mart.id}'s {field} {differs} unchanged"
            )
    where = _view_where(contract, view)
    if where is not None:
        column, values = where
        _check_where_values(contract, mart, ds, column, values)
        if column not in _view_read(contract):
            raise ValueError(f"{contract.id}: a {VIEW} selects the column its where reads ({column})")
    left_out = sorted(set(columns) - _view_read(contract))
    if left_out:
        raise ValueError(
            f"{contract.id}: a {VIEW} keeps every column of {mart.id}, its flags, statuses and provenance "
            f"included; it leaves out {', '.join(left_out)}"
        )
    view_dims = conformed_dimensions(contract)
    if view_dims is None:
        raise ValueError(f"{contract.id}: a {VIEW} declares its conformedDimensions")
    named = _view_names(contract)
    mart_dims = conformed_dimensions(mart)
    if mart_dims is not None:
        expected = {
            dim: ({**b, "column": named[str(b["column"])]} if "column" in b else dict(b))
            for dim, b in mart_dims.items()
        }
        if view_dims != expected:
            raise ValueError(
                f"{contract.id}: a {VIEW} declares {mart.id}'s conformedDimensions, with its own column names"
            )
    _view_candidate_key(contract, mart)
    mart_limits = _limitations(mart)
    if mart_limits and mart_limits not in _limitations(contract):
        raise ValueError(
            f"{contract.id}: a {VIEW}'s limitations carry {mart.id}'s word for word, open questions included"
        )
    return mart, ds


def _check_column_notes(contract: Contract, where_column: str) -> None:
    """Refuse a viewNote that isn't text, or sits on a column the view describes itself (see VIEW)."""
    for prop in _mart_properties(contract):
        custom = _custom_props(prop)
        if COLUMN_NOTE not in custom:
            continue
        note = custom[COLUMN_NOTE]
        if not isinstance(note, str) or not note.strip() or note != note.strip():
            raise ValueError(
                f"{contract.id}: {prop['name']}'s {COLUMN_NOTE} is a short text, with no spaces around it"
            )
        if DERIVED_BY in custom or str(custom.get("sourceField") or prop["name"]) == where_column:
            raise ValueError(
                f"{contract.id}: {prop['name']} takes no {COLUMN_NOTE}: the view writes its description itself, "
                "so say it there"
            )


def _noted(description: Any, note: Any) -> Any:
    """A view column's description: its mart's, then the view's note where it declares one."""
    return description if note is None else " ".join(filter(None, (description, note)))


def _source_column(mart: Contract, ds: Dataset, column: str) -> str | None:
    """The source contract's column a mart column passes through as it is, through a period model's lineage too;
    None where the mart or the period model works the column out."""
    prop = next(p for p in _mart_properties(mart) if p["name"] == column)
    custom = _custom_props(prop)
    if DERIVED_BY in custom:
        return None
    field: str | None = str(custom.get("sourceField") or column)
    model = mart_input(mart)
    if model != f"int_{ds.id}":
        field = period_lineage(ds).get(model, {}).get(str(field))
    return field if field in ds.contract.column_names else None


def _holds_labels(mart: Contract, ds: Dataset, column: str) -> bool:
    """Whether a mart column holds the source's condition labels, by what the mart, catalog and semantic model
    declare."""
    condition = (conformed_dimensions(mart) or {}).get("condition", {})
    if condition.get("column") == column and condition.get("keyedBy") == "label":
        return True
    dimension = ds.entry.conditions.dimension
    if dimension is None or ds.semantic is None or not ds.entry.conditions.labels:
        return False
    return _source_column(mart, ds, column) == ds.semantic.dimension(dimension).column


def _declared_values(mart: Contract, ds: Dataset, column: str) -> tuple[tuple[str, ...], str]:
    """The values a mart column is declared to take, and where that is said: the catalog's condition labels, or the
    source column's enum. Empty where nothing lists them."""
    if _holds_labels(mart, ds, column):
        return tuple(ds.entry.conditions.labels), f"a condition label catalog/{ds.id} lists"
    source = _source_column(mart, ds, column)
    listed = tuple(ds.contract.column(source).enum) if source else ()
    return listed, f"a {column} value {ds.entry.contract} lists"


def _check_where_values(
    contract: Contract, mart: Contract, ds: Dataset, column: str, values: Sequence[str]
) -> None:
    """Refuse a where value the column can't hold, where a declared list says what it holds, and a where on a key
    made from a label (visibleText): no list holds its values, so a misspelt one would build an empty port."""
    spec = _custom_props(_mart_prop(mart, column) or {}).get(DERIVED_BY)
    if isinstance(spec, Mapping) and VISIBLE_TEXT in spec:
        raise ValueError(
            f"{contract.id}: a {VIEW} where reads the label as printed ({spec[VISIBLE_TEXT]}), not {column}, the "
            "key made from it"
        )
    listed, said = _declared_values(mart, ds, column)
    unlisted = [v for v in values if v not in listed]
    if listed and unlisted:
        raise ValueError(f"{contract.id}: {unlisted[0]!r} is not {said}")


def _limitations(contract: Contract) -> str:
    """A contract's description.limitations, with runs of whitespace made one space."""
    description = contract.raw.get("description")
    text = description.get("limitations") if isinstance(description, Mapping) else None
    return " ".join(str(text or "").split())


def _view_names(contract: Contract) -> dict[str, str]:
    """Each mart column a view selects (by sourceField, or by name) and the name the view gives it."""
    return {
        str(_custom_props(p).get("sourceField") or p["name"]): str(p["name"])
        for p in _mart_properties(contract)
        if DERIVED_BY not in _custom_props(p)
    }


def _view_read(contract: Contract) -> set[str]:
    """The mart columns a view selects (by sourceField, or by name)."""
    return set(_view_names(contract))


def _view_candidate_key(contract: Contract, mart: Contract) -> list[str] | None:
    """The key a view's warn test watches: its own candidateKey, which must be its mart's (with the view's column
    names) when the mart declares one, else the mart's key; None when neither declares one."""
    named = _view_names(contract)
    mart_key = _custom_props((mart.raw.get("schema") or [{}])[0]).get(CANDIDATE_KEY)
    carried = (
        [named[str(c)] for c in mart_key] if mart_key and all(str(c) in named for c in mart_key) else None
    )
    own = _custom_props((contract.raw.get("schema") or [{}])[0]).get(CANDIDATE_KEY)
    if own is None:
        return carried
    names = {str(p["name"]) for p in _mart_properties(contract)}
    if (
        not isinstance(own, list)
        or not own
        or not all(isinstance(c, str) and c in names for c in own)
        or len(set(own)) != len(own)
    ):
        raise ValueError(f"{contract.id}: a {VIEW} candidateKey lists distinct columns of the view")
    if mart_key and own != carried:
        raise ValueError(
            f"{contract.id}: a {VIEW} candidateKey is {mart.id}'s, with its own column names: {carried}"
        )
    return [str(c) for c in own]


def _view_column_differs(view: Mapping[str, Any], mart: Mapping[str, Any], *, describe: bool) -> str | None:
    """The first part of a mart column's declaration a view's column doesn't carry unchanged, or None. The name,
    the sourceField and the mart's own derivedBy (how the mart made the column) are the view's to differ in."""
    skip = {"name", "customProperties"} | ({"description"} if describe else set())
    note = _custom_props(view).get(COLUMN_NOTE)
    for key in sorted((set(view) | set(mart)) - skip):
        carried = _noted(mart.get(key), note) if key == "description" else mart.get(key)
        if view.get(key) != carried:
            return key
    own = {"sourceField", DERIVED_BY, COLUMN_NOTE}
    view_custom = {k: v for k, v in _custom_props(view).items() if k not in own}
    mart_custom = {k: v for k, v in _custom_props(mart).items() if k not in own}
    for key in sorted(set(view_custom) | set(mart_custom)):
        if view_custom.get(key) != mart_custom.get(key):
            return key
    return None


# A view contract's columns, from its `properties:` line to the next line that starts at the margin.
_VIEW_COLUMNS = re.compile(r"(?ms)^( +)properties:\n.*?(?=^\S|\Z)")
VIEW_NOTE = (
    "# `make contracts` writes these from the mart's contract, after the view's own columns (derivedBy). By hand: "
    "those,\n# the description of the column the view's where reads, and any viewNote, written after the mart's "
    "description."
)


def view_contract_text(path: str, text: str, contract: Contract, mart: Contract) -> str:
    """A view's contract with every column of its mart carried, as the mart declares it (see VIEW), so a change to a
    mart's column reaches each view of it. The view's own columns (derivedBy) come first; a column keeps the name
    the view gives it, the where column keeps the description the view gives it, and a column with a viewNote gets
    it after the mart's description.

    A view's column the mart doesn't have is refused, never dropped: its readers would lose it unannounced."""
    custom = _custom_props((contract.raw.get("schema") or [{}])[0])
    where = _view_where(contract, custom[VIEW])
    mine = {str(_custom_props(p).get("sourceField") or p["name"]): p for p in _mart_properties(contract)}
    columns = [dict(p) for p in _mart_properties(contract) if DERIVED_BY in _custom_props(p)]
    has, names = {str(p["name"]) for p in _mart_properties(mart)}, _view_names(contract)
    lost = [
        f"{p['name']} (reads {field})"
        for p in _mart_properties(contract)
        if DERIVED_BY not in _custom_props(p)
        and (
            (field := str(_custom_props(p).get("sourceField") or p["name"])) not in has
            or names[field] != p["name"]
        )
    ]
    if lost:
        raise ValueError(
            f"{path}: each column of the view reads one column of {mart.id} that no other reads, and these don't: "
            f"{', '.join(lost)}. If the mart renamed it, give the view's column the new sourceField; if it is gone, "
            "delete it from the view"
        )
    for prop in _mart_properties(mart):
        field = str(prop["name"])
        kept = [
            c for c in prop.get("customProperties") or [] if c["property"] not in ("sourceField", DERIVED_BY)
        ]
        column = {
            **prop,
            "name": mine.get(field, prop)["name"],
            "customProperties": [*kept, {"property": "sourceField", "value": field}],
        }
        note = _custom_props(mine.get(field, {})).get(COLUMN_NOTE)
        if note is not None:
            column["customProperties"].insert(-1, {"property": COLUMN_NOTE, "value": note})
        if where and field == where[0] and field in mine:
            column["description"] = mine[field].get("description")
        elif note is not None:
            column["description"] = _noted(prop.get("description"), note)
        columns.append(column)
    body = VIEW_NOTE + "\n" + yaml.safe_dump(columns, sort_keys=False, allow_unicode=True, width=116)
    out = _VIEW_COLUMNS.sub(lambda m: f"{m[1]}properties:\n" + textwrap.indent(body, m[1]), text, count=1)
    doc = load_yaml(out)
    if doc["schema"] != [{**contract.raw["schema"][0], "properties": columns}]:
        raise ValueError(f"{path}: properties comes last in a view's one schema object")
    return out


def _mart_enums(contract: Contract, registry: Registry) -> dict[str, list[dict[str, Any]]]:
    """The enum each of a mart's flag columns carries: its source flag column's own, empty where the source has none.
    Empty altogether when neither the source nor the mart has any, so there is nothing to write."""
    source = mart_source(contract)
    if source is None:
        return {}
    ds = registry.get(source)
    listed = {
        str(p["name"]): p.get("enum") or []
        for p in _mart_properties(ds.contract)
        if _custom_props(p).get("flagFor") is not None
    }
    # A mart reading a period model names that model's columns: trace them to the source's own.
    model = str(_custom_props(contract.raw["schema"][0]).get(SOURCE_MODEL))
    lineage = period_lineage(ds).get(model, {})
    fields = {
        str(p["name"]): str(_custom_props(p).get("sourceField") or p["name"])
        for p in _mart_properties(contract)
        if DERIVED_BY not in _custom_props(p)
    }
    reads = {name: lineage.get(field, field) for name, field in fields.items()}
    found = {name: listed[field] for name, field in reads.items() if field in listed}
    has = {str(p["name"]) for p in _mart_properties(contract) if p.get("enum")}
    return found if any(found.values()) or has & set(found) else {}


def mart_enum_text(path: str, text: str, enums: Mapping[str, list[dict[str, Any]]]) -> str:
    """A mart's contract text with each flag column's enum as its source contract has it (_mart_enums): written before
    the column's customProperties, or over the enum that is there, which goes when the source has none. Every other
    line stays as it was."""
    tree: Any = yaml.compose(text, Loader=yaml.SafeLoader)
    keys = {k.value: v for k, v in tree.value}
    schema = {k.value: v for k, v in keys["schema"].value[0].value}
    lines = text.splitlines(keepends=True)
    for prop in reversed(schema["properties"].value):
        at = {k.value: k.start_mark for k, _ in prop.value}
        values = {k.value: v for k, v in prop.value}
        name = str(values["name"].value)
        if name not in enums or not (enums[name] or "enum" in at):
            continue
        starts = sorted(m.line for m in at.values())
        if len(set(starts)) != len(starts) or "customProperties" not in at:
            raise ValueError(f"{path}: write {name} as a block, one key a line, with its customProperties")
        start = end = at["customProperties"].line
        if "enum" in at:
            start = at["enum"].line
            end = next((n for n in starts if n > start), values["enum"].end_mark.line)
        body = yaml.safe_dump({"enum": enums[name]}, sort_keys=False, allow_unicode=True, width=116)
        lines[start:end] = [textwrap.indent(body, " " * at["customProperties"].column)] if enums[name] else []
    return "".join(lines)


def _add_place_keys(registry: Registry, models: list[tuple[Path, Contract]], files: dict[Path, str]) -> None:
    """Write place_key into each mart contract that takes one and doesn't declare it yet, in place."""
    known = {ds.id: ds for ds in registry}
    for n, (path, contract) in enumerate(models):
        ds = known.get(str(mart_source(contract)))
        if ds is None or mart_view(contract) is not None or _mart_prop(contract, PLACE_KEY) is not None:
            continue
        if model_layer(contract) == "marts" and place_key_kind(contract, ds) is not None:
            text = files.get(path) or (registry.root / path).read_text(encoding="utf-8")
            every_row = place_key_kind(contract, ds) == "fixed" and not _schema_props(contract).get(
                PLACE_KEY_WHERE
            )
            files[path] = keyed_contract_text(
                str(path), text, contract, live=is_live_only(ds), required=every_row
            )
            models[n] = (path, parse_contract(load_yaml(files[path]), expected_id=contract.id))


def filled_contracts(
    registry: Registry,
    read: Sequence[tuple[Path, Contract]] | None = None,
    texts: Mapping[Path, str] | None = None,
) -> tuple[list[tuple[Path, Contract]], dict[Path, str]]:
    """Every model contract as it should read, and the text of those that repeat another: a mart's flag codes (its
    source's) and place_key column, and a view's columns (its mart's). ``texts`` holds the contracts generated
    whole (mart_contract.py), which are read from it, not from disk."""
    root = registry.root
    models: list[tuple[Path, Contract]] = list(model_contracts(root) if read is None else read)
    files: dict[Path, str] = dict(texts or {})
    for n, (path, contract) in enumerate(models):
        if enums := _mart_enums(contract, registry):
            text = files.get(path) or (root / path).read_text(encoding="utf-8")
            files[path] = mart_enum_text(str(path), text, enums)
            models[n] = (path, parse_contract(load_yaml(files[path]), expected_id=contract.id))
    _add_place_keys(registry, models, files)
    by_id = {c.id: c for _p, c in models}
    for n, (path, contract) in enumerate(models):
        mart = by_id.get(str((mart_view(contract) or {}).get("model")))
        if mart is not None:
            text = (root / path).read_text(encoding="utf-8")
            files[path] = view_contract_text(str(path), text, contract, mart)
            models[n] = (path, parse_contract(load_yaml(files[path]), expected_id=contract.id))
    return models, files


def view_sql(contract: Contract, contract_path: str, mart: Contract, ds: Dataset) -> str:
    """A view's SQL: the rows of its mart that its where keeps, each column selected or given its one value."""
    columns = []
    for prop in _mart_properties(contract):
        custom = _custom_props(prop)
        if DERIVED_BY in custom:
            expr = _derived_sql(custom[DERIVED_BY], ds)
        else:
            expr = _q(str(custom.get("sourceField") or prop["name"]))
        columns.append(f"  {expr} as {_q(str(prop['name']))}")
    where = _view_where_sql(_view_where(contract, mart_view(contract) or {}))
    return (
        f"-- {HEADER.format(src=contract_path)}\n"
        "-- A data product view: "
        + (f"the rows of {mart.id} its where keeps" if where else f"every row of {mart.id}")
        + ", none changed, added or summed; each column is\n"
        "-- selected from the mart as its contract's sourceField says, or one declared value on every row.\n"
        "select\n" + ",\n".join(columns) + f"\nfrom {_ref(mart.id)}\n" + (f"where {where}\n" if where else "")
    )


def _left_out_match(mart: Contract, ds: Dataset, column: str, values: Sequence[str]) -> str:
    """The mart rows whose value matches a declared one once case, outer spaces and zero-width characters are
    ignored. A value the catalog or the source contract lists is its own, not a respelling, so one the view didn't
    choose is left out of the match."""
    folded = [visible_text(v).strip().lower() for v in values]
    match = f"lower(trim({visible_text_sql(_q(column))})) in ({', '.join(_lit(v) for v in folded)})"
    listed, _said = _declared_values(mart, ds, column)
    others = [v for v in listed if v not in values and visible_text(v).strip().lower() in folded]
    if others:
        match += f" and {_q(column)} not in ({', '.join(_lit(v) for v in others)})"
    return match


def view_tests(
    contract: Contract, mart: Contract, ds: Dataset
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """A view's product tests. Errors: its row count equals the mart's rows that its where keeps, and its where
    column holds only the declared values (it can't fail while the where stands; it guards the SQL against a later
    edit). Warnings, which block nothing: the view's candidate key (its own, or its mart's) holds on the view; each
    declared value is in the data, so a label the publisher drops or renames shows as a port that lost a series; and
    no mart row is left out whose value matches a declared one once case and outer spaces are ignored, so a respelt
    label shows rather than vanishing from the port. That last test catches case and spacing only: a reworded label
    (say, "Candida auris, clinical cases") is caught by the source contract's own label rules and by the
    each-declared-present warning, not here."""
    view = mart_view(contract) or {}
    where = _view_where(contract, view)
    arguments: dict[str, Any] = {"compare_model": f"ref('{view['model']}')"}
    if where is not None:
        arguments["compare_row_condition"] = _view_where_sql(where)
    tests: list[dict[str, Any]] = [
        {
            "dbt_expectations.expect_table_row_count_to_equal_other_table": {
                "name": f"{contract.id}_rows_match_{view['model']}",
                "arguments": arguments,
            }
        }
    ]
    named = _view_names(contract)
    candidate = _view_candidate_key(contract, mart)
    if candidate:
        tests.append(
            {
                "one_row_per_key": {
                    "name": f"{contract.id}_candidate_key_holds",
                    "arguments": {"columns": candidate},
                    "config": {"severity": "warn"},
                }
            }
        )
    column_tests: dict[str, list[dict[str, Any]]] = {}
    if where is not None:
        column, values = where
        tests.append(
            {
                "dbt_expectations.expect_table_row_count_to_equal_other_table": {
                    "name": f"{contract.id}_no_respelt_{column}_left_out",
                    "arguments": {
                        "compare_model": f"ref('{view['model']}')",
                        "compare_row_condition": _left_out_match(mart, ds, column, values),
                    },
                    "config": {"severity": "warn"},
                }
            }
        )
        selected = named[column]
        column_tests[selected] = [
            {
                "accepted_values": {
                    "name": f"{contract.id}_{selected}_declared",
                    "arguments": {"values": [_lit(v) for v in values], "quote": False},
                }
            },
            {
                "dbt_expectations.expect_column_distinct_values_to_contain_set": {
                    "name": f"{contract.id}_{selected}_each_declared_present",
                    "arguments": {"value_set": [_lit(v) for v in values], "quote_values": False},
                    "config": {"severity": "warn"},
                }
            },
        ]
    return tests, column_tests


def _ref(model: str) -> str:
    return "{{ ref('" + model + "') }}"


_SELECT, _FROM = "select ", " from "


def _select(columns: str, source: str, tail: str = "") -> str:
    """One SELECT of quoted contract identifiers over a dbt ref or a CTE name (generated, never user input)."""
    return _SELECT + columns + _FROM + source + tail


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _key_sql(col: str) -> str:
    """SQL for registry.label_key (the same edge whitespace, case, dots and zero-width characters as the read
    path)."""
    return label_key_sql(_q(col))


def _period_status_column(contract: Contract) -> list[tuple[str, str, str, str]]:
    """The period_status column, where the contract declares how final the publisher says its rows are, described
    for the one case that applies to this source."""
    status = period_status_sql(contract)
    if not status:
        return []
    if contract.provisional_column:
        said = (
            f"How final the publisher says this row is: its own provisional mark in {contract.provisional_column}, as "
            "published, or, for an unmarked row, that the publisher marks its provisional rows and doesn't call an "
            "unmarked one final."
        )
    elif contract.dataset_status:
        said = (
            "How final the publisher says this row is: its statement for the whole dataset, quoted (where it says "
            "so is in the contract and provenance)."
        )
    else:
        said = (
            "How final the publisher says this row is: the status its notes give this period, applied only when "
            "the file's hash still matches the copy those notes were read from."
        )
    return [(PERIOD_STATUS, "varchar", status, said)]


def _key_description(c: Column) -> str:
    """What a <column>_key column holds, in plain words; a rename is mentioned only where the contract has one."""
    said = (
        "The same label written the same way in every year, so one place or group matches across years: upper "
        "case, with dots and edge spaces removed"
    )
    return said + (
        ", and a label the publisher renamed read as the label it continues." if c.renamed_labels else "."
    )


def _period_mark_column(c: Column) -> list[tuple[str, str, str, str]]:
    """The intermediate column that says what a marked period's mark means, for a column with periodMarks."""
    if not c.period_marks:
        return []
    return [
        (
            f"{c.name}_period_mark",
            "varchar",
            period_mark_sql(c, _q(c.name)),
            f"What the publisher's mark on {c.name} means, in its own footnote's words (the contract's "
            "periodMarks, the read path's period_mark): empty for a period with no mark. The period is kept as "
            "written (#518).",
        )
    ]


def derived_columns(contract: Contract) -> list[tuple[str, str, str, str]]:
    """The intermediate columns each contract property adds: (name, dbt type, SQL, description)."""
    total = contract.total_rows
    out = [
        (
            TOTAL_ROW,
            "boolean",
            f"coalesce(({total}), false)" if total else "false",
            "True on the publisher's own total and summary rows. They are kept as rows; adding one to the rows "
            "it totals would count those cases twice."
            if total
            else "Always false: the contract declares no total rows for this table, so no row is set apart as "
            "a total. Whether a row covers others, such as an all-groups row beside its groups, is read from its "
            "labels, not from this column.",
        )
    ]
    for c in contract.columns:
        out.extend(_period_mark_column(c))
        if c.renamed_labels or c.partial_places:
            renamed = {label_key(a): label_key(b) for a, b in c.renamed_labels}
            whens = " ".join(f"WHEN {_lit(a)} THEN {_lit(b)}" for a, b in renamed.items())
            out.append(
                (
                    f"{c.name}_key",
                    "varchar",
                    f"CASE {_key_sql(c.name)} {whens} ELSE {_key_sql(c.name)} END"
                    if whens
                    else _key_sql(c.name),
                    _key_description(c),
                )
            )
        if c.renamed_labels:
            names = {label_key(x): earlier for later, earlier in c.renamed_labels for x in (later, earlier)}
            whens = " ".join(f"WHEN {_lit(k)} THEN {_lit(v)}" for k, v in names.items())
            out.append(
                (
                    f"{c.name}_label",
                    "varchar",
                    f"CASE {_key_sql(c.name)} {whens} ELSE {_q(c.name)} END",
                    "The label as that row printed it, except a label the publisher renamed, which reads as the "
                    "earlier label it continues, so a renamed place or group has one name in every year.",
                )
            )
        if c.partial_places:
            notes = {label_key(k): v for k, v in c.partial_places}
            other = _lit(notes.pop("*")) if "*" in notes else "NULL"
            whens = " ".join(f"WHEN {_lit(k)} THEN {_lit(v)}" for k, v in notes.items())
            body = f"CASE {_key_sql(c.name)} {whens} ELSE {other} END" if whens else other
            out.append(
                (
                    f"{c.name}_partial_note",
                    "varchar",
                    f"CASE WHEN {_q(c.name)} IS NULL THEN NULL ELSE {body} END",
                    "Why this label covers only part of the place it is named after, as this registry's contract for the "
                    "source explains it; empty for a whole place.",
                )
            )
        if under := c.printed_under:
            heading, order_by, within = under.heading, under.order_by, under.within
            # A row can't be its own heading, a heading is a printed label, and a table split by its own row order
            # would put every row alone, so every heading would silently come out empty (#563's review). The
            # registry has checked each named column exists.
            if (
                heading == c.name
                or contract.column(heading).physical_type.upper() != "VARCHAR"
                or order_by in within
            ):
                raise ValueError(
                    f"{contract.id}.{c.name}: printedUnder's heading is another text (VARCHAR) column, and its "
                    "orderBy column isn't in within"
                )
            out.append(
                (
                    f"{c.name}_printed_under",
                    "varchar",
                    f"last_value(nullif({_key_sql(heading)}, '') ignore nulls) over (partition by "
                    f"{', '.join(_q(w) for w in within)} order by {_q(order_by)} "
                    "rows between unbounded preceding and current row)",
                    f"The heading row the publisher printed this {c.name} row under, as a key (the contract's "
                    f"printedUnder): the nearest row at or before it in {order_by} order, within one "
                    f"{', '.join(within)}, whose {heading} is filled; a heading row is under itself. Empty when "
                    "no heading row comes before it." + _out_of_order_words(under),
                )
            )
        if c.flag_codes:
            whens = " ".join(f"WHEN {_lit(code)} THEN {_lit(meaning)}" for code, meaning in c.flag_codes)
            out.append(
                (
                    f"{c.name}_meaning",
                    "varchar",
                    f"CASE trim({_q(c.name)}) {whens} ELSE NULL END",
                    f"What the publisher's {c.name} code means, quoted from its codebook (the contract's codes); "
                    "empty when there is no code or the code is not listed.",
                )
            )
            # Whether the row's code is the one the contract declares as "not reported, never a zero" (its
            # noCasesCode), so a mart reads the declaration as a column instead of writing the code into its SQL.
            # Only where the contract declares one: a constant false would contradict a flag whose own meaning
            # says "not reported", so a column without the declaration has no such mark (its meaning says it).
            zero = c.no_cases_code
            if zero is not None:
                out.append(
                    (
                        f"{c.name}_not_reported",
                        "boolean",
                        f"coalesce(trim({_q(c.name)}) = {_lit(zero)}, false)",
                        f"True where the publisher's {c.name} code is the one the contract declares as not "
                        f"reported ({_lit(zero)}, its noCasesCode): the value has no number and is never a zero.",
                    )
                )
    out += _label_columns(contract)
    out += _period_status_column(contract)
    taken = contract.column_names
    clash = [name for name, *_ in out if name in taken]
    if clash:
        raise ValueError(f"{contract.id}: the contract already has a column named {clash[0]}")
    return out


def _label_columns(contract: Contract) -> list[tuple[str, str, str, str]]:
    """The intermediate columns read from a condition label by the contract's declarations: labelCaseStatus,
    totalLabelEndings, notIncidence and caseStatusByCondition with caseStatusYear (#322, #215, #992)."""
    out: list[tuple[str, str, str, str]] = []
    for c in contract.columns:
        col = _q(c.name)
        if c.label_case_status:
            whens = " ".join(
                f"WHEN ends_with({col}, {_lit(e)}) THEN {_lit(v)}" for e, v in c.label_case_status
            )
            out.append(
                (
                    f"{c.name}_case_status",
                    "varchar",
                    f"CASE {whens} ELSE NULL END",
                    f"The case status the {c.name} itself names at its end (the contract's labelCaseStatus: "
                    f"{', '.join(repr(e) for e, _v in c.label_case_status)}); empty for any other label, never "
                    "taken to be confirmed.",
                )
            )
        if c.total_label_endings:
            ends = " or ".join(f"ends_with({col}, {_lit(e)})" for e in c.total_label_endings)
            out.append(
                (
                    f"is_total_{c.name}",
                    "boolean",
                    f"coalesce({ends}, false)",
                    f"True where the {c.name} ends as a total does (the contract's totalLabelEndings: "
                    f"{', '.join(repr(e) for e in c.total_label_endings)}): it counts again cases its parts, "
                    "where printed, count too, so it is never added to them. Not the same as a case status, and not "
                    "a total of places (is_total_row).",
                )
            )
        if c.not_incidence:
            whens = " ".join(f"WHEN {col} = {_lit(a)} THEN {_lit(why)}" for a, why in c.not_incidence)
            out.append(
                (
                    "not_incidence_reason",
                    "varchar",
                    f"CASE {whens} ELSE NULL END",
                    f"Why this {c.name}'s counts are not new cases of disease in the population (the contract's "
                    "notIncidence), so no rate per 100,000 people read from them is incidence; empty for every "
                    "other label.",
                )
            )
        if c.case_status_year is not None and contract.case_status_spans:
            year = _q(contract.column(c.case_status_year).name)
            out.append(("declared_case_status", "varchar", _declared_status_sql(contract, col, year),
                        f"The case status the publisher's own notes give this {c.name} for the row's "
                        f"{c.case_status_year} (the contract's caseStatusByCondition); empty where the contract "
                        "declares none, never guessed."))  # fmt: skip
    return out


def _declared_status_sql(contract: Contract, label: str, year: str) -> str:
    whens = []
    for span in contract.case_status_spans:
        tests = [f"{label} = {_lit(span.condition)}"]
        tests += [f"{year} >= {span.from_year}"] if span.from_year is not None else []
        tests += [f"{year} <= {span.to_year}"] if span.to_year is not None else []
        whens.append(f"WHEN {' AND '.join(tests)} THEN {_lit(span.status)}")
    return f"CASE {' '.join(whens)} ELSE NULL END"


def _out_of_order_words(under: PrintedUnder | None) -> str:
    """What a heading column's description adds for a source with tables out of heading order."""
    if under is None or not under.out_of_order:
        return ""
    return (
        " In a table the contract lists as printed out of heading order (outOfOrder), a row that is no heading "
        "takes instead the one heading its own label has in the other tables, and none if it has two or more, or "
        "none, there."
    )


def usual_heading_sql(contract: Contract, rows: str, reach: str) -> str | None:
    """A SELECT of `rows`, every row and column, with each printedUnder column that declares outOfOrder read from
    the other tables' headings in `reach`: both relations already carry derived_columns, whose positional heading
    is a window, so this is a second step over it. None when no column declares outOfOrder. The intermediate model
    and compare_publications (revisions.py, over the engine's rows) share it."""
    derived = {n for n, *_ in derived_columns(contract)}
    swaps: list[str] = []
    joins: list[str] = []
    for c in contract.columns:
        under = c.printed_under
        if under is None or not under.out_of_order:
            continue
        col = _q(f"{c.name}_printed_under")
        key = _q(f"{c.name}_key") if f"{c.name}_key" in derived else _key_sql(c.name)
        tables = " or ".join(
            "("
            + " and ".join(f"{_q(n)} = {repr(v) if isinstance(v, int) else _lit(v)}" for n, v in table)
            + ")"
            for table in under.out_of_order
        )
        odd, u = f"coalesce({tables}, false)", f"_usual_{len(joins)}"
        heading = f"{u}_heading"
        learned = _select(
            f"{key} as {u}_key, min({col}) as {heading}",
            reach,
            f"\n  where not {odd}\n  group by all\n  having min({col}) = max({col})",
        )
        joins.append("\n".join(["left join (", f"  {learned}", f") as {u} on {u}_key = {key}"]))
        swaps.append(
            f"case when {odd} and nullif({_key_sql(under.heading)}, '') is null then {u}_heading "
            f"else {col} end as {col}"
        )
    if not joins:
        return None
    body = ",\n  ".join(swaps)
    return _select(f"_rows.* replace (\n  {body}\n)", f"{rows} as _rows", "\n" + "\n".join(joins))


def intermediate_sql(ds: Dataset) -> str:
    derived = ",\n  ".join(f"{sql} AS {_q(name)}" for name, _t, sql, _d in derived_columns(ds.contract))
    select = "\n".join(["select", "  stg.*,", f"  {derived}", f"from {_ref(f'stg_{ds.id}')} as stg", ""])
    if usual := usual_heading_sql(ds.contract, "printed", "printed"):
        select = f"with printed as materialized (\n{select})\n{usual}\n"
    return (
        f"-- {HEADER.format(src=ds.entry.contract)}\n"  # noqa: S608 - generated from quoted contract identifiers
        "-- Business rules from the contract only: total rows, renamed labels, partial places, flag meanings.\n"
        "-- Nothing is removed or changed: each rule adds a column beside the published values.\n"
        f"{_live_config(ds)}"
        f"{select}"
    )


def quality_tests(ds: Dataset) -> list[dict[str, Any]]:
    """Every contract quality rule and fill-rate check, as a named dbt test running the read path's own SQL."""
    return [
        {
            "odcs_check": {
                "name": f"{ds.id}_{r.id}",
                "arguments": {
                    "measure_sql": measure_sql(r, "{object}"),
                    "condition": condition_sql(r, "measured"),
                    # A value rule over a column with no values has nothing to judge: the test's error says
                    # "Not evaluated", so the release gate labels it apart from a rule that could not run.
                    **(
                        {"nothing_to_judge": True}
                        if r.metric == "invalidValues" and not r.may_be_empty
                        else {}
                    ),
                },
                "config": {
                    # The synthetic fixtures hold a few made-up rows, never a whole load (LIVE_VAR is set only
                    # by `make transform`): there a whole-load rule still runs, as a warning.
                    "severity": (
                        f"{{{{ 'warn' if var('{LIVE_VAR}', false) else '{r.severity}' }}}}"
                        if r.whole_load
                        else r.severity
                    ),
                    "meta": {
                        "dimension": r.dimension,
                        "rule": r.id,
                        "contract": ds.entry.contract,
                        "checks": r.description,
                    },
                },
            }
        }
        for r in rules_for(ds.contract)
    ]


def dq_tests(ds: Dataset, model: str) -> list[dict[str, Any]]:
    """The dbt-expectations tests the contract declares on one layer (staging or intermediate) that run on the
    model, as dbt config. Each is a `custom` quality rule in the contract; dq_checks.CHECK_TYPES maps its check
    type to the test. Tests dbt runs under a column are in dq_column_tests."""
    return [
        dbt_test(c, ds.id, ds.entry.contract)
        for c in ds.contract.checks
        if c.model == model and not c.on_column
    ]


def dq_column_tests(ds: Dataset, model: str) -> dict[str, list[dict[str, Any]]]:
    """The dbt-expectations tests on one layer that dbt runs under their column, by column name."""
    out: dict[str, list[dict[str, Any]]] = {}
    for c in ds.contract.checks:
        if c.model == model and c.on_column and c.column is not None:
            out.setdefault(c.column, []).append(dbt_test(c, ds.id, ds.entry.contract))
    return out


def _with_column_tests(
    columns: list[dict[str, Any]], tests: Mapping[str, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The columns, each with the column tests given for it added to its own data_tests."""
    unknown = sorted(set(tests) - {c["name"] for c in columns})
    if unknown:
        raise ValueError(f"a column check names {unknown[0]}, which the model has no column for")
    return [
        {**c, "data_tests": c.get("data_tests", []) + tests[c["name"]]} if c["name"] in tests else c
        for c in columns
    ]


def dq_test_severities(ds: Dataset) -> dict[str, str]:
    """Every dbt-expectations test a source's contract declares, by test name, with its severity: the release
    gate expects each one in a build's run record."""
    return {f"{ds.id}_{c.id}": c.severity for c in ds.contract.checks}


UNMAPPED_LABELS = MODELS_DIR / "flag" / "flag_unmapped_labels.sql"
UNMAPPED_PLACES = MODELS_DIR / "flag" / "flag_unmapped_places.sql"


def unmapped_labels_sql(registry: Registry) -> str:
    """The unmapped-labels review queue: published labels missing from each stored source's catalog list."""
    parts = []
    for ds in stored(registry):
        cond = ds.entry.conditions
        if cond.dimension is None or not cond.labels:
            continue
        col = _q(ds.semantic.dimension(cond.dimension).column)
        listed = ", ".join(_lit(x) for x in cond.labels)
        parts.append(
            f"select {_lit(ds.id)} as dataset, {col} as label, count(*) as row_count\n"  # noqa: S608 - generated from quoted catalog identifiers
            f"from {{{{ ref('int_{ds.id}') }}}}\n"
            f"where {col} is not null and {col} not in ({listed})\n"
            f"group by {col}"
        )
    body = "\nunion all\n".join(parts) or (
        "select cast(null as varchar) as dataset, cast(null as varchar) as label, cast(0 as bigint) as row_count "
        "where false"
    )
    return (
        f"-- {HEADER.format(src='catalog/ (conditions.labels)')}\n"
        "-- Review queue (contracts/models/flag_unmapped_labels.odcs.yaml): labels compared exactly as published.\n"
        f"with unlisted as (\n{body}\n)\n\n"
        "select dataset, label, row_count,\n"
        "    'The catalog''s reviewed label list for ' || dataset || ' does not have this label, so questions about it '\n"
        "    || 'are not routed. Add it, or declare it a rename, after checking the publisher.' as reason\n"
        "from unlisted\n"
    )


PLACE_KEY = "place_key"
# The custom property that marks a place_key column `make contracts` wrote into a model contract (keyed_contract_text).
GENERATED_KEY = "placeKey"
# The join to dim_place, as ODCS states it (a property's relationships, by element id): declared once on each
# place_key column, and the dbt relationships test is made from the declaration (_with_key_test).
DIM_PLACE_JOIN = "dim_place.odcs.yaml#/schema/dim_place/properties/place_key"
LIVE_KEY_NOTE = (
    " This source is read live: the column is the dbt build's alone, because a live read has no dim_place."
)
# A mart without the column says why; a mart over a fixed place says which rows are about the place itself.
NO_PLACE_KEY = "noPlaceKey"
PLACE_KEY_WHERE = "placeKeyWhere"
# The values of a code column that mark no place (suppressed, unknown): no key, and nothing to map.
NOT_QUEUED = "placeKeyNotQueued"
# A hand-written mart that fills its own place_key names the columns its unkeyed rows are queued by.
QUEUE_BY = "placeKeyQueue"
# The dimension itself, and the models whose place_key already comes from it or from declared coverage.
DIM_PLACE_MODEL = "dim_place"
PLACE_KEY_DESCRIPTION = (
    "The dim_place key of the row's place, the same key on every fact and mart, matched as the source contract's "
    "conformedDimensions declares, and never guessed. Empty where the publisher's label or code names no place in "
    "dim_place or more than one: the row is kept and flag_unmapped_places queues it. Also empty, and not queued, "
    "where the contract says the label is only part of a place or a network's catchment, or marks a suppressed or "
    "unknown value, or the row has no label."
)


def place_columns(ds: Dataset) -> list[str]:
    """The publisher columns a source's place match reads; none for a fixed place or a source that names none."""
    cd = ds.contract.conformed
    if cd is None or cd.match == "fixed":
        return []
    if cd.match == "fips":
        return [c for c in (cd.state_column, cd.county_column) if c]
    return [cd.column] if cd.column else []


def place_key_model_name(ds: Dataset) -> str:
    return f"int_{ds.id}_place_keys"


def _place_key_sources(registry: Registry, models: Sequence[tuple[Path, Contract]]) -> list[Dataset]:
    """The sources whose place labels are resolved, once, in int_<id>_place_keys: those with a place column, except
    where the mart derives its own key or fills it by hand, since nothing would read the model and its key could
    differ from the mart's."""
    own = {*_derived_keys(models), *_queued_by_mart(models)}
    return [ds for ds in modelled(registry) if not is_private(ds) and place_columns(ds) and ds.id not in own]


def _fixed_place_key(ds: Dataset) -> str | None:
    cd = ds.contract.conformed
    if cd is None or cd.match != "fixed":
        return None
    return next((p.key for p in cd.places if p.label is None), None)


def _declared_pairs(cd: Any) -> str:
    """The contract's own labels and keys, as rows of (label_key, place_key)."""
    pairs = {label_key(c.label): c.key for c in cd.places if c.label is not None and c.key is not None}
    return "".join(f"\n            union select {_lit(k)}, {_lit(v)}" for k, v in sorted(pairs.items()))


def _label_join(cd: Any) -> str:
    """Join a label the contract's places map alone reads (match label) or an ISO3 code to dim_place."""
    declared = sorted(label_key(c.label) for c in cd.places if c.label is not None)
    skip = f" and {label_key_sql('place_key')} not in ({', '.join(map(_lit, declared))})" if declared else ""
    # USA is dim_place's nation row, not a country row, and is the same ISO3 code.
    where = f"place_level in ('country', 'nation'){skip}" if cd.match == "iso3" else "false"
    return "\n".join(
        [
            "left join (",
            "        select label_key, min(place_key) as place_key",
            "        from (",
            f"            select {label_key_sql('place_key')} as label_key, place_key",
            "            from {{ ref('dim_place') }}",
            f"            where {where}" + _declared_pairs(cd),
            "        ) as named",
            "        where place_key in (select place_key from {{ ref('dim_place') }})",
            "        group by label_key",
            "        having count(distinct place_key) = 1",
            f"    ) as k on {_key_sql_src(cd.column)} = k.label_key",
        ]
    )


def _place_match(ds: Dataset) -> tuple[str, str]:
    """(the key expression, the join it reads) for a source's declared place match."""
    cd = ds.contract.conformed
    if cd is None or cd.match == "none":
        return "cast(null as varchar)", ""
    if cd.match == "fips":
        key, _join, where = _fips_place_sql(cd)
        return "k.place_key", f"left join {{{{ ref('dim_place') }}}} as k on k.place_key = {key} and {where}"
    if cd.match == "state_name":
        return "k.place_key", _name_lookup_join(ds, cd, how="left join")
    return "k.place_key", _label_join(cd)


def _partial_notes(ds: Dataset) -> list[str]:
    """The <column>_partial_note columns of the place columns: filled where the contract's partialPlaces says the
    label covers only part of the place it is named after."""
    return [
        f"{c}_partial_note"
        for c in place_columns(ds)
        if c in ds.contract.column_names and ds.contract.column(c).partial_places
    ]


def _whole_place(ds: Dataset) -> str:
    """The condition that a row's label names a whole place (empty where the contract declares no partialPlaces)."""
    return " and ".join(f"src.{_q(c)} is null" for c in _partial_notes(ds))


def _only_where_whole(ds: Dataset, key: str) -> str:
    """A key is the row's own place at its own level: a part of a place never takes the whole place's key."""
    whole = _whole_place(ds).replace("src.", "")
    return f"case when {whole} then {key} end" if whole else key


def _period_keys(ds: Dataset) -> list[str]:
    """The <column>_key columns a period model groups the place by, carried so its mart can join on them."""
    derived = {n for n, *_ in derived_columns(ds.contract)}
    if not period_model_names(ds):
        return []
    return [f"{c}_key" for c in place_columns(ds) if f"{c}_key" in derived]


def place_key_models(ds: Dataset) -> dict[Path, str]:
    """int_<id>_place_keys: the source's distinct place labels, each with its dim_place key or none, and its yml."""
    name = place_key_model_name(ds)
    columns = [*place_columns(ds), *_period_keys(ds), *_partial_notes(ds)]
    picked = ", ".join(f"src.{_q(c)}" for c in columns)
    key, join = _place_match(ds)
    if whole := _whole_place(ds):
        key = f"case when {whole} then {key} end"
    lines = [
        f"-- {HEADER.format(src=ds.entry.contract + ' (conformedDimensions)')}",
        "-- Each distinct place label the source publishes, resolved once: a key only where exactly one place in",
        "-- dim_place matches, else empty, and empty for a label the contract says is only part of that place.",
        "-- The marts join on these columns; no row is added or removed.",
        _live_config(ds) + "with labels as (",
        _select(f"{picked}, count(*) as row_count", f"{_ref(f'int_{ds.id}')} as src", " group by all"),
        ")",
        "",
        _select(f"{picked}, src.row_count, {key} as place_key", "labels as src"),
        *([join] if join else []),
    ]
    sql = "\n".join(lines) + "\n"
    types = {c.name: DBT_TYPES[c.physical_type] for c in ds.contract.columns}
    types |= {n: t for n, t, *_ in derived_columns(ds.contract)}
    words = {c.name: c.description for c in ds.contract.columns}
    words |= {n: d for n, _t, _sql, d in derived_columns(ds.contract)}
    entry = {
        "name": name,
        "description": f"Each distinct place label {ds.id} publishes, with its dim_place key.",
        "config": {"materialized": "table", "tags": _tags(ds, "intermediate")},
        "meta": {"contract": ds.entry.contract, "contract_version": ds.contract.version},
        "data_tests": [
            {
                "one_row_per_key": {
                    "name": f"{name}_one_row_per_label",
                    "arguments": {"columns": place_columns(ds)},
                }
            }
        ],
        "columns": [
            *({"name": c, "data_type": types[c], "description": words[c]} for c in columns),
            {
                "name": "row_count",
                "data_type": "bigint",
                "description": "How many of the source's rows carry this label.",
            },
            {
                "name": PLACE_KEY,
                "data_type": "varchar",
                "description": PLACE_KEY_DESCRIPTION,
                "data_tests": [_key_exists_test(name)],
            },
        ],
    }
    folder = INTERMEDIATE_DIR
    header = HEADER.format(src=ds.entry.contract)
    return {
        folder / f"{name}.sql": sql,
        folder / f"{name}.yml": _dump(header, {"version": 2, "models": [entry]}),
    }


def _key_exists_test(model: str) -> dict[str, Any]:
    return {
        "relationships": {
            "name": f"{model}_place_key_in_dim_place",
            "arguments": {"to": f"ref('{DIM_PLACE_MODEL}')", "field": PLACE_KEY},
        }
    }


def _place_key_files(registry: Registry, models: Sequence[tuple[Path, Contract]]) -> dict[Path, str]:
    """Every source's int_<id>_place_keys and the queue of the labels they give no key."""
    out = {UNMAPPED_PLACES: unmapped_places_sql(registry, models)}
    for ds in _place_key_sources(registry, models):
        out.update(place_key_models(ds))
    return out


def unmapped_places_sql(registry: Registry, models: Sequence[tuple[Path, Contract]] | None = None) -> str:
    """Place labels a source publishes that int_<id>_place_keys gives no key: queued, never dropped or guessed."""
    stored_parts: list[str] = []
    live_parts: list[str] = []
    models = model_contracts(registry.root) if models is None else models
    derived = _derived_keys(models)
    own = _queued_by_mart(models)
    for dataset, (mart, columns) in own.items():
        stored_parts.append(_unmapped_mart_part(dataset, mart, columns))
    read = {ds.id for ds in _place_key_sources(registry, models)}
    for ds in modelled(registry):
        if ds.id in read:
            part = _unmapped_place_part(ds)
        elif ds.id in derived and place_columns(ds):
            part = _unmapped_derived_part(ds, derived[ds.id])
        else:
            continue
        (live_parts if is_live_only(ds) else stored_parts).append(part)
    body = "\nunion all\n".join(stored_parts) or (
        "select cast(null as varchar) as dataset, cast(null as varchar) as label, "
        "cast(0 as bigint) as row_count where false"
    )
    if live_parts:
        on = f"{{% if var('{LIVE_VAR}', false) %}}"
        body += f"\n{on}\nunion all\n" + "\nunion all\n".join(live_parts) + "\n{% endif %}"
    return (
        f"-- {HEADER.format(src='contracts/ (schema customProperties.conformedDimensions)')}\n"
        "-- Review queue (contracts/models/flag_unmapped_places.odcs.yaml): a published place label that does not\n"
        "-- reach dim_place. The source row stays; nothing is guessed into a key.\n"
        f"with unmatched as (\n{body}\n)\n\n"
        "select dataset, label, row_count,\n"
        "    'This place label does not reach dim_place, so it is queued for review and never dropped or guessed.' "
        "as reason\n"
        "from unmatched\n"
    )


def _unmapped_place_part(ds: Dataset) -> str:
    cd = cast(ConformedDimensions, ds.contract.conformed)  # _place_key_sources
    codes = [f"src.{_q(c)}" for c in place_columns(ds)]
    label = codes[0] if len(codes) == 1 else f"concat_ws(' ', {', '.join(codes)})"
    where = [f"{codes[0]} is not null", "src.place_key is null"]
    # A declared part of a place (a network's sites combined) has no key of its own by declaration: not a question.
    keyless = [_lit(label_key(c.label)) for c in cd.places if c.label is not None and c.key is None]
    if keyless and cd.column:
        where.append(f"{_key_sql_src(cd.column)} not in ({', '.join(keyless)})")
    # Nor is a label the contract declares part of a place (partialPlaces): it has no key on purpose.
    if whole := _whole_place(ds):
        where.append(whole)
    return (
        f"select {_lit(ds.id)} as dataset, cast({label} as varchar) as label, "
        "cast(sum(src.row_count) as bigint) as row_count\n"
        f"from {{{{ ref('{place_key_model_name(ds)}') }}}} as src\n"
        f"where {' and '.join(where)}\n"
        f"group by {label}"
    )


def _derived_keys(models: Sequence[tuple[Path, Contract]]) -> dict[str, Mapping[str, Any]]:
    """Each source whose mart derives its own place_key, with that derivedBy."""
    out: dict[str, Mapping[str, Any]] = {}
    for _path, contract in models:
        source, prop = mart_source(contract), _mart_prop(contract, PLACE_KEY)
        if source is not None and prop is not None and model_layer(contract) == "marts":
            spec = _custom_props(prop).get(DERIVED_BY)
            if spec is not None and mart_view(contract) is None:
                out[source] = {**spec, NOT_QUEUED: _schema_props(contract).get(NOT_QUEUED)}
    return out


def _queued_by_mart(models: Sequence[tuple[Path, Contract]]) -> dict[str, tuple[str, list[str]]]:
    """Each source whose hand-written mart fills its own place_key: (the mart, the columns to queue it by)."""
    out: dict[str, tuple[str, list[str]]] = {}
    for _path, contract in models:
        declared = _schema_props(contract).get(QUEUE_BY)
        if declared is not None:
            out[str(declared["dataset"])] = (contract.id, [str(c) for c in declared["columns"]])
    return out


def _unmapped_mart_part(dataset: str, mart: str, columns: Sequence[str]) -> str:
    """The rows a hand-written mart leaves without a key, by the columns its contract names."""
    read = [f"src.{_q(c)}" for c in columns]
    label = read[0] if len(read) == 1 else f"concat_ws(' ', {', '.join(read)})"
    return "\n".join(
        [
            _select(
                f"{_lit(dataset)} as dataset, cast({label} as varchar) as label, count(*) as row_count",
                f"{_ref(mart)} as src",
            ),
            f"where {read[0]} is not null and src.{_q(PLACE_KEY)} is null",
            f"group by {label}",
        ]
    )


def _columns_read(spec: Any) -> list[str]:
    """The source columns a derivedBy reads, in the order it names them."""
    found: list[str] = []
    if isinstance(spec, Mapping):
        if "column" in spec:
            found.append(str(spec["column"]))
        if VISIBLE_TEXT in spec:
            found.append(str(spec[VISIBLE_TEXT]))
        found += [str(p) for p in spec.get("concat") or [] if isinstance(p, str)]
        for value in spec.values():
            found += _columns_read(value)
    elif isinstance(spec, list):
        for value in spec:
            found += _columns_read(value)
    return list(dict.fromkeys(found))


def _unmapped_derived_part(ds: Dataset, spec: Mapping[str, Any]) -> str:
    """The rows whose derived key dim_place doesn't have, by the labels the derivation reads: what that mart leaves
    empty, so the queue and the mart can't disagree."""
    spec = dict(spec)
    markers = spec.pop(NOT_QUEUED, None)
    columns = [f"src.{_q(c)}" for c in _columns_read(spec)]
    label = columns[0] if len(columns) == 1 else f"concat_ws(' ', {', '.join(columns)})"
    key = (
        "(" + _select(f"{_derived_sql(spec, ds)} as candidate, src.*", f"{_ref(f'int_{ds.id}')} as src") + ")"
    )
    whole = _whole_place(ds)
    if markers:
        listed = ", ".join(_lit(str(v)) for v in markers["values"])
        whole = " and ".join(
            [*([whole] if whole else []), f"trim(src.{_q(markers['column'])}) not in ({listed})"]
        )
    return "\n".join(
        [
            _select(
                f"{_lit(ds.id)} as dataset, cast({label} as varchar) as label, count(*) as row_count",
                f"{key} as src",
            ),
            f"where {columns[0]} is not null" + (f" and {whole}" if whole else ""),
            "and not exists ("
            + _select("1", _ref(DIM_PLACE_MODEL), f" as p where p.{_q(PLACE_KEY)} = src.candidate")
            + ")",
            f"group by {label}",
        ]
    )


def _mart_prop(contract: Contract, name: str) -> Mapping[str, Any] | None:
    return next((p for p in _mart_properties(contract) if p["name"] == name), None)


def place_key_kind(contract: Contract, ds: Dataset) -> str | None:
    """How a generated mart fills place_key, or None where it has none.

    derived: the mart's contract derives the key from declared facts; it is kept where dim_place has it. fixed: the
    source contract declares one place for the whole table. join: the source's place match, through
    int_<id>_place_keys. unmatched: the mart claims a place column but the source contract declares no match, so
    the key is empty. A source that names no place, or a mart whose contract says why it has none, gets no column."""
    prop = _mart_prop(contract, PLACE_KEY)
    if prop is not None and DERIVED_BY in _custom_props(prop):
        return "derived"
    if _schema_props(contract).get(NO_PLACE_KEY):
        return None
    cd = ds.contract.conformed
    if cd is None or is_private(ds):
        return None
    if cd.match == "fixed":
        return "fixed" if _fixed_place_key(ds) else None
    if cd.match != "none":
        return "join"
    claimed = (conformed_dimensions(contract) or {}).get("place") or {}
    return "unmatched" if cd.column and "column" in claimed else None


def generated_key(contract: Contract) -> bool:
    """True where the contract's place_key is one `make contracts` wrote: the dbt build fills it, the live read
    doesn't, so no answer changes and no tool reads dim_place."""
    prop = _mart_prop(contract, PLACE_KEY)
    return prop is not None and _custom_props(prop).get(GENERATED_KEY) == "conformed"


def keyed_contract_text(
    path: str, text: str, contract: Contract, *, live: bool = False, required: bool = False
) -> str:
    """A generated mart's contract with its place_key column written at the end of its properties."""
    column = {
        "name": PLACE_KEY,
        "physicalType": "VARCHAR",
        "logicalType": "string",
        "required": required,
        "semanticType": "dimension",
        "relationships": [{"to": DIM_PLACE_JOIN}],
        "description": PLACE_KEY_DESCRIPTION + (LIVE_KEY_NOTE if live else ""),
        "customProperties": [
            {"property": "role", "value": "dimension"},
            {"property": GENERATED_KEY, "value": "conformed"},
        ],
    }
    found = _VIEW_COLUMNS.search(text)
    if found is None:
        raise ValueError(f"{path}: the contract lists no properties to add {PLACE_KEY} to")
    block = found[0].rstrip("\n")
    item = re.search(r"(?m)^( *)- ", block)
    if item is None:
        raise ValueError(f"{path}: properties is written as a block list, so {PLACE_KEY} can be added to it")
    body = yaml.safe_dump([column], sort_keys=False, allow_unicode=True, width=100)
    out = f"{text[: found.start()]}{block}\n{textwrap.indent(body, item[1])}{text[found.end() :]}"
    if load_yaml(out)["schema"] != [
        {**contract.raw["schema"][0], "properties": [*_mart_properties(contract), column]}
    ]:
        raise ValueError(f"{path}: properties comes last in a mart's one schema object")
    return out


def _place_key_join(contract: Contract, ds: Dataset, model: str) -> str:
    """The left join that gives a generated mart its source's key, one row per input row at most."""
    keys = place_key_model_name(ds)
    columns = place_columns(ds)
    if model == f"int_{ds.id}":
        on = " and ".join(f"pk.{_q(c)} = src.{_q(c)}" for c in columns)
        return f"left join {_ref(keys)} as pk on {on}"
    # A period model groups by the renamed label key, so the labels under one key must agree on one place.
    lineage = period_lineage(ds)[model]
    pairs = []
    for c in columns:
        read = next((p for p, source in lineage.items() if source in (f"{c}_key", c)), None)
        if read is None:
            raise ValueError(f"{contract.id}: {model} carries no column read from {ds.id}.{c} to key it by")
        pairs.append((f"{c}_key" if lineage[read] == f"{c}_key" else c, read))
    by = ", ".join(_q(k) for k, _ in pairs)
    one = "case when count(distinct coalesce(place_key, '')) = 1 then min(place_key) end as place_key"
    grouped = "(" + _select(f"{by}, {one}", _ref(keys), f" group by {by}") + ")"
    on = " and ".join(f"pk.{_q(k)} = src.{_q(read)}" for k, read in pairs)
    return f"left join {grouped} as pk on {on}"


def _sql_value(v: object, typ: str = "varchar") -> str:
    return (
        f"cast(null as {typ})"
        if v is None
        else _lit(str(v))
        if typ == "varchar"
        else f"cast({_lit(str(v))} as {typ})"
    )


def _row(row: Sequence[object], columns: Sequence[tuple[str, str]]) -> str:
    return "(" + ", ".join(_sql_value(v, t) for v, (_n, t) in zip(row, columns, strict=True)) + ")"


def _values(columns: list[tuple[str, str]], rows: list[list[object]]) -> str:
    """A typed VALUES list: every value cast to its column's type, so an empty first value can't set the type."""
    names = ", ".join(n for n, _t in columns)
    body = ",\n    ".join(_row(row, columns) for row in rows)
    return f"(values\n    {body}\n) as t({names})"


def dim_place_sql(contract: Contract) -> str:
    """dim_place: one row per place. Existing keys stay; staging fills names and codes when a load is present.

    The contract's places list is still the key spine geo.py reads, so a sparse CI fixture or a hub build
    without WHO's live COUNTRY list keeps every key dim_place already had. Census ANSI staging supplies
    state and county codes; WHO COUNTRY staging, when live-only models run, supplies ISO alpha-3 and WHO
    region. Counties already listed from the population file keep those keys (Connecticut planning regions).
    """
    places = next(
        cp["value"] for cp in contract.raw.get("customProperties") or [] if cp.get("property") == "places"
    )
    n = places["nation"]
    # The source behind each input (hard rule 16: named in the contract, never here).
    reads = {
        role: f"int_{source}"
        for role, source in next(
            cp["value"] for cp in contract.raw.get("customProperties") or [] if cp.get("property") == "inputs"
        ).items()
    }
    # A Census state code for a place the list already keys another way (74: the Minor Outlying Islands, UMI).
    elsewhere = {str(k): str(v) for k, v in (places.get("censusStateKeys") or {}).items()}
    other_codes = ", ".join(_lit(k) for k in sorted(elsewhere)) or "null"
    county_parent = "".join(f" when {_lit(k)} then {_lit(v)}" for k, v in sorted(elsewhere.items()))
    county_parent = (
        f"case state_fips{county_parent} else 'US-' || state_fips end"
        if county_parent
        else "'US-' || state_fips"
    )
    rows: list[list[object]] = [
        [n["key"], n["name"], "nation", None, None, n["fips"], n["postal"], "USA", None, None]
    ]
    for name, postal, fips in places["states"]:
        key = f"US-{fips}"
        rows.append(
            [
                key,
                name,
                "state",
                geo.parent_key(key),
                geo.territory_of(key),
                fips,
                postal,
                None,
                f"US-{postal}",
                None,
            ]
        )
    rows += [
        [
            f"US-{f}",
            name,
            "state",
            geo.parent_key(f"US-{f}"),
            geo.territory_of(f"US-{f}"),
            f,
            postal,
            None,
            f"US-{postal}",
            None,
        ]
        for name, postal, f in places["territories"]
    ]
    rows += [
        [c["key"], c["name"], "city", geo.parent_key(c["key"]), None, None, None, None, None, None]
        for c in places["cities"]
    ]
    rows += [[k, name, "country", None, None, None, None, k, None, None] for k, name in places["countries"]]
    rows += [
        [r["key"], r["name"], "who_region", None, None, None, None, None, None, r["key"].removeprefix("WHO-")]
        for r in places["whoRegions"]
    ]
    names = (
        "place_key",
        "place_name",
        "place_level",
        "parent_key",
        "territory_of",
        "fips",
        "postal",
        "iso_alpha3",
        "iso_3166_2",
        "who_region",
    )
    cols = [(c, "varchar") for c in names]
    # Territory FIPS are above 56 (Puerto Rico, Guam, ...): parent_key is empty, territory_of is USA.
    ansi_parent = "case when cast(state_fips as integer) > 56 then cast(null as varchar) else 'USA' end"
    ansi_territory = "case when cast(state_fips as integer) > 56 then 'USA' else cast(null as varchar) end"
    who_join = (
        "{% if var('live_only_models', false) %}\n"
        f"left join {{{{ ref('{reads['countries']}') }}}} as who\n"
        "    on who.country_code = keyed.iso_alpha3\n"
        "{% endif %}"
    )
    who_region = (
        "{% if var('live_only_models', false) %}"
        "coalesce(who.who_region, keyed.who_region)"
        "{% else %}keyed.who_region{% endif %}"
    )
    header = f"-- {HEADER.format(src=str(MODEL_CONTRACTS / 'dim_place.odcs.yaml'))}\n"
    body = [
        "-- One row per place. Existing keys stay: the contract's places list (geo.py reads it too) plus every\n",
        "-- county the Census population file lists. Census ANSI staging fills state names and ISO 3166-2 when\n",
        "-- that load is present; ANSI counties the population file does not list are added. WHO COUNTRY staging\n",
        "-- fills WHO region when live-only models run. No seed and no data file is read.\n",
        "with fixed as (\n",
        "    select * ",
        f"from {_values(cols, rows)}\n",
        "),\n",
        "ansi_state as (\n",
        "    select\n",
        "        'US-' || state_fips as place_key,\n",
        "        state_name as place_name,\n",
        "        state_fips as fips,\n",
        "        postal,\n",
        "        'US-' || postal as iso_3166_2,\n",
        f"        {ansi_parent} as parent_key,\n",
        f"        {ansi_territory} as territory_of\n",
        f"    from {{{{ ref('{reads['states']}') }}}}\n",
        f"    where state_fips is not null and postal is not null and state_fips not in ({other_codes})\n",
        "),\n",
        "states as (\n",
        "    select\n",
        "        f.place_key,\n",
        "        coalesce(f.place_name, a.place_name) as place_name,\n",
        "        f.place_level,\n",
        "        f.parent_key,\n",
        "        f.territory_of,\n",
        "        coalesce(a.fips, f.fips) as fips,\n",
        "        coalesce(a.postal, f.postal) as postal,\n",
        "        f.iso_alpha3,\n",
        "        coalesce(a.iso_3166_2, f.iso_3166_2) as iso_3166_2,\n",
        "        f.who_region\n",
        "    from fixed as f\n",
        "    left join ansi_state as a on a.place_key = f.place_key\n",
        "    where f.place_level = 'state'\n",
        "    union all\n",
        "    select\n",
        "        a.place_key,\n",
        "        a.place_name,\n",
        "        'state' as place_level,\n",
        "        a.parent_key,\n",
        "        a.territory_of,\n",
        "        a.fips,\n",
        "        a.postal,\n",
        "        cast(null as varchar) as iso_alpha3,\n",
        "        a.iso_3166_2,\n",
        "        cast(null as varchar) as who_region\n",
        "    from ansi_state as a\n",
        "    where not exists (select 1 from fixed as f where f.place_key = a.place_key)\n",
        "),\n",
        "other_fixed as (\n",
        "    select * from fixed where place_level <> 'state'\n",
        "),\n",
        "pop_county as (\n",
        "    select\n",
        "        'US-' || state_fips || county_fips as place_key,\n",
        "        arg_max(county_name, year) as place_name,\n",
        "        'county' as place_level,\n",
        "        'US-' || state_fips as parent_key,\n",
        "        cast(null as varchar) as territory_of,\n",
        "        state_fips || county_fips as fips,\n",
        "        cast(null as varchar) as postal,\n",
        "        cast(null as varchar) as iso_alpha3,\n",
        "        cast(null as varchar) as iso_3166_2,\n",
        "        cast(null as varchar) as who_region\n",
        f"    from {{{{ ref('{reads['population']}') }}}}\n",
        "    where sumlev = '050' and state_fips is not null and county_fips is not null\n",
        "    group by state_fips, county_fips\n",
        "),\n",
        "ansi_county as (\n",
        "    select\n",
        "        'US-' || state_fips || county_fips as place_key,\n",
        "        county_name as place_name,\n",
        "        'county' as place_level,\n",
        f"        {county_parent} as parent_key,\n",
        "        cast(null as varchar) as territory_of,\n",
        "        state_fips || county_fips as fips,\n",
        "        cast(null as varchar) as postal,\n",
        "        cast(null as varchar) as iso_alpha3,\n",
        "        cast(null as varchar) as iso_3166_2,\n",
        "        cast(null as varchar) as who_region\n",
        f"    from {{{{ ref('{reads['counties']}') }}}}\n",
        "    where state_fips is not null and county_fips is not null\n",
        "),\n",
        "counties as (\n",
        "    select * from pop_county\n",
        "    union all\n",
        "    select a.* from ansi_county as a\n",
        "    where not exists (select 1 from pop_county as p where p.place_key = a.place_key)\n",
        "),\n",
        "keyed as (\n",
        "    select * from states\n",
        "    union all\n",
        "    select * from other_fixed\n",
        "    union all\n",
        "    select * from counties\n",
        ")\n",
        "select\n",
        "    keyed.place_key,\n",
        "    keyed.place_name,\n",
        "    keyed.place_level,\n",
        "    keyed.parent_key,\n",
        "    keyed.territory_of,\n",
        "    keyed.fips,\n",
        "    keyed.postal,\n",
        "    keyed.iso_alpha3,\n",
        "    keyed.iso_3166_2,\n",
        f"    {who_region} as who_region\n",
        "from keyed\n",
        f"{who_join}\n",
    ]
    return header + "".join(body)


def coverage_declarations_sql(registry: Registry) -> str:
    """Every contract's coverage block as rows: the input of dim_dataset_coverage (no seed, no data file)."""
    cols = [("dataset_id", "varchar"), ("place_key", "varchar"), ("valid_from", "bigint"), ("valid_to", "bigint"),
            ("coverage_kind", "varchar"), ("denominator", "varchar"), ("time_unit", "varchar"), ("part", "varchar"),
            ("counties", "varchar"), ("basis_url", "varchar"), ("basis_quote", "varchar"),
            ("contract_version", "varchar"), ("declared_in_contract_version", "varchar"), ("declared_at", "date"),
            ("dataset_first_year", "bigint"), ("dataset_last_year", "bigint"), ("reported_levels", "varchar"),
            ("national_scope", "varchar")]  # fmt: skip
    # Each row stands between lines no other source's row touches, and starts with its own comma after a first empty
    # row, so git merges two pull requests that change or add neighbouring sources.
    body = ["select *", "from (values", f"    {_row([None] * len(cols), cols)}"]
    for ds in registry:
        cov = ds.contract.coverage
        if cov is None:
            continue
        rows: list[list[object]] = []
        e = ds.entry
        common = [cov.kind, cov.denominator, cov.time_unit]
        tail = [e.years.start, e.years.end, " ".join(e.geography),
                cov.national_scope.includes if cov.national_scope else None]  # fmt: skip
        if not cov.places:
            rows.append([ds.id, None, None, None, *common, None, None, None, None, ds.contract.version, None, None,
                         *tail])  # fmt: skip
        for pl in cov.places:
            rows.append([ds.id, pl.place_key, pl.valid_from, pl.valid_to, *common, pl.part,
                         " ".join(pl.counties) if pl.counties else None, pl.basis_url, pl.basis_quote,
                         ds.contract.version, pl.declared_in_version, pl.declared_at, *tail])  # fmt: skip
        body += [f"    -- {ds.id}", *(f"    , {_row(row, cols)}" for row in rows), f"    -- end of {ds.id}"]
    body += [f") as t({', '.join(n for n, _t in cols)})", "where dataset_id is not null", ""]
    return (
        f"-- {HEADER.format(src='contracts/ (customProperties.coverage)')}\n"
        "-- One row per declared place and interval; a source that declares no place has one row with no place.\n"
        "-- The first row is empty and left out below, so that every source's row can start with its own comma.\n"
        + "\n".join(body)
    )


def observed_places_sql(registry: Registry) -> str:
    """The places and years each stored source's rows name, keyed to dim_place by its conformedDimensions."""
    parts = []
    for ds in stored(registry):
        cd = ds.contract.conformed
        if cd is None or cd.year_column is None or cd.match not in ("state_name", "fips"):
            continue
        # Coverage reconciliation (#223) is only for sources that declare which places they cover.
        if ds.contract.coverage is None or not ds.contract.coverage.places:
            continue
        year = _q(cd.year_column)
        if cd.match == "fips":
            key, join, where = _fips_place_sql(cd)
        else:
            join = "\n" + _name_lookup_join(ds, cd, how="join")
            key, where = "k.place_key", f"src.{_q(cd.column or '')} IS NOT NULL"
        parts.append(
            "\n".join(
                [
                    f"select {_lit(ds.id)} as dataset_id, {key} as place_key, cast(src.{year} as bigint) as year,",
                    "    count(*) as row_count",
                    f"from {{{{ ref('int_{ds.id}') }}}} as src{join}",
                    f"where {where} and src.{year} IS NOT NULL",
                    "group by all",
                ]
            )
        )
    body = "\nunion all\n".join(parts) or (
        "select cast(null as varchar) as dataset_id, cast(null as varchar) as place_key, "
        "cast(null as bigint) as year, cast(0 as bigint) as row_count where false"
    )
    return (
        f"-- {HEADER.format(src='contracts/ (schema customProperties.conformedDimensions)')}\n"
        "-- A place label matches dim_place by name (label_key: case, edge spaces, dots and zero-width\n"
        "-- characters ignored) at the levels the\n"
        "-- source reports, or by its contract's conformedDimensions label; FIPS sources build the key (county 000 is\n"
        "-- the Census file's state row). dim_place's label aliases (readIn: labels) are matched too. A label that names\n"
        "-- no place in dim_place, or names more than one, is left out of this observed list; flag_unmapped_places queues it for review.\n"
        "-- Only sources whose coverage block declares places are listed: the coverage reconciliation reads this model.\n"
        f"{body}\n"
    )


def _fips_place_sql(cd: Any) -> tuple[str, str, str]:
    """place_key expression, join and WHERE for a FIPS match: state, state+county, or a 5-digit county code."""
    if cd.state_column and cd.county_column:
        state = f"src.{_q(cd.state_column)}"
        county = f"src.{_q(cd.county_column)}"
        tail = f" || CASE WHEN {county} = '000' THEN '' ELSE {county} END"
        return f"'US-' || {state}{tail}", "", f"{state} IS NOT NULL"
    if cd.county_column:
        county = f"src.{_q(cd.county_column)}"
        return f"'US-' || {county}", "", f"regexp_full_match(cast({county} as varchar), '[0-9]{{5}}')"
    state = f"src.{_q(cd.state_column or '')}"
    return f"'US-' || {state}", "", f"{state} IS NOT NULL"


def _name_lookup_join(ds: Any, cd: Any, *, how: str) -> str:
    """Join a label column to dim_place by name, postal abbreviation, declared labels and label aliases."""
    levels = ", ".join(_lit(x) for x in ds.entry.geography)
    declared = {label_key(c.label): c.key for c in cd.places if c.label is not None and c.key is not None}
    named = dict(declared)
    for alias, key in sorted(geo.label_aliases().items()):
        if geo.level_of(key) in ds.entry.geography:
            named.setdefault(label_key(alias), key)
    labels = "".join(f"\n            union select {_lit(k)}, {_lit(v)}" for k, v in named.items())
    # No clause at all when nothing is declared: "not in (null)" is never true, and would match no place.
    skip = ", ".join(_lit(k) for k in sorted(declared))
    name_key = label_key_sql("place_name")
    postal_key = label_key_sql("postal")
    union = ["", f"            union select {postal_key} as label_key, place_key", "            from {{ ref('dim_place') }}",
             f"            where postal is not null and place_level in ({levels})"]  # fmt: skip
    if skip:
        union.append(f"            and {postal_key} not in ({skip})")
    postal = "\n".join(union)
    # A contract label wins. A name that still fits two places is not keyed: the queue keeps it.
    return "\n".join(
        [
            f"{how} (",
            "        select label_key, min(place_key) as place_key",
            "        from (",
            f"            select {name_key} as label_key, place_key",
            "            from {{ ref('dim_place') }}",
            f"            where place_level in ({levels})",
            (f"            and {name_key} not in ({skip})" if skip else "") + postal + labels,
            "        ) as named",
            "        group by label_key",
            "        having count(distinct place_key) = 1",
            f"    ) as k on {_key_sql_src(cd.column or '')} = k.label_key",
        ]
    )


def _key_sql_src(col: str) -> str:
    return label_key_sql(f"src.{_q(col)}")


DIM_CONDITION = MODELS_DIR / "marts" / "dim_condition.sql"
DIM_CONDITION_LINK = MODELS_DIR / "marts" / "dim_condition_link.sql"
DIM_GBD_SCOPE = MODELS_DIR / "marts" / "dim_gbd_scope.sql"
# The keys dbt computes from a name, in SQL: the same reduction as registry.spelling_key (letters and digits, lower
# case) and registry.norm_label (words joined by one space). tests/test_conditions.py checks they agree on every name.
NAME_KEY_SQL = "regexp_replace(lower({col}), '[^a-z0-9]+', '', 'g')"
NAME_WORDS_SQL = "trim(regexp_replace(lower({col}), '[^a-z0-9]+', ' ', 'g'))"


def _model_contract(registry: Registry, path: Path) -> Contract:
    contract = next((c for _, c in model_contracts(registry.root) if c.id == path.stem), None)
    if contract is None:
        raise ValueError(f"the {path.stem} model needs its contract, contracts/models/{path.stem}.odcs.yaml")
    return contract


def _values_model(contract: Contract, rows: list[dict[str, str | None]], derived: Mapping[str, str]) -> str:
    """A model whose rows are declarations: the contract's columns, each read from the row's field of the same name,
    or from `derived` (a SQL expression over the declared fields). An empty list gives the columns and no row."""
    declared = [c.name for c in contract.columns if c.name not in derived]
    lit = [
        "(" + ", ".join("cast(null as varchar)" if r[n] is None else _lit(str(r[n])) for n in declared) + ")"
        for r in rows
    ]
    out = ", ".join(derived.get(c.name, _q(c.name)) + f" as {_q(c.name)}" for c in contract.columns)
    names = ", ".join(_q(n) for n in declared)
    empty = ", ".join(f"cast(null as varchar) as {_q(n)}" for n in declared)
    source = (
        "\n".join(["select *", "from (values", ",\n".join(f"    {r}" for r in lit), f") as t({names})"])
        if lit
        else "\n".join([f"select {empty}", "where false"])
    )
    return "\n".join([f"with declared as (\n{source}\n)", f"select {out}", "from declared"])


CATALOG_ALIAS_KIND = "catalog_alias"


def dim_condition_rows(registry: Registry, contract: Contract) -> list[dict[str, str | None]]:
    """dim_condition's declared rows: each catalogued label (name_kind is the codeList's first code, the
    publisher's own label), then each declared synonym once per label it names, with the label's GBD pairing."""
    kinds = dict(contract.column("name_kind").code_list)
    label_kind = next(iter(kinds))
    rows: list[dict[str, str | None]] = []
    for ds in registry:
        gbd = {g.condition: g for g in ds.entry.gbd.causes}
        named: list[tuple[str, str, str, str, str | None, str | None]] = [
            (label, label, label_kind, ds.entry.conditions.source, None, None)
            for label in ds.condition_labels
        ]
        for syn in ds.semantic.condition_synonyms:
            if syn.kind not in kinds or syn.kind in (label_kind, CATALOG_ALIAS_KIND):
                raise ValueError(
                    f"{ds.id}: synonym {syn.synonym!r} has kind {syn.kind!r}; dim_condition's codeList allows "
                    + ", ".join(k for k in kinds if k not in (label_kind, CATALOG_ALIAS_KIND))
                )
            named += [(syn.synonym, label, syn.kind, syn.source, syn.quote, syn.note) for label in syn.labels]
        # The catalog's conditions.aliases (the older form, kept until they move to condition_synonyms): one row
        # each, of the codeList's catalog_alias kind, with no quote or note; one a label or synonym already names
        # for the same label is not repeated.
        have = {(spelling_key(n), label) for n, label, *_ in named}
        for a in ds.entry.conditions.aliases:
            if (spelling_key(a.alias), a.label) not in have:
                have.add((spelling_key(a.alias), a.label))
                named.append((a.alias, a.label, CATALOG_ALIAS_KIND, a.source, None, None))
        for name, label, kind, source, quote, note in named:
            g = gbd.get(label)
            rows.append(
                {"dataset": ds.id, "name": name, "label": label, "name_kind": kind, "source": source,
                 "quote": quote, "note": note, "gbd_cause": g.cause if g else None,
                 "gbd_pathogen": g.pathogen if g else None}
            )  # fmt: skip
    return rows


def dim_condition_sql(registry: Registry, contract: Contract | None = None) -> str:
    """dim_condition: every name a question may use for each source's condition labels, with name_key and
    name_words computed here, in SQL. The server runs this same text in memory (conditions.py)."""
    contract = contract or _model_contract(registry, DIM_CONDITION)
    derived = {
        "name_key": NAME_KEY_SQL.format(col='"name"'),
        "name_words": NAME_WORDS_SQL.format(col='"name"'),
    }
    return (
        f"-- {HEADER.format(src='catalog/ (conditions, gbd) and semantic/ (condition_synonyms)')}\n"
        f"{_values_model(contract, dim_condition_rows(registry, contract), derived)}\n"
    )


def dim_condition_link_sql(registry: Registry, contract: Contract | None = None) -> str:
    """dim_condition_link: each source contract's labelCrosswalk, one row per earlier and later label."""
    contract = contract or _model_contract(registry, DIM_CONDITION_LINK)
    rows: list[dict[str, str | None]] = []
    for ds in registry:
        for col in ds.contract.columns:
            for link in col.label_links:
                rows += [
                    {"dataset": ds.id, "earlier": link.earlier, "later": later, "relation": link.relation,
                     "evidence": link.evidence, "quote": link.quote, "note": link.note}
                    for later in link.later
                ]  # fmt: skip
    return f"-- {HEADER.format(src='contracts/ (labelCrosswalk)')}\n{_values_model(contract, rows, {})}\n"


def dim_gbd_scope_sql(registry: Registry, contract: Contract | None = None) -> str:
    """dim_gbd_scope: each source contract's gbdScope items as declared, one row per condition, with the GBD cause and
    pathogen the declaration itself names (validate checks they are the catalog crosswalk's). The contract is the
    only source; the catalog's gbd.causes is never read here, so a condition it lists twice can't add a row. The
    server runs this same text in memory (gbd_scope.py)."""
    contract = contract or _model_contract(registry, DIM_GBD_SCOPE)
    rows: list[dict[str, str | None]] = [
        {"dataset": ds.id, "condition": str(item["condition"]), "gbd_cause": str(item["gbdCause"]),
         "gbd_pathogen": None if item.get("gbdPathogen") is None else str(item["gbdPathogen"]),
         "scope": str(item["scope"])}
        for ds in registry
        for item in _custom_props(ds.contract.raw).get("gbdScope") or []
    ]  # fmt: skip
    return f"-- {HEADER.format(src='contracts/ (gbdScope)')}\n{_values_model(contract, rows, {})}\n"


def intermediate_yml(ds: Dataset) -> str:
    schema = (ds.contract.raw.get("schema") or [{}])[0]
    columns = [
        # A view takes no constraints (dbt-duckdb): the staging table under it enforces them.
        {k: v for k, v in c.items() if k not in ("data_tests", "constraints")}
        for c in _columns(ds.contract, f"int_{ds.id}")
    ]
    # Every row keeps the snapshot id and raw sha256 staging carries (hard rule 8).
    columns += [
        {"name": p, "data_type": "varchar", "description": _provenance_docs(ds)[p]} for p in PROVENANCE
    ]
    columns += [
        {"name": name, "data_type": typ, "description": desc, "meta": {"derived_from_contract": True}}
        # Non-null by construction today (a literal, or a CASE with a literal ELSE): kept as a guard so a later
        # change to period_status_sql can never leave a declaring source's row without a status.
        | ({"data_tests": ["not_null"]} if name == PERIOD_STATUS else {})
        for name, typ, _sql, desc in derived_columns(ds.contract)
    ]
    entry = {
        "name": f"int_{ds.id}",
        "description": str(schema.get("description") or ds.entry.title).strip(),
        "config": {"materialized": "view", "contract": {"enforced": True}, "tags": _tags(ds, "intermediate")},
        "meta": {
            "contract": ds.entry.contract,
            "contract_id": ds.contract.id,
            "contract_version": ds.contract.version,
        },
        "data_tests": quality_tests(ds) + dq_tests(ds, "intermediate"),
        "columns": _with_column_tests(columns, dq_column_tests(ds, "intermediate")),
    }
    return _dump(HEADER.format(src=ds.entry.contract), {"version": 2, "models": [entry]})


# A running total (a semantic measure of kind running_count, read by a cumulative_latest metric with its order_by,
# such as NNDSS's year-to-date by MMWR week) is read once per period. Its period model, int_<id>_by_<period>, is
# generated from the semantic model and the contract alone: one row per place, condition or other categorical group
# and period, with the running total at the last order_by value that has a number, the order_by value it is from,
# the group's own last order_by value, the whole table's last order_by value in that period, and the flag at the
# group's last value with its meaning. Where the metric declares restated_by, the next period's figure for this
# period (its own running total of the restating measure) sits beside it, never in its place. Where the period and
# order_by dimensions declare grains year and week, the MMWR calendar (reference model mmwr_calendar) gives the
# period's dates and its number of weeks, so the period is complete when the whole table reaches its last week.
# Nothing is added up across groups or weeks; nothing about any source is written in this code.
CALENDAR_BY_GRAIN = {("year", "week"): "mmwr_calendar"}
# Each calendar model's period and order columns, as its contract names them.
CALENDAR_COLUMNS = {"mmwr_calendar": ("mmwr_year", "mmwr_week")}
# The kinds the period model writes, each tested with accepted_values so a change to the SQL that misspells or adds
# one fails the build. value_kind's first is '<grain>_end' ('period_end' where the period declares no grain).
VALUE_KINDS = ("running_total", "incomplete", "not_published")
RESTATED_KINDS = ("published", "partial", "not_published", "no_matching_row", "no_next_table")


def _group_key_sql(contract: Contract, column: str, derived: set[str]) -> str:
    """SQL over int_<id> for the key a group is matched on across periods: int_<id>'s own <column>_key where the
    contract derives one (renamed labels included), else registry.label_key of a text column, so a label the
    publisher re-cased or re-dotted between years stays one group (#435). Nothing looser."""
    if f"{column}_key" in derived:
        return _q(f"{column}_key")
    return _key_sql(column) if contract.column(column).physical_type.upper() == "VARCHAR" else _q(column)


def _only_next_kind(grain: str | None) -> str:
    """The value_kind of a group only the next period's tables print (#433)."""
    return f"only_in_next_{grain or 'period'}_table"


class _Grid(NamedTuple):
    """Which rows the period model keeps: the period's own groups, or, where the next period's table restates the
    measure, the groups of both (#433). A group only the next table prints has empty own-period columns, and what
    describes it (its names, total mark and snapshot) is read from the next period's rows."""

    both: bool
    keys: list[str]  # the group's key columns and p

    @property
    def base(self) -> str:
        return "grid" if self.both else "cur"

    def own(self, name: str) -> str:
        if not self.both:
            return f"cur.{_q(name)}"
        return f"case when cur.p is null then nxt.{_q(name)} else cur.{_q(name)} end as {_q(name)}"

    def when_only_next(self, grain: str | None) -> str:
        return f"when cur.p is null then {_lit(_only_next_kind(grain))} " if self.both else ""

    def cte(self) -> list[str]:
        if not self.both:
            return []
        cols = ", ".join(_q(n) for n in self.keys)
        return ["grid as (" + _select(cols, "cur") + " union " + _select(cols, "nxt") + ")"]

    def joins(self, calendar: bool) -> str:
        """The joins onto the base rows. Only periods whose own tables are held: the first loaded period's figures
        for the one before it have no table of their own to be left out of."""

        def side(name: str) -> str:
            match = " and ".join(f"{name}.{_q(n)} is not distinct from grid.{_q(n)}" for n in self.keys)
            return f" left join {name} on {match}"

        base = self.base
        joins = f" join tbl on tbl.p = {base}.p left join tbl as nx on nx.p = {base}.p + 1"
        joins += f" left join cal on cal.p = {base}.p" if calendar else ""
        return side("cur") + joins + side("nxt") if self.both else joins


def _kind_with_only_next(
    cols: list[tuple[str, str, str]], grid: _Grid, period: str, grain: str | None
) -> None:
    """value_kind's description, with the kind of a row only the next period's tables print."""
    if not grid.both:
        return
    at = next(i for i, c in enumerate(cols) if c[0] == "value_kind")
    cols[at] = (
        "value_kind",
        "varchar",
        cols[at][2].removesuffix(".")
        + f"; or '{_only_next_kind(grain)}' (the {period}'s own tables have no row for this group: only the next "
        f"{period}'s tables print it, so the {period}'s own columns are empty).",
    )


def _period_specs(ds: Dataset) -> list[tuple[str, str, str, str | None]]:
    """(period dimension, order_by dimension, measure, restating measure) for each running-total metric."""
    sem = ds.semantic
    if sem is None:
        return []
    specs: list[tuple[str, str, str, str | None]] = []
    for m in sem.metrics:
        if m.aggregation != "cumulative_latest" or not m.order_by:
            continue
        if sem.measure(m.measure).kind != "running_count":
            # Only a running count (the comment above): a running rate's period (RESP-NET's season) is a labelled
            # span, not a number whose next period is +1, and when a season has ended is not declared yet (#437).
            continue
        periods = [d.name for d in sem.dimensions if d.type == "time" and d.name != m.order_by]
        if len(periods) != 1:
            raise ValueError(f"{ds.id}: {m.name} needs exactly one time dimension besides {m.order_by}")
        spec = (periods[0], m.order_by, m.measure, m.restated_by.measure if m.restated_by else None)
        if spec not in specs:
            specs.append(spec)
    names = [f"int_{ds.id}_by_{p}" for p, *_ in specs]
    if len(set(names)) != len(names):
        raise ValueError(f"{ds.id}: two running-total metrics read one period differently: {names}")
    return specs


def period_model_names(ds: Dataset) -> list[str]:
    return [f"int_{ds.id}_by_{p}" for p, *_ in _period_specs(ds)]


def period_lineage(ds: Dataset) -> dict[str, dict[str, str]]:
    """For each period model, the int_<id> column each of its group, period and flag columns is read from, so a mart
    reading the period model can be traced to the source's own columns (_mart_enums, and
    tests/test_model_completeness.py)."""
    sem = ds.semantic
    if sem is None:
        return {}
    derived = {n for n, *_ in derived_columns(ds.contract)}
    out: dict[str, dict[str, str]] = {}
    for period, _order_by, *measures in _period_specs(ds):
        cols = {period: sem.dimension(period).column}
        flags = {m: ds.contract.flag_column(sem.measure(m).column) for m in measures if m}
        cols |= {f"{m}_flag": flag.name for m, flag in flags.items() if flag}
        for d in sem.dimensions:
            if d.type == "categorical":
                cols[f"{d.name}_key"] = f"{d.column}_key" if f"{d.column}_key" in derived else d.column
                cols[d.name] = f"{d.column}_label" if f"{d.column}_label" in derived else d.column
        out[f"int_{ds.id}_by_{period}"] = cols
    return out


def _period_columns(
    ds: Dataset, spec: tuple[str, str, str, str | None]
) -> tuple[list[tuple[str, str, str]], str]:
    """The period model's columns as (name, dbt type, description), and its SQL."""
    sem, contract = ds.semantic, ds.contract
    if sem is None:
        raise ValueError(f"{ds.id}: a period model needs the dataset's semantic model")
    period, order_by, measure, restating = spec
    pdim, odim, meas = sem.dimension(period), sem.dimension(order_by), sem.measure(measure)
    derived = {n for n, *_ in derived_columns(contract)}
    typ = {c.name: DBT_TYPES[c.physical_type] for c in contract.columns}
    t, ob = _q(pdim.column), _q(odim.column)
    calendar = CALENDAR_BY_GRAIN.get((pdim.grain or "", odim.grain or ""))
    cols: list[tuple[str, str, str]] = []
    keys, shown = [], []
    for d in sem.dimensions:
        if d.type != "categorical":
            continue
        key = _group_key_sql(contract, d.column, derived)
        label = f"{d.column}_label" if f"{d.column}_label" in derived else d.column
        keys.append((f"{d.name}_key", key))
        cols.append(
            (
                f"{d.name}_key",
                typ[d.column],
                f"The {d.name} as the key it is matched on across {period} values ("
                + (
                    f"{d.column}_key of int_{ds.id}"
                    if f"{d.column}_key" in derived
                    else f"the {d.column} of int_{ds.id} without regard to capital letters, dots, edge spaces or "
                    "invisible characters"
                )
                + "): the group this row is read for.",
            )
        )
        shown.append(f"arg_max({_q(label)}, _ord) as {_q(d.name)}")
        cols.append(
            (
                d.name,
                typ[d.column],
                f"The {d.name} as the publisher wrote it at the group's last "
                f"{order_by} in the {period} ({label}); where the {period}'s own tables have no row, as the next "
                f"{period}'s tables wrote it.",
            )
        )
        if f"{d.column}_partial_note" in derived:
            shown.append(f"arg_max({_q(d.column + '_partial_note')}, _ord) as {_q(d.name + '_partial_note')}")
            cols.append(
                (
                    f"{d.name}_partial_note",
                    "varchar",
                    f"Where the {d.name} covers only part of the place "
                    "of the same name, what it covers (the contract's partialPlaces); empty otherwise.",
                )
            )
        if f"{d.column}_printed_under" in derived:
            shown.append(
                # arg_max_null, not arg_max: the heading as printed in the last row, empty included, so a place
                # printed under no heading that week isn't given an earlier week's heading (#563's review).
                f"arg_max_null({_q(d.column + '_printed_under')}, _ord) as {_q(d.name + '_printed_under')}"
            )
            cols.append(
                (
                    f"{d.name}_printed_under",
                    "varchar",
                    f"The heading row the publisher printed the {d.name} under at the group's last {order_by} "
                    "in the period, as a key (the contract's printedUnder); empty when none comes before it in "
                    "that table." + _out_of_order_words(contract.column(d.column).printed_under),
                )
            )
    group = ", ".join(k + " as " + _q(n) for n, k in keys)
    gnames = [n for n, _ in keys]
    cols += [
        (period, typ[pdim.column], f"The {period} the running total is read for."),
        (
            "is_total_row",
            "boolean",
            "True on the publisher's own total and summary rows. They are kept as rows; adding one to the rows "
            "it totals would count those cases twice.",
        ),
    ]
    if pdim.grain:
        cols.append(("period_grain", "varchar", f"What one {period} is, as the semantic model declares it."))
    if calendar:
        cols += [
            ("period_start", "date", f"The first day of the {period}'s first {order_by} ({calendar})."),
            ("period_end", "date", f"The last day of the {period}'s last {order_by} ({calendar})."),
            (
                f"calendar_last_{order_by}",
                typ[odim.column],
                f"How many {order_by} values the {period} has ({calendar}): its last {order_by}.",
            ),
        ]

    def running(col: str, prefix: str) -> tuple[str, list[tuple[str, str, str]]]:
        c = _q(col)
        f = contract.flag_column(col)
        sql = (
            f"arg_max({c}, _ord) filter (where {c} is not null) as {_q(prefix)}, "
            f"max({ob}) filter (where {c} is not null) as {_q(prefix + '_' + order_by)}, "
            f"max({ob}) as {_q(prefix + '_last_' + order_by)}"
        )
        out = [
            (
                prefix,
                typ[col],
                f"The running total ({col}) at the group's last {order_by} in the {period} that "
                "has a number, as published; empty where no number was published, never a zero.",
            ),
            (f"{prefix}_{order_by}", typ[odim.column], f"The {order_by} that number is from."),
            (
                f"{prefix}_last_{order_by}",
                typ[odim.column],
                f"The group's last {order_by} in the {period}, with a number or not.",
            ),
        ]
        if f is not None:
            # The flag is read from the same row as the number, so a published number never sits beside a later
            # week's flag; where no week has a number, from the group's last row, which says why.
            def at_value(expr: str) -> str:
                return (
                    f"case when count({c}) > 0 then arg_max({expr}, _ord) filter (where {c} is not null)"
                    f" else arg_max({expr}, _ord) end"
                )

            fq = _q(f.name)
            flag = at_value(f"coalesce({fq}, '')")
            sql += f", nullif({flag}, '') as {_q(prefix + '_flag')}"
            out.append(
                (
                    f"{prefix}_flag",
                    "varchar",
                    f"The publisher's flag ({f.name}) at the {order_by} that number is from, or, where no "
                    f"{order_by} has a number, at the group's last {order_by}; exactly as written, empty where "
                    "there is none.",
                )
            )
            # The flag's meaning and the not-reported mark exist only where the contract lists the flag's codes
            # (derived_columns); a flag without them is carried as written, alone.
            if f"{f.name}_meaning" in derived:
                sql += f", {at_value(_q(f.name + '_meaning'))} as {_q(prefix + '_flag_meaning')}"
                out.append(
                    (
                        f"{prefix}_flag_meaning",
                        "varchar",
                        "What that flag means, in the codebook's words (the contract's codes).",
                    )
                )
            if f"{f.name}_not_reported" in derived:
                # Only where no number was published: a number beside CDC's pre-2025 '-' is a number.
                nr = _q(f.name + "_not_reported")
                sql += f", case when count({c}) > 0 then false else arg_max({nr}, _ord) end as {_q(prefix + '_not_reported')}"
                out.append(
                    (
                        f"{prefix}_not_reported",
                        "boolean",
                        f"True where no {order_by} has a number and the flag at the group's last {order_by} is the "
                        "code the contract declares as not reported (noCasesCode): no number, never a zero. False "
                        "wherever a number was published, whatever flag sits beside it.",
                    )
                )
        return sql, out

    cur_sql, cur_cols = running(meas.column, measure)
    cols += cur_cols
    rows_per = f"rows_per_{order_by}"
    cols.append(
        (
            rows_per,
            "bigint",
            f"The most rows the group has at any one {order_by} in the {period}: 1 when each {order_by} is one "
            f"row. More means two published labels share one key at one {order_by}; the figures here are then "
            "read from one of them, in a fixed order, and the data test on this column warns.",
        )
    )
    cols += [
        (
            f"table_last_{order_by}",
            typ[odim.column],
            f"The whole table's last {order_by} in the {period}, over "
            "every group: how far the publisher's tables for the period reach.",
        ),
        (
            "period_complete",
            "boolean",
            (
                f"True when the whole table reaches the {period}'s last {order_by} ({calendar})"
                if calendar
                else f"True when the table holds the next {period}, so this {period}'s tables have ended"
            )
            + ": read from the whole table, never from one group.",
        ),
        (
            "value_kind",
            "varchar",
            f"What the running total is: '{pdim.grain or 'period'}_end' (the {period} is "
            f"complete and the group has a number at the table's last {order_by}); 'running_total' (the {period} is "
            f"not complete, so this is the total so far); 'incomplete' (the group's last number is from before the "
            f"table's last {order_by}, so it is not the {period}'s total); or 'not_published' (no number).",
        ),
    ]
    # One fixed order of a group's rows in a period: by order_by, then by the whole row, so a read never depends on
    # how the engine breaks a tie. Two rows of one group at one order_by value (two published labels sharing one
    # key) are counted, shown in rows_per_<order_by> and tested, never silently merged.
    part = ", ".join([*(k for _, k in keys), t])
    sql_parts = [
        "base as ("
        + _select(
            f"*, count(*) over (partition by {part}, {ob}) as _rows_at_order, "
            f"row_number() over (partition by {part} order by {ob}, i) as _ord",
            _ref(f"int_{ds.id}") + " as i",
        )
        + ")",
        "tbl as (" + _select(f"{t} as p, max({ob}) as table_last", "base", " group by 1") + ")",
        "cur as ("
        + _select(
            f"{group}, {t} as p, {', '.join(shown)}, bool_or(is_total_row) as is_total_row, {cur_sql}, "
            f"max(_rows_at_order) as {_q(rows_per)}, max(_snapshot_id) as snapshot_id, "
            "max(_raw_sha256) as raw_sha256",
            "base",
            " group by ALL",
        )
        + ")",
    ]
    if calendar:
        sql_parts.append(
            "cal as ("
            + _select(
                "mmwr_year as p, min(week_start) as period_start, max(week_end) as period_end, "
                "max(mmwr_week) as calendar_last",
                _ref(calendar),
                " group by 1",
            )
            + ")"
        )
        complete = "tbl.table_last >= cal.calendar_last"
    else:
        complete = "nx.p is not null"
    end = f"{pdim.grain or 'period'}_end"
    ca = _q(f"{measure}_{order_by}")

    grid = _Grid(restating is not None, [*gnames, "p"])
    named = [d.name for d in sem.dimensions if d.type == "categorical"]
    named += [c[0] for c in cols if c[0].endswith(("_partial_note", "_printed_under"))]
    sel = [*(f"{grid.base}.{_q(n)}" for n in gnames)]
    sel += [grid.own(n) for n in named]
    sel += [f"{grid.base}.p as {_q(period)}", grid.own("is_total_row")]
    if pdim.grain:
        sel.append(f"{_lit(pdim.grain)} as period_grain")
    if calendar:
        sel += [
            "cal.period_start",
            "cal.period_end",
            f"cal.calendar_last as {_q('calendar_last_' + order_by)}",
        ]
    sel += [f"cur.{_q(c[0])}" for c in cur_cols]
    sel.append(f"cur.{_q(rows_per)}")
    sel += [
        f"tbl.table_last as {_q('table_last_' + order_by)}",
        f"coalesce({complete}, false) as period_complete",
        f"case {grid.when_only_next(pdim.grain)}when cur.{_q(measure)} is null then 'not_published'"
        f" when cur.{ca} < tbl.table_last then 'incomplete'"
        f" when coalesce({complete}, false) then {_lit(end)} else 'running_total' end as value_kind",
    ]
    # The next period's table, over every group: whether the publisher has started it.
    if restating:
        rmeas = sem.measure(restating)
        r_sql, r_cols = running(rmeas.column, restating)
        sql_parts.append(
            "nxt as ("
            + _select(
                f"{group}, {t} - 1 as p, {', '.join(shown)}, bool_or(is_total_row) as is_total_row, {r_sql}, "
                "max(_snapshot_id) as snapshot_id, max(_raw_sha256) as raw_sha256",
                "base",
                " group by ALL",
            )
            + ")"
        )
        sel += [f"nxt.{_q(c[0])}" for c in r_cols]
        rl = _q(f"{restating}_{order_by}")
        # Partial whenever the figure is read at an earlier order_by value than this period's table reaches. That
        # includes a 52-week year after a 53-week one: whether the next year's prior-year column covers week 53 is
        # not in the codebook (hard rule 1), so its figure is never labelled as reaching it.
        sel.append(
            f"case when nx.p is null then 'no_next_table' when nxt.p is null then 'no_matching_row'"
            f" when nxt.{_q(restating)} is null then 'not_published'"
            f" when nxt.{rl} < tbl.table_last then 'partial' else 'published' end as {_q(restating + '_kind')}"
        )
        cols += [
            (
                f"{c[0]}",
                c[1],
                c[2].replace("running total", f"next {period}'s running total of this {period}"),
            )
            for c in r_cols
        ]
        cols.append(
            (
                f"{restating}_kind",
                "varchar",
                f"What the next {period}'s figure for this {period} is: "
                f"'published'; 'partial' (it is read at an earlier {order_by} than this {period}'s table reaches, "
                f"including where the next {period} has fewer {order_by}s, since the codebook doesn't say its "
                f"figure covers the last one); 'not_published' (the next {period}'s table has a row for this group "
                f"with no number); 'no_matching_row' (the next {period}'s table has no row for this group's keys "
                "as written, which is also how a label the publisher respelled between years reads); or "
                "'no_next_table'. It is an unverified restatement, never the period's own total and never in its "
                "place.",
            )
        )
    sql_parts += grid.cte()
    sel += [grid.own("snapshot_id"), grid.own("raw_sha256")]
    _kind_with_only_next(cols, grid, period, pdim.grain)
    cols += [
        ("snapshot_id", "varchar", PROVENANCE_DOCS["_snapshot_id"]),
        ("raw_sha256", "varchar", PROVENANCE_DOCS["_raw_sha256"]),
    ]
    sql = (
        "with "
        + ",\n".join(sql_parts)
        + "\n"
        + _select(",\n  ".join(sel) + "\n", grid.base + grid.joins(calendar is not None))
        + "\n"
    )
    return cols, sql


def _running_total_config(ds: Dataset) -> dict[str, Any]:
    """A table, not the intermediate default of a view: these models group and pair rows, so a view would do that
    work again for every test and model that reads it."""
    return {"materialized": "table", "contract": {"enforced": True}, "tags": _tags(ds, "intermediate")}


def period_models(ds: Dataset) -> dict[Path, str]:
    """Each running-total metric's period model, int_<id>_by_<period>: its SQL and its enforced schema."""
    out: dict[Path, str] = {}
    for spec in _period_specs(ds):
        name = f"int_{ds.id}_by_{spec[0]}"
        cols, sql = _period_columns(ds, spec)
        semantic = f"semantic/{ds.id}.yaml"
        text = (
            f"-- {HEADER.format(src=f'{ds.entry.contract} and {semantic}')}\n"
            f"-- One row per group and {spec[0]}: the running total {spec[2]} read at its last {spec[1]} with a "
            "number, beside the whole table's\n-- reach in the period; nothing is added up across groups or "
            f"{spec[1]}s.\n" + sql
        )
        # A live-only source's period model reads its disabled int_<id>, so it is off on the lake too.
        out[INTERMEDIATE_DIR / f"{name}.sql"] = (
            _with_config(text, PRIVATE_CONFIG)
            if is_private(ds)
            else _with_live_config(text)
            if is_live_only(ds)
            else text
        )
        keys = [c[0] for c in cols if c[0].endswith("_key")] + [spec[0]]
        grain = ds.semantic.dimension(spec[0]).grain if ds.semantic else None
        tested: dict[str, tuple[str, list[Any], bool, str]] = {
            # Two rows of one group at one order_by value (two labels sharing one key) warn: counted in base,
            # before the group is read, so the test can fail (a key test on the grouped output never could).
            f"rows_per_{spec[1]}": (f"{name}_one_row_per_group_and_{spec[1]}", [1], False, "warn"),
            "value_kind": (
                f"{name}_value_kind_declared",
                [
                    f"{grain or 'period'}_end",
                    *VALUE_KINDS,
                    *filter(None, [spec[3] and _only_next_kind(grain)]),
                ],
                True,
                "error",
            ),
        }
        if spec[3]:
            tested[f"{spec[3]}_kind"] = (
                f"{name}_{spec[3]}_kind_declared",
                list(RESTATED_KINDS),
                True,
                "error",
            )
        entry = {
            "name": name,
            "description": f"One row per group and {spec[0]} of int_{ds.id}: the running total {spec[2]} read "
            f"once per {spec[0]} (see the generated SQL's header), with whether the {spec[0]} is complete.",
            "config": _running_total_config(ds),
            "meta": {"contract": ds.entry.contract, "semantic_model": semantic, "primary_key": keys},
            "columns": [
                {"name": n, "data_type": t, "description": d}
                | ({"data_tests": [_accepted(*tested[n])]} if n in tested else {})
                for n, t, d in cols
            ],
        }
        out[INTERMEDIATE_DIR / f"{name}.yml"] = _dump(
            HEADER.format(src=f"{ds.entry.contract} and {semantic}"), {"version": 2, "models": [entry]}
        )
    return out


# ------------------------------------------- the publication-pairs model (#926): compare_publications reads it
# One row per group, reference period and order_by value: a running total in its own period's table beside the same
# period to the same order_by value in the next period's table (the restating measure), and the pair's status. The
# same SQL is rendered for dbt (over int_<id> and the calendar model) and for the read path (revisions.py, over the
# engine's own rows), so the pairing is defined once.
PAIR_STATUSES = (
    "matched",
    "ambiguous_key",
    "original_missing",
    "later_missing",
    "label_not_printed",
    "later_not_yet",
    "no_later_week",
    "no_later_table",
)


def pair_model_name(ds: Dataset) -> str:
    return f"int_{ds.id}_publication_pairs"


def pair_spec(ds: Dataset) -> tuple[str, str, str, str] | None:
    """(period dimension, order_by dimension, measure, restating measure) of the one running count the next
    period's table prints again, when its periods have a calendar (how many order_by values a period has); None
    when the source has none."""
    specs = [
        (p, o, m, r)
        for p, o, m, r in _period_specs(ds)
        if r is not None and ds.semantic is not None
        and (ds.semantic.dimension(p).grain or "", ds.semantic.dimension(o).grain or "") in CALENDAR_BY_GRAIN
    ]  # fmt: skip
    if len(specs) > 1:
        raise ValueError(f"{ds.id}: two running counts are printed again in the next period's table: {specs}")
    return specs[0] if specs else None


def _place_dimensions(ds: Dataset) -> set[str]:
    sem = ds.semantic
    if sem is None:
        return set()
    found = {s.location_dimension for s in sem.series if s.location_dimension}
    return found | {g.location_dimension for g in sem.generic_series if g.location_dimension}


def publication_pairs(
    ds: Dataset,
    *,
    rows: str | None = None,
    reach: str | None = None,
    calendar: str | None = None,
    printed: str | None = None,
    carry: Sequence[str] = (),
    prelude: Sequence[str] = (),
    where: str = "",
) -> tuple[list[tuple[str, str, str]], str]:
    """The pair model's columns as (name, dbt type, description), and its SQL.

    `rows` is the relation of int_<id>'s rows that are paired (default: its dbt ref). `reach` is the relation the
    later tables' reach is read from, over every condition, so a later year whose tables don't print this condition
    is told from one not yet loaded (default: the same ref). `printed` is the relation that says whether the later
    tables print the condition at all, over every place (default: the rows paired; the read path pairs only the places
    asked for). `calendar` is the calendar relation (CALENDAR_COLUMNS). `carry` names further columns of `rows` read
    from the chosen row, as they are (the read path's place level); the dbt model carries none. `prelude` puts the
    read path's own CTEs (the relations it names) first, and `where` narrows the final select (over k, the pairs'
    keys)."""
    spec = pair_spec(ds)
    sem, contract = ds.semantic, ds.contract
    if spec is None or sem is None:
        raise ValueError(f"{ds.id}: no running count is printed again in the next period's table")
    period, order_by, measure, restating = spec
    pdim, odim = sem.dimension(period), sem.dimension(order_by)
    cal_model = CALENDAR_BY_GRAIN[(pdim.grain or "", odim.grain or "")]
    cal_period, cal_order = CALENDAR_COLUMNS[cal_model]
    rows = rows or _ref(f"int_{ds.id}")
    reach = reach or _ref(f"int_{ds.id}")
    calendar = calendar or _ref(cal_model)
    derived = {n for n, *_ in derived_columns(contract)}
    typ = {c.name: DBT_TYPES[c.physical_type] for c in contract.columns}
    t, ob = _q(pdim.column), _q(odim.column)
    places = _place_dimensions(ds)
    cats = [d for d in sem.dimensions if d.type == "categorical"]
    headings = [pu for d in cats if (pu := contract.column(d.column).printed_under) is not None]
    order_col = headings[0].order_by if headings else None
    # One fixed order of the rows that share a key in one table: by the area as printed, then the publisher's row
    # order, so the chosen row never depends on how the engine breaks a tie.
    order_parts = [f"cast({_q(d.column)} as varchar)" for d in cats if d.name in places]
    order_parts += [f"cast({_q(order_col)} as varchar)"] if order_col else []
    by = "[" + ", ".join(order_parts or ["''"]) + "]"
    cols: list[tuple[str, str, str]] = []
    keys: list[tuple[str, str]] = []  # (output name, SQL over a row of `rows`)
    chosen: list[tuple[str, str]] = []  # the chosen row's descriptive columns: (output name, SQL over a row)
    for d in cats:
        # As int_<id>_by_<period> keys it: int_<id>'s derived key, else registry.label_key's own SQL (#435).
        key = _group_key_sql(contract, d.column, derived)
        keys.append((f"{d.name}_key", key))
        keyed_on = (f"{d.column}_key of int_{ds.id}" if f"{d.column}_key" in derived
                    else f"the {d.column} of int_{ds.id} without regard to capital letters, dots, edge spaces or "
                    "invisible characters")  # fmt: skip
        cols.append((f"{d.name}_key", typ[d.column], f"The {d.name} as the key both tables are matched on "
                     f"({keyed_on}): one row per key, whatever spellings share it."))  # fmt: skip
        if f"{d.column}_label" in derived:
            label, label_doc = _q(f"{d.column}_label"), f"({d.column}_label)"
        elif d.name in places:  # the read path shows the contract's display label (registry.display_label)
            label, label_doc = "cast(NULL as varchar)", "(empty: the contract derives no display label)"
        else:
            label, label_doc = _q(d.column), f"({d.column})"
        chosen.append((d.name, label))
        cols.append((d.name, typ[d.column], f"The {d.name} as the publisher wrote it {label_doc}, from the chosen row: "
                     f"the reference {period}'s table where it has a row for the key, else the next {period}'s."))  # fmt: skip
        if d.name in places:
            chosen.append((f"{d.name}_as_printed", _q(d.column)))
            cols.append((f"{d.name}_as_printed", typ[d.column], f"The {d.name} exactly as printed in the chosen row "
                         f"({d.column})."))  # fmt: skip
        for extra, desc in (
            ("partial_note", f"Where the {d.name} covers only part of the place of the same name, what it covers "
             "(the contract's partialPlaces), in the chosen row; empty otherwise."),
            ("printed_under", f"The heading row the publisher printed the {d.name} under in the chosen row, as a key "
             "(the contract's printedUnder); empty when none comes before it."
             + _out_of_order_words(contract.column(d.column).printed_under)),
        ):  # fmt: skip
            if f"{d.column}_{extra}" in derived:
                chosen.append((f"{d.name}_{extra}", _q(f"{d.column}_{extra}")))
                cols.append((f"{d.name}_{extra}", "varchar", desc))
    chosen.append(("is_total_row", "is_total_row"))
    chosen += [(x, _q(x)) for x in carry]
    gnames = [n for n, _ in keys]
    group = ", ".join(f"{k} as {_q(n)}" for n, k in keys)
    cols += [
        (period, typ[pdim.column], f"The reference {period}: the {period} whose running total both tables print. "
         f"Only {period}s whose own tables the copy holds: the first loaded {period}'s figures as the next table "
         "reprints them have no table of their own to pair with."),
        (order_by, typ[odim.column], f"The {order_by} both figures are read at: the same in both tables, never "
         "another."),
        ("is_total_row", "boolean", "True on the publisher's total and summary rows (the contract's totalRows), in "
         "the chosen row. They are kept as rows; adding one to the rows it totals counts those cases twice."),
    ]  # fmt: skip

    def side(name: str, col: str, shift: str) -> tuple[str, list[tuple[str, str, str]]]:
        c = _q(col)
        f = contract.flag_column(col)
        fq = _q(f.name) if f else "NULL"
        meaning = f is not None and f"{f.name}_meaning" in derived
        trace = (
            f"cast({t} as varchar) || ' table row ' || "
            + (f"coalesce(nullif(cast({_q(order_col)} as varchar), ''), '(no order key)')" if order_col
               else "'(no order key)'")
        )  # fmt: skip
        # The chosen row whole, one struct per key: arg_min skips a NULL value, so each column taken on its own
        # could come from a different row (#986's review).
        pick = "struct_pack(" + ", ".join(f"{_q(n)} := {e}" for n, e in chosen) + ")"
        sql = _select(
            f"{group}, {t}{shift} as p, {ob} as w, count(*) as n, "
            f"case when count(*) = 1 then any_value({c}) end as v, "
            f"case when count(*) = 1 then any_value({fq}) end as f, "
            + (f"case when count(*) = 1 then any_value({_q(f.name + '_meaning')}) end as fm, " if f and meaning
               else "cast(NULL as varchar) as fm, ")
            + f"string_agg({trace}, '; ' order by {by}) as trace, arg_min({pick}, {by}) as r, "
            "max(_snapshot_id) as snapshot_id, max(_raw_sha256) as raw_sha256",
            "base",
            " group by ALL",
        )  # fmt: skip
        out = [
            (f"{name}_rows", "bigint", f"How many rows the {name} table prints for this key at this {order_by}: 1 "
             "pairs; more than 1 means two spellings share one key, and none of their figures is paired; 0 means "
             "no row."),
            (col_name(name), typ[col], f"The {name} table's figure ({col}) where it prints exactly one row; empty "
             "where it prints no number, no row or more than one row, never a zero."),
            (f"{col_name(name)}_flag", "varchar", f"The publisher's flag ({f.name if f else 'none'}) beside it, exactly "
             "as written (a number keeps the flag printed beside it); empty where there is none."),
        ]  # fmt: skip
        if meaning:
            out.append((f"{col_name(name)}_flag_meaning", "varchar", "What that flag means, in the codebook's words "
                        "(the contract's codes); empty where there is no flag."))  # fmt: skip
        out.append((f"{name}_trace", "varchar", f"The {name} table's rows for this key ('<year> table row "
                    "<order>'), ordered by the area as printed and then the publisher's row order, joined with '; '; "
                    "empty where it has none."))  # fmt: skip
        return sql, out

    def col_name(name: str) -> str:
        return measure if name == "original" else restating

    o_sql, o_cols = side("original", sem.measure(measure).column, "")
    l_sql, l_cols = side("later", sem.measure(restating).column, " - 1")
    cols += o_cols + l_cols
    cols += [
        (f"later_table_last_{order_by}", typ[odim.column], f"The next {period}'s tables' last {order_by}, over "
         f"every condition: how far the copy of the later tables reaches; empty where it holds none."),
        (f"later_calendar_last_{order_by}", typ[odim.column], f"How many {order_by} values the next {period} has "
         f"({cal_model}); empty only for a {period} the calendar doesn't cover, and a data test warns."),
        ("condition_in_later_tables", "boolean", f"Whether the next {period}'s tables print any row under this "
         "row's keys other than its place (its condition label), in any place."),
        ("pair_status", "varchar", "Why the two figures are or aren't paired: 'matched' (each table prints one "
         "row); 'ambiguous_key' (a table prints more than one row for the key); 'original_missing' or "
         "'later_missing' (one table has no row for it); 'label_not_printed' (the later tables print no row "
         f"under this condition); 'later_not_yet' (the copy of the later tables doesn't reach this {order_by}); "
         f"'no_later_week' (the next {period} has no such {order_by}); or 'no_later_table' (the copy holds no "
         f"tables for the next {period}). Read at one {order_by}, so it is finer than int_{ds.id}_by_{period}'s "
         f"{restating}_kind, which reads each {period} once: its 'no_next_table' is 'no_later_table' here, and its "
         "'no_matching_row' is 'later_missing' or 'label_not_printed'."),
        ("snapshot_id", "varchar", "The snapshot of the reference table's rows for this key, else of the later "
         "table's: one id per pair, not one per figure. " + PROVENANCE_DOCS["_snapshot_id"]),
        ("raw_sha256", "varchar", "The raw fetch hash of the same rows as snapshot_id. " + PROVENANCE_DOCS["_raw_sha256"]),
    ]  # fmt: skip
    cond_keys = [(n, k) for n, k in keys if n.removesuffix("_key") not in places]
    on = " and ".join(f"{{a}}.{_q(n)} = k.{_q(n)}" for n in [*gnames, "p", "w"])
    lab_on = " and ".join([*(f"lab.{_q(n)} = k.{_q(n)}" for n, _ in cond_keys), "lab.p = k.p + 1"])
    lab_group = ", ".join(f"{k} as {_q(n)}" for n, k in cond_keys)
    sql_parts = [
        "base as (" + _select("*", rows) + ")",
        "o as (" + o_sql + ")",
        "l as (" + l_sql + ")",
        "reach as (" + _select(f"{t} as p, max({ob}) as table_last", reach, " group by 1") + ")",
        "cal as (" + _select(f"{_q(cal_period)} as p, max({_q(cal_order)}) as weeks", calendar, " group by 1") + ")",
        "lab as (" + _select(f"distinct {lab_group + ', ' if lab_group else ''}{t} as p", printed or "base") + ")",
        "k as (" + _select(", ".join(_q(n) for n in [*gnames, "p", "w"]), "o")
        + " union " + _select(", ".join(_q(n) for n in [*gnames, "p", "w"]), "l") + ")",
    ]  # fmt: skip

    def picked(n: str) -> str:
        # The reference table's chosen row where it has one for the key, else the later table's: whole rows,
        # never a column from each.
        return f"case when o.n is null then struct_extract(l.r, {_lit(n)}) else struct_extract(o.r, {_lit(n)}) end"

    # Each output column by name, written in the order the schema lists them (cols), so dbt's enforced contract
    # and the read path see one order.
    expr = {n: f"k.{_q(n)}" for n in gnames}
    expr.update({n: picked(n) for n, _ in chosen})
    expr.update({
        period: "k.p", order_by: "k.w",
        "original_rows": "coalesce(o.n, 0)", measure: "o.v", f"{measure}_flag": "o.f",
        f"{measure}_flag_meaning": "o.fm", "original_trace": "coalesce(o.trace, '')",
        "later_rows": "coalesce(l.n, 0)", restating: "l.v", f"{restating}_flag": "l.f",
        f"{restating}_flag_meaning": "l.fm", "later_trace": "coalesce(l.trace, '')",
        f"later_table_last_{order_by}": "reach.table_last",
        f"later_calendar_last_{order_by}": "cal.weeks",
        "condition_in_later_tables": "lab.p is not null",
        "pair_status": "case when coalesce(o.n, 0) > 1 or coalesce(l.n, 0) > 1 then 'ambiguous_key'"
        " when o.n is null then 'original_missing'"
        " when l.n is null then case when reach.p is null then 'no_later_table'"
        " when k.w > cal.weeks then 'no_later_week' when k.w > reach.table_last then 'later_not_yet'"
        " when lab.p is null then 'label_not_printed' else 'later_missing' end"
        " else 'matched' end",
        "snapshot_id": "coalesce(o.snapshot_id, l.snapshot_id)",
        "raw_sha256": "coalesce(o.raw_sha256, l.raw_sha256)",
    })  # fmt: skip
    sel = [f"{expr[n]} as {_q(n)}" for n, _t, _d in cols]
    sel += [f"{picked(x)} as {_q(x)}" for x in carry]
    joins = (
        # Only reference periods whose own tables the copy holds: the first period's restated figures have no
        # table of their own to pair with here, so they are no reference period.
        " join reach as here on here.p = k.p"
        " left join o on " + on.format(a="o") + " left join l on " + on.format(a="l")
        + " left join reach on reach.p = k.p + 1 left join cal on cal.p = k.p + 1"
        + " left join lab on " + lab_on
    )  # fmt: skip
    sql = (
        "with " + ",\n".join([*prelude, *sql_parts]) + "\n" + _select(",\n  ".join(sel) + "\n", "k" + joins + where)
        + "\n"
    )  # fmt: skip
    return cols, sql


def pair_models(ds: Dataset) -> dict[Path, str]:
    """The publication-pairs model, int_<id>_publication_pairs, where a running count is printed again in the next
    period's table: its SQL and its enforced schema, with the status, key and calendar tests."""
    spec = pair_spec(ds)
    if spec is None or ds.semantic is None:
        return {}
    name = pair_model_name(ds)
    cols, sql = publication_pairs(ds)
    semantic = f"semantic/{ds.id}.yaml"
    text = (
        f"-- {HEADER.format(src=f'{ds.entry.contract} and {semantic}')}\n"
        f"-- One row per reporting key, reference {spec[0]} and {spec[1]}: the running total {spec[2]} in its own "
        f"{spec[0]}'s table beside\n-- {spec[3]} in the next {spec[0]}'s table at the same {spec[1]}, and why they "
        "are or aren't paired; nothing is added up.\n" + sql
    )
    out = {
        INTERMEDIATE_DIR / f"{name}.sql": (
            _with_config(text, PRIVATE_CONFIG) if is_private(ds) else _with_live_config(text) if is_live_only(ds)
            else text
        )
    }  # fmt: skip
    keys = [c[0] for c in cols if c[0].endswith("_key")] + [spec[0], spec[1]]
    cal_last = f"later_calendar_last_{spec[1]}"
    tested: dict[str, list[dict[str, Any]]] = {
        "pair_status": [_accepted(f"{name}_pair_status_declared", list(PAIR_STATUSES), True, "error")],
        # A year past the calendar's range reads every week as one the later year has: say so in the build.
        cal_last: [{"not_null": {"name": f"{name}_{cal_last}_in_calendar", "config": {"severity": "warn"}}}],
    }
    entry = {
        "name": name,
        "description": f"One row per key of int_{ds.id}'s categorical dimensions (each "
        f"<dimension>_key), reference {spec[0]} and {spec[1]}: the running total {spec[2]} as its own {spec[0]}'s "
        f"table printed it beside {spec[3]} in the next {spec[0]}'s table at the same {spec[1]}, with the pair's "
        f"status. Only {spec[0]}s whose own tables the copy holds are reference {spec[0]}s. compare_publications "
        "reads this model's SQL.",
        "config": _running_total_config(ds),
        "meta": {"contract": ds.entry.contract, "semantic_model": semantic, "primary_key": keys},
        # A test, not a dedupe: the pairing is one row per key by construction, and this says so in the build.
        "data_tests": [
            {
                "one_row_per_key": {
                    "name": f"{name}_one_row_per_{'_'.join(keys)}",
                    "arguments": {"columns": keys},
                }
            }
        ],
        "columns": [
            {"name": n, "data_type": t, "description": d} | ({"data_tests": tested[n]} if n in tested else {})
            for n, t, d in cols
        ],
    }
    out[INTERMEDIATE_DIR / f"{name}.yml"] = _dump(
        HEADER.format(src=f"{ds.entry.contract} and {semantic}"), {"version": 2, "models": [entry]}
    )
    return out


def _accepted(name: str, values: list[Any], quote: bool, severity: str) -> dict[str, Any]:
    test: dict[str, Any] = {"name": name, "arguments": {"values": values, "quote": quote}}
    if severity != "error":
        test["config"] = {"severity": severity}
    return {"accepted_values": test}


LIVE_RAW = "_live_raw_{id}"
LIVE_LAYERS = (("stg", STAGING_DIR, "table"), ("int", INTERMEDIATE_DIR, "view"))


def live_sql(ds: Dataset, text: str) -> str:
    """A live-only model's SQL as the live read runs it: the dbt model's text with its config line removed and each
    relation named for the in-memory read (the raw source as the read's raw table, each ref as that model's name).
    Refuses anything else Jinja would render, so the two can't differ in more than relation names."""
    out = text.replace(LIVE_CONFIG + "\n", "")
    out = out.replace(f"{{{{ source('raw', '{ds.id}') }}}}", _q(LIVE_RAW.format(id=ds.id)))
    for layer in ("stg", "int"):
        out = out.replace(f"{{{{ ref('{layer}_{ds.id}') }}}}", _q(f"{layer}_{ds.id}"))
    if "{{" in out or "{%" in out:
        raise ValueError(f"{ds.id}: a live-only model may use only source(), ref() and its config line")
    return out


def live_mart(
    registry: Registry, ds: Dataset, models: Sequence[tuple[Path, Contract]] | None = None
) -> tuple[Path, Contract]:
    """The one generated mart a live-only source's reads answer from: the model contract whose source is the
    dataset, in the marts layer. Refused when there is none or more than one, so the read never guesses. `models`
    is model_contracts(registry.root) where the caller has read it, so a loop over sources parses it once."""
    found = [
        (path, c)
        for path, c in (model_contracts(registry.root) if models is None else models)
        if mart_source(c) == ds.id and model_layer(c) == "marts"
    ]
    if len(found) != 1:
        raise ValueError(
            f"{ds.id} is read live, so exactly one mart model contract declares it as its source "
            f"(contracts/models/, customProperties source); found {len(found)}"
        )
    if found[0][1].id != f"fct_{ds.id}":
        # live.models_for refuses compiled models whose mart is not fct_<id>, so a stale file can't pass for this.
        raise ValueError(
            f"{ds.id} is read live, so its mart model contract's id is fct_{ds.id}, not {found[0][1].id}"
        )
    return found[0]


def live_model_files(
    registry: Registry, ds: Dataset, models: Sequence[tuple[Path, Contract]] | None = None
) -> list[tuple[Path, str]]:
    """A live-only source's models in build order, each as (its dbt SQL file, how dbt materialises it): staging,
    intermediate, then its mart."""
    _path, mart = live_mart(registry, ds, models)
    return [
        *((folder / f"{layer}_{ds.id}.sql", m) for layer, folder, m in LIVE_LAYERS),
        (MODELS_DIR / model_layer(mart) / f"{mart.id}.sql", "table"),
    ]


def _with_live_config(sql: str) -> str:
    """A generated model's SQL with the live-only config line after its header comments."""
    return _with_config(sql, LIVE_CONFIG)


def _with_config(sql: str, config: str) -> str:
    """A generated model's SQL with a config line after its header comments."""
    lines = sql.split("\n")
    at = next(i for i, line in enumerate(lines) if not line.startswith("--"))
    return "\n".join([*lines[:at], config, *lines[at:]])


_ROW_COUNT_TEST = "dbt_expectations.expect_table_row_count_to_equal_other_table"
_REF = re.compile(r"ref\('([A-Za-z0-9_]+)'\)")


def _unliteral(value: str) -> str:
    """A label written as a SQL literal (accepted_values with quote: false) back as the label."""
    if len(value) < 2 or value[0] != "'" or value[-1] != "'":
        raise ValueError(f"an accepted value is not a SQL literal: {value!r}")
    return value[1:-1].replace("''", "'")


# The keys each data test the live read runs may carry, beside its name. Anything else (a `where`, `error_if`,
# `warn_if` or `limit` config, a dbt_expectations `group_by` or `row_condition`) would make dbt's check and the
# live read's differ, so it stops `make contracts` until live.mart_rules runs it the same way.
_TEST_KEYS = frozenset({"name", "config", "arguments"})
_CONFIG_KEYS = frozenset({"severity"})
_ARGUMENT_KEYS = {
    _ROW_COUNT_TEST: frozenset({"compare_model"}),
    "accepted_values": frozenset({"values", "quote"}),
    "not_all_empty": frozenset(),
    "not_null": frozenset(),
    "one_row_per_key": frozenset({"columns"}),
    "one_level_per_place": frozenset({"place", "level"}),
}


def _check(model: str, test: Any, column: str | None) -> dict[str, Any]:
    """One dbt data test from a generated mart schema as the live read runs it (live.mart_rules). A test kind,
    config key or argument the live read doesn't run the way dbt does stops `make contracts`."""
    if not isinstance(test, dict) or len(test) != 1:
        raise ValueError(f"{model}: a data test is not one named test: {test!r}")
    ((kind, spec),) = test.items()
    spec = dict(spec or {})
    config = dict(spec.get("config") or {})
    args = dict(spec.get("arguments") or {})
    if kind not in _ARGUMENT_KEYS:
        # Every test dbt runs on the mart must run on the live read too (hard rule 2: a check that never ran
        # blocks), so a kind the live read can't run stops `make contracts` rather than going unrun.
        raise ValueError(f"{model}: the live read can't run its data test {kind!r}; teach live.mart_rules it")
    extra = sorted(
        (set(spec) - _TEST_KEYS) | (set(config) - _CONFIG_KEYS) | (set(args) - _ARGUMENT_KEYS[kind])
    )
    if extra:
        raise ValueError(
            f"{model}: its data test {kind!r} sets {', '.join(map(str, extra))}, which the live read doesn't apply, "
            "so the two would check different things; teach live.mart_rules it"
        )
    severity = str(config.get("severity") or "error")
    out: dict[str, Any] = {"id": str(spec.get("name") or ""), "severity": severity}
    if kind == _ROW_COUNT_TEST and column is None:
        found = _REF.fullmatch(str(args.get("compare_model") or ""))
        if found is None:
            raise ValueError(f"{model}: its row-count test compares with no ref(): {args!r}")
        out |= {"test": "rows_match", "compare": found.group(1)}
    elif kind == "accepted_values" and column is not None and args.get("quote") is False:
        values = args.get("values")
        if not isinstance(values, list) or not values:
            raise ValueError(f"{model}.{column}: its accepted-values test lists no values")
        out |= {"test": "accepted_values", "column": column, "values": [_unliteral(str(v)) for v in values]}
    elif kind in ("not_null", "not_all_empty") and column is not None:
        out |= {"test": kind, "column": column}
    elif kind == "one_row_per_key" and column is None:
        out |= {"test": "one_row_per_key", "columns": [str(c) for c in args.get("columns") or []]}
    elif kind == "one_level_per_place" and column is None:
        place, level = args.get("place"), args.get("level")
        if not (isinstance(place, str) and place and isinstance(level, str) and level):
            raise ValueError(
                f"{model}: its one-level-per-place test names no place or level column: {args!r}"
            )
        out |= {"test": "one_level_per_place", "place": place, "level": level}
    else:
        raise ValueError(f"{model}: the live read can't run its data test {kind!r} in this form: {spec!r}")
    if not out["id"] or severity not in ("error", "warn"):
        raise ValueError(f"{model}: data test {kind!r} needs a name and an error or warn severity")
    return out


def mart_checks(yml: str) -> list[dict[str, Any]]:
    """Every data test (and any not-null constraint) dbt runs on a generated mart (its schema YAML, as `make contracts`
    writes it), in the form the live read runs them in memory (live.mart_rules): the row count against
    intermediate, each declared status's accepted values, each enforced not-null column, and the warnings
    (not_all_empty, one_row_per_key, one_level_per_place). Read from the YAML itself, so the two can't list different checks.

    A data test's id is its dbt test name. A required column is a not-null data test. A not-null constraint, should
    a mart declare one, fails the model's build and reports no test, so its check takes the id
    <model>_<column>_not_null here and the live read runs it as a check (a caveat when it fails, hard rule 2)."""
    (model,) = (load_yaml(yml) or {}).get("models") or [None]
    if not isinstance(model, dict):
        raise ValueError("a mart schema must describe exactly one model")
    name = str(model["name"])
    out = [_check(name, t, None) for t in model.get("data_tests") or []]
    for col in model.get("columns") or []:
        cname = str(col["name"])
        for c in col.get("constraints") or []:
            if c.get("type") != "not_null":
                raise ValueError(f"{name}.{cname}: the live read can't check a {c.get('type')!r} constraint")
            out.append(
                {"id": f"{name}_{cname}_not_null", "severity": "error", "test": "not_null", "column": cname}
            )
        # A relationships test reads dim_place, which the live read never does: dbt alone runs it.
        out.extend(
            _check(name, t, cname) for t in col.get("data_tests") or [] if list(t) != ["relationships"]
        )
    if not any(c["test"] == "rows_match" for c in out):
        raise ValueError(f"{name}: a live mart needs its row-count test against intermediate")
    return out


def _live_key_checks(mart: Contract) -> list[dict[str, Any]]:
    """The not-null check a live read keeps on a derived place_key that always says something (its derivedBy has an
    otherwise). dbt's column may be empty, since the build keeps only a key dim_place has; the live read, which has
    no dim_place, keeps the derived value on every row."""
    prop = _mart_prop(mart, PLACE_KEY)
    spec = _custom_props(prop).get(DERIVED_BY) if prop is not None else None
    if not isinstance(spec, Mapping) or "otherwise" not in spec:
        return []
    name = f"{mart.id}_{PLACE_KEY}_not_null"
    return [{"id": name, "severity": "error", "test": "not_null", "column": PLACE_KEY}]


def live_models_file(
    registry: Registry, files: Mapping[Path, str], models_read: Sequence[tuple[Path, Contract]] | None = None
) -> str:
    """Every live-only source's models, compiled for the in-memory read: written by `make contracts`, read by
    live.py. Each names its contract version, so a contract changed without regenerating is refused at read. The
    mart carries its dbt tests too (mart_checks), which the live read runs on every read."""
    datasets = {}
    contracts = model_contracts(registry.root) if models_read is None else models_read
    for ds in live_only(registry):
        mart_path, mart = live_mart(registry, ds, contracts)
        models: list[dict[str, Any]] = [
            {
                "name": path.stem,
                "dbt_model": path.as_posix(),
                "materialized": materialized,
                "sql": live_sql(
                    ds,
                    _with_live_config(mart_sql(mart, str(mart_path), registry, keyed=False))
                    if path.stem == mart.id
                    else files[path],
                ),
            }
            for path, materialized in live_model_files(registry, ds, contracts)
        ]
        models[-1]["checks"] = [
            c
            for c in mart_checks(files[Path(models[-1]["dbt_model"]).with_suffix(".yml")])
            if not (generated_key(mart) and c.get("column") == PLACE_KEY)
        ]
        models[-1]["checks"] += _live_key_checks(mart)
        datasets[ds.id] = {
            "contract": ds.entry.contract,
            "contract_version": ds.contract.version,
            "raw_fields": raw_fields(ds.entry, source_fields(ds.contract)),
            "models": models,
        }
    body = yaml.dump(
        {
            "raw_relation": LIVE_RAW,
            "provenance_columns": list(PROVENANCE),
            "datasets": datasets,
            "derived": derived_read_marts(registry, contracts),
        },
        Dumper=_LiteralDumper,
        sort_keys=False,
        allow_unicode=True,
        width=1000,
    )
    return f"# {HEADER.format(src='contracts/ (the live-only sources)')}\n{_set_apart(body, list(datasets))}"


def _set_apart(body: str, ids: Sequence[str]) -> str:
    """Comment lines round each source and after its contract version, which every contract change moves, so git
    merges two pull requests that change neighbouring sources, or the version and what follows it."""
    lines: list[str] = []
    waiting, current = list(ids), ""
    for line in body.splitlines():
        if waiting and line == f"  {waiting[0]}:":
            lines += [f"  # end of {current}"] if current else []
            current = waiting.pop(0)
            lines.append(f"  # {current}")
        elif current and not waiting and line.startswith("derived:"):
            lines.append(f"  # end of {current}")
            current = ""
        lines.append(line)
        if current and line.startswith("    contract_version: "):
            lines.append(f"    # what the live read of {current} runs")
    return "\n".join(lines) + "\n"


# A hand-written mart over sources' stored reads declares them (schema customProperties.overStoredReads).
OVER_STORED_READS = "overStoredReads"


def derived_read_marts(
    registry: Registry, models: Sequence[tuple[Path, Contract]] | None = None
) -> dict[str, Any]:
    """The hand-written marts computed from sources' stored reads, compiled to run over the in-memory tables named
    after those sources (derived_marts.py): each ref to a source's mart as that table, the MMWR calendar written in
    from its own model and dbt_project.yml's years. Anything else Jinja would render is refused."""
    if not (registry.root / "transform").is_dir():
        return {}  # a registry with no dbt project (a test's copy of the declarations) has no hand-written marts
    project = yaml.safe_load((registry.root / "transform" / "dbt_project.yml").read_text(encoding="utf-8"))
    calendar = (registry.root / "transform" / "models" / "reference" / "mmwr_calendar.sql").read_text(
        encoding="utf-8"
    )
    for var in ("mmwr_first_year", "mmwr_last_year"):
        calendar = calendar.replace(f"{{{{ var('{var}') }}}}", str(project["vars"][var]))
    out: dict[str, Any] = {}
    contracts = model_contracts(registry.root) if models is None else models
    for _, contract in contracts:
        sources = stored_read_sources(contract)
        if not sources:
            continue
        declared = _schema_props(contract)[OVER_STORED_READS]
        sql = (registry.root / "transform" / "models" / "marts" / f"{contract.id}.sql").read_text(
            encoding="utf-8"
        )
        sql = sql.replace(LIVE_CONFIG + "\n", "").replace("{{ ref('mmwr_calendar') }}", f"(\n{calendar})")
        parents = {}
        for source_id in sources:
            sql = sql.replace(f"{{{{ ref('fct_{source_id}') }}}}", _q(source_id))
            mart = live_mart(registry, registry.get(source_id), contracts)[1]
            parents[source_id] = [
                [str(p["name"]), str(p["physicalType"])]
                for p in _mart_properties(mart)
                if not (generated_key(mart) and p["name"] == PLACE_KEY)
            ]
        if "{{" in sql or "{%" in sql:
            raise ValueError(f"{contract.id}: reads something other than its sources and the MMWR calendar")
        out[contract.id] = {
            "contract_version": contract.version,
            "sources": parents,
            "columns": [str(p["name"]) for p in _mart_properties(contract)],
            "never_added_across": list(declared["neverAddedAcross"]),
            "note": " ".join(str(contract.raw["description"]["limitations"]).split()),
            "sql": sql,
        }
    return out


class _LiteralDumper(yaml.SafeDumper):
    """Writes multi-line SQL as YAML literal blocks, so the file reads as the SQL it runs."""


def _literal(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


_LiteralDumper.add_representer(str, _literal)


# A model contract may declare its SQL from the registry, so no dataset id or list is written into a model by hand:
#   stacks: {<key>: <value>, ...}   every catalogued dataset the selector matches (`tier` against its catalog tier,
#                                   `domain` against its contract's domain, `primaryKey` against its contract's
#                                   primary key columns, a list in key order, so sources keyed differently are never
#                                   stacked into one grain; any other key against its contract's
#                                   schema property of that name), each read from its int_<id>, stacked on the
#                                   model's own columns. A column reads the source column its sourceField names (or
#                                   its own name), _dataset_id for the dataset's id, with the same type (a type
#                                   change is refused: types are set in staging). A column the model doesn't name
#                                   (an abstract's text) is never read.
#   unnests: {from, separator, key, value, columns}   one row per value of the separated lists `columns` names
#                                   ({<key code>: <column>}), read from the model `from`; `key` names which list a
#                                   value came from (its codeList must be exactly the lists), `value` the value,
#                                   each trimmed, an empty piece no row. Every other column is carried by name.
# A model that reads a private-tier dataset or model declares `tier: private`, and is then built only when the
# private tier is on, into the private schema.
STACKS = "stacks"
UNNESTS = "unnests"
SELECT_PRIMARY_KEY = (
    "primaryKey"  # a stacks selector key: the source contract's primary key columns, in order
)
MODEL_TIER = "tier"
DATASET_ID_FIELD = "_dataset_id"


def _schema_props(contract: Contract) -> dict[str, Any]:
    return _custom_props((contract.raw.get("schema") or [{}])[0])


def is_private_model(contract: Contract) -> bool:
    """A model contract that declares `tier: private` (it reads private-tier rows)."""
    tier = _schema_props(contract).get(MODEL_TIER)
    if tier not in (None, "private"):
        raise ValueError(f"{contract.id}: a model contract's tier is private, or it declares none")
    return tier == "private"


def _matches(ds: Dataset, select: Mapping[str, Any]) -> bool:
    props = _custom_props((ds.contract.raw.get("schema") or [{}])[0])
    for key, want in select.items():
        if key == SELECT_PRIMARY_KEY:
            if not isinstance(want, list) or primary_key(ds.contract) != [str(w) for w in want]:
                return False
            continue
        have = (
            ds.entry.tier
            if key == "tier"
            else ds.contract.raw.get("domain")
            if key == "domain"
            else props.get(key)
        )
        if str(have) != str(want):
            return False
    return True


def stacked_datasets(registry: Registry, contract: Contract) -> list[Dataset]:
    """The modelled datasets a model contract's `stacks` selector matches, in id order (empty when it has none)."""
    select = _schema_props(contract).get(STACKS)
    if select is None:
        return []
    if not isinstance(select, Mapping) or not select:
        raise ValueError(f"{contract.id}: {STACKS} maps catalog or contract fields to the values to match")
    return sorted((ds for ds in modelled(registry) if _matches(ds, select)), key=lambda ds: ds.id)


def stacked_sql(registry: Registry, contract: Contract, contract_path: str) -> str:
    """A model stacking every dataset its `stacks` selector matches (see STACKS): one select per dataset over its
    intermediate model, nothing removed, matched across sources or added up."""
    found = stacked_datasets(registry, contract)
    if not found:
        raise ValueError(f"{contract.id}: its {STACKS} selector matches no modelled dataset")
    private = [ds.id for ds in found if is_private(ds)]
    if private and not is_private_model(contract):
        raise ValueError(
            f"{contract.id} stacks private-tier {', '.join(private)}, so it declares tier: private"
        )
    if any(is_live_only(ds) for ds in found):
        raise ValueError(
            f"{contract.id}: a stacked model reads stored or private-tier datasets, never live-only"
        )
    parts = []
    for ds in found:
        cols = []
        for c in contract.columns:
            if c.source_field == DATASET_ID_FIELD:
                expr = _lit(ds.id)
            elif c.source_field in PROVENANCE:
                expr = _q(c.source_field)
            else:
                if c.source_field not in ds.contract.column_names:
                    raise ValueError(
                        f"{contract.id}: {ds.id} has no column {c.source_field} to read {c.name} from"
                    )
                src = ds.contract.column(c.source_field)
                expr = _q(src.name)
                if src.physical_type.upper() != c.physical_type.upper():
                    # Types are set in staging from each source's contract (hard rule 15); a cast here could turn a
                    # value into an empty one without a flag (hard rule 2).
                    raise ValueError(
                        f"{contract.id}.{c.name} is {c.physical_type}, but {ds.id}.{src.name} is {src.physical_type}: "
                        "a stacked column keeps its source's type, which staging sets from the source's contract"
                    )
            cols.append(f"{expr} AS {_q(c.name)}")
        body = ",\n  ".join(cols)
        parts.append(f"select\n  {body}\nfrom {{{{ ref('int_{ds.id}') }}}}")
    sql = (
        f"-- {HEADER.format(src=f'{contract_path} ({STACKS})')}\n"
        "-- Stacks every dataset the contract's stacks selector matches, each row as its source has it: nothing is\n"
        "-- removed, matched across sources, added up or cast (each column keeps the type staging gave it).\n"
        + "\nunion all\n".join(parts)
        + "\n"
    )
    return _with_config(sql, PRIVATE_CONFIG) if is_private_model(contract) else sql


def unnested_sql(contract: Contract, contract_path: str, models: Mapping[str, Contract]) -> str:
    """A model with one row per value of the separated lists its `unnests` declaration names (see UNNESTS)."""
    spec = _schema_props(contract).get(UNNESTS)
    try:
        if not isinstance(spec, Mapping):
            raise TypeError("not a mapping")
        source, sep, key, value = (str(spec[k]) for k in ("from", "separator", "key", "value"))
        lists = {str(k): str(v) for k, v in dict(spec["columns"]).items()}
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(
            f"{contract.id}: {UNNESTS} needs from, separator, key, value and columns ({e})"
        ) from e
    read = models.get(source)
    if read is None:
        raise ValueError(f"{contract.id}: {UNNESTS} reads {source}, which has no model contract")
    if is_private_model(read) and not is_private_model(contract):
        raise ValueError(f"{contract.id} reads private-tier {source}, so it declares tier: private")
    unknown = sorted({key, value} - contract.column_names)
    if unknown:
        raise ValueError(f"{contract.id}: {UNNESTS} names {unknown[0]}, which the contract has no column for")
    if sorted(code for code, _m in contract.column(key).code_list) != sorted(lists):
        raise ValueError(
            f"{contract.id}: the codeList of {key} is exactly the unnested lists ({', '.join(lists)})"
        )
    have = read.column_names
    carried = [c.name for c in contract.columns if c.name not in (key, value)]
    missing = sorted({*carried, *lists.values()} - have)
    if missing:
        raise ValueError(f"{contract.id}: {source} has no column {missing[0]}")
    parts = []
    for code, column in lists.items():
        cols = ", ".join([*(_q(n) for n in carried), f"{_lit(code)} AS {_q(key)}",
                          f"trim(unnest(string_split({_q(column)}, {_lit(sep)}))) AS {_q(value)}"])  # fmt: skip
        # Built from quoted identifiers and literals only, as the staging models are.
        lines = (
            "  select " + cols,
            f"  from {{{{ ref('{source}') }}}}",
            f"  where nullif(trim({_q(column)}), '') is not null",
        )
        parts.append("\n".join(lines))
    order = ", ".join(_q(c.name) for c in contract.columns)
    sql = (
        f"-- {HEADER.format(src=f'{contract_path} ({UNNESTS})')}\n"
        "-- One row per value of each declared list, trimmed; an empty piece is no row. Nothing is added up: a row\n"
        "-- counts under each of its values.\n"
        "with unnested as (\n" + "\n  union all\n".join(parts) + "\n)\n\n"
        f"select {order}\nfrom unnested\nwhere {_q(value)} <> ''\n"
    )
    return _with_config(sql, PRIVATE_CONFIG) if is_private_model(contract) else sql


def reconciliation_tests(registry: Registry, contract: Contract) -> list[dict[str, Any]]:
    """A stacked or unnested model's row count against what it is made from, as errors (our own SQL): a stack
    has the sum of its int_ models' rows; an unnest has a row for every non-empty piece of each list."""
    props = _schema_props(contract)
    if STACKS in props:
        parts = [f"ref('int_{ds.id}')" for ds in stacked_datasets(registry, contract)]
        name = f"{contract.id}_rows_match_stacked_sources"
        return [{"rows_match_sum": {"name": name, "arguments": {"parts": parts}}}]
    spec = props[UNNESTS]
    arguments = {
        "from_model": f"ref('{spec['from']}')",
        "key": str(spec["key"]),
        "separator": str(spec["separator"]),
        "lists": {str(k): str(v) for k, v in spec["columns"].items()},
    }
    name = f"{contract.id}_keeps_every_row_of_each_list"
    return [{"every_list_piece_has_a_row": {"name": name, "arguments": arguments}}]


def private_model_names(registry: Registry) -> set[str]:
    """The dbt models built only when the private tier is on: every private-tier source's staging, intermediate and
    period models, and every model contract that declares tier: private."""
    names = {f"{layer}_{ds.id}" for ds in private_tier(registry) for layer in ("stg", "int")}
    names |= {
        path.stem
        for ds in private_tier(registry)
        for path in [*period_models(ds), *pair_models(ds)]
        if path.suffix == ".sql"
    }
    names |= {c.id for _p, c in model_contracts(registry.root) if is_private_model(c)}
    return names


def generate(registry: Registry) -> dict[Path, str]:
    """Every generated file, keyed by its path relative to the repo root."""
    out: dict[Path, str] = {SOURCES_FILE: raw_sources(registry)}
    for ds in modelled(registry):
        out[STAGING_DIR / f"stg_{ds.id}.sql"] = staging_sql(ds)
        out[STAGING_DIR / f"stg_{ds.id}.yml"] = staging_yml(ds)
        out.update(review_tests(ds))
        out[INTERMEDIATE_DIR / f"int_{ds.id}.sql"] = intermediate_sql(ds)
        out[INTERMEDIATE_DIR / f"int_{ds.id}.yml"] = intermediate_yml(ds)
        out.update(period_models(ds))
        out.update(pair_models(ds))
    out[UNMAPPED_LABELS] = unmapped_labels_sql(registry)
    from health_data_registry.mart_contract import with_default_marts  # it imports this module

    read, defaults = with_default_marts(registry, model_contracts(registry.root))
    out.update(_place_key_files(registry, read))
    by_stem = {c.id: c for _p, c in read}
    for path, dim_sql in (
        (DIM_CONDITION, dim_condition_sql),
        (DIM_CONDITION_LINK, dim_condition_link_sql),
        (DIM_GBD_SCOPE, dim_gbd_scope_sql),
    ):
        if path.stem in by_stem:
            out[path] = dim_sql(registry, by_stem[path.stem])
    if control_plane_contracts(registry.root):
        out[CONTROL_PLANE_SOURCES] = control_plane_sources(registry.root)
    live_ids = {ds.id for ds in live_only(registry)}
    private_ids = {ds.id for ds in private_tier(registry)}
    models, filled = filled_contracts(registry, read, defaults)
    out.update(filled)
    by_id = {c.id: c for _p, c in models}
    live_names = live_model_names(registry, read)
    out.update(product_files(registry, ports_of(models)))
    for path, contract in models:
        layer, unique = model_layer(contract), unique_tests(contract)
        if mart_view(contract) is not None:
            mart, ds = view_mart(contract, by_id, registry)
            tests, column_tests = view_tests(contract, mart, ds)
            out[MODELS_DIR / layer / f"{contract.id}.sql"] = view_sql(contract, str(path), mart, ds)
            out[MODELS_DIR / layer / f"{contract.id}.yml"] = _model_yml(
                contract,
                contract.id,
                str(path),
                [layer, PRODUCT_TAG],
                extra_tests=tests,
                column_tests=column_tests,
                meta={"conformed_dimensions": conformed_dimensions(contract), "view_of": mart.id},
                flags=view_flag_columns(contract, mart, registry),
                may_be_empty=frozenset({PLACE_KEY}) & mart_may_be_empty(mart, registry),
                int_checked=view_int_checked(contract, mart, registry),
            )
            continue
        props = _schema_props(contract)
        if STACKS in props or UNNESTS in props:
            if STACKS in props and UNNESTS in props:
                raise ValueError(f"{contract.id}: a model declares {STACKS} or {UNNESTS}, not both")
            sql = (
                stacked_sql(registry, contract, str(path))
                if STACKS in props
                else unnested_sql(contract, str(path), by_id)
            )
            out[MODELS_DIR / layer / f"{contract.id}.sql"] = sql
            conformed = conformed_dimensions(contract)
            out[MODELS_DIR / layer / f"{contract.id}.yml"] = _model_yml(
                contract,
                contract.id,
                str(path),
                [layer, PRIVATE_TAG] if is_private_model(contract) else [layer],
                extra_tests=reconciliation_tests(registry, contract),
                meta={"conformed_dimensions": conformed} if conformed else None,
            )
            continue
        if mart_source(contract) is None:
            # A hand-written model: its SQL is its own, but its contract's derivedBy labels and its conformed
            # dimensions are still checked and carried, as a generated mart's are.
            if is_private_model(contract):
                raise ValueError(
                    f"{contract.id}: a private-tier model is generated (stacks, unnests or source), so it is always "
                    "off unless the private tier is on; it is never hand-written"
                )
            conformed = conformed_dimensions(contract)
            out[MODELS_DIR / layer / f"{contract.id}.yml"] = _model_yml(
                contract,
                contract.id,
                str(path),
                _hand_written_tags(layer, contract.id, live_names),
                column_tests=derived_by_tests(contract),
                extra_tests=unique + gbd_scope_tests(contract),
                meta={"conformed_dimensions": conformed} if conformed else None,
            )
            if contract.id == "dim_place":
                out[MODELS_DIR / layer / "dim_place.sql"] = dim_place_sql(contract)
            elif contract.id == "coverage_declarations":
                out[MODELS_DIR / layer / "coverage_declarations.sql"] = coverage_declarations_sql(registry)
            elif contract.id == "int_observed_places":
                out[MODELS_DIR / layer / "int_observed_places.sql"] = observed_places_sql(registry)
            continue
        tests, column_tests = mart_tests(contract)
        check_condition_literals(contract, registry.get(str(mart_source(contract))))
        conformed = conformed_dimensions(contract)
        live = mart_source(contract) in live_ids  # off on the lake, run in memory on each live read
        if (
            not live
        ):  # a live mart's tests are the live read's too (mart_checks), which runs no cross-mart test
            tests += entity_tests(contract, registry, by_id)
        private = mart_source(contract) in private_ids
        if private != is_private_model(contract):
            raise ValueError(
                f"{contract.id}: a mart declares tier: private exactly when its source is a private-tier dataset"
            )
        sql = mart_sql(contract, str(path), registry)
        tests += calendar_tests(
            contract, by_id, live
        )  # after mart_sql, which refuses a half-declared calendar
        out[MODELS_DIR / layer / f"{contract.id}.sql"] = (
            _with_live_config(sql) if live else _with_config(sql, PRIVATE_CONFIG) if private else sql
        )
        out[MODELS_DIR / layer / f"{contract.id}.yml"] = _model_yml(
            contract,
            contract.id,
            str(path),
            [layer, LIVE_TAG] if live else [layer, PRIVATE_TAG] if private else [layer],
            extra_tests=tests,
            column_tests=column_tests,
            meta={"conformed_dimensions": conformed} if conformed else None,
            flags=mart_flag_columns(contract, registry),
            may_be_empty=mart_may_be_empty(contract, registry),
            int_checked=mart_int_checked(contract, registry),
        )
    if live_ids:
        out[LIVE_MODELS_FILE] = live_models_file(registry, out, models)
    return out


def _hand_written_tags(layer: str, name: str, live_names: set[str]) -> list[str]:
    """A hand-written model's tags: live_only when a lake build leaves it off, so the gate excuses its tests."""
    return [layer, LIVE_TAG] if name in live_names else [layer]


def _raw_versions(text: str) -> dict[str, tuple[str, list[str]]]:
    doc = load_yaml(text) or {}
    found: dict[str, tuple[str, list[str]]] = {}
    for src in doc.get("sources") or []:
        for t in src.get("tables") or []:
            meta = t.get("meta") or {}
            found[str(t["name"])] = (
                str(meta.get("raw_contract_version", "")),
                [str(c["name"]) for c in t.get("columns") or [] if c["name"] not in PROVENANCE],
            )
    return found


def check_raw_versions(old: str, new: str) -> None:
    """Refuse a raw field change that keeps the same contract version."""
    before, after = _raw_versions(old), _raw_versions(new)
    for name, (version, fields) in after.items():
        if name in before and before[name][0] == version and before[name][1] != fields:
            raise RawContractChanged(
                f"{name}: the raw fields changed ({', '.join(before[name][1])} -> {', '.join(fields)}) but the "
                f"contract version is still {version}; bump the contract's version"
            )


def is_generated(path: Path) -> bool:
    """True when the file starts with the generated header (a # or -- comment)."""
    try:
        with path.open(encoding="utf-8") as fh:
            first = fh.readline()
    except (OSError, UnicodeDecodeError):
        return False
    return first.startswith(("# ", "-- ")) and GENERATED_MARK in first


def strays(root: Path, files: Mapping[Path, str]) -> list[Path]:
    """Files the generator doesn't write now: anything in staging/, and generated files elsewhere."""
    from health_data_registry.mart_contract import stale_contracts

    found = [
        p.relative_to(root)
        for p in sorted((root / TESTS_DIR).glob("*.sql"))
        if p.relative_to(root) not in files and is_generated(p)
    ]
    models = root / MODELS_DIR
    if models.is_dir():
        for p in sorted(models.rglob("*")):
            rel = p.relative_to(root)
            if p.is_file() and rel not in files and (rel.parent == STAGING_DIR or is_generated(p)):
                found.append(rel)
    return found + stale_contracts(root, files)


def _differs(path: Path, text: str) -> bool:
    return not path.is_file() or path.read_text(encoding="utf-8") != text


def stale(root: Path, files: Mapping[Path, str]) -> list[str]:
    """Generated files that are missing or differ, and stray files in the generator's place."""
    out = [str(p) for p, text in files.items() if _differs(root / p, text)]
    return out + [str(p) for p in strays(root, files)]


def write(root: Path, files: Mapping[Path, str]) -> list[str]:
    """Write every generated file. Deletes only stale generated files in staging/ and tests/ and stale plain marts
    (mart_contract.py); refuses on anything else."""
    old = root / SOURCES_FILE
    if old.is_file():
        check_raw_versions(old.read_text(encoding="utf-8"), files[SOURCES_FILE])
    # Under contracts/, only the generated part of a hand-written file is new (filled_contracts, product_files).
    kept = [
        p
        for p in files
        if p.parts[0] != CONTRACTS_DIR and (root / p).is_file() and not is_generated(root / p)
    ]
    from health_data_registry.mart_contract import removable

    found = strays(root, files)
    plain = removable(root, found)
    deletable = [
        p for p in found if p in plain or (p.parent in (STAGING_DIR, TESTS_DIR) and is_generated(root / p))
    ]
    refused = sorted({*kept, *(p for p in found if p not in deletable)})
    if refused:
        raise NotGenerated(
            "make contracts writes and deletes only its own generated files, and these are in its place but "
            "weren't generated (or are generated files outside staging/ and tests/ that no contract makes any more): "
            + ", ".join(str(p) for p in refused)
            + ". Move hand-written models out of staging/, or delete these files yourself, then run it again."
        )
    changed = stale(root, files)
    for p in deletable:
        (root / p).unlink()
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return changed


_COMPILED_RELATION = r'"[^"]+"\."{schema}"\."{name}"'


def _key_relations_named(ds: Dataset, model: Path, compiled: str, text: str) -> tuple[str, str]:
    """A dbt mart adds place_key, so it reads two relations the live read doesn't: name them alike in dbt's
    compiled SQL and in the committed text. Any other model is returned as it is."""
    import re

    if model.parent.name == "marts":
        for name in (place_key_model_name(ds), DIM_PLACE_MODEL):
            compiled = re.sub(_COMPILED_RELATION.format(schema='[^"]+', name=name), _q(name), compiled)
            text = text.replace(f"{{{{ ref('{name}') }}}}", _q(name))
    return compiled, text


def compiled_differences(registry: Registry, target: Path) -> list[str]:
    """Each live-only model whose SQL, as dbt compiled it in `target` (target/compiled after `dbt build`), differs
    from what the live read runs (live_models.yml) in more than its relation names: dbt's database and schema
    qualify each relation, and its config line compiles to an empty line. A missing compiled model differs too."""
    import re

    files = generate(registry)
    contracts = model_contracts(registry.root)
    compiled = target / "compiled" / "health_data_registry"
    out = []
    for ds in live_only(registry):
        for model, _m in live_model_files(registry, ds, contracts):
            found = compiled / model.relative_to(Path("transform"))
            if not found.is_file():
                out.append(f"{model}: dbt compiled no SQL for it in {target} (was it built with --vars "
                           f"'{{{LIVE_VAR}: true}}'?)")  # fmt: skip
                continue
            got = found.read_text(encoding="utf-8")
            got, want_text = _key_relations_named(ds, model, got, files[model])
            got = re.sub(_COMPILED_RELATION.format(schema="raw", name=re.escape(ds.id)),
                         _q(LIVE_RAW.format(id=ds.id)), got)  # fmt: skip
            for ref in ("stg", "int"):
                got = re.sub(_COMPILED_RELATION.format(schema="[^\"]+", name=f"{ref}_{re.escape(ds.id)}"),
                             _q(f"{ref}_{ds.id}"), got)  # fmt: skip
            want = live_sql(ds, want_text.replace(LIVE_CONFIG, ""))
            if got.rstrip("\n") != want.rstrip("\n"):
                out.append(f"{model}: dbt's compiled SQL differs from the live read's ({LIVE_MODELS_FILE})")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the committed files differ; write nothing")
    ap.add_argument(
        "--check-compiled",
        type=Path,
        metavar="TARGET",
        help="after a dbt build with the live-only models on: fail if the SQL dbt compiled for them in TARGET "
        "differs from what the live read runs; write nothing",
    )
    ap.add_argument("--root", type=Path, default=Path.cwd())
    args = ap.parse_args(argv)
    try:
        return _run(args)
    except ValueError as e:  # a hand-written file it can't use, or one of its own it won't change
        print(f"make contracts stopped: {e}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    registry = load_registry(args.root)
    if args.check_compiled is not None:
        differ = compiled_differences(registry, args.check_compiled)
        for line in differ:
            print(line, file=sys.stderr)
        if not differ:
            print(
                f"the live read runs the SQL dbt compiled for all {len(live_only(registry)) * 3} live-only models"
            )
        return 1 if differ else 0
    files = generate(registry)
    if args.check:
        committed = args.root / SOURCES_FILE
        if committed.is_file():
            check_raw_versions(committed.read_text(encoding="utf-8"), files[SOURCES_FILE])
        differ = stale(args.root, files)
        for p in differ:
            print(f"out of date: {p} (run make contracts)", file=sys.stderr)
        return 1 if differ else 0
    for p in write(args.root, files):
        print(f"wrote {p}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
