"""Saved tables of sources read live (the maintainer's decisions of 25 Dec 2026; ADR 0009's note).

A source read live keeps no raw response, raw record or staging row. A scheduled job (`health-data-registry ingest
<source>`, keep-live.yml) reads it as often as its catalog says it changes and saves its intermediate and mart
tables, which are this registry's own, in one private dataset with a folder per source: one folder per copy, never
rewritten, with the pages it was read from, the sha256 of their bytes (the bytes are not kept), the contract version
and the data checks. They are never public: the licence's terms still hold.

The server only reads. A question is answered from the newest saved mart the current contract and models can read,
as from any stored source, and says when it was read and what period it runs through. Copies are never rewritten, so
the next release's copies are saved beside the served ones before the server switches (deploy-space.yml). Without a
usable copy the hosted server says the figures aren't loaded yet; a local install reads the publisher.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

import duckdb

from health_data_registry import deadline, geo, naming, private
from health_data_registry.adapters.errors import LiveReadTooLarge
from health_data_registry.fetch import FetchRefused
from health_data_registry.hub import contract_compatible
from health_data_registry.ingest import PAGE_RECORDS, PAGE_UPLOADS, STORE_FILES, _say, _say_if_stopped
from health_data_registry.live import (
    LiveTable,
    Scope,
    ask_by,
    fetch_live,
    live_provenance,
    load_live,
    models_for,
)
from health_data_registry.page_pictures import PageKeeper
from health_data_registry.quality import expected_ids, unchecked_message
from health_data_registry.registry import Dataset, Registry, load_yaml
from health_data_registry.store import Manifest

MANIFEST: Final = f"copy{private.MANIFEST_SUFFIX}"
# When the source was last read, beside its copies: a read that found the same figures adds no copy.
CHECKED: Final = f"checked{private.MANIFEST_SUFFIX}"
# Beside the copies, written by every run of the scheduled job: the newest copy of each contract text and compiled
# models, which is all the server can ever answer from. A listing and an answer both pick from it.
INDEX: Final = f"index{private.MANIFEST_SUFFIX}"
_INDEXED: Final = (
    "content_sha256", "retrieved_at", "source_urls", "raw_sha256", "contract_version", "contract_sha256",
    "models_sha256", "mart",
)  # fmt: skip
# How far back the server looks in a folder that has no index yet (hard rule 16).
CONFIG: Final = Path("control_plane/saved_copies.yaml")
DATASET: Final = "saved_live_tables"  # its private dataset's name, as a source's is (naming.private_dataset)
# The days each of the catalog's `refresh` words means: how old the last read may be before the next one is due.
CADENCE_DAYS: Final = {"daily": 1, "weekly": 7, "monthly": 28, "quarterly": 91, "annual": 365, "irregular": 7}
# Columns that differ between two reads of the same figures, so they are left out when copies are compared.
_READ_COLUMNS: Final = frozenset(
    {"snapshot_id", "raw_sha256", "_snapshot_id", "_raw_sha256", "document_retrieved_at"}
)
# A column type as DuckDB's DESCRIBE writes it; anything else in a manifest is never put into SQL.
_TYPE: Final = re.compile(r"(?:VARCHAR|BIGINT|INTEGER|HUGEINT|DOUBLE|BOOLEAN|DATE|TIMESTAMP(?: WITH TIME ZONE)?|DECIMAL\(\d+,\d+\))(?:\[\])?")  # fmt: skip
# A text column's first and last by letter mean nothing, so it gives no period (as Engine.row_profile).
_PERIOD_TYPES: Final = ("BIGINT", "INTEGER", "HUGEINT", "DATE", "TIMESTAMP")
HUB_CAP_S: Final = 20.0  # the most one question waits for the private dataset
HUB_RETRY_S: Final = 300.0  # how long a failed hub read is remembered, so each question doesn't try again

_log = logging.getLogger(__name__)
_hub_read_at: dict[str, float] = {}
_hub_failed_at: dict[str, float] = {}
# One download of a source at a time, checked against the last one, and no source waits for another's.
_hub_locks: dict[str, threading.Lock] = {}


class NotKept(ValueError):
    """A read that isn't saved, or a saved copy that isn't used, in plain words."""


@dataclass(frozen=True)
class SavedCopy:
    folder: Path
    manifest: dict[str, Any]


def require_live(ds: Dataset) -> None:
    if ds.entry.tier != "live" or ds.entry.licence.redistribution:
        raise NotKept(f"{ds.id} is not read live, so no tables of it are saved this way")


def full_scope(ds: Dataset) -> Scope | None:
    """Every page of a source: for one asked by place, every US state and territory."""
    if (narrow := ask_by(ds)) is None:
        return None
    return {narrow.place_field: frozenset(p.postal.lower() for p in geo.places() if p.level == "state")}


@functools.cache
def _fingerprint(contract_id: str, models: str) -> str:
    return hashlib.sha256(models.encode()).hexdigest()


def models_fingerprint(ds: Dataset) -> str:
    """The compiled models a copy was built with (their SQL and their mart's checks): a mart that has since changed
    its columns or its tests never reads an older copy, whether or not the source contract's version moved."""
    return _fingerprint(ds.id, json.dumps(models_for(ds), sort_keys=True, default=str))


def _mart_name(ds: Dataset) -> str:
    return str(models_for(ds)[-1]["name"])


def _text(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, default=str) + "\n" for r in rows)


