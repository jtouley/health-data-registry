"""The private tier: per-source stores for sources whose terms forbid public redistribution.

A source is private-tier when its catalog entry sets ``private_store`` (``records`` or ``rows``, what its store
holds; registry.PrivateStore) and its contract says ``tier: private``. Its rows live only in that source's own store, never in the public lake area, a public
release or git:

    lake/private/<source_id>/<partition>.jsonl      written by the maintainer's crawl (CLI or API only)
    lake/private/<source_id>/<partition>.manifest.json   its row count, sha256 (its version), completeness
    lake/private/<source_id>/raw/<sha256>           the raw API responses those rows came from (owner-only)
    lake/private/_hub/<source_id>/                  read-only copy of the source's private Hugging Face dataset

The hosted server reads one private Hugging Face dataset per source,
``<owner>/health-data-registry-private-<source-id>`` (named by ``naming.private_dataset``), so each source can
be deleted on its own. The owner comes from ``HDR_PRIVATE_HF_OWNER`` and the read-only token
from ``HDR_PRIVATE_HF_TOKEN`` (a Space secret): it is never shown to users and nobody signs in. This module
never creates or uploads to a Hugging Face dataset; the maintainer does that.

``python -m health_data_registry.private --lake DIR --release DIR --wait-s N`` copies each text store into DIR's hub
cache (``HF_TOKEN``) and prints how many strings of a staged release match one, by file and source: the weekly
publish job's report (publish.private_text_matches), which stops nothing. DIR is a throwaway folder, never the lake.

Read order: the local private area, then the source's private hub dataset, then nothing, in which case each
tool falls back to the source's live links with a plain note. ``purge`` deletes one source's private copies.

Only contract columns are ever written, and every row must carry the contract's primary key, so an
undeclared field (a poster PDF, a page's HTML) can never slip into a store.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from health_data_registry import __version__, deadline, history, naming, research_tags
from health_data_registry.access import atomic_write
from health_data_registry.fetch import require_installed
from health_data_registry.history import METADATA, Read
from health_data_registry.registry import CatalogEntry, Dataset, Registry, load_registry
from health_data_registry.store import RawFetch, sha256_file

PRIVATE_DIR = "private"
HUB_CACHE_DIR = "_hub"
BUILT_DIR = ".built"  # under private/; not a source id, so no source's store
HF_OWNER_ENV = naming.OWNER_ENV
HF_TOKEN_ENV = "HDR_PRIVATE_HF_TOKEN"  # noqa: S105 - the name of an environment variable, not a secret
HUB_TTL_S = 3600.0
RAW_DIR = "raw"  # raw API responses of a private-tier source: lake/private/<id>/raw/<sha256>
MANIFEST_SUFFIX = ".manifest.json"

_log = logging.getLogger(__name__)
_SOURCE_ID = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_PARTITION = re.compile(r"^[a-z0-9][a-z0-9_=.-]{0,63}$")
# A partition of one conference year, as the DOI harvest (doi_harvest.py) and the listing crawl (private_listing.py)
# both name it: year=<year>.
_YEAR_PARTITION = re.compile(r"^year=(\d{4})$")


def partition_year(partition: str) -> int | None:
    """The year a partition named year=<year> holds, or None for a partition named any other way."""
    found = _YEAR_PARTITION.match(partition)
    return int(found.group(1)) if found else None


class PrivateRefused(ValueError):
    """A private-store rule was broken; ``code`` is for programs, the message is plain words."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PrivateRows:
    rows: list[dict[str, Any]]
    origin: str  # "local" or "hub"
    manifests: list[dict[str, Any]] = field(default_factory=list)  # one per partition (private.write_rows)
    revision: str | None = None  # the hub commit read (hub only)
    # Partitions left out of `rows`, each with why: for any store, one holding another kind than the catalog declares
    # (_rows_kept, _records_kept); for a store of records, also a missing or mismatched manifest, another contract
    # version, or a partition the catalog doesn't declare (_records_kept).
    skipped: list[tuple[str, str]] = field(default_factory=list)
    # For a source with `history`: what the answer says about the dates of the reads served (history.notes).
    history_notes: list[str] = field(default_factory=list)
    unread_files: tuple[str, ...] = ()  # link texts of the files the newest dated read couldn't read
    overdue: str | None = None  # history.overdue, for get_provenance only
    selection: str | None = None  # selection_digest, for a source served by infection tag

    @property
    def complete(self) -> bool:
        """Every partition was read in full (a sample, or a partition without a manifest, is not)."""
        return bool(self.manifests) and all(m.get("complete") is True for m in self.manifests)

    @property
    def version(self) -> str:
        """The rows' version: a digest of every partition's sha256, in partition order, and of the selection where
        one is made (selected_version)."""
        joined = "".join(str(m.get("sha256")) for m in self.manifests)
        return selected_version(hashlib.sha256(joined.encode()).hexdigest()[:12], self.selection)


Downloader = Callable[[str, str, Path], "str | None"]  # (repo_id, token, local_dir) -> the revision read


def private_root(lake: Path) -> Path:
    return lake / PRIVATE_DIR


def _check_id(source_id: str) -> str:
    if not _SOURCE_ID.fullmatch(source_id):
        raise PrivateRefused(
            "bad_source_id", f"{source_id!r} is not a source id (snake_case letters and digits)"
        )
    return source_id


def built_folder(lake: Path, source_id: str) -> Path:
    """Where the server writes a store's built table (built_files.py): a copy of its rows, purged with them."""
    return private_root(lake) / BUILT_DIR / _check_id(source_id)


def area(lake: Path, source_id: str) -> Path:
    """The local private area of one source."""
    return private_root(lake) / _check_id(source_id)


def hub_cache(lake: Path, source_id: str) -> Path:
    return private_root(lake) / HUB_CACHE_DIR / _check_id(source_id)


def hf_repo(source_id: str, owner: str | None = None) -> str | None:
    """The private Hugging Face dataset of one source, or None when no owner is configured."""
    found = naming.owner(owner)
    return naming.private_dataset(_check_id(source_id), found) if found else None


def is_private(ds: Dataset) -> bool:
    return ds.entry.tier == "private"


def text_column(ds: Dataset) -> str | None:
    """The column of a private-tier store that holds its text (research_columns.text, #1066), or None."""
    columns = ds.entry.research_columns
    return columns.text if is_private(ds) and columns is not None else None


def require_private(ds: Dataset) -> None:
    if not is_private(ds):
        raise PrivateRefused(
            "not_private_tier",
            f"{ds.id} is not a private-tier source (its tier is {ds.entry.tier}), so it has no private store",
        )


def primary_key(ds: Dataset) -> tuple[str, ...]:
    keys = tuple(
        str(p["name"])
        for obj in ds.contract.raw.get("schema") or []
        for p in obj.get("properties") or []
        if p.get("primaryKey")
    )
    if not keys:
        raise PrivateRefused("no_primary_key", f"{ds.id}: its contract marks no primaryKey column")
    return keys


# ------------------------------------------------------------------------------------------------ write


def _stored(ds: Dataset) -> list[str]:
    """The columns a store of rows holds: every contract column except those a staging step makes on each read, so
    the store is the publisher's values as sent and the metadata added to them (hard rule 15)."""
    from health_data_registry.staging import raw_fields

    read = set(raw_fields(ds.entry, [c.source_field for c in ds.contract.columns]))
    return [c.name for c in ds.contract.columns if c.source_field in read]


def _clean(ds: Dataset, row: Mapping[str, Any]) -> dict[str, Any]:
    kept = _stored(ds)
    extra = sorted(set(row) - set(kept))
    if extra:
        raise PrivateRefused(
            "undeclared_field",
            f"{ds.id}: {', '.join(extra)} is not a column of its contract, so it is never stored",
        )
    for c in ds.contract.columns:
        if c.name in kept and c.required and row.get(c.name) in (None, ""):
            raise PrivateRefused("missing_required", f"{ds.id}: a row has no {c.name}")
    return {name: row.get(name) for name in kept}


