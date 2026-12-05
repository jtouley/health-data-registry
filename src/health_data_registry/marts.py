"""The marts the server answers from (ADR 0020, decision 1): which mart serves each source, which marts may be written
as files, their export from a gate-passed build, and the view that reads one.

A generated mart (its model contract names its `source`, transform_gen.mart_source) reads every row of its source's
intermediate model, or of a period model built from it. The source's *primary* mart is the one that reads
int_<source> itself: one row per published row, so it carries every row the publisher sent with its flag (hard rule
2). The server reads that mart in place of the snapshot.

Licences decide what is written (hard rule 10, ADR 0009): a mart is written as a file, into builds/<build_id>/marts/,
only for a source whose licence allows redistribution and whose rows live in the public tier. A restricted, live-only
or private-store source's mart is never written to disk, by anyone: it is built in memory on each live read (the
live-models lane, #422). A hub release carries a mart only for a source it hosts (publish.stage).

The view keeps the source's own column names, so the semantic models, query_sql's tables and every prompt read the
same names as before: each mart column whose contract names a sourceField is shown under that source column's name
(the lineage), and a column the mart derives keeps its mart name beside them.
"""

from __future__ import annotations

import json
import weakref
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import transform_gen as tg
from health_data_registry.registry import Contract, Dataset, Registry

MARTS_DIR = "marts"  # inside builds/<build_id>/
MARTS_FILE = "marts.json"  # builds/<build_id>/marts.json: every mart file, its source, sha256 and rows
SCHEMA = "marts"  # where dbt builds them (transform/dbt_project.yml)


class MartError(ValueError):
    """A mart file that can't be written or read as its build recorded it."""


@dataclass(frozen=True)
class Mart:
    """One generated mart of a source: its model contract, and whether it is the source's primary mart."""

    contract: Contract
    source: str
    primary: bool

    @property
    def name(self) -> str:
        return self.contract.id


# marts_of, read once per registry: a Registry never changes in a process, and the engine asks on every connect.
# Keyed by the registry object itself (a weak reference, so a dropped registry's entry is dropped too).
_BY_REGISTRY: dict[int, tuple[weakref.ref[Registry], dict[str, list[Mart]]]] = {}


def marts_of(registry: Registry) -> dict[str, list[Mart]]:
    """Every generated mart, by the source it reads; the primary one first."""
    key = id(registry)
    held = _BY_REGISTRY.get(key)
    if held is not None and held[0]() is registry:
        return held[1]
    out = _read_marts(registry)
    _BY_REGISTRY[key] = (weakref.ref(registry, lambda _: _BY_REGISTRY.pop(key, None)), out)
    return out


def _read_marts(registry: Registry) -> dict[str, list[Mart]]:
    out: dict[str, list[Mart]] = {}
    for _, contract in tg.model_contracts(registry.root):
        source = tg.mart_source(contract)
        if source is None:
            continue  # a hand-written model: no source to answer for
        primary = tg.mart_input(contract) == f"int_{source}"
        out.setdefault(source, []).append(Mart(contract, source, primary))
    for source, marts in out.items():
        marts.sort(key=lambda m: (not m.primary, m.name))
        if sum(m.primary for m in marts) != 1:
            names = ", ".join(m.name for m in marts if m.primary) or "none"
            raise MartError(f"{source} needs exactly one mart that reads int_{source} itself (found {names})")
    return out


def primary_mart(registry: Registry, dataset_id: str) -> Mart | None:
    marts = marts_of(registry).get(dataset_id) or []
    return marts[0] if marts else None


def may_write(ds: Dataset) -> bool:
    """May this source's marts be written as files (builds/, a hub release)? Only in the public tier: a licence that
    allows redistribution and no private store. Restricted and live-only sources' marts stay in memory (hard rule 10).
    """
    return ds.entry.tier == "public"