def _table(con: duckdb.DuckDBPyConnection, name: str) -> tuple[list[list[str]], list[dict[str, Any]]]:
    columns = [[str(r[0]), str(r[1])] for r in con.execute(f'DESCRIBE "{name}"').fetchall()]
    found = con.table(name).order("ALL")
    return columns, [dict(zip(found.columns, row, strict=True)) for row in found.fetchall()]


def _digest(ds: Dataset, tables: Mapping[str, list[dict[str, Any]]]) -> str:
    """What makes two copies the same: the contract, the models and every row, without the read's own columns."""
    said = [ds.contract.version, models_fingerprint(ds)]
    for name in sorted(tables):
        rows = [{k: v for k, v in r.items() if k not in _READ_COLUMNS} for r in tables[name]]
        said.append(name + "\n" + "".join(sorted(_text(rows).splitlines(keepends=True))))
    return hashlib.sha256("\x00".join(said).encode()).hexdigest()


def save(lake: Path, ds: Dataset, table: LiveTable) -> str | None:
    """Save one read's intermediate and mart tables; the copy's name, or None when the newest copy already holds
    these rows. Refused (NotKept, or the load's own refusal) when a check did not run or the read is narrowed."""
    require_live(ds)
    if table.scope != full_scope(ds):
        raise NotKept(f"{ds.id}: a read of some places or years is never saved as the source's copy")
    tables: dict[str, list[dict[str, Any]]] = {}
    columns: dict[str, list[list[str]]] = {}
    con = duckdb.connect(":memory:")
    try:

        def keep(intermediate: str, mart: str) -> None:
            columns[intermediate], tables[intermediate] = _table(con, intermediate)
            columns[mart], tables[mart] = _table(con, ds.id)

        staged = load_live(con, ds, table.records, provenance=live_provenance(table.manifest), on_models=keep)
    finally:
        con.close()
    quality = staged.quality.as_dict()
    if why := unchecked_message(
        ds.id, quality, expected=expected_ids(ds.contract), publisher=ds.entry.publisher
    ):
        raise NotKept(why)
    if not tables[_mart_name(ds)]:  # an empty answer would hide the last good copy
        raise NotKept(f"{ds.id}: the read gave no rows, so it is not saved over the newest copy")
    digest = _digest(ds, tables)
    newest_held = _newest(private.kept_area(lake, ds.id), ds)
    if newest_held is not None and newest_held.manifest.get("content_sha256") == digest:
        return None
    m = table.manifest
    bodies = {name: _text(rows) for name, rows in tables.items()}
    name = f"{datetime.fromisoformat(m.retrieved_at):%Y%m%dt%H%M%Sz}-{digest[:12]}"
    manifest = {
        "dataset": ds.id,
        "content_sha256": digest,
        "retrieved_at": m.retrieved_at,
        "source_urls": m.source_urls,
        "raw_sha256": m.raw_sha256,
        "snapshot_id": m.snapshot_id,
        "contract_version": ds.contract.version,
        "contract_sha256": ds.contract_sha256,
        "models_sha256": models_fingerprint(ds),
        "semantic_version": ds.semantic.version,
        "licence": ds.entry.licence.id,
        "staging": staged.staging.as_dict(),
        "quality": quality,
        # The read's own notes (access-policy overrides) and the checks'; not the two that are about a live read.
        "notes": [*m.notes[2:], *staged.notes()],
        "layouts": m.layouts,
        "method": m.method,
        "mart": _mart_name(ds),
        "tables": {
            n: {
                "columns": columns[n],
                "rows": len(tables[n]),
                "sha256": hashlib.sha256(bodies[n].encode()).hexdigest(),
            }
            for n in bodies
        },
    }
    files = {f"{n}.jsonl": body for n, body in bodies.items()}
    files[MANIFEST] = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    private.write_kept(lake, ds.id, name, files)
    return name