def _key(row: Mapping[str, Any], keys: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(str(row[k]) for k in keys)


def _project(ds: Dataset, row: Mapping[str, Any]) -> dict[str, Any]:
    """A stored row onto the current contract's columns: a column the contract dropped is dropped from it too."""
    return {name: row.get(name) for name in _stored(ds)}


def _private_dir(path: Path) -> Path:
    """Make a folder readable by its owner only."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def partitions(lake: Path, ds: Dataset) -> list[str]:
    """The partitions the source's local private area holds."""
    require_private(ds)
    return sorted(p.name.removesuffix(".jsonl") for p in area(lake, ds.id).glob("*.jsonl"))


def is_complete(lake: Path, ds: Dataset, partition: str) -> bool:
    """Whether a stored partition's manifest says it was read in full."""
    found = read_manifest(area(lake, ds.id), partition)
    return bool(found and found.get("complete") is True)


def _read_partition(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()]


def _manifest_path(folder: Path, partition: str) -> Path:
    return folder / f"{partition}{MANIFEST_SUFFIX}"


def stored_rows(lake: Path, ds: Dataset, partition: str) -> dict[tuple[str, ...], dict[str, Any]]:
    """One partition's rows as stored now, by primary key (empty when it has none)."""
    require_private(ds)
    if not _PARTITION.fullmatch(partition):
        raise PrivateRefused("bad_partition", f"{partition!r} is not a valid partition name")
    keys = primary_key(ds)
    return {_key(r, keys): r for r in _read_partition(area(lake, ds.id) / f"{partition}.jsonl")}


def write_text(lake: Path, ds: Dataset, relative: Path, text: str) -> Path:
    """Write a file of the source's own private area that isn't a partition of rows, owner-only."""
    require_private(ds)
    _private_dir(private_root(lake))
    folder = _private_dir(area(lake, ds.id))
    for part in relative.parts[:-1]:
        folder = _private_dir(folder / part)
    path = folder / relative.name
    atomic_write(path, text)
    path.chmod(0o600)
    return path


def keeps_raw(ds: Dataset) -> bool:
    """Whether a source's raw answers may be stored. A dashboard's (tableau) aren't: only rows as the dashboard
    shows them, and each answer's sha256, are kept (hard rule 4)."""
    return ds.entry.source.kind != "tableau"


def write_raw_private(lake: Path, ds: Dataset, fetches: Iterable[RawFetch]) -> None:
    """Keep raw API responses in the source's own private area (``raw/<sha256>``, owner-only), never in the shared
    lake/raw/: a response can carry text whose licence keeps it private."""
    require_private(ds)
    _private_dir(private_root(lake))
    folder = _private_dir(area(lake, ds.id) / RAW_DIR)
    for f in fetches:
        if hashlib.sha256(f.content).hexdigest() != f.sha256:
            raise PrivateRefused("sha256_mismatch", f"the bytes from {f.url} don't match their sha256")
        target = folder / f.sha256
        if (
            target.is_symlink()
        ):  # a link is never followed, nor trusted for its name (as in store.raw_problem)
            raise PrivateRefused(
                "raw_mismatch",
                f"the stored raw file {RAW_DIR}/{f.sha256} of {ds.id} is a link to another file, not the stored "
                "bytes; nothing was written. Replace it with the file itself from the private raw archive",
            )
        if (
            target.exists()
        ):  # reused: the stored copy is re-hashed, streamed, never trusted for its name (#269)
            if sha256_file(target) != f.sha256:
                raise PrivateRefused(
                    "raw_mismatch",
                    f"the stored raw file {RAW_DIR}/{f.sha256} of {ds.id} no longer holds the bytes it is named "
                    "for; nothing was written. Restore it from the private raw archive, or delete it and crawl "
                    "the source again",
                )
        else:
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(f.content)
            tmp.chmod(0o600)
            tmp.replace(target)


def write_records(
    lake: Path,
    ds: Dataset,
    partition: str,
    records: Iterable[Mapping[str, Any]],
    fetches: list[RawFetch],
) -> int:
    """Store one partition of a private-store source whose models run in memory (CatalogEntry.models_in_memory):
    the publisher's records exactly as read (text or null, hard rule 15), keyed by the source's raw fields, replacing
    the partition whole. The raw pages go to the source's owner-only raw area first, and the manifest, written last,
    names every page's URL, sha256 and fetch time (hard rule 8), so a read from the store cites what was fetched.

    A field the source doesn't read is refused, never stored, as is a value that isn't text (the raw layer keeps
    what the publisher sent, as sent). Returns the number of records."""
    from health_data_registry.staging import raw_fields
    from health_data_registry.transform_gen import number_format_fields

    require_private(ds)
    require_installed()  # the manifest names the build that wrote it (harvester_version)
    if not ds.entry.models_in_memory:
        raise PrivateRefused(
            "not_modelled",
            f"{ds.id} has no models that run in memory, so its rows are stored by contract column (write_rows)",
        )
    if not _PARTITION.fullmatch(partition):
        raise PrivateRefused("bad_partition", f"{partition!r} is not a partition name")
    if not fetches:
        raise PrivateRefused(
            "no_pages", f"{ds.id}: a partition is stored only with the pages it was read from"
        )
    allowed = set(raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns})))
    allowed |= set(number_format_fields(ds))  # an xlsx cell's number format, kept beside it (hard rule 15)
    kept: list[dict[str, Any]] = []
    for r in records:
        extra = sorted(set(r) - allowed)
        if extra:
            raise PrivateRefused(
                "undeclared_field",
                f"{ds.id}: {', '.join(extra)} is not a field this source reads, so it is never stored",
            )
        if any(v is not None and not isinstance(v, str) for v in r.values()):
            raise PrivateRefused(
                "not_as_sent", f"{ds.id}: a record holds a value that isn't text, so nothing was stored"
            )
        # Only the fields the publisher sent: a field it dropped stays absent, so the read's layout check sees it
        # (staging.absent_fields) as it would on a live read, never a null the store made up.
        kept.append({k: r[k] for k in sorted(r)})
    if keeps_raw(ds):
        write_raw_private(lake, ds, fetches)
    _save_records(_private_dir(area(lake, ds.id)), ds, partition, kept, fetches)
    return len(kept)


def _save_records(
    folder: Path,
    ds: Dataset,
    partition: str,
    kept: list[dict[str, Any]],
    fetches: list[RawFetch],
    **extra: Any,
) -> None:
    """Write one partition of records and the manifest that names their pages, the rows first."""
    body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in kept)
    tmp = folder / f".{partition}.jsonl.tmp"
    tmp.write_text(body, encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(folder / f"{partition}.jsonl")
    _write_manifest(
        folder,
        partition,
        {
            "partition": partition,
            "rows": len(kept),
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "complete": True,
            "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "contract_version": ds.contract.version,
            "contract_sha256": ds.contract_sha256,
            "harvester_version": __version__,
            "store": "records",
            "pages": [
                {"url": f.url, "sha256": f.sha256, "retrieved_at": f.retrieved_at.astimezone(UTC).isoformat()}
                for f in fetches
            ],
            **extra,
        },
    )


def _partitions(folder: Path) -> Iterator[tuple[str, bytes, str, dict[str, Any] | None]]:
    """Each partition of a folder: its name, its bytes, their sha256 and its manifest."""
    for p in sorted(folder.glob("*.jsonl")):
        body = p.read_bytes()
        partition = p.name.removesuffix(".jsonl")
        yield partition, body, hashlib.sha256(body).hexdigest(), read_manifest(folder, partition)


def _records(body: bytes) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in body.decode("utf-8").split("\n") if line.strip()]
    # One request's address is on every row read from it (up to 1,900 characters for 200 ids): held once.
    shared: dict[str, str] = {}
    for row in rows:
        if isinstance(url := row.get("request_url"), str):
            row["request_url"] = shared.setdefault(url, url)
    return rows