def lineage(contract: Contract) -> list[tuple[str, str]]:
    """(mart column, name shown) for every mart column: the source column it renames (its sourceField), else its own
    name. A derived column, or one whose source name another column already shows, keeps the mart name."""
    shown: list[tuple[str, str]] = []
    taken: set[str] = set()
    props = tg._mart_properties(contract)  # noqa: SLF001 - the generator's own reading of a mart contract
    sources = {}
    for prop in props:
        custom = tg._custom_props(prop)  # noqa: SLF001
        if tg.DERIVED_BY not in custom:
            sources[str(prop["name"])] = str(custom.get("sourceField") or prop["name"])
    for prop in props:
        name = str(prop["name"])
        as_shown = sources.get(name, name)
        if as_shown in taken:
            as_shown = name
        shown.append((name, as_shown))
        taken.add(as_shown)
    # A mart name kept beside its source name, where that name is free (no column shows it yet).
    for name, as_shown in list(shown):
        if as_shown != name and name not in taken:
            shown.append((name, name))
            taken.add(name)
    return shown


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def view_sql(contract: Contract, relation: str) -> str:
    """A SELECT over a mart (`relation`, already quoted or a read_parquet call) with the lineage's names."""
    cols = ", ".join(f"{_q(m)} AS {_q(s)}" for m, s in lineage(contract))
    return f"SELECT {cols} FROM {relation}"  # noqa: S608 - quoted contract identifiers, a checked relation


def export(registry: Registry, database: Path, build_dir: Path, *, sha256: Any) -> dict[str, dict[str, Any]]:
    """Write every writable source's marts from a gate-passed dbt database into build_dir/marts/<model>.parquet and
    list them in build_dir/marts.json, last. Rows are written in one fixed order. A build is written once: when its
    listing exists, each file is checked against it instead (MartError when one differs). Returns the listing."""
    existing = read_listing(build_dir)
    if existing:  # written once: a rerun of the same build checks the files it wrote, never rewrites them
        for name, entry in existing.items():
            if sha256(build_dir / str(entry.get("file", ""))) != entry.get("sha256"):
                raise MartError(f"{name}'s file in {build_dir} is not the one its build wrote")
        return existing
    listing: dict[str, dict[str, Any]] = {}
    out = build_dir / MARTS_DIR
    con = duckdb.connect(str(database), read_only=True)
    try:
        for source, marts in sorted(marts_of(registry).items()):
            if source not in registry.datasets or not may_write(registry.get(source)):
                continue
            for mart in marts:
                out.mkdir(parents=True, exist_ok=True)
                target = out / f"{mart.name}.parquet"
                tmp = target.with_suffix(".parquet.tmp")
                rel = f"{_q(SCHEMA)}.{_q(mart.name)}"
                con.execute(
                    f"COPY (SELECT * FROM {rel} ORDER BY ALL) TO {_lit(str(tmp))} (FORMAT parquet)"  # noqa: S608
                )
                rows = con.execute(f"SELECT count(*) FROM {rel}").fetchone()  # noqa: S608
                tmp.replace(target)
                listing[mart.name] = {
                    "source": source,
                    "primary": mart.primary,
                    "contract_version": mart.contract.version,
                    "file": f"{MARTS_DIR}/{mart.name}.parquet",
                    "sha256": sha256(target),
                    "rows": int(rows[0]) if rows else 0,
                }
    finally:
        con.close()
    build_dir.mkdir(parents=True, exist_ok=True)
    path = build_dir / MARTS_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(listing, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)  # the listing last: a build whose listing exists has every file it names
    return listing