def write_index(folder: Path) -> bool:
    """Write a source's index from the copy manifests in its kept folder; whether it changed."""
    newest_of: dict[tuple[Any, ...], dict[str, Any]] = {}
    for copy in sorted((p for p in folder.glob("[!.]*") if p.is_dir()), reverse=True):
        record = copy / MANIFEST
        if not record.is_file():
            continue
        m = json.loads(record.read_text(encoding="utf-8"))
        entry = {k: m.get(k) for k in _INDEXED}
        entry["copy"] = copy.name
        entry["tables"] = {m["mart"]: {k: m["tables"][m["mart"]][k] for k in ("rows", "sha256")}}
        key = tuple(m.get(k) for k in ("contract_version", "contract_sha256", "models_sha256", "mart"))
        newest_of.setdefault(key, entry)
    if not newest_of:
        return False
    body = json.dumps({"copies": list(newest_of.values())}, indent=2, sort_keys=True) + "\n"
    path = folder / INDEX
    if path.is_file() and path.read_text(encoding="utf-8") == body:
        return False
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    return True


def _indexed(ds: Dataset, path: Path) -> dict[str, Any] | None:
    """The newest copy an index names that the current contract and models read."""
    held = json.loads(path.read_text(encoding="utf-8"))["copies"]
    return next((e for e in sorted(held, key=lambda e: e["copy"], reverse=True) if readable(ds, e)), None)


def _newest_few(ds: Dataset, files: Sequence[str]) -> list[str]:
    """The copy manifests the server looks at where a source has no index yet, newest first: as many as the config
    says (all of them for a registry with no control plane)."""
    prefix = f"{ds.id}/{private.KEPT_DIR}/"
    found = sorted((f for f in files if f.startswith(prefix) and f.endswith(f"/{MANIFEST}")), reverse=True)
    config = None if ds.root is None else ds.root / CONFIG
    if config is None or not config.is_file():
        return found
    return found[: int(load_yaml(config.read_text(encoding="utf-8"))["newest_copies_without_index"])]


def _checked(lake: Path, ds: Dataset) -> dict[str, Any]:
    path = private.kept_area(lake, ds.id) / CHECKED
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _checked_on(lake: Path, ds: Dataset) -> date | None:
    """When the source was last read with these models: two releases' reads date themselves apart, so one never
    passes for the other's. A record from before they did has one date for all."""
    record = _checked(lake, ds)
    by_models = record.get("by_models")
    on = record.get("checked_on") if by_models is None else by_models.get(models_fingerprint(ds))
    return None if on is None else date.fromisoformat(on)


def is_due(lake: Path, ds: Dataset, today: date, max_age_days: int | None = None) -> bool:
    """Whether the source's next read is due: no copy the current contract reads, or the last read is as old as the
    catalog's `refresh` cadence, or as `max_age_days` where that is sooner (ingestion's live_copy_max_age_days)."""
    held = _newest(private.kept_area(lake, ds.id), ds)
    checked = _checked_on(lake, ds)
    if held is None or checked is None:
        return True
    days = CADENCE_DAYS[ds.entry.refresh]
    return (today - checked).days >= (days if max_age_days is None else min(days, max_age_days))


def read_and_save(lake: Path, ds: Dataset, get: Any) -> str | None:
    """One whole read of a live source through the server's own live path, saved (save), and dated."""
    require_live(ds)
    table = fetch_live(ds, get, scope=full_scope(ds))
    name = save(lake, ds, table)
    folder = private.kept_area(lake, ds.id)
    on = table.manifest.retrieved_at[:10]
    by_models = {**_checked(lake, ds).get("by_models", {}), models_fingerprint(ds): on}
    (folder / CHECKED).write_text(json.dumps({"checked_on": on, "by_models": by_models}) + "\n", "utf-8")
    (folder / CHECKED).chmod(0o600)
    write_index(folder)
    return name