def history_reads(
    lake_folder: Path, ds: Dataset
) -> tuple[list[Read], list[dict[str, Any]], list[tuple[str, str]]]:
    """The dated reads in one folder of a source with `history`, their manifests, and the partitions left out."""
    rows, manifests, skipped = [], [], []
    for partition, body, digest, found in _partitions(lake_folder):
        why = "stored without its manifest" if found is None else _history_left_out(ds, found, digest)
        if found is None or why is not None:
            skipped.append((partition, str(why)))
            continue
        records = _records(body)
        rows.append(Read(str(found["read_date"]), records, tuple(str(d) for d in found.get("checked") or ())))
        manifests.append({**found, "sha256": digest})
    return rows, manifests, skipped


def _history_left_out(ds: Dataset, manifest: dict[str, Any], digest: str) -> str | None:
    """Why a dated read is not used, or None. A read made under an earlier contract stays in use while every field
    it holds is still read and it holds the key: dated reads can't be made again (hard rule 15)."""
    if not manifest.get("read_date"):
        return "stored without its manifest"
    if (other := _not_this_kind(ds, manifest)) is not None:
        return other
    if manifest.get("sha256") != digest:
        return "its rows don't match the manifest that names its pages"
    held = set(manifest.get("fields") or [])
    key = ds.entry.history.key if ds.entry.history else []
    # A key field the catalog says was added later is on no earlier read: such a read keeps its rows, with that
    # field empty.
    added = set(ds.entry.history.added_fields) if ds.entry.history else set()
    if not set(key) - added <= held <= _publisher_fields(ds):
        return (
            "stored for an earlier definition of this source's fields, which can't be read as the current one"
        )
    return None


def _publisher_fields(ds: Dataset) -> set[str]:
    """The publisher fields a source's records hold: its raw fields and, for an xlsx table, each cell's number format,
    without the metadata history.py adds."""
    from health_data_registry.staging import raw_fields
    from health_data_registry.transform_gen import number_format_fields

    fields = raw_fields(ds.entry, sorted({c.source_field for c in ds.contract.columns}))
    return set([*fields, *number_format_fields(ds)]) - METADATA


def _still_read(ds: Dataset, records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The stored records of worksheets the catalog entry still reads. A redesigned dashboard's earlier worksheets
    are gone, so a new read lacking them is whole, not partial."""
    tableau = ds.entry.source.tableau
    if tableau is None:
        return list(records)
    read = {(v.view, w) for v in tableau.views for w in v.worksheets}
    return [r for r in records if (r.get("view"), r.get("worksheet")) in read]


def write_history(
    lake: Path,
    ds: Dataset,
    records: Iterable[Mapping[str, Any]],
    fetches: list[RawFetch],
    *,
    unread: Sequence[str] = (),
) -> int:
    """Store one dated read of a source with `history`. A read that found what the newest stored read holds adds no
    copy: its date is noted in that read's manifest. Otherwise a new partition is written beside the earlier ones,
    which are never rewritten. No raw answer is stored (keeps_raw). Returns the records written (0 when unchanged).
    A linked file the read couldn't read (`unread`, "<link text>: why") is noted on the read, so answers name it.
    """
    require_private(ds)
    require_installed()  # the manifest names the build that wrote it (harvester_version)
    if ds.entry.history is None:
        raise PrivateRefused("no_history", f"{ds.id} keeps no dated reads")
    if not fetches:
        raise PrivateRefused("no_pages", f"{ds.id}: a read is stored only with the pages it was read from")
    allowed = _publisher_fields(ds)
    kept = [{k: r[k] for k in sorted(r)} for r in records]
    if not kept:
        raise PrivateRefused("empty_read", f"{ds.id}: the dashboard gave no rows, so nothing was stored")
    if extra := sorted({k for r in kept for k in r} - allowed):
        raise PrivateRefused(
            "undeclared_field",
            f"{ds.id}: {', '.join(extra)} is not a field this source reads, so it is never stored",
        )
    if any(v is not None and not isinstance(v, str) for r in kept for v in r.values()):
        raise PrivateRefused(
            "not_as_sent", f"{ds.id}: a record holds a value that isn't text, so nothing was stored"
        )
    _private_dir(private_root(lake))
    folder = _private_dir(area(lake, ds.id))
    when = max(f.retrieved_at for f in fetches).astimezone(UTC)
    today = when.date().isoformat()
    reads, manifests, _ = history_reads(folder, ds)
    if reads:
        newest = max(range(len(reads)), key=lambda i: str(manifests[i]["partition"]))
        if history.unchanged(reads[newest].records, kept):
            partition = str(manifests[newest]["partition"])
            manifest = read_manifest(folder, partition) or {}
            manifest["checked"] = sorted({*(manifest.get("checked") or []), today})
            manifest["unread"] = list(unread)
            _write_manifest(folder, partition, manifest)
            return 0
        if lacks := history.partly_empty(ds.entry.history, _still_read(ds, reads[newest].records), kept):
            raise PrivateRefused(
                "partial_read",
                f"{ds.id}: {lacks}, so nothing was stored and the earlier reads stay as they were",
            )
    partition = f"read={when:%Y%m%dt%H%M%S}z"
    target = folder / f"{partition}.jsonl"
    if target.exists():
        raise PrivateRefused("read_exists", f"{ds.id}: the read {partition} is already stored")
    _save_records(
        folder,
        ds,
        partition,
        kept,
        fetches,
        read_date=today,
        checked=[],
        fields=sorted(allowed),
        unread=list(unread),
    )
    return len(kept)


def write_mart(
    lake: Path, dataset_id: str, name: str, body: str, manifest: Mapping[str, Any], *, built_at: str
) -> bool:
    """Save a mart built from a source's stored reads under its private area (marts/, which no read of the store
    opens), with a manifest naming those reads. Left as it is when nothing but the build time would change."""
    if not _PARTITION.fullmatch(name):
        raise PrivateRefused("bad_partition", f"{name!r} is not a valid mart name")
    folder = _private_dir(_private_dir(area(lake, dataset_id)) / "marts")
    rows, record = folder / f"{name}.jsonl", folder / f"{name}{MANIFEST_SUFFIX}"
    if record.is_file() and rows.is_file():
        held = json.loads(record.read_text(encoding="utf-8"))
        if {k: v for k, v in held.items() if k != "built_at"} == dict(manifest):
            return False
    for path, text in (
        (rows, body),
        (record, json.dumps({**manifest, "built_at": built_at}, indent=2, sort_keys=True) + "\n"),
    ):
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)
    return True


KEPT_DIR = "kept"  # saved tables of a source read live (kept_live.py): no read of a private store opens it


def kept_area(lake: Path, source_id: str) -> Path:
    """Where one live source's saved tables are, one folder per saved copy."""
    return area(lake, source_id) / KEPT_DIR


def write_kept(lake: Path, dataset_id: str, copy: str, files: Mapping[str, str]) -> Path:
    """Write one saved copy's files, owner-only, into a new folder that appears whole. A copy is never rewritten."""
    if not _PARTITION.fullmatch(copy):
        raise PrivateRefused("bad_partition", f"{copy!r} is not a valid copy name")
    _private_dir(private_root(lake))
    _private_dir(area(lake, dataset_id))
    folder = _private_dir(kept_area(lake, dataset_id))
    target, fresh = folder / copy, folder / f".{copy}.tmp"
    if target.exists():
        raise PrivateRefused("bad_partition", f"{dataset_id}: the saved copy {copy} is already there")
    shutil.rmtree(fresh, ignore_errors=True)
    _private_dir(fresh)
    for name, text in files.items():
        (fresh / name).write_text(text, encoding="utf-8")
        (fresh / name).chmod(0o600)
    fresh.rename(target)
    return target


def _write_manifest(folder: Path, partition: str, manifest: Mapping[str, Any]) -> None:
    tmp = folder / f".{partition}{MANIFEST_SUFFIX}.tmp"
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(_manifest_path(folder, partition))


