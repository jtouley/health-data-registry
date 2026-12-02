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
                                                columns, a fill-rate test for every other column the contract
                                                doesn't mark mayBeEmpty, the flag code list as an accepted_values
                                                test, and a one-row-per-key test when the contract declares a key

For each contract in contracts/models/ (a model computed in dbt, such as the MMWR calendar) it writes
transform/models/<layer>/<id>.yml (layer: reference, intermediate or marts), the same enforced dbt contract; the
model's SQL is hand-written beside it, unless the contract declares it: `stacks` (a selector over catalog and
contract fields: every matching dataset's intermediate model, stacked on the model's own columns) or `unnests` (one
row per value of declared separated lists). Then its SQL is generated too, so no dataset id, list or label is
written into a model by hand.
So every column of every model has its type, description and constraints from an ODCS contract, and dbt has
no seeds and no data files (owner decision, 25 Nov).

Sources read live only (licence.redistribution: false, e.g. WHO GHO) get no dbt model: they are never stored
(ADR 0009), so there is nothing on disk for dbt to read. Their in-memory staging uses the same projection.

Private-tier sources (`private_store: true`, e.g. the conference abstract indexes) are stored, but only in their own
private store (private.py), never in the public lake or a release. They get the same generated staging and
intermediate models, under transform/models/private/ (`private/staging/`, `private/intermediate/`), read from the
`private_raw` source, and their hand-written marts sit beside them (model contracts with `layer: private`). Every
model there builds into the `private` schema and only when the build turns the private tier on
(`--vars '{private_tier: true}'`, transform/dbt_project.yml): the maintainer's own build and CI's synthetic fixtures.
The weekly public build never turns it on, so it never reads a private row, and the release gate expects none of
these models (release_gate.expected_from).

`make contracts` writes the files; `check` (and tests/test_transform_gen.py in CI) fails when the committed
files differ from what the contracts generate. It deletes only files it generated (they start with the generated
header) in staging/, and refuses, naming them, rather than delete or overwrite anything else: hand-written
intermediate, flag and mart models and their schemas are never touched.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from health_data_registry.dbt_raw import PROVENANCE, SHA256_COLUMN, SNAPSHOT_COLUMN
from health_data_registry.dq_checks import dbt_test
from health_data_registry.quality import condition_sql, measure_sql, rules_for
from health_data_registry.registry import (
    Contract,
    Dataset,
    Registry,
    RegistryError,
    label_key,
    label_key_sql,
    load_registry,
    parse_contract,
)
from health_data_registry.staging import raw_fields, silver_schema, staged_source, typed_select

MODELS_DIR = Path("transform/models")
STAGING_DIR = MODELS_DIR / "staging"
INTERMEDIATE_DIR = MODELS_DIR / "intermediate"
# Private-tier models: built into the `private` schema, and only when the build turns the private tier on.
PRIVATE_DIR = MODELS_DIR / "private"
PRIVATE_STAGING_DIR = PRIVATE_DIR / "staging"
PRIVATE_INTERMEDIATE_DIR = PRIVATE_DIR / "intermediate"
GENERATED_STAGING_DIRS = (STAGING_DIR, PRIVATE_STAGING_DIR)
RAW_SOURCE = "raw"
PRIVATE_RAW_SOURCE = "private_raw"
TOTAL_ROW = "is_total_row"
SOURCES_FILE = STAGING_DIR / "_raw_sources.yml"
MODEL_CONTRACTS = Path("contracts/models")
GENERATED_MARK = "Generated by `make contracts`"
HEADER = GENERATED_MARK + " from {src}. Do not edit: change the contract and regenerate."
LAYERS = ("reference", "intermediate", "flag", "marts", "private")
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
    """The public-tier sources the public dbt build reads: those whose licence lets them be stored in the lake."""
    return [ds for ds in registry if ds.entry.licence.redistribution]


def private_stored(registry: Registry) -> list[Dataset]:
    """The private-tier sources (`private_store: true`): kept only in their own private store, and modelled only in a
    build that turns the private tier on."""
    return [ds for ds in registry if ds.entry.tier == "private"]


def is_private_model(path: Path) -> bool:
    """True for a model file under transform/models/private/ (built only with the private tier on)."""
    return PRIVATE_DIR in path.parents


def source_fields(contract: Contract) -> list[str]:
    return sorted({c.source_field for c in contract.columns})


