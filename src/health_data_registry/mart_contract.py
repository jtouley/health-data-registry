"""The plain mart contract `make contracts` writes for a source that has none by hand (contracts/models/fct_<id>).

A plain mart is every row of int_<source>: each source column under its own name, the columns the intermediate
model adds, a status beside each optional number, and the row's snapshot id and raw sha256. Every fact in it comes
from the source contract, the catalog entry and the semantic model; nothing about any source is written here.

A source has no mart when no hand-written model contract names it as its `source`, no hand-written mart SQL reads
int_<id>, and its catalog entry declares no dbt_models. A private-tier source gets none: its marts are stacked or
unnested by hand-written contracts. A generated file starts with the generated header. Removing the header makes
the file hand-written, and a hand-written mart always wins.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from health_data_registry import build_manifest, product
from health_data_registry import transform_gen as tg
from health_data_registry.dbt_raw import SHA256_COLUMN, SNAPSHOT_COLUMN
from health_data_registry.period_status import PERIOD_STATUS
from health_data_registry.registry import (
    COVARIATE,
    REFERENCE,
    Column,
    Contract,
    Dataset,
    Registry,
    load_yaml,
    parse_contract,
)
from health_data_registry.source_config import DOCUMENT_FIELDS

Models = list[tuple[Path, Contract]]

# One comment line, so a mart is taken over by removing the header and this.
TAKE_OVER = (
    "# Raise only `version` here, when make contract-versions asks. To take this mart over, remove these two lines "
    "and edit the file: a hand-written mart wins."
)
# Research areas whose sources are joined to, so their mart is a dimension somebody writes.
_DIMENSIONS = {"denominator", COVARIATE, REFERENCE}
# The time grains from the finest to the coarsest; a time dimension that declares none comes last.
_GRAINS = ("week", "period_end", "season", "school_year", "year", "survey_cycle")
_PROVENANCE_COLUMNS = (
    (
        "snapshot_id",
        SNAPSHOT_COLUMN,
        "The lake snapshot this row was read from (the dataset's LATEST load). Its manifest gives the source "
        "address, retrieval time and dataset version that go with every answer built on this row.",
    ),
    (
        "raw_sha256",
        SHA256_COLUMN,
        "The sha256 fingerprint of each raw file the row was parsed from, space-separated in fetch order: the "
        "exact bytes the publisher sent. A load fetched in several pages carries several.",
    ),
)


def with_default_marts(
    registry: Registry, read: Sequence[tuple[Path, Contract]]
) -> tuple[Models, dict[Path, str]]:
    """The model contracts as they should read (the hand-written ones and one plain mart for each source without
    a mart), and the text of each plain mart. Earlier generated contracts are replaced. Refuses where one that is
    no longer made is still read."""
    if not _has_dbt_project(registry.root):
        return list(read), {}  # a copy of the declarations alone: its hand-written marts can't be seen
    generated = {path for path, _c in read if tg.is_generated(registry.root / path)}
    hand = [(path, c) for path, c in read if path not in generated]
    models: Models = list(hand)
    texts: dict[Path, str] = {}
    for ds in _without_mart(registry, hand):
        if joined := _DIMENSIONS.intersection(ds.entry.research_areas):
            raise ValueError(
                f"{ds.id} is a {joined.pop()} source, which other models join to: write its dimension by hand, "
                f"contracts/models/dim_{ds.id}.odcs.yaml with source: {ds.id} (docs/dev/README.md, Adding a dataset)"
            )
        path = tg.MODEL_CONTRACTS / f"fct_{ds.id}.odcs.yaml"
        if any(p == path for p, _c in hand):
            raise ValueError(
                f"{path} is hand-written but doesn't name {ds.id} as its source: add it or rename"
            )
        committed = next((c.version for p, c in read if p == path and p in generated), None)
        texts[path] = mart_text(ds, _version(ds.contract.version, committed))
        models.append((path, parse_contract(load_yaml(texts[path]), expected_id=f"fct_{ds.id}")))
    _refuse_read(registry.root, hand, sorted(path for path in generated if path not in texts))
    return sorted(models, key=lambda m: m[0]), texts


def stale_contracts(root: Path, files: Mapping[Path, str]) -> list[Path]:
    """Generated model contracts that are no longer made."""
    if not _has_dbt_project(root):
        return []
    return [
        path.relative_to(root)
        for path in sorted((root / tg.MODEL_CONTRACTS).glob("*.odcs.yaml"))
        if path.relative_to(root) not in files and tg.is_generated(path)
    ]


def removable(root: Path, found: Sequence[Path]) -> set[Path]:
    """Of the stray files, each generated model contract and the mart SQL and schema made from it."""
    contracts = [p for p in found if p.parent == tg.MODEL_CONTRACTS and tg.is_generated(root / p)]
    marts = {
        tg.MODELS_DIR / "marts" / f"{p.name.removesuffix('.odcs.yaml')}{suffix}"
        for p in contracts
        for suffix in (".sql", ".yml")
    }
    return {*contracts, *(p for p in found if p in marts)}


def _has_dbt_project(root: Path) -> bool:
    return (root / build_manifest.DBT_PROJECT).is_file()


def _without_mart(registry: Registry, hand: Models) -> list[Dataset]:
    marts = registry.root / tg.MODELS_DIR / "marts"
    named = {tg.mart_source(c) for _p, c in hand if tg.mart_view(c) is None}
    sql = [p.read_text(encoding="utf-8") for p in sorted(marts.glob("*.sql")) if not tg.is_generated(p)]
    return [
        ds
        for ds in tg.modelled(registry)
        if not tg.is_private(ds)
        and ds.entry.dbt_models is None
        and ds.id not in named
        and not any(_reads(f"int_{ds.id}(_by_[a-z0-9_]+)?", text) for text in sql)
    ]


def _reads(model: str, sql: str) -> bool:
    return re.search(rf"""ref\(\s*['"]{model}['"]\s*\)""", sql) is not None


def _refuse_read(root: Path, hand: Models, stale: Sequence[Path]) -> None:
    for path in stale:
        model = path.name.removesuffix(".odcs.yaml")
        readers = list(_readers(root, hand, model))
        if readers:
            raise ValueError(
                f"{path} is no longer generated (its source is gone or has a hand-written mart), but "
                f"{', '.join(readers)} still reads {model}. Change that first, then run make contracts again."
            )


def _readers(root: Path, hand: Models, model: str) -> Iterator[str]:
    """What still reads a model: a view, a hand-written model's SQL, or a data product's port."""
    for path, contract in hand:
        if (tg.mart_view(contract) or {}).get("model") == model:
            yield str(path)
    for sql in sorted((root / "transform").rglob("*.sql")):
        if sql.stem != model and not tg.is_generated(sql) and _reads(model, sql.read_text(encoding="utf-8")):
            yield str(sql.relative_to(root))
    for odps in sorted((root / product.PRODUCTS_DIR).glob("*.odps.yaml")):
        doc = product.read(odps)
        ports = [*(doc.get("inputPorts") or []), *(doc.get("outputPorts") or [])]
        if any(port.get("contractId") == model for port in ports):
            yield str(odps.relative_to(root))


def _version(source: str, committed: str | None) -> str:
    """The source contract's version, unless the committed generated mart already has a higher one: a change that
    came from the catalog, the semantic model or this file's wording is raised there by hand."""

    def key(version: str) -> tuple[int, ...]:
        return tuple(int(part) for part in re.findall(r"\d+", version))

    return committed if committed is not None and key(committed) > key(source) else source


def mart_text(ds: Dataset, version: str) -> str:
    """The plain mart contract's file text."""
    header = tg.HEADER.format(src=ds.entry.contract)
    return tg._dump(f"{header}\n{TAKE_OVER}", mart_doc(ds, version))


def mart_doc(ds: Dataset, version: str) -> dict[str, Any]:
    """The plain mart contract of one source, without the place_key column (tg._add_place_keys writes it)."""
    source = ds.contract.raw
    name = f"fct_{ds.id}"
    schema = {
        "name": name,
        "physicalName": name,
        "physicalType": "table",
        "logicalType": "object",
        "description": f"One row for each row of {ds.id}: every row of the latest load, none removed or added.",
        **{k: v for k, v in source["schema"][0].items() if k == "dataGranularityDescription"},
        "customProperties": _schema_properties(ds),
        "properties": _columns(ds),
    }
    unreliable = [p for p in source.get("customProperties") or [] if p["property"] == "unreliableRule"]
    return {
        "apiVersion": "v3.2.0",
        "kind": "DataContract",
        "id": name,
        "name": f"Fact - {source.get('name') or ds.entry.title}",
        "version": version,
        "status": "draft",
        "domain": source.get("domain") or "infectious_disease",
        "description": _description(ds),
        "schema": [schema],
        "customProperties": copy.deepcopy(unreliable),
    }


def _description(ds: Dataset) -> dict[str, Any]:
    source = ds.contract.raw.get("description") or {}
    purpose, usage, limitations = (
        str(source.get(k) or "").strip() for k in ("purpose", "usage", "limitations")
    )
    made = (
        f"Generated by `make contracts` into transform/models/marts/fct_{ds.id}.sql from int_{ds.id}; the source "
        f"contract ({ds.entry.contract}) holds every fact about the numbers."
    )
    return {
        "purpose": f"Every row of {ds.id}, kept as published. {purpose}".strip(),
        "usage": f"{usage} {made}".strip(),
        "limitations": f"The same limits and open questions as the source contract, which lists them. {limitations}".strip(),
        "authoritativeDefinitions": [
            {
                "type": "businessDefinition",
                "url": ds.entry.contract,
                "description": "The source dataset's contract, whose descriptions and rules this fact carries",
            }
        ],
    }


def _schema_properties(ds: Dataset) -> list[dict[str, Any]]:
    values = {
        "layer": "marts",
        "totalRows": "is_total_row" if ds.contract.total_rows else "none",
        "tableShape": ds.contract.table_shape,
        "source": ds.id,
        "conformedDimensions": {"place": _place(ds), "condition": _condition(ds), "time": _time(ds)},
    }
    return [{"property": k, "value": v} for k, v in values.items()]


def _place(ds: Dataset) -> dict[str, str]:
    declared = ds.contract.conformed
    if declared is not None and declared.match == "none":
        raw = ds.contract.raw["schema"][0].get("customProperties") or []
        value = next(p["value"] for p in raw if p["property"] == tg.CONFORMED)
        return {"none": str(value["place"]["unresolved"])}
    if declared is None or (declared.match == "fixed" and tg._fixed_place_key(ds) is None):
        raise ValueError(
            f"{ds.entry.contract}: declare conformedDimensions.place, either a match whose places have dim_place "
            "keys or match: none with the reason in unresolved, so make contracts can key its mart"
        )
    return {"column": tg.PLACE_KEY, "keyedBy": "key"}


def _condition(ds: Dataset) -> dict[str, str]:
    conditions = ds.entry.conditions
    if conditions.dimension:
        columns = {d.name: d.column for d in ds.semantic.dimensions}
        return {"column": columns.get(conditions.dimension, conditions.dimension), "keyedBy": "label"}
    if not conditions.labels:
        return {"none": "The catalog declares no condition for this source."}
    if len(conditions.labels) == 1:
        return {"none": f"Every row is {conditions.labels[0]}, the catalog's one condition for this source."}
    return {
        "none": "No column names the condition of a row. The catalog's conditions for this source: "
        f"{'; '.join(conditions.labels)}."
    }


def _time(ds: Dataset) -> dict[str, str]:
    """The semantic time dimension: the one idDimensions.period names, else the one of the finest grain."""
    times = [d for d in ds.semantic.dimensions if d.type == "time"]
    if not times:
        return {"none": "The source contract declares no period column."}
    custom = tg._schema_props(ds.contract).get("idDimensions") or {}
    named = custom.get("period")
    fields = {c.name: c.source_field for c in ds.contract.columns}
    best = min(
        times,
        key=lambda d: (
            named not in (d.column, fields.get(d.column)),
            d.bucket is not None,  # a bucketed dimension reads a column of days, not of its grain
            _GRAINS.index(d.grain) if d.grain else len(_GRAINS),
        ),
    )
    return {
        "column": best.column,
        "grain": best.grain or f"the period in {best.column}, as the publisher gives it",
    }


def _property(
    name: str,
    physical: str,
    description: str,
    *,
    required: bool,
    role: str,
    logical: str | None = None,
    custom: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    logical = logical or {"VARCHAR": "string", "BOOLEAN": "boolean"}[physical]
    values = {"role": role, **(custom or {})}
    return {
        "name": name,
        "physicalType": physical,
        "logicalType": logical,
        "required": required,
        "description": description,
        "customProperties": [{"property": k, "value": v} for k, v in values.items()],
    }


def _source_column(column: Column, raw: Mapping[str, Any]) -> dict[str, Any]:
    custom: dict[str, Any] = {} if column.unit is None else {"unit": column.unit}
    prop = _property(
        column.name,
        column.physical_type,
        column.description,
        required=column.required,
        role=column.role,
        logical=column.logical_type,
        custom={**custom, "sourceField": column.name},
    )
    last = prop.pop("customProperties")  # mart_enum_text writes a flag's enum just above it
    kept = ("primaryKey", "primaryKeyPosition", "enum", "examples")
    return {**prop, **{k: raw[k] for k in kept if k in raw}, "customProperties": last}


def _bounds(ds: Dataset) -> set[str]:
    """The columns that hold an interval bound, as the semantic metrics' uncertainty names them."""
    columns = {m.name: m.column for m in ds.semantic.measures}
    return {
        columns[bound]
        for metric in ds.semantic.metrics
        if not isinstance(metric.uncertainty, str) and metric.uncertainty is not None
        for bound in (metric.uncertainty.lower, metric.uncertainty.upper)
    }


def _status_column(ds: Dataset, column: Column) -> dict[str, Any]:
    cases = [{"when": {"column": column.name, "filled": True}, "then": "published"}]
    flag = ds.contract.flag_column(column.name)
    if flag is not None:
        cases.append(
            {"when": {"column": flag.name, "filled": True}, "then": f"no number read: see {flag.name}"}
        )
    return _property(
        f"{column.name}_status",
        "VARCHAR",
        f"Whether a number was read in {column.name} on this row. Where none was, the publisher's cell was empty, "
        "held a code, or held text that couldn't be read as a number. Every row is kept; an empty number is never "
        "a zero.",
        required=True,
        role="attribute",
        custom={tg.DERIVED_BY: {"cases": cases, "otherwise": "no number read from the publisher's cell"}},
    )


def _derived(ds: Dataset) -> Iterator[dict[str, Any]]:
    """The columns the intermediate model adds. A key, a label or a note on every label is as required as the column
    it is made from."""
    follows = {f"{c.name}_{end}": c for c in ds.contract.columns for end in ("key", "label")}
    # "*" gives every label a note, so the note is empty only where the column is.
    follows |= {f"{c.name}_partial_note": c for c in ds.contract.columns if "*" in dict(c.partial_places)}
    for name, dbt_type, _sql, description in tg.derived_columns(ds.contract):
        if name == tg.TOTAL_ROW and not ds.contract.total_rows:
            continue
        physical = {v: k for k, v in tg.DBT_TYPES.items()}[dbt_type]
        source = follows.get(name)
        if source is not None:
            required, may_be_empty = source.required, source.may_be_empty
        else:
            required = physical == "BOOLEAN" or name == PERIOD_STATUS
            may_be_empty = not required
        custom: dict[str, Any] = {"sourceField": name}
        if may_be_empty and not required:
            custom["mayBeEmpty"] = True
        yield _property(name, physical, description, required=required, role="attribute", custom=custom)


def _columns(ds: Dataset) -> list[dict[str, Any]]:
    raw = {str(p["name"]): p for p in ds.contract.raw["schema"][0]["properties"]}
    bounds = _bounds(ds)
    columns: list[dict[str, Any]] = []
    for column in ds.contract.columns:
        if column.name in DOCUMENT_FIELDS and not ds.entry.models_in_memory:
            continue  # the snapshot and raw_sha256 carry them; a read in memory has only its rows
        columns.append(_source_column(column, raw[column.name]))
        if column.role == "measure" and not column.required and column.name not in bounds:
            columns.append(_status_column(ds, column))
    columns.extend(_derived(ds))
    columns.extend(
        _property(
            name, "VARCHAR", description, required=True, role="attribute", custom={"sourceField": field}
        )
        for name, field, description in _PROVENANCE_COLUMNS
    )
    names = [c["name"] for c in columns]
    clash = sorted({n for n in names if names.count(n) > 1 or n == tg.PLACE_KEY})
    if clash:
        raise ValueError(
            f"{ds.entry.contract}: column {clash[0]} is one a plain mart adds. Rename it, or write "
            f"contracts/models/fct_{ds.id}.odcs.yaml by hand."
        )
    return columns