def _keys_elsewhere(folder: Path, target: Path, keys: tuple[str, ...]) -> dict[tuple[str, ...], str]:
    """The partition of each key stored outside ``target``. Reading them all is the slow part of a write."""
    return {
        _key(r, keys): p.name.removesuffix(".jsonl")
        for p in sorted(folder.glob("*.jsonl"))
        if p != target
        for r in _read_partition(p)
    }


def _carried(before: Mapping[str, Any] | None, **said: str | None) -> dict[str, Any]:
    """A manifest's marks of how it was read: as said now, else as the one before recorded them."""
    return {k: v for k, given in said.items() if (v := given or (before or {}).get(k))}


def write_rows(
    lake: Path,
    ds: Dataset,
    partition: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    complete: bool = False,
    replace: bool = False,
    moving: bool = False,
    search: str | None = None,
    shape: str | None = None,
    keyed_partitions: bool = False,
) -> int:
    """Write rows into one partition file of the source's private area. Returns its size.

    By default the rows are upserted by primary key. ``replace`` (a complete run) makes the partition exactly
    these rows, so whatever the caller didn't pass is removed (the DOI harvest passes the stored rows its listing
    left out: doi_harvest.left_out). Stored
    rows are projected onto the current contract's columns. A key already stored in another partition of the
    source is refused (the primary key is unique across the source). A manifest beside the partition
    (``<partition>.manifest.json``) records its row count, sha256, whether it was read in full, the time and the
    contract and harvester versions: its sha256 is the partition's version. ``search`` names what the source's
    search selected when the partition was last read through (search_digest), whether or not every record came
    back; None keeps the one already recorded. ``shape`` does the same for the record elements kept
    (read_under_older). ``keyed_partitions``: the caller's partition is a function of the key, so no other partition
    can hold it and they aren't read.
    """
    require_private(ds)
    require_installed()  # the manifest names the build that wrote it (harvester_version)
    if ds.entry.models_in_memory:
        raise PrivateRefused(
            "records_only",
            f"{ds.id}'s models run in memory over the publisher's records, so it stores records (write_records)",
        )
    if not _PARTITION.fullmatch(partition):
        raise PrivateRefused("bad_partition", f"{partition!r} is not a partition name")
    keys = primary_key(ds)
    _private_dir(private_root(lake))
    folder = _private_dir(area(lake, ds.id))
    target = folder / f"{partition}.jsonl"
    held = {_key(r, keys): _project(ds, r) for r in _read_partition(target)}
    current: dict[tuple[str, ...], dict[str, Any]] = {} if replace else dict(held)
    new = [_clean(ds, row) for row in rows]
    # The other partitions are read only for a key new to this one: reading them all is the slow part.
    added = not keyed_partitions and any(_key(r, keys) not in held for r in new)
    elsewhere = _keys_elsewhere(folder, target, keys) if added else {}
    clash = sorted({k for r in new if (k := _key(r, keys)) in elsewhere})
    if clash and not moving:  # moving: the caller takes the key out of its old partition after this write
        raise PrivateRefused(
            "duplicate_key",
            f"{ds.id}: {', '.join('/'.join(k) for k in clash[:3])} is already stored in "
            f"{elsewhere[clash[0]]}; one row per {', '.join(keys)} across the source",
        )
    for clean in new:
        current[_key(clean, keys)] = clean
    body = "".join(json.dumps(current[k], ensure_ascii=False, sort_keys=True) + "\n" for k in sorted(current))
    before = read_manifest(folder, partition)
    manifest = {
        "partition": partition,
        "rows": len(current),
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        # A sample upserted onto a partition read in full keeps every DOI the full read listed.
        "complete": bool(complete or (not replace and before is not None and before.get("complete") is True)),
        "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "contract_version": ds.contract.version,
        "harvester_version": __version__,
        "store": "rows",
    }
    if latest := max((str(r.get("retrieved_at") or "") for r in current.values()), default=""):
        manifest["rows_retrieved_at"] = latest  # what a listing dates the store by, with no rows downloaded
    manifest |= _carried(before, search=search, shape=shape)
    tmp = folder / f".{partition}.jsonl.tmp"
    tmp.write_text(body, encoding="utf-8")
    tmp.chmod(0o600)
    mtmp = folder / f".{partition}{MANIFEST_SUFFIX}.tmp"
    mtmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    mtmp.chmod(0o600)
    tmp.replace(target)
    mtmp.replace(_manifest_path(folder, partition))
    return len(current)


def search_digest(ds: Dataset) -> str | None:
    """What a source read by search term selects now, as a digest of the term; None for any other source. A
    partition whose manifest records another, or none, was read before the term changed: it is not whole."""
    term = getattr(ds.entry.source.config(), "term", None)
    return None if term is None else hashlib.sha256(" ".join(term.split()).encode()).hexdigest()[:16]


# The elements of a record the E-utilities harvest keeps (adapters/eutils.py, _record). Raise it when one is added: a
# year stored under an earlier shape counts as read in part, and the next run reads it again.
RECORD_SHAPE: Final = "2"


def read_under_older(ds: Dataset, manifest: Mapping[str, Any]) -> bool:
    """Whether a partition of a source read by search term was read before its term changed, or before the harvest
    kept the record elements it keeps now: such a year is not read in full. The shape is apart from the term's digest,
    so an older server reading a newer store still knows its term."""
    now = search_digest(ds)
    if now is None:
        return False
    return manifest.get("search") != now or manifest.get("shape") != RECORD_SHAPE


# ------------------------------------------------------------------------------------------------ read


def read_manifest(folder: Path, partition: str) -> dict[str, Any] | None:
    path = _manifest_path(folder, partition)
    if not path.is_file():
        return None
    found = json.loads(path.read_text(encoding="utf-8"))
    return found if isinstance(found, dict) else None


class PrivateStoreChanged(PrivateRefused):
    """A partition's bytes no longer match the sha256 its own manifest records."""

    def __init__(self, message: str) -> None:
        super().__init__("store_changed", message)


@dataclass(frozen=True)
class Partitions:
    """What a dbt build may read of one source's local private store: each partition read in full, with the sha256
    of its bytes and its row count, and the partitions left out (a sample, no manifest, or another kind than the
    store holds). `other_kind` names those of the last group, so a warning can say why."""

    read: list[dict[str, Any]]  # {"file": "<partition>.jsonl", "sha256": ..., "rows": ...}, in file order
    left_out: list[str]
    other_kind: list[str] = field(default_factory=list)  # also in left_out

    @property
    def version(self) -> str:
        """The store's version as a build reads it: 'private-' and a digest of the sha256 of every partition read,
        in partition order. When every partition is complete it is the snapshot id the read path cites for the same
        store (query.py: 'private-' and PrivateRows.version); a partition left out gives another digest."""
        joined = "".join(str(p["sha256"]) for p in self.read)
        return "private-" + hashlib.sha256(joined.encode()).hexdigest()[:12]


def complete_partitions(lake: Path, source_id: str, *, kind: str) -> Partitions:
    """The partitions of one source's local private store that a dbt build reads: only those whose manifest says
    they were read in full and that hold `kind` (what the catalog declares the store holds, #768), each with the
    sha256 of its bytes. Raises PrivateStoreChanged when a complete partition's bytes don't match the sha256 its
    manifest records. Reads the local area only, never the hub.
    """
    if kind not in _KIND_WORDS:
        # Only a dbt build or a pin reaches this, never a question: a raw source or catalog entry gone wrong.
        raise ValueError(
            f"{source_id}: {kind!r} is not a kind of private store (records or rows), so nothing of it is read; "
            "regenerate the raw sources (make contracts)"
        )
    folder = area(lake, source_id)
    read: list[dict[str, Any]] = []
    left_out: list[str] = []
    other_kind: list[str] = []
    for path in sorted(folder.glob("*.jsonl")) if folder.is_dir() else []:
        partition = path.name.removesuffix(".jsonl")
        manifest = read_manifest(folder, partition)
        if manifest is None or manifest.get("complete") is not True:
            left_out.append(partition)
            continue
        if stored_kind(manifest) != kind:  # never pinned or built as the kind the store holds
            left_out.append(partition)
            other_kind.append(partition)
            continue
        sha = sha256_file(path)
        if not isinstance(manifest.get("sha256"), str):
            raise PrivateStoreChanged(
                f"{source_id}: the manifest of {path.name} in its private store records no sha256, so nothing of the "
                "source is read; write the partition again (its harvest writes the manifest with it)"
            )
        if manifest.get("sha256") != sha:
            raise PrivateStoreChanged(
                f"{source_id}: {path.name} in its private store no longer matches the sha256 its manifest records, "
                "so nothing of the source is read; restore it from the source's private hub dataset or harvest it "
                "again"
            )
        read.append({"file": path.name, "sha256": sha, "rows": manifest.get("rows")})
    return Partitions(read, left_out, other_kind)