def primary_key(contract: Contract) -> list[str]:
    """The contract's own primary key (ODCS primaryKey: true, in primaryKeyPosition order); empty if undeclared."""
    props = ((contract.raw.get("schema") or [{}])[0]).get("properties") or []
    keyed = [p for p in props if p.get("primaryKey") is True]
    return [str(p["name"]) for p in sorted(keyed, key=lambda p: int(p.get("primaryKeyPosition") or 0))]


def _dump(header: str, doc: Mapping[str, Any]) -> str:
    body = yaml.safe_dump(dict(doc), sort_keys=False, allow_unicode=True, width=110)
    return f"# {header}\n{body}"


def _staging_steps(ds: Dataset) -> list[tuple[Any, Any]]:
    from health_data_registry.adapters.extensions import resolved

    return resolved(ds.entry.source.extensions, "staging")


def _raw_description(ds: Dataset, f: str, read_into: Mapping[str, list[str]]) -> str:
    """What one raw field holds: the adapter's own metadata as such; a publisher field and the contract column it
    is read into, or, for a field a staging step reads, which value it holds and the column it lands in."""
    into = "; read into " + "; ".join(read_into[f]) if f in read_into else ""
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


def _raw_table(ds: Dataset, provenance_docs: Mapping[str, str], read_from: str) -> dict[str, Any]:
    fields = raw_fields(ds.entry, source_fields(ds.contract))
    read_into: dict[str, list[str]] = {}
    for c in ds.contract.columns:
        read_into.setdefault(c.source_field, []).append(f"{c.name} ({c.description})")
    columns = [
        {"name": f, "data_type": "varchar", "description": _raw_description(ds, f, read_into)} for f in fields
    ]
    columns += [{"name": p, "data_type": "varchar", "description": provenance_docs[p]} for p in PROVENANCE]
    steps = _staging_steps(ds)
    held = (
        "the file exactly as the publisher laid it out; staging reshapes it ("
        + ", ".join(ext.name for ext, _a in steps)
        + ")"
        if steps
        else "the publisher's own fields, or for a wide table the adapter's structural reshaping of them (see "
        "the staging model)"
    )
    handed = "as the adapter hands them on"
    if ds.entry.tier == "private":
        handed, held = (
            "as its harvester stored them",
            "the contract's columns, each row with its own provenance",
        )
    return {
        "name": ds.id,
        "description": f"Raw records of {ds.entry.title} {handed}, every value as text: {held}. {read_from}",
        "meta": {
            "raw_contract_version": ds.contract.version,
            "contract": ds.entry.contract,
            "load": ds.contract.raw_load.mode,
            "load_key": list(ds.contract.raw_load.key),
            "updated_field": ds.contract.raw_load.updated_field,
            "plugin": "hdr_raw",
            "source_fields": fields,
            **({"tier": "private"} if ds.entry.tier == "private" else {}),
        },
        "columns": columns,
    }


PRIVATE_PROVENANCE_DOCS = {
    SNAPSHOT_COLUMN: "The version of the source's private store this row was read from: 'private:' and a digest of "
    "the sha256 of every complete partition read, in partition order (the version private.read_rows gives).",
    SHA256_COLUMN: "The sha256 fingerprint of the private partition file this row was read from, checked against the "
    "partition's own manifest before any row was read.",
}


def raw_sources(registry: Registry) -> str:
    tables = [
        _raw_table(ds, PROVENANCE_DOCS, "Only the full load the dataset's LATEST pointer names is read.")
        for ds in stored(registry)
    ]
    sources: list[dict[str, Any]] = [
        {
            "name": RAW_SOURCE,
            "description": "Parsed publisher records in the lake (raw_records/<id>/<snapshot id>.ndjson), "
            "resolved to the dataset's LATEST full load by the dbt_raw plugin (profiles.yml).",
            "schema": "raw",
            "tables": tables,
        }
    ]
    private = [
        _raw_table(
            ds,
            PRIVATE_PROVENANCE_DOCS,
            "Read from the source's own private store on this machine (lake/private/<id>/), complete partitions "
            "only; never from the public lake, and only when the build turns the private tier on.",
        )
        for ds in private_stored(registry)
    ]
    if private:
        sources.append(
            {
                "name": PRIVATE_RAW_SOURCE,
                "description": "Rows of the private-tier sources (private_store: true) as their harvester stored them, "
                "every value as text, read by the dbt_raw plugin from each source's private store "
                "(lake/private/<id>/<partition>.jsonl, each checked against its manifest's sha256). Enabled only "
                "when the build turns the private tier on (dbt_project.yml), so the public build never reads them.",
                "schema": PRIVATE_RAW_SOURCE,
                "tables": private,
            }
        )
    return _dump(HEADER.format(src="contracts/"), {"version": 2, "sources": sources})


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
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        out.append(
            (path.relative_to(root), parse_contract(doc, expected_id=path.name.removesuffix(".odcs.yaml")))
        )
    return out