def _newest(folder: Path, ds: Dataset) -> SavedCopy | None:
    """The newest copy in a source's kept folder (by name, which starts with the read's time) that the current
    contract and models read; a newer one saved for another release is passed over."""
    for copy in sorted((p for p in folder.glob("[!.]*") if p.is_dir()), reverse=True):
        record = copy / MANIFEST
        if record.is_file():
            manifest = json.loads(record.read_text(encoding="utf-8"))
            if readable(ds, manifest):
                return SavedCopy(copy, manifest)
    return None


def readable(ds: Dataset, manifest: Mapping[str, Any]) -> bool:
    """Whether the current contract and models read a copy: the contract as a hub release is judged
    (hub.contract_compatible, ADR 0026), and the same compiled models."""
    return (
        contract_compatible(ds, str(manifest.get("contract_version")), manifest.get("contract_sha256"))
        and manifest.get("models_sha256") == models_fingerprint(ds)
        and manifest.get("mart") == _mart_name(ds)
    )


def newest(lake: Path, ds: Dataset, *, downloader: private.Downloader | None = None) -> SavedCopy | None:
    """The newest saved copy the current contract can read: on this machine, else in the private dataset (with the
    server's read token). None when there is none; never an error. Any source that has one is read, whatever its
    tier."""
    local = private.kept_area(lake, ds.id)
    if any(local.glob(f"*/{MANIFEST}")):
        found = _newest(local, ds)
    else:
        found = _from_hub(lake, ds, downloader or _download(ds))
    if found is None or not _intact(found):
        return None
    return found


def _intact(copy: SavedCopy) -> bool:
    """Whether the copy's mart is there and holds the rows its manifest names."""
    path = copy.folder / f"{copy.manifest['mart']}.jsonl"
    held = copy.manifest["tables"][copy.manifest["mart"]]["sha256"]
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == held


def repo_name() -> str | None:
    """The one private dataset that holds every live source's saved tables, a folder per source."""
    return private.hf_repo(DATASET)


def _download(ds: Dataset) -> private.Downloader:
    """Only the copy to answer from: the one the index names (or, with no index yet, the newest of the last few that
    is readable), its manifest and mart. Never another copy's mart or an intermediate table."""

    def download(repo_id: str, token: str, local_dir: Path) -> str | None:
        from huggingface_hub import HfApi, snapshot_download

        api = HfApi(token=token)
        revision = private.require_private_repo(repo_id, api)
        prefix = f"{ds.id}/{private.KEPT_DIR}/"
        files = api.list_repo_files(repo_id, repo_type="dataset", revision=revision)

        def get(patterns: Sequence[str]) -> None:
            if patterns:
                snapshot_download(
                    repo_id,
                    repo_type="dataset",
                    token=token,
                    local_dir=str(local_dir),
                    revision=revision,
                    allow_patterns=list(patterns),
                )

        if f"{prefix}{INDEX}" in files:
            get([f"{prefix}{INDEX}"])
            entry = _indexed(ds, local_dir / prefix / INDEX)
            chosen = None if entry is None else f"{prefix}{entry['copy']}/{MANIFEST}"
        else:
            few = _newest_few(ds, files)
            get(few)
            chosen = next(
                (f for f in few if readable(ds, json.loads((local_dir / f).read_text(encoding="utf-8")))),
                None,
            )
        if chosen is not None:
            get([chosen, f"{chosen.removesuffix(MANIFEST)}{_mart_name(ds)}.jsonl"])
        return revision

    return download


def _from_hub(lake: Path, ds: Dataset, downloader: private.Downloader) -> SavedCopy | None:
    repo = repo_name()
    token = os.environ.get(private.HF_TOKEN_ENV, "").strip()
    if repo is None or not token:
        return None
    cache = private.hub_cache(lake, ds.id)

    def fetch() -> (
        None
    ):  # holds the lock itself: deadline.bounded may leave it running after the caller has gone
        with _hub_locks.setdefault(ds.id, threading.Lock()):
            private.swap_in(cache, private.private_root(lake), repo, token, downloader)
            _hub_read_at[ds.id] = time.monotonic()

    now = time.monotonic()
    fresh = now - _hub_read_at.get(ds.id, -private.HUB_TTL_S) < private.HUB_TTL_S
    failed = now - _hub_failed_at.get(ds.id, -HUB_RETRY_S) < HUB_RETRY_S
    if not (fresh and cache.is_dir()) and not failed:
        try:
            with deadline.call_deadline(HUB_CAP_S):
                deadline.bounded(fetch)
        except Exception as e:  # noqa: BLE001 - no copy to be had
            _hub_failed_at[ds.id] = time.monotonic()
            status = getattr(getattr(e, "response", None), "status_code", "")
            _log.warning(
                "the saved copy of %s couldn't be downloaded (%s %s)", ds.id, type(e).__name__, status
            )
    return _newest(cache / ds.id / private.KEPT_DIR, ds)