# Why a partition is left out of a read (_records_kept, _rows_kept), in plain words for the answer's notes.
SAVED_EARLIER: Final = "it was saved before the registry changed how it reads these tables"
Keep = Callable[
    [str, "dict[str, Any] | None", str], "str | None"
]  # (partition, manifest, sha256 of the bytes)


def _read_folder(
    folder: Path, keep: Keep | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str]]]:
    """Every partition's rows and its manifest (a partition with none gets one that isn't complete). The sha256
    is always that of the bytes read, whatever the manifest says. With `keep`, a partition it gives a reason for is
    left out, and returned with that reason."""
    rows: list[dict[str, Any]] = []
    manifests: list[dict[str, Any]] = []
    skipped: list[tuple[str, str]] = []
    for partition, body, digest, found in _partitions(folder):
        if keep is not None and (why := keep(partition, found, digest)) is not None:
            skipped.append((partition, why))
            continue
        rows += _records(body)
        m = found or {"partition": partition, "complete": False}
        manifests.append({**m, "sha256": digest})
    return rows, manifests, skipped


def stored_kind(manifest: Mapping[str, Any]) -> str:
    """What a partition holds, by its manifest: the kind its writer recorded ("records" or "rows", #768), else, for a
    manifest written before writers recorded it, "records" when it names the pages it was read from (only
    write_records does) and "rows" otherwise. Existing partitions are never rewritten to add it."""
    kind = manifest.get("store")
    if isinstance(kind, str):
        return kind
    return "records" if "pages" in manifest else "rows"


_KIND_WORDS: Final = {
    "records": "the publisher's records as sent",
    "rows": "rows by contract column",
}


def _not_this_kind(ds: Dataset, manifest: Mapping[str, Any]) -> str | None:
    """Why a partition is left out because it holds another kind than the catalog declares, or None."""
    kind = stored_kind(manifest)
    if kind == ds.entry.private_store:
        return None
    held = _KIND_WORDS.get(kind, f"an unknown kind ({kind!r})")
    return f"stored as {held}, while this source's store holds {_KIND_WORDS[str(ds.entry.private_store)]}"


def _rows_kept(ds: Dataset) -> Keep:
    """For a store of rows (write_rows): leave out a partition whose manifest says it holds the publisher's records,
    so a store whose declared kind changed is never read as the other kind (#768). A partition without a manifest is
    read as before."""

    def keep(partition: str, manifest: dict[str, Any] | None, digest: str) -> str | None:
        return None if manifest is None else _not_this_kind(ds, manifest)

    return keep


def _rules_in_use(entry: CatalogEntry) -> dict[str, Any]:
    """The word rules that select a source's served rows. Refused (ResearchTagsError) when they can't be read, or
    lack a tag the entry asks for: they may be another root's than the ones the entry was checked against, and a
    missing tag would silently serve nothing."""
    tables = research_tags.tables()
    if unknown := sorted(set(entry.infection_tags or []) - set(tables["CONDITION_RULES"])):
        raise research_tags.ResearchTagsError(
            f"{research_tags.CONFIG_PATH.as_posix()} has no condition tag {', '.join(map(repr, unknown))}, which "
            f"{entry.id}'s infection_tags names"
        )
    return tables


def selection_digest(entry: CatalogEntry) -> str | None:
    """A digest of what decides which stored rows are served and how they are tagged: the entry's infection_tags and
    the word rules in use. None for a source served whole."""
    if entry.infection_tags is None:
        return None
    t = _rules_in_use(entry)
    what = [
        sorted(entry.infection_tags),
        t["CONDITION_RULES"],
        t["DESIGN_RULES"],
        t["DATA_SOURCE_RULES"],
        t["GEOGRAPHY_RULES"],
        sorted(t["_CASE_SENSITIVE_PLACES"]),
    ]
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()


def selected_version(version: str, selection: str | None) -> str:
    """A store's version as answers cite it: the stored bytes' digest, mixed with the selection's where one is made,
    so two different selections of the same bytes never share a version (hard rule 8)."""
    if selection is None:
        return version
    return hashlib.sha256(f"{version}:{selection}".encode()).hexdigest()[:12]