def control_plane_sources(root: Path) -> str:
    """The control_plane source, from each export's ODCS contract: every column with its type, description and
    code list. No dbt test reads the source itself: each would make the plugin load it again, at the same time as
    the model, and DuckDB refuses two concurrent loads of one source table. The plugin has already run every check
    the server runs (decisions.validate_export: seq unique and gap-free, required fields, kinds and states) before
    dbt sees a row, and the model's own tests (codes, not null, one row per subject) check what dbt builds."""
    tables = []
    for path, contract in control_plane_contracts(root):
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
    private = ds.entry.tier == "private"
    # The source's staging extensions (if any) wrap the raw relation: the same SQL the lake and the live read run.
    raw = f"{{{{ source('{PRIVATE_RAW_SOURCE if private else RAW_SOURCE}', '{ds.id}') }}}}"
    sql, _fields, rows_per_row = staged_source(ds.entry, raw, None)
    steps = _staging_steps(ds)
    reshape = (
        "-- Staging steps: "
        + ", ".join(ext.name for ext, _a in steps)
        + f" (one raw row makes {rows_per_row} rows; they reshape, never compute or filter). The load checks the\n"
        "-- file's layout and this row count before LATEST moves (staging.stage_entry); dbt reads only that load.\n"
        if steps
        else ""
    )
    reads = (
        "-- Private tier: types the complete partitions of the source's own private store; built only when the\n"
        "-- build turns the private tier on. Every business rule lives in intermediate models.\n"
        if private
        else "-- Types the load the dataset's LATEST pointer names; every business rule lives in intermediate models.\n"
    )
    return (
        f"-- {HEADER.format(src=ds.entry.contract)}\n"  # noqa: S608 - generated from quoted contract identifiers
        f"{reads}"
        f"{reshape}"
        "-- No row is dropped or deduplicated: a duplicate key fails the model's one-row-per-key test.\n"
        f"select\n  {typed_select(ds.contract)},\n  {provenance}\n"
        f"from {sql}\n"
    )