def forget() -> None:
    """Drop what is remembered of the private dataset (tests)."""
    _hub_read_at.clear()
    _hub_failed_at.clear()


def newest_manifests(lake: Path, datasets: Sequence[Dataset]) -> dict[str, dict[str, Any] | None]:
    """For a listing of many sources: each live source's copy to answer from, as its index (or, with no index, one of
    its last few manifests) describes it, and no rows. The same copy an answer would read: from this machine, from the
    answer's own download while that is current, else from the private dataset in one download. None: the dataset
    holds no readable copy. A source that couldn't be looked at is left out."""
    found: dict[str, dict[str, Any] | None] = {}
    rest = []
    for ds in datasets:
        fresh = time.monotonic() - _hub_read_at.get(ds.id, -private.HUB_TTL_S) < private.HUB_TTL_S
        if (held := _newest(private.kept_area(lake, ds.id), ds)) is not None:
            found[ds.id] = held.manifest
        elif fresh:
            found[ds.id] = _cached(lake, ds)
        else:
            rest.append(ds)
    repo = repo_name()
    token = os.environ.get(private.HF_TOKEN_ENV, "").strip()
    if not rest or repo is None or not token:
        return found
    try:
        found.update(_look_in_dataset(repo, token, rest))
    except Exception:  # noqa: BLE001 - no copy to be had
        _log.warning("the saved copies couldn't be listed")
        # An earlier download is better than saying nothing.
        found.update({ds.id: old for ds in rest if (old := _cached(lake, ds)) is not None})
    return found


def _cached(lake: Path, ds: Dataset) -> dict[str, Any] | None:
    """The newest readable copy's manifest in the answer's own download of the private dataset."""
    held = _newest(private.hub_cache(lake, ds.id) / ds.id / private.KEPT_DIR, ds)
    return None if held is None else held.manifest


def _look_in_dataset(repo: str, token: str, datasets: Sequence[Dataset]) -> dict[str, dict[str, Any] | None]:
    from huggingface_hub import HfApi, snapshot_download

    api = HfApi(token=token)
    revision = private.require_private_repo(repo, api)
    files = set(api.list_repo_files(repo, repo_type="dataset", revision=revision))
    ask = {}
    for ds in datasets:
        index = f"{ds.id}/{private.KEPT_DIR}/{INDEX}"
        ask[ds.id] = [index] if index in files else _newest_few(ds, sorted(files))
    found: dict[str, dict[str, Any] | None] = {}
    with tempfile.TemporaryDirectory() as tmp:  # owner-only, and gone when read
        if wanted := sorted(f for names in ask.values() for f in names):
            snapshot_download(
                repo,
                repo_type="dataset",
                token=token,
                local_dir=tmp,
                revision=revision,
                allow_patterns=wanted,
            )
        for ds in datasets:
            try:
                found[ds.id] = _picked(ds, [Path(tmp) / f for f in ask[ds.id]])
            except (OSError, ValueError, KeyError):  # one unreadable record hides no other source
                _log.warning("the saved copy of %s couldn't be listed", ds.id)
    return found


def _picked(ds: Dataset, paths: Sequence[Path]) -> dict[str, Any] | None:
    """The copy to answer from among what was downloaded for a source: its index, or its newest manifests."""
    if paths and paths[0].name == INDEX:
        return _indexed(ds, paths[0])
    held = (json.loads(p.read_text(encoding="utf-8")) for p in paths)
    return next((m for m in held if readable(ds, m)), None)