def served_rows(entry: CatalogEntry, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The stored rows of a source that are served: all of them, unless its catalog entry names infection_tags; then
    only the abstracts that carry one (hard rule 11). Every reader of a store of rows goes through here (read_rows,
    and dbt_raw for the private-tier models); the harvest and the publish leak check read the store whole.

    The tags are worked out again from each row's title and text, by today's word rules, not taken from the tag
    columns stored at harvest: a rule added since reaches the abstracts already held without a new harvest, and a
    rule tightened since stops serving what it no longer matches. The served row carries those tags, so what an
    answer shows is why the row is there. The stored files are never changed. Only the wanted rules are run on a row
    that is left out, and the call's deadline is checked on every row."""
    if entry.infection_tags is None:
        return rows
    conditions = _rules_in_use(entry)["CONDITION_RULES"]
    wanted = {tag: conditions[tag] for tag in entry.infection_tags}
    text = entry.research_columns.text if entry.research_columns else ""
    out = []
    for r in rows:
        deadline.check()
        title, body = str(r.get("title") or ""), str(r.get(text) or "")
        if research_tags.tags(wanted, research_tags.words_read(title, body)):
            out.append({**r, **research_tags.tag_record(title, body)})
    return out


def held_rows(lake: Path, ds: Dataset) -> list[dict[str, Any]]:
    """Every row of the source held on this machine, in its local area and in its hub cache, read as files: nothing
    is downloaded and the hub cache's freshness is not touched (for export-public's leak check, publish.py)."""
    require_private(ds)
    rows: list[dict[str, Any]] = []
    for folder in (area(lake, ds.id), hub_cache(lake, ds.id)):
        if folder.is_dir():
            rows += _read_folder(folder)[0]
    return rows


def _records_kept(ds: Dataset) -> Keep:
    """For a store of records (write_records): keep a partition only when its manifest is there, describes these
    exact bytes (its pages are the answer's provenance, hard rule 8), was written under a contract text the installed
    one reads (hub.stored_contract_compatible: the same version, or every change since is metadata, ADR 0026; a
    raw-layer change is a re-pull, hard rule 15), and names a partition the catalog declares. Anything else is
    not held, so its place is read live or named as missing, never answered from a copy that may not be what it says."""
    from health_data_registry.hub import stored_contract_compatible
    from health_data_registry.private_fill import parts

    declared = {p.name for p in parts(ds)}

    def keep(partition: str, manifest: dict[str, Any] | None, digest: str) -> str | None:
        if partition not in declared:
            return "a partition the catalog no longer declares"
        if manifest is None:
            return "stored without its manifest"
        if (other := _not_this_kind(ds, manifest)) is not None:
            return other
        if manifest.get("sha256") != digest:
            return "its rows don't match the manifest that names its pages"
        sha = manifest.get("contract_sha256")
        if not stored_contract_compatible(
            ds, str(manifest.get("contract_version")), sha if isinstance(sha, str) else None
        ):
            return SAVED_EARLIER
        return None

    return keep


def unread_partitions(lake: Path, ds: Dataset) -> list[str]:
    """The declared partitions of a store of records that the server would not answer from as this machine holds it:
    not stored, or left out by the same rule an answer reads by (_records_kept)."""
    from health_data_registry.private_fill import parts

    if ds.entry.history is not None:  # dated reads, not one partition per declared part
        reads, _, _ = history_reads(area(lake, ds.id), ds)
        return [] if reads else [p.name for p in parts(ds)]
    _, manifests, _ = _read_folder(area(lake, ds.id), _records_kept(ds))
    read = {str(m.get("partition")) for m in manifests}
    return [p.name for p in parts(ds) if p.name not in read]


def require_private_repo(repo_id: str, api: Any) -> str | None:
    """Refuse a hub dataset that isn't private; return the commit it is at now, so a read can be pinned to it."""
    info = api.repo_info(repo_id, repo_type="dataset")
    if getattr(info, "private", None) is not True:
        raise PrivateRefused(
            "hub_not_private",
            f"{repo_id} is not a private dataset, so nothing is read from it; make it private on the hub first",
        )
    sha = getattr(info, "sha", None)
    return str(sha) if sha else None


def _hf_download(repo_id: str, token: str, local_dir: Path) -> str | None:
    return download_private(repo_id, token, local_dir, ["*.jsonl", f"*{MANIFEST_SUFFIX}"])


def download_private(repo_id: str, token: str, local_dir: Path, patterns: list[str]) -> str | None:
    """The files matching `patterns` of a dataset that must be private, at the commit returned."""
    from huggingface_hub import HfApi, snapshot_download

    revision = require_private_repo(repo_id, HfApi(token=token))
    snapshot_download(
        repo_id,
        repo_type="dataset",
        token=token,
        local_dir=str(local_dir),
        revision=revision,
        allow_patterns=patterns,
    )
    return revision


_hub_read_at: dict[str, float] = {}
_hub_revision: dict[str, str | None] = {}


def _swap_in(lake: Path, ds: Dataset, repo: str, token: str, downloader: Downloader) -> None:
    """Download into a fresh folder and swap it in whole, so a file removed upstream is gone here too."""
    _hub_revision[repo] = swap_in(hub_cache(lake, ds.id), private_root(lake), repo, token, downloader)


def _remove_dir_logged(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError as e:
        logging.getLogger(__name__).warning("private: could not remove %s: %s", path, e)


def _replace_dir(fresh: Path, cache: Path) -> None:
    old = cache.with_name(f".{cache.name}.old")
    if old.exists() and cache.exists():
        shutil.rmtree(old)
    moved_old = cache.exists()
    if moved_old:
        cache.rename(old)
    try:
        fresh.rename(cache)
    except BaseException:
        if moved_old and old.exists() and not cache.exists():
            old.rename(cache)
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    if moved_old and old.exists():
        _remove_dir_logged(old)


# Held only for local work (renames, and reading a cache's files), never across a download, so a wait for it is short.
_swap_lock = threading.Lock()
_downloading: set[Path] = set()  # fresh folders a download in this process is still writing


def swap_in(cache: Path, owner_only_from: Path, repo: str, token: str, downloader: Downloader) -> str | None:
    """Download a private hub dataset into a fresh folder beside `cache` and swap it in whole, so a file removed
    upstream is gone here too. Every folder from `owner_only_from` down to `cache`, and every file downloaded, is
    readable by its owner only. Returns the revision read. Each download has a fresh folder of its own, so two at
    once never share one and neither waits for the other."""
    for folder in reversed([cache.parent, *cache.parent.parents]):
        if folder == owner_only_from or owner_only_from in folder.parents:
            _private_dir(folder)
    old = cache.with_name(f".{cache.name}.old")
    with _swap_lock:
        if not cache.exists() and old.exists():
            old.rename(cache)
        for left in cache.parent.glob(f".{cache.name}.new*"):  # a download that was stopped part-way
            if left not in _downloading:
                shutil.rmtree(left)
        fresh = Path(tempfile.mkdtemp(prefix=f".{cache.name}.new-", dir=cache.parent))
        _downloading.add(fresh)
    try:
        revision = downloader(repo, token, fresh)
        for f in fresh.rglob("*"):
            f.chmod(0o700 if f.is_dir() else 0o600)
        with _swap_lock:
            _replace_dir(fresh, cache)
    except BaseException:
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    finally:
        _downloading.discard(fresh)
    return revision


# HTTP statuses at which the hub refuses the token itself (wrong, expired, or without permission). huggingface_hub
# also answers a dataset that doesn't exist, or that this token can't see, with a 401 or a 404: it raises
# RepositoryNotFoundError for both (the hub hides a private dataset's existence), and DisabledRepoError for a
# disabled one. Those are not a token the hub refused, and stay "not reached" (#769).
TOKEN_REFUSED_STATUS: Final = frozenset({401, 403})


def _causes(error: BaseException | None) -> list[BaseException]:
    """The error and the errors it was raised from or while handling, as Python shows them: an explicit cause, else
    the context unless `raise ... from None` suppressed it. A cycle ends the walk."""
    out: list[BaseException] = []
    e = error
    while e is not None and all(e is not seen for seen in out):
        out.append(e)
        e = e.__cause__ if e.__cause__ is not None else (None if e.__suppress_context__ else e.__context__)
    return out


def _token_refused(error: BaseException | None) -> bool:
    """Did the hub refuse this server's token? A huggingface_hub HTTP error carrying a 401 or 403 that the library
    did not classify as a dataset not found (or not visible) or disabled."""
    from huggingface_hub.errors import DisabledRepoError, RepositoryNotFoundError

    for e in _causes(error):
        if isinstance(e, RepositoryNotFoundError | DisabledRepoError):
            return False
        if getattr(getattr(e, "response", None), "status_code", None) in TOKEN_REFUSED_STATUS:
            return True
    return False


# A refused token, kept for HUB_TTL_S so each question doesn't send the same bad token to the hub again. Keyed by the
# dataset and a digest of the token (never the token), so a renewed token is tried at once.
_hub_refused: dict[tuple[str, str], tuple[float, PrivateRefused]] = {}


def _rows_in(folder: Path, ds: Dataset, origin: str, revision: str | None = None) -> PrivateRows:
    """One folder's rows as an answer reads them: for a source with `history`, what its dated reads serve."""
    if ds.entry.history is None:
        keep = _records_kept(ds) if ds.entry.models_in_memory else _rows_kept(ds)
        rows, manifests, skipped = _read_folder(folder, keep)
        return PrivateRows(
            served_rows(ds.entry, rows),
            origin,
            manifests,
            revision,
            skipped,
            selection=selection_digest(ds.entry),
        )
    reads, manifests, skipped = history_reads(folder, ds)
    served = history.serve(ds.entry.history, reads)
    linked = history.of_report_files(ds.entry)
    said = history.notes(
        ds.entry.history,
        reads,
        served,
        publisher=ds.entry.publisher,
        what="report files" if linked else "dashboard",
    )
    late = history.overdue(ds.entry.history, reads, datetime.now(UTC).date())
    unread = _unread_files(manifests) if linked else ()
    if unread:
        said.append(
            f"The latest read of {ds.entry.publisher}'s report files has no figures from these: "
            f"{', '.join(unread)}. Figures shown here for them, if any, are from an earlier read; the current ones "
            f"are on {ds.entry.source.landing_url}."
        )
    return PrivateRows(
        served.rows,
        origin,
        manifests,
        revision,
        skipped,
        history_notes=said,
        unread_files=unread,
        overdue=late,
    )


def _unread_files(manifests: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """The link texts of the files the newest dated read couldn't read."""
    if not manifests:
        return ()
    newest = max(manifests, key=lambda m: str(m["partition"]))
    return tuple(str(u).split(": ")[0] for u in newest.get("unread") or ())


def _usable(ds: Dataset, got: PrivateRows | None) -> PrivateRows | None:
    """What was read, or None for a source with `history` whose every stored read was left out (or holds nothing):
    an empty answer would read as no cases, so the store counts as not there."""
    if got is None or ds.entry.history is None or got.rows:
        return got
    if got.skipped:
        _log.warning("no stored read of %s can be used (%d left out)", ds.id, len(got.skipped))
    return None


def _hub_store(lake: Path, ds: Dataset) -> tuple[str, str, Path] | None:
    """A source's hub dataset, the token that reads it and the local cache of it; None with no dataset to read."""
    repo = hf_repo(ds.id)
    token = os.environ.get(HF_TOKEN_ENV, "").strip()
    return None if repo is None or not token else (repo, token, hub_cache(lake, ds.id))


def read_summary(lake: Path, ds: Dataset) -> PrivateRows | None:
    """What a source's private store holds, from its partition manifests alone: no rows, and nothing of the store is
    downloaded but those manifests (for a listing of many sources). The partitions counted are the ones a read would
    keep, so the version is the read's own; a read's own download is used while it is current, so a listing and an
    answer name the same copy. None when there is no store to be had."""
    require_private(ds)
    folder = area(lake, ds.id)
    if folder.is_dir() and any(folder.glob(f"*{MANIFEST_SUFFIX}")):
        return _manifests_in(folder, ds)
    if (hub := _hub_store(lake, ds)) is None:
        return None
    repo, token, cache = hub
    held = cache.is_dir() and any(cache.glob(f"*{MANIFEST_SUFFIX}"))
    if held and time.monotonic() - _hub_read_at.get(repo, -HUB_TTL_S) < HUB_TTL_S:
        return _manifests_in(cache, ds, _hub_revision.get(repo))
    try:
        with tempfile.TemporaryDirectory() as tmp:  # owner-only, and gone when read
            revision = download_private(repo, token, Path(tmp), [f"*{MANIFEST_SUFFIX}"])
            return _manifests_in(Path(tmp), ds, revision)
    except PrivateRefused:
        raise
    except Exception:
        if not held:
            raise
        return _manifests_in(cache, ds, _hub_revision.get(repo))  # an earlier download is better than none


def _history_kept(ds: Dataset, partition: str, found: dict[str, Any] | None, digest: str) -> str | None:
    return "stored without its manifest" if found is None else _history_left_out(ds, found, digest)


def _manifests_in(folder: Path, ds: Dataset, revision: str | None = None) -> PrivateRows | None:
    keep: Keep
    if ds.entry.history is None:
        keep = _records_kept(ds) if ds.entry.models_in_memory else _rows_kept(ds)
    else:
        keep = functools.partial(_history_kept, ds)
    kept = []
    skipped = []
    for path in sorted(
        folder.glob(f"*{MANIFEST_SUFFIX}"), key=lambda p: f"{p.name.removesuffix(MANIFEST_SUFFIX)}.jsonl"
    ):
        partition = path.name.removesuffix(MANIFEST_SUFFIX)
        found = read_manifest(folder, partition)
        if found is None:
            continue
        if (why := keep(partition, found, str(found.get("sha256")))) is None:
            kept.append(found)
        else:
            skipped.append((partition, why))
    if not kept:
        return None
    return PrivateRows([], "hub", kept, revision, selection=selection_digest(ds.entry), skipped=skipped)


def read_rows(lake: Path, ds: Dataset, *, downloader: Downloader | None = None) -> PrivateRows | None:
    """The source's private rows: local area first, then its private hub dataset; None when neither exists.

    A hub dataset that isn't private is refused (PrivateRefused), never read.
    """
    require_private(ds)
    local = area(lake, ds.id)
    if local.is_dir() and any(local.glob("*.jsonl")):
        return _usable(ds, _rows_in(local, ds, "local"))
    if (hub := _hub_store(lake, ds)) is None:
        return None
    repo, token, cache = hub
    refused_key = (repo, hashlib.sha256(token.encode()).hexdigest())
    if (held := _hub_refused.get(refused_key)) is not None and time.monotonic() - held[0] < HUB_TTL_S:
        raise held[1]
    fresh = time.monotonic() - _hub_read_at.get(repo, -HUB_TTL_S) < HUB_TTL_S
    if not (fresh and cache.is_dir()):
        try:
            _swap_in(lake, ds, repo, token, downloader or _hf_download)
        except PrivateRefused:
            raise
        except Exception:  # noqa: BLE001 - gone, unreachable or not yet created: fall back to live links
            if _token_refused(sys.exc_info()[1]):
                # A wrong or expired token isn't "not reachable": answered as such, every question would quietly
                # read the publisher instead of the store, and no one would hear of it (#769).
                refusal = PrivateRefused(
                    "hub_token_refused",
                    f"the private hub dataset {repo} refused this server's read token, so nothing was read from it; "
                    f"the maintainer needs to renew or fix {HF_TOKEN_ENV}",
                )
                _hub_refused[refused_key] = (time.monotonic(), refusal)
                raise refusal from sys.exc_info()[1]
            # Not created yet, under another owner, or not visible to this token: the hub can't tell these apart,
            # so the store isn't reached and a question may be read live; the warning keeps it from passing unseen.
            _log.warning(
                "the private hub dataset %s couldn't be read: not created, not visible to the read token, or the hub "
                "not reached",
                repo,
            )
            return None
        _hub_read_at[repo] = time.monotonic()
    with _swap_lock:  # never read between a swap's two renames
        got = _usable(ds, _rows_in(cache, ds, "hub", _hub_revision.get(repo)) if cache.is_dir() else None)
    return None if got is None or _holds_nothing(ds, got) else got


def _holds_nothing(ds: Dataset, got: PrivateRows) -> bool:
    """Whether a hub copy gave nothing at all. A store served by infection tag whose partitions were read but hold
    nothing served is reached, not missing."""
    if ds.entry.infection_tags is not None and got.manifests:
        return False
    return not got.rows and not got.skipped


def reached_and_empty(lake: Path, ds: Dataset) -> bool:
    """Whether the source's hub dataset was read and holds no partition: the store is reachable and nothing has been
    stored in it yet, which is not the same as a store that can't be reached."""
    repo = hf_repo(ds.id)
    if repo is None or repo not in _hub_read_at:
        return False
    with _swap_lock:
        return not any(hub_cache(lake, ds.id).glob("*.jsonl"))


# What the start-up check found for one private store's hub dataset (#812): a state, never a token or a reply.
HubState = Literal[
    "visible", "not_visible", "disabled", "not_private", "token_refused", "not_reached", "not_configured"
]


# What a question about a store in each state gets, for the start-up line and docs/dev/hosting.md.
REFUSED_STATES: Final = frozenset(
    {"token_refused", "not_private"}
)  # every question is refused; nothing is read


def _within(fn: Callable[[], Any], timeout_s: float) -> Any:
    """`fn()`, or TimeoutError once `timeout_s` passes: huggingface_hub's own client waits for ever (timeout=None),
    and a hub that takes the connection and never answers must not hold the check. The call is left to finish on
    its own daemon thread."""
    out: list[tuple[bool, Any]] = []

    def run() -> None:
        try:
            out.append((True, fn()))
        except Exception as e:
            out.append((False, e))

    worker = threading.Thread(target=run, daemon=True, name="private-store-check")
    worker.start()
    worker.join(timeout_s)
    if not out:
        raise TimeoutError(f"the hub did not answer within {timeout_s:g} s")
    ok, value = out[0]
    if not ok:
        raise value
    return value


def _repo_state(api: Any, repo: str, timeout_s: float) -> HubState:
    from huggingface_hub.errors import DisabledRepoError, RepositoryNotFoundError

    try:
        _within(lambda: require_private_repo(repo, api), timeout_s)
    except PrivateRefused:
        return "not_private"
    except RepositoryNotFoundError:
        return "not_visible"  # not created yet, or not visible to this token: the hub answers both alike
    except DisabledRepoError:
        return "disabled"
    except Exception as e:
        return "token_refused" if _token_refused(e) else "not_reached"
    return "visible"


def hub_visibility(source_ids: Iterable[str], *, timeout_s: float, api: Any = None) -> dict[str, HubState]:
    """Can this server's read token see each private store's hub dataset? Checked once, at start-up (#812).

    On a question, a dataset the token can't see looks exactly like one not created yet (the hub hides a private
    dataset's existence), so `read_rows` only warns. This check says it once, per source, so the maintainer can fix
    the setup. It reports and never blocks; nothing is read or downloaded, and each hub call is cut off after
    `timeout_s`. "not_configured" when the owner or the token is missing (or the owner isn't a valid name); empty
    only when there is no source to check.
    """
    ids = sorted(source_ids)
    if not ids:
        return {}
    token = os.environ.get(HF_TOKEN_ENV, "").strip()
    try:
        repos = {i: hf_repo(i) for i in ids}
    except naming.BadName:
        return dict.fromkeys(ids, "not_configured")
    if not token or None in repos.values():
        return dict.fromkeys(ids, "not_configured")
    if api is None:
        from huggingface_hub import HfApi

        api = HfApi(token=token)
    try:
        _within(
            api.whoami, timeout_s
        )  # a refused token is told apart here: repo_info answers it as not found
    except Exception as e:
        if _token_refused(e):
            return dict.fromkeys(ids, "token_refused")
        # Anything else (a 429 from whoami's strict rate limit, a hub not reached) says nothing about the datasets,
        # so each is still asked.
    return {i: _repo_state(api, repo, timeout_s) for i, repo in repos.items() if repo is not None}


def contract_terms(ds: Dataset) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in ds.contract.raw.get("customProperties") or []:
        if isinstance(item, Mapping) and "property" in item:
            out[str(item["property"])] = item.get("value")
    return out


# How notes() carries each catalog caveat; query._caveats_not_in_notes reads it back so a caveat is printed once.
CAVEAT_NOTE: Final = "Note: "


def notes(ds: Dataset) -> list[str]:
    """What every answer from a private-tier source carries: attribution, licence, footnotes, suppression, citation."""
    terms = contract_terms(ds)
    e = ds.entry
    lines = []
    if terms.get("attribution"):
        lines.append(str(terms["attribution"]))
    licence = f"Licence: {e.licence.id} ({e.licence.terms_url})"
    if terms.get("licenceNote"):
        licence += f": {terms['licenceNote']}"
    lines.append(licence)
    lines += [f"{CAVEAT_NOTE}{c}" for c in e.caveats]  # a condition's own caveats come with its answers only
    lines.append(
        "Suppression: "
        + (
            str(terms["suppression"])
            if terms.get("suppression")
            else "the publisher declares none for this source."
        )
    )
    lines.append(f"How to cite: {e.citation}")
    return lines


# ------------------------------------------------------------------------------------------------ purge


def _purge_kept(api: Any, source_id: str, owner: str | None) -> list[str]:
    """Delete a live source's folder of the shared saved-tables dataset (kept_live), and squash the dataset's
    history so the files are gone for good."""
    shared = hf_repo("saved_live_tables", owner)
    if (
        shared is None
        or not hasattr(api, "list_repo_files")
        or not api.repo_exists(shared, repo_type="dataset")
    ):
        return []
    if not any(f.startswith(f"{source_id}/") for f in api.list_repo_files(shared, repo_type="dataset")):
        return []
    api.delete_folder(path_in_repo=source_id, repo_id=shared, repo_type="dataset")
    api.super_squash_history(shared, repo_type="dataset")
    return [f"deleted {source_id}'s saved tables from {shared}, and its history"]


def purge(lake: Path, source_id: str, *, api: Any = None, owner: str | None = None) -> list[str]:
    """Delete every private copy of one source: its local area, its hub cache and its private hub dataset.

    The hub dataset is deleted only when an owner is configured and a write token is in HF_TOKEN (or ``api``
    is passed). Returns one plain line per thing deleted or skipped.
    """
    done: list[str] = []
    hub = hub_cache(lake, source_id)
    for folder, what in (
        (area(lake, source_id), "local private area"),
        (built_folder(lake, source_id), "server's built copy"),
        (hub, "hub cache"),
        (hub.with_name(f".{hub.name}.old"), "previous hub cache"),
        *((left, "staging hub cache") for left in hub.parent.glob(f".{hub.name}.new*")),
    ):
        if folder.exists():
            shutil.rmtree(folder)
            done.append(f"deleted the {what} {folder}")
    repo = hf_repo(source_id, owner)
    if repo is not None and api is None and os.environ.get("HF_TOKEN"):
        from huggingface_hub import HfApi

        api = HfApi(token=os.environ["HF_TOKEN"])
    done += _purge_kept(api, source_id, owner)
    if repo is not None:
        if api is None and os.environ.get("HF_TOKEN"):
            from huggingface_hub import HfApi

            api = HfApi(token=os.environ["HF_TOKEN"])
        if api is not None:
            api.delete_repo(repo, repo_type="dataset", missing_ok=True)
            done.append(f"deleted the private hub dataset {repo}")
        else:
            done.append(
                f"the private hub dataset {repo} was not deleted: set HF_TOKEN to a write token and rerun"
            )
    _hub_read_at.pop(repo or "", None)
    return done or [f"{source_id} had no private copy on this computer"]


# ------------------------------------------------------------------------------------------------ the leak check's copy


class _NotCopied(RuntimeError):
    """Why one text store wasn't copied, in words that are safe to print."""


def _fetch_text_store(
    lake: Path, ds: Dataset, token: str, wait_s: float, downloader: Downloader
) -> str | None:
    """Copy one text store into the hub cache; why its text isn't held, or None. The reason never repeats an
    error's message, which can name the dataset."""

    def fetch() -> None:
        repo = str(hf_repo(ds.id, naming.private_owner()))
        swap_in(hub_cache(lake, ds.id), private_root(lake), repo, token, downloader)

    if not token:
        return "there is no Hugging Face token"
    try:
        _within(fetch, wait_s)
    except PrivateRefused:  # require_private_repo's
        return "it is not a private dataset"
    except Exception as e:  # huggingface_hub's and httpx's errors: only the type is kept
        raise _NotCopied(f"it couldn't be read ({type(e).__name__})") from e
    try:
        return None if held_rows(lake, ds) else "it holds no rows"
    except (OSError, ValueError) as e:
        return f"its copy can't be read ({type(e).__name__})"


def main(
    argv: Sequence[str] | None = None,
    *,
    registry: Registry | None = None,
    downloader: Downloader = _hf_download,
) -> int:
    """Copy every text store, saying which can't be read, then count the staged release's possible matches, never
    printing text. Always 0: neither a match nor an unreadable store stops a release. Nothing on the hub changes."""
    from huggingface_hub.utils import logging as hub_logging

    from health_data_registry.publish import private_text_matches  # publish reads this module's stores

    parser = argparse.ArgumentParser(prog="python -m health_data_registry.private", description=main.__doc__)
    parser.add_argument("--lake", type=Path, required=True)
    parser.add_argument("--release", type=Path, required=True, help="the staged release to search")
    parser.add_argument("--wait-s", type=float, required=True, help="the longest to wait for one store")
    args = parser.parse_args(argv)
    hub_logging.set_verbosity(
        logging.CRITICAL
    )  # its warnings carry the request's URL, which names the dataset
    token = os.environ.get("HF_TOKEN", "").strip()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        registry = registry if registry is not None else load_registry()
        for ds in registry:
            if text_column(ds) is None:
                continue
            try:
                why = _fetch_text_store(args.lake, ds, token, args.wait_s, downloader)
            except _NotCopied as e:
                why = str(e)
            if why:
                print(
                    f"::warning::The private text report does not cover {ds.id}: {why}. The release is checked "
                    "only for links into the private area there."
                )
            else:
                print(f"{ds.id}: its text is held for the release's private text report.")
    matches = private_text_matches(registry, args.lake, args.release)
    for (name, source), count in sorted(matches.items()):
        print(f"::warning::{name}: {count} value(s) may hold text from {source}. Nothing was stopped.")
    print(f"{len(matches)} possible match(es) between a release file and a private text store.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