def adopt(registry: Registry, staged: Path, build_dir: Path, *, sha256: Any) -> dict[str, dict[str, Any]]:
    """Copy marts another job exported (`export-marts`, a folder with marts.json) into a passed build's folder.

    The folder comes from another job, so nothing in it is taken on trust beyond its bytes: each entry must name a
    generated mart of a catalogued, public-tier source (may_write, checked here again: a restricted, live-only or
    private source's mart is never adopted) at marts/<model>.parquet, and each file must have the sha256 the
    listing gives. Anything else is a MartError, and nothing is listed in the build."""
    listing = read_listing(staged)
    known = {m.name: m for ms in marts_of(registry).values() for m in ms}
    out = build_dir / MARTS_DIR
    adopted: dict[str, dict[str, Any]] = {}
    for name, entry in sorted(listing.items()):
        mart = known.get(name)
        if mart is None or entry.get("source") != mart.source or mart.source not in registry.datasets:
            raise MartError(f"{name} in {staged} is not a mart of the source it names")
        if not may_write(registry.get(mart.source)):
            raise MartError(f"{name} is a mart of {mart.source}, whose licence keeps it from being written")
        if entry.get("file") != f"{MARTS_DIR}/{name}.parquet":
            raise MartError(f"{name} in {staged} names a file outside marts/")
        source = staged / MARTS_DIR / f"{name}.parquet"
        if not source.is_file() or source.is_symlink() or sha256(source) != entry.get("sha256"):
            raise MartError(f"{name}'s file in {staged} is not the one its listing names")
        out.mkdir(parents=True, exist_ok=True)
        target = out / f"{name}.parquet"
        tmp = target.with_suffix(".parquet.tmp")
        tmp.write_bytes(source.read_bytes())
        if sha256(tmp) != entry.get("sha256"):
            tmp.unlink(missing_ok=True)
            raise MartError(f"{name} changed while it was copied")
        tmp.replace(target)
        adopted[name] = {**entry, "primary": mart.primary, "contract_version": mart.contract.version}
    path = build_dir / MARTS_FILE
    tmp_listing = path.with_suffix(".json.tmp")
    build_dir.mkdir(parents=True, exist_ok=True)
    tmp_listing.write_text(json.dumps(adopted, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp_listing.replace(path)
    return adopted


def read_listing(build_dir: Path) -> dict[str, dict[str, Any]]:
    """builds/<build_id>/marts.json, or {} for a build that wrote no marts."""
    path = build_dir / MARTS_FILE
    if not path.is_file():
        return {}
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, Mapping):
        raise MartError(f"{path} is not a listing of mart files")
    return {str(k): dict(v) for k, v in doc.items()}


def semantic_columns(ds: Dataset) -> set[str]:
    """Every source column the semantic model reads: dimensions, measures and series filters."""
    sem = ds.semantic
    if sem is None:
        return set()
    cols = {d.column for d in sem.dimensions} | {m.column for m in sem.measures}
    for s in sem.series:
        cols |= {sem.dimension(k).column for k in s.filters if _has_dimension(sem, k)}
    return cols


def _has_dimension(sem: Any, name: str) -> bool:
    try:
        sem.dimension(name)
    except (KeyError, ValueError, LookupError):
        return False
    return True


def missing_columns(ds: Dataset, contract: Contract) -> list[str]:
    """Source columns the semantic model reads that the mart doesn't show: served from the mart, they'd be gone."""
    shown = {s for _, s in lineage(contract)}
    return sorted(semantic_columns(ds) - shown)


def flag_columns(ds: Dataset) -> list[str]:
    """The source's flag columns (each flags another column): every one must reach an answer (hard rule 2)."""
    return sorted({f.name for c in ds.contract.columns if (f := ds.contract.flag_column(c.name)) is not None})


def parity_problems(
    con: duckdb.DuckDBPyConnection, ds: Dataset, contract: Contract, mart: str, snapshot: str
) -> list[str]:
    """Does the mart, read through its view, carry the snapshot's rows and flags? Every column both show is
    compared row for row (as multisets), and every flag column of the source must be shown."""
    view = view_sql(contract, mart)
    shown = {s for _, s in lineage(contract)}
    snap_cols = [r[0] for r in con.execute(f"DESCRIBE {snapshot}").fetchall()]  # noqa: S608
    both = [c for c in snap_cols if c in shown]
    problems = [
        f"{ds.id}: flag column {f} is not in {contract.id}" for f in flag_columns(ds) if f not in shown
    ]
    counts = con.execute(
        f"SELECT (SELECT count(*) FROM ({view})), (SELECT count(*) FROM {snapshot})"  # noqa: S608
    ).fetchone()
    if counts is None or counts[0] != counts[1]:
        problems.append(
            f"{ds.id}: {contract.id} has {counts and counts[0]} rows, the snapshot {counts and counts[1]}"
        )
    cols = ", ".join(_q(c) for c in both)
    for left, right, what in (
        (f"({view})", snapshot, "only in the mart"),
        (snapshot, f"({view})", "only in the snapshot"),
    ):
        n = con.execute(
            f"SELECT count(*) FROM (SELECT {cols} FROM {left} EXCEPT ALL SELECT {cols} FROM {right})"  # noqa: S608
        ).fetchone()
        if n and n[0]:
            problems.append(f"{ds.id}: {n[0]} row(s) {what} ({contract.id})")
    return problems


def sources_with_marts(registry: Registry) -> Iterable[str]:
    return sorted(s for s in marts_of(registry) if s in registry.datasets)