def period(ds: Dataset, copy: SavedCopy) -> str | None:
    """The latest period a saved mart holds, by the source's time dimension; None where it has none, or one whose
    values don't order (text)."""
    held = copy.manifest["tables"][copy.manifest["mart"]]
    types = {str(n): str(t) for n, t in held["columns"]}
    column = next((d.column for d in ds.semantic.dimensions if d.type == "time"), None)
    if column is None or not types.get(column, "").startswith(_PERIOD_TYPES):
        return None
    rows = (copy.folder / f"{_mart_name(ds)}.jsonl").read_text(encoding="utf-8").splitlines()
    values = [v for line in rows if (v := json.loads(line).get(column)) is not None]
    return str(max(values)) if values else None


def summary(ds: Dataset, m: Mapping[str, Any]) -> Manifest:
    """What a copy's manifest says about it, with no rows read: enough to name its read date and provenance."""
    return Manifest(
        dataset=ds.id,
        snapshot_id=f"saved-{str(m['content_sha256'])[:12]}",
        contract_version=str(m["contract_version"]),
        semantic_version=ds.semantic.version,
        catalog_status=ds.entry.status,
        retrieved_at=str(m["retrieved_at"]),
        source_urls=list(m["source_urls"]),
        raw_sha256=list(m["raw_sha256"]),
        row_count=int(m["tables"][m["mart"]]["rows"]),
        licence=ds.entry.licence.id,
        redistribution=False,
        partial=False,
        origin="private",
    )


def as_read(registry: Registry, ds: Dataset, copy: SavedCopy) -> LiveTable:
    """A saved copy in the shape of a live read, so the engine holds it, and lets it go, as it does one."""
    m = copy.manifest
    e = ds.entry
    through = period(ds, copy)
    said = (
        f"Data from {e.publisher}, used under {e.licence.plain_name} ({e.licence.terms_url}); from the registry's "
        f"saved copy, read from the publisher on {str(m['retrieved_at'])[:10]}"
    )
    said += f", running through {through}." if through else "."
    manifest = replace(
        summary(ds, m),
        notes=[f"{said} Cite as: {e.citation}", *m["notes"]],
        layouts=m["layouts"],
        method=m["method"],
        silver=m["staging"],
        quality=m["quality"],
    )
    return LiveTable(records=[], manifest=manifest, fetched=time.monotonic(), saved=copy)


def load(con: duckdb.DuckDBPyConnection, ds: Dataset, copy: SavedCopy) -> None:
    """Put a saved mart on an in-memory connection as the table named after the dataset, with its saved types.
    Refused when its rows are not the ones its manifest names."""
    mart = _mart_name(ds)
    if copy.manifest["mart"] != mart:
        raise NotKept(f"{ds.id}: the saved copy names another mart")
    held = copy.manifest["tables"][mart]
    path = copy.folder / f"{mart}.jsonl"
    if hashlib.sha256(path.read_bytes()).hexdigest() != held["sha256"]:
        raise NotKept(f"{ds.id}: the saved copy's rows don't match its manifest")
    columns = [(str(n), str(t)) for n, t in held["columns"]]
    if any(not _TYPE.fullmatch(t) or '"' in n for n, t in columns):
        raise NotKept(f"{ds.id}: the saved copy names a column this server won't read")
    con.execute(f'CREATE TEMP TABLE "{ds.id}" ({", ".join(f"""\"{n}\" {t}""" for n, t in columns)})')
    if held["rows"]:
        typed = ", ".join(f"""'{n.replace("'", "''")}': '{t}'""" for n, t in columns)
        con.execute(
            f"INSERT INTO \"{ds.id}\" SELECT * FROM read_json(?, columns={{{typed}}}, format='newline_delimited')",  # noqa: S608 - names checked above
            [str(path)],
        )


# ------------------------------------------------------------------------------------------------ the scheduled job


def live_sources(registry: Registry) -> list[str]:
    return sorted(d.id for d in registry if d.entry.tier == "live")


def _repo(api: Any) -> str:
    """That dataset, checked private (and created private when missing) before anything is read from or sent to it."""
    return naming.assert_private(api, naming.private_dataset(DATASET, naming.private_owner()))


def restore(api: Any, lake: Path, ds: Dataset) -> None:
    """The stored copies' manifests and the date of the last read, so unchanged figures are not saved again, and
    the page records, so an unchanged page isn't either."""
    api.snapshot_download(
        _repo(api),
        repo_type="dataset",
        local_dir=str(private.private_root(lake)),
        allow_patterns=[
            f"{ds.id}/{private.KEPT_DIR}/*{private.MANIFEST_SUFFIX}",
            f"{ds.id}/{PAGE_RECORDS}",
        ],
    )