def _columns(contract: Contract, model: str, made: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """The dbt columns of a model: every type, description, constraint and code list from its contract. ``made``
    names the staging step that makes a source field the publisher never sent (wide_to_long's key)."""
    columns = []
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
            reasons = "; ".join(f"'{label}' counts {why}" for label, why in column.not_incidence)
            description = f"{description} Not new cases of disease, so no rate per 100,000 people: {reasons}."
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
            },
        }
        if made and c.source_field in made:
            col["meta"]["made_by"] = made[c.source_field]
        tests: list[dict[str, Any]] = []
        if column.required:
            col["constraints"] = [{"type": "not_null"}]
        elif not column.may_be_empty:
            # An all-empty column passes every value check: a renamed publisher field would load that way.
            # Warn here: the load itself refuses a declared field that never appears (staging.stage).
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
            "contract_status": contract.status,
            "primary_key": pk,
        },
    }
    if steps:
        entry["meta"]["staging_extensions"] = steps
    if pk:
        # A test, not a dedupe: two rows with one key in a load are a data finding, never resolved in SQL.
        entry["data_tests"] = [
            {"one_row_per_key": {"name": f"{model}_one_row_per_{'_'.join(pk)}", "arguments": {"columns": pk}}}
        ]
    if extra_tests:
        entry["data_tests"] = entry.get("data_tests", []) + extra_tests
    made = {k: s["name"] for s in steps or [] for k in s["adds_to_grain"]}
    entry["columns"] = _with_column_tests(_columns(contract, model, made), column_tests or {})
    if provenance:
        entry["columns"] += [
            {
                "name": p,
                "data_type": "varchar",
                "description": PROVENANCE_DOCS[p],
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
        ["staging"],
        provenance=True,
        extra_tests=dq_tests(ds, "staging"),
        column_tests=dq_column_tests(ds, "staging"),
        steps=steps or None,
    )


def model_contracts(root: Path) -> list[tuple[Path, Contract]]:
    """The contracts of models computed in dbt (contracts/models/<id>.odcs.yaml), each parsed like a dataset's.

    A model contract may not declare dbt-expectations checks yet: they compare a source's layers, which a model
    computed in dbt doesn't have. Refused here, where the contract is parsed, so `validate` says so plainly."""
    out = []
    for path in sorted((root / MODEL_CONTRACTS).glob("*.odcs.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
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


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _key_sql(col: str) -> str:
    """SQL for registry.label_key (the same edge whitespace, case and dots as the read path)."""
    return label_key_sql(_q(col))


def derived_columns(contract: Contract) -> list[tuple[str, str, str, str]]:
    """The intermediate columns each contract property adds: (name, dbt type, SQL, description)."""
    total = contract.total_rows
    out = [
        (
            TOTAL_ROW,
            "boolean",
            f"coalesce(({total}), false)" if total else "false",
            "True on the publisher's total and summary rows (the contract's totalRows), which are never added to "
            "the rows they sum (hard rule 2)."
            if total
            else "Always false: the contract declares that this table has no total rows.",
        )
    ]
    for c in contract.columns:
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
                    f"{c.name} as a key for matching the same place across years: upper case, edge whitespace and "
                    "dots removed, and a renamed label mapped to the label it continues (the read path's label "
                    "key), so 'MINNESOTA' in one year and 'Minnesota' in the next match.",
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
                    f"{c.name} with a renamed label shown as the earlier label it continues (the contract's "
                    "renamedLabels), so every year of it reads the same.",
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
                    f"Why the {c.name} label covers only part of the place it is named after (the contract's "
                    "partialPlaces); empty for a whole place.",
                )
            )
        if c.flag_codes:
            whens = " ".join(f"WHEN {_lit(code)} THEN {_lit(meaning)}" for code, meaning in c.flag_codes)
            out.append(
                (
                    f"{c.name}_meaning",
                    "varchar",
                    f"CASE trim({_q(c.name)}) {whens} ELSE NULL END",
                    f"What the publisher's {c.name} code means, quoted from its codebook (the contract's flagCodes); "
                    "empty when there is no code or the code is not listed.",
                )
            )
    taken = contract.column_names
    clash = [name for name, *_ in out if name in taken]
    if clash:
        raise ValueError(f"{contract.id}: the contract already has a column named {clash[0]}")
    return out


def intermediate_sql(ds: Dataset) -> str:
    derived = ",\n  ".join(f"{sql} AS {_q(name)}" for name, _t, sql, _d in derived_columns(ds.contract))
    return (
        f"-- {HEADER.format(src=ds.entry.contract)}\n"  # noqa: S608 - generated from quoted contract identifiers
        "-- Business rules from the contract only: total rows, renamed labels, partial places, flag meanings.\n"
        "-- Nothing is removed or changed: each rule adds a column beside the published values.\n"
        f"select\n  stg.*,\n  {derived}\nfrom {{{{ ref('stg_{ds.id}') }}}} as stg\n"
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
                    "severity": r.severity,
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


def intermediate_yml(ds: Dataset) -> str:
    schema = (ds.contract.raw.get("schema") or [{}])[0]
    columns = [
        # A view takes no constraints (dbt-duckdb): the staging table under it enforces them.
        {k: v for k, v in c.items() if k not in ("data_tests", "constraints")}
        for c in _columns(ds.contract, f"int_{ds.id}")
    ]
    # Every row keeps the snapshot id and raw sha256 staging carries (hard rule 8).
    columns += [{"name": p, "data_type": "varchar", "description": PROVENANCE_DOCS[p]} for p in PROVENANCE]
    columns += [
        {"name": name, "data_type": typ, "description": desc, "meta": {"derived_from_contract": True}}
        for name, typ, _sql, desc in derived_columns(ds.contract)
    ]
    entry = {
        "name": f"int_{ds.id}",
        "description": str(schema.get("description") or ds.entry.title).strip(),
        "config": {"materialized": "view", "contract": {"enforced": True}, "tags": ["intermediate"]},
        "meta": {
            "contract": ds.entry.contract,
            "contract_id": ds.contract.id,
            "contract_version": ds.contract.version,
            "contract_status": ds.contract.status,
        },
        "data_tests": quality_tests(ds) + dq_tests(ds, "intermediate"),
        "columns": _with_column_tests(columns, dq_column_tests(ds, "intermediate")),
    }
    return _dump(HEADER.format(src=ds.entry.contract), {"version": 2, "models": [entry]})


# The source field a stacked model's column reads to get the id of the dataset each row comes from.
DATASET_ID_FIELD = "_dataset_id"


def _schema_props(contract: Contract) -> dict[str, Any]:
    schema = (contract.raw.get("schema") or [{}])[0]
    return {str(p.get("property")): p.get("value") for p in schema.get("customProperties") or []}


def _matches(ds: Dataset, select: Mapping[str, Any]) -> bool:
    """A dataset matches a model's `stacks` selector when every key agrees: `tier` with its catalog tier, `domain`
    with its contract's domain, and any other key with the contract's own schema property of that name."""
    props = _schema_props(ds.contract)
    for key, want in select.items():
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
    """The datasets a model contract's `stacks` selector names, in id order (empty when it declares none)."""
    select = _schema_props(contract).get("stacks")
    if not select:
        return []
    if not isinstance(select, Mapping):
        raise ValueError(
            f"{contract.id}: stacks is a mapping of catalog or contract fields to the values to match"
        )
    return sorted((ds for ds in [*stored(registry), *private_stored(registry)] if _matches(ds, select)),
                  key=lambda ds: ds.id)  # fmt: skip


def stacked_sql(registry: Registry, contract: Contract) -> str:
    """A model that stacks every dataset its `stacks` selector matches, one select per dataset over its
    intermediate model, each column read from the source field its contract names (the dataset's id for
    _dataset_id, the provenance columns as they are) and cast to the model's type where the source's differs."""
    found = stacked_datasets(registry, contract)
    if not found:
        raise ValueError(f"{contract.id}: its stacks selector matches no catalogued dataset")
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
                    expr = f"try_cast({expr} AS {c.physical_type.upper()})"
            cols.append(f"{expr} AS {_q(c.name)}")
        body = ",\n  ".join(cols)
        parts.append(f"select\n  {body}\nfrom {{{{ ref('int_{ds.id}') }}}}")
    return (
        f"-- {HEADER.format(src=f'{MODEL_CONTRACTS.as_posix()}/{contract.id}.odcs.yaml (stacks)')}\n"
        "-- Stacks every dataset the contract's stacks selector matches, each row as its source has it: nothing is\n"
        "-- removed, matched across sources or added up. A column whose type differs from its source's is cast; a\n"
        "-- value that doesn't cast reads empty and fails the column's constraint where it is required.\n"
        + "\nunion all\n".join(parts)
        + "\n"
    )


def unnested_sql(contract: Contract) -> str:
    """A model with one row per value of the separated lists its `unnests` declaration names: `from` (the model it
    reads), `separator`, `key` (the column naming which list a value came from, whose codeList must be exactly the
    lists), `value` (the column the value goes in) and `columns` (each list's key code and column). Every other
    column is carried from `from` by name. Each value is trimmed; an empty one is no row."""
    spec = _schema_props(contract).get("unnests")
    if not isinstance(spec, Mapping):
        raise ValueError(f"{contract.id}: unnests needs from, separator, key, value and columns")
    try:
        source, sep, key, value = (str(spec[k]) for k in ("from", "separator", "key", "value"))
        lists = {str(k): str(v) for k, v in dict(spec["columns"]).items()}
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"{contract.id}: unnests needs from, separator, key, value and columns ({e})") from e
    codes = [code for code, _m in contract.column(key).code_list]
    if sorted(codes) != sorted(lists):
        raise ValueError(
            f"{contract.id}: the codeList of {key} must be exactly the unnested lists ({', '.join(lists)})"
        )
    carried = [c.name for c in contract.columns if c.name not in (key, value)]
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
    return (
        f"-- {HEADER.format(src=f'{MODEL_CONTRACTS.as_posix()}/{contract.id}.odcs.yaml (unnests)')}\n"
        "-- One row per value of each declared list, trimmed; an empty piece is no row. Nothing is added up: a row\n"
        "-- counts under each of its values.\n"
        "with unnested as (\n" + "\n  union all\n".join(parts) + "\n)\n\n"
        f"select {order}\nfrom unnested\nwhere {_q(value)} <> ''\n"
    )


def generate(registry: Registry) -> dict[Path, str]:
    """Every generated file, keyed by its path relative to the repo root."""
    out: dict[Path, str] = {SOURCES_FILE: raw_sources(registry)}
    tiers = ((stored(registry), STAGING_DIR, INTERMEDIATE_DIR),
             (private_stored(registry), PRIVATE_STAGING_DIR, PRIVATE_INTERMEDIATE_DIR))  # fmt: skip
    for datasets, staging_dir, intermediate_dir in tiers:
        for ds in datasets:
            out[staging_dir / f"stg_{ds.id}.sql"] = staging_sql(ds)
            out[staging_dir / f"stg_{ds.id}.yml"] = staging_yml(ds)
            out[intermediate_dir / f"int_{ds.id}.sql"] = intermediate_sql(ds)
            out[intermediate_dir / f"int_{ds.id}.yml"] = intermediate_yml(ds)
    out[UNMAPPED_LABELS] = unmapped_labels_sql(registry)
    if control_plane_contracts(registry.root):
        out[CONTROL_PLANE_SOURCES] = control_plane_sources(registry.root)
    for path, contract in model_contracts(registry.root):
        layer = model_layer(contract)
        out[MODELS_DIR / layer / f"{contract.id}.yml"] = _model_yml(contract, contract.id, str(path), [layer])
        # A model declared from the registry (stacks, unnests) gets its SQL generated too; others are hand-written.
        props = _schema_props(contract)
        if "stacks" in props:
            out[MODELS_DIR / layer / f"{contract.id}.sql"] = stacked_sql(registry, contract)
        elif "unnests" in props:
            out[MODELS_DIR / layer / f"{contract.id}.sql"] = unnested_sql(contract)
    return out


def _raw_versions(text: str) -> dict[str, tuple[str, list[str]]]:
    doc = yaml.safe_load(text) or {}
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
    found = []
    models = root / MODELS_DIR
    if models.is_dir():
        for p in sorted(models.rglob("*")):
            rel = p.relative_to(root)
            if p.is_file() and rel not in files and (rel.parent in GENERATED_STAGING_DIRS or is_generated(p)):
                found.append(rel)
    return found


def _differs(path: Path, text: str) -> bool:
    return not path.is_file() or path.read_text(encoding="utf-8") != text


def stale(root: Path, files: Mapping[Path, str]) -> list[str]:
    """Generated files that are missing or differ, and stray files in the generator's place."""
    out = [str(p) for p, text in files.items() if _differs(root / p, text)]
    return out + [str(p) for p in strays(root, files)]


def write(root: Path, files: Mapping[Path, str]) -> list[str]:
    """Write every generated file. Deletes only stale generated files in staging/; refuses on anything else."""
    old = root / SOURCES_FILE
    if old.is_file():
        check_raw_versions(old.read_text(encoding="utf-8"), files[SOURCES_FILE])
    kept = [p for p in files if (root / p).is_file() and not is_generated(root / p)]
    found = strays(root, files)
    deletable = [p for p in found if p.parent in GENERATED_STAGING_DIRS and is_generated(root / p)]
    refused = sorted({*kept, *(p for p in found if p not in deletable)})
    if refused:
        raise NotGenerated(
            "make contracts writes and deletes only its own generated files, and these are in its place but "
            "weren't generated (or are generated files outside a staging folder that no contract makes any more): "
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the committed files differ; write nothing")
    ap.add_argument("--root", type=Path, default=Path.cwd())
    args = ap.parse_args(argv)
    registry = load_registry(args.root)
    files = generate(registry)
    if args.check:
        committed = args.root / SOURCES_FILE
        if committed.is_file():
            check_raw_versions(committed.read_text(encoding="utf-8"), files[SOURCES_FILE])
        differ = stale(args.root, files)
        for p in differ:
            print(f"out of date: {p} (run make contracts)", file=sys.stderr)
        return 1 if differ else 0
    try:
        written = write(args.root, files)
    except (NotGenerated, RawContractChanged) as e:
        print(f"make contracts stopped: {e}", file=sys.stderr)
        return 1
    for p in written:
        print(f"wrote {p}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