def upload(api: Any, lake: Path, ds: Dataset) -> None:
    """Send the source's saved copies, and nothing else of its folder."""
    api.upload_folder(
        repo_id=_repo(api),
        repo_type="dataset",
        folder_path=str(private.kept_area(lake, ds.id)),
        path_in_repo=f"{ds.id}/{private.KEPT_DIR}",
        allow_patterns=STORE_FILES,
        ignore_patterns=["*.tmp"],
        commit_message=f"keep {ds.id}",
    )


def upload_pages(api: Any, lake: Path, ds: Dataset) -> None:
    """Send this run's page pictures, into the source's own folder of the same private dataset."""
    area = private.area(lake, ds.id)
    if not any(area.glob(PAGE_UPLOADS)):
        return
    api.upload_folder(
        repo_id=_repo(api),
        repo_type="dataset",
        folder_path=str(area),
        path_in_repo=ds.id,
        allow_patterns=[PAGE_UPLOADS],
        ignore_patterns=["*.tmp"],
        commit_message=f"keep pages of {ds.id}",
    )


def transient(error: BaseException) -> bool:
    """Whether a read's failure may pass on its own. A refusal, a block, a held host or a changed layout won't."""
    if isinstance(error, LiveReadTooLarge):
        return False
    if isinstance(error, FetchRefused):
        status = getattr(error, "status", None)
        return error.code in {"timeout", "connect_failed", "dns_failed"} or (
            error.code == "http_error" and status is not None and status >= 500
        )
    return isinstance(error, OSError)


def _read(
    lake: Path,
    ds: Dataset,
    get: Any,
    retry_waits_s: Sequence[float],
    sleep: Callable[[float], None],
) -> tuple[bool, str | None]:
    """Read and save, trying a passing publisher error again: whether it was read, and the new copy's name."""
    waits = list(retry_waits_s)
    while True:
        try:
            return True, read_and_save(lake, ds, get)
        except Exception as e:  # noqa: BLE001 - a passing publisher error is tried again, anything else is not
            if not waits or not transient(e):
                print(f"FAIL {ds.id}: {e}", file=sys.stderr)
                return False, None
            print(f"{ds.id}: {e}; trying again in {waits[0]:.0f} s")
            sleep(waits.pop(0))


def _keep_pages(pages: PageKeeper | None, get: Any, read: bool, api: Any, lake: Path, ds: Dataset) -> None:
    """The notes tab, the scan and the upload of this run's pictures, after the tables are stored. A failed read's
    pictures are kept too (a redesigned tab's shows why). Nothing here fails the run."""
    if pages is None:
        return
    _say(pages.finish(get if read else None))
    _say_if_stopped(ds.entry.source.host, lake)
    if api is None:
        return
    try:
        upload_pages(api, lake, ds)
    except Exception as e:  # noqa: BLE001 - the tables are stored; a picture upload never fails the run
        _say([f"::warning::{ds.id}: the page pictures weren't uploaded ({type(e).__name__})"])


def run(
    lake: Path,
    ds: Dataset,
    get: Any,
    *,
    api: Any,
    scheduled: bool,
    max_age_days: int | None,
    retry_waits_s: Sequence[float],
    sleep: Callable[[float], None],
    pages: PageKeeper | None = None,
) -> int:
    """`health-data-registry ingest <live source>`: restore the manifests, read if due, save, send. 0 when it
    finished. Ingest's checkpoint is not used: it keeps every response, and no raw response of these is saved."""
    require_live(ds)
    if api is not None:
        restore(api, lake, ds)
    if scheduled and not is_due(lake, ds, datetime.now(UTC).date(), max_age_days):
        if api is not None and write_index(private.kept_area(lake, ds.id)):
            upload(api, lake, ds)  # copies saved before there was an index: the publisher is asked nothing
        print(f"{ds.id}: last read {_checked_on(lake, ds)}, so no read is due yet; nothing was fetched")
        return 0
    read, name = _read(lake, ds, get, retry_waits_s, sleep)
    if read and api is not None:
        upload(api, lake, ds)
    _keep_pages(pages, get, read, api, lake, ds)
    if not read:
        return 1
    print(f"{ds.id}: saved {name}" if name else f"{ds.id}: unchanged since the newest saved copy")
    return 0
