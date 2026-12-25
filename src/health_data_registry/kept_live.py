"""Saved tables of sources read live (the maintainer's decision of 25 Dec 2026; ADR 0009's note).

A source read live keeps no raw response, raw record or staging row. After a read, its intermediate and mart tables,
which are this registry's own tables, are saved in the source's private store (private.kept_area): one folder per
copy, never rewritten, with the pages it was read from, the sha256 of their bytes (the bytes are not kept), the
contract version and the data checks. They are never public: the licence's terms still hold.

The scheduled job (`health-data-registry ingest <source>`, keep-live.yml) does the saving, all sources into one
private dataset with a folder per source. The server only reads: when the publisher
can't be reached, the newest saved mart answers, and says the period it runs through.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import duckdb

from health_data_registry import geo, naming, private
from health_data_registry.ingest import STORE_FILES
from health_data_registry.live import (
    LiveTable,
    Scope,
    ask_by,
    attribution,
    fetch_live,
    live_provenance,
    load_live,
)
from health_data_registry.quality import expected_ids, unchecked_message
from health_data_registry.registry import Dataset, Registry
from health_data_registry.store import Manifest

MANIFEST: Final = f"copy{private.MANIFEST_SUFFIX}"
DATASET: Final = "saved_live_tables"  # its private dataset's name, as a source's is (naming.private_dataset)
# Columns that differ between two reads of the same figures, so they are left out when copies are compared.
_READ_COLUMNS: Final = frozenset({"snapshot_id", "raw_sha256", "_snapshot_id", "_raw_sha256"})
# A column type as DuckDB's DESCRIBE writes it; anything else in a manifest is never put into SQL.
_TYPE: Final = re.compile(r"(?:VARCHAR|BIGINT|INTEGER|HUGEINT|DOUBLE|BOOLEAN|DATE|TIMESTAMP(?: WITH TIME ZONE)?|DECIMAL\(\d+,\d+\))(?:\[\])?")  # fmt: skip

_log = logging.getLogger(__name__)
_hub_read_at: dict[str, float] = {}
_hub_lock = threading.Lock()  # swap_in's fresh folder has a fixed name: one download at a time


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


def _text(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, default=str) + "\n" for r in rows)


def _table(con: duckdb.DuckDBPyConnection, name: str) -> tuple[list[list[str]], list[dict[str, Any]]]:
    columns = [[str(r[0]), str(r[1])] for r in con.execute(f'DESCRIBE "{name}"').fetchall()]
    found = con.table(name).order("ALL")
    return columns, [dict(zip(found.columns, row, strict=True)) for row in found.fetchall()]


def _digest(ds: Dataset, tables: Mapping[str, list[dict[str, Any]]]) -> str:
    """What makes two copies the same: the contract version and every row, without the read's own columns."""
    said = [ds.contract.version]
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
    digest = _digest(ds, tables)
    newest = _newest(private.kept_area(lake, ds.id))
    if newest is not None and newest.manifest.get("content_sha256") == digest:
        return None
    m = table.manifest
    bodies = {name: _text(rows) for name, rows in tables.items()}
    mart = next(n for n in bodies if not n.startswith("int_"))
    name = f"{datetime.fromisoformat(m.retrieved_at):%Y%m%dt%H%M%Sz}-{digest[:12]}"
    manifest = {
        "dataset": ds.id,
        "content_sha256": digest,
        "retrieved_at": m.retrieved_at,
        "source_urls": m.source_urls,
        "raw_sha256": m.raw_sha256,
        "snapshot_id": m.snapshot_id,
        "contract_version": ds.contract.version,
        "semantic_version": ds.semantic.version,
        "licence": ds.entry.licence.id,
        "attribution": attribution(ds),
        "staging": staged.staging.as_dict(),
        "quality": quality,
        "notes": staged.notes(),
        "mart": mart,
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


def read_and_save(lake: Path, ds: Dataset, get: Any) -> str | None:
    """One whole read of a live source through the server's own live path, saved (save)."""
    require_live(ds)
    return save(lake, ds, fetch_live(ds, get, scope=full_scope(ds)))


def _newest(folder: Path) -> SavedCopy | None:
    """The newest copy in a source's kept folder (by name, which starts with the read's time)."""
    for copy in sorted((p for p in folder.glob("[!.]*") if p.is_dir()), reverse=True):
        record = copy / MANIFEST
        if record.is_file():
            return SavedCopy(copy, json.loads(record.read_text(encoding="utf-8")))
    return None


def newest(lake: Path, ds: Dataset, *, downloader: private.Downloader | None = None) -> SavedCopy | None:
    """The newest saved copy that the current contract can read: on this machine, else in the source's private hub
    dataset (with the server's read token). None when there is none; never an error, since it is only a fallback."""
    if ds.entry.tier != "live":
        return None
    found = _newest(private.kept_area(lake, ds.id))
    if found is None:
        found = _from_hub(lake, ds, downloader or _download(ds.id))
    if found is None or found.manifest.get("contract_version") != ds.contract.version:
        return None
    return found


def _download(source_id: str) -> private.Downloader:
    def download(repo_id: str, token: str, local_dir: Path) -> str | None:
        return private.download_private(repo_id, token, local_dir, [f"{source_id}/{private.KEPT_DIR}/*"])

    return download


def _from_hub(lake: Path, ds: Dataset, downloader: private.Downloader) -> SavedCopy | None:
    repo = repo_name()
    token = os.environ.get(private.HF_TOKEN_ENV, "").strip()
    if repo is None or not token:
        return None
    cache = private.hub_cache(lake, ds.id)
    with _hub_lock:
        if (
            time.monotonic() - _hub_read_at.get(ds.id, -private.HUB_TTL_S) >= private.HUB_TTL_S
            or not cache.is_dir()
        ):
            try:
                private.swap_in(cache, private.private_root(lake), repo, token, downloader)
            except Exception:  # noqa: BLE001 - no copy to fall back on: the publisher's refusal stands
                _log.warning("the saved copy of %s couldn't be read from its private dataset", ds.id)
                return None
            _hub_read_at[ds.id] = time.monotonic()
        return _newest(cache / ds.id / private.KEPT_DIR)


def period(ds: Dataset, rows_path: Path) -> str | None:
    """The latest period a saved mart holds, by the source's time dimension."""
    column = next((d.column for d in ds.semantic.dimensions if d.type == "time"), None)
    if column is None:
        return None
    values = [
        v
        for line in rows_path.read_text(encoding="utf-8").splitlines()
        if (v := json.loads(line).get(column))
    ]
    return str(max(values)) if values else None


def as_read(registry: Registry, ds: Dataset, copy: SavedCopy) -> LiveTable:
    """A saved copy in the shape of a live read, so the engine holds it, and lets it go, as it does one."""
    m = copy.manifest
    held = m["tables"][m["mart"]]
    read_on = str(m["retrieved_at"])[:10]
    through = period(ds, copy.folder / f"{m['mart']}.jsonl")
    said = f"From the registry's saved copy of {ds.entry.publisher}'s figures, read on {read_on}"
    said += f"; it runs through {through}." if through else "."
    manifest = Manifest(
        dataset=ds.id,
        snapshot_id=f"saved-{str(m['content_sha256'])[:12]}",
        contract_version=str(m["contract_version"]),
        semantic_version=ds.semantic.version,
        catalog_status=ds.entry.status,
        retrieved_at=str(m["retrieved_at"]),
        source_urls=list(m["source_urls"]),
        raw_sha256=list(m["raw_sha256"]),
        row_count=int(held["rows"]),
        licence=ds.entry.licence.id,
        redistribution=False,
        partial=False,
        origin="private",
        notes=[str(m["attribution"]), said, *m["notes"]],
        silver=m["staging"],
        quality=m["quality"],
    )
    return LiveTable(records=[], manifest=manifest, fetched=time.monotonic(), saved=copy)


def load(con: duckdb.DuckDBPyConnection, ds: Dataset, copy: SavedCopy) -> None:
    """Put a saved mart on an in-memory connection as the table named after the dataset, with its saved types.
    Refused when its rows are not the ones its manifest names."""
    mart = copy.manifest["mart"]
    held = copy.manifest["tables"][mart]
    path = copy.folder / f"{ds.id if mart == ds.id else mart}.jsonl"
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


def repo_name() -> str | None:
    """The one private dataset that holds every live source's saved tables, a folder per source."""
    return private.hf_repo(DATASET)


def _repo(api: Any) -> str:
    """That dataset, checked private (and created private when missing) before anything is read from or sent to it."""
    return naming.assert_private(api, naming.private_dataset(DATASET, naming.private_owner()))


def restore(api: Any, lake: Path, ds: Dataset) -> None:
    """The stored copies' manifests, so unchanged figures are not saved again."""
    api.snapshot_download(
        _repo(api),
        repo_type="dataset",
        local_dir=str(private.private_root(lake)),
        allow_patterns=[f"{ds.id}/{private.KEPT_DIR}/*{private.MANIFEST_SUFFIX}"],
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


def run(
    lake: Path,
    ds: Dataset,
    get: Any,
    *,
    api: Any,
    retry_waits_s: Sequence[float],
    sleep: Callable[[float], None],
    attempts_say: Callable[[str], None] = print,
) -> int:
    """`health-data-registry ingest <live source>`: restore the manifests, read once, save, send. 0 when it finished.
    Ingest's checkpoint is not used: it keeps every response, and no raw response of a live source is saved."""
    require_live(ds)
    if api is not None:
        restore(api, lake, ds)
    waits = list(retry_waits_s)
    while True:
        try:
            name = read_and_save(lake, ds, get)
            break
        except (NotKept, private.PrivateRefused) as e:
            print(f"FAIL {ds.id}: {e}", file=sys.stderr)
            return 1
        except Exception as e:  # noqa: BLE001 - a publisher error: tried again after each configured wait
            if not waits:
                print(f"FAIL {ds.id}: {e}", file=sys.stderr)
                return 1
            attempts_say(f"{ds.id}: {e}; trying again in {waits[0]:.0f} s")
            sleep(waits.pop(0))
    if api is not None and name is not None:
        upload(api, lake, ds)
    attempts_say(f"{ds.id}: saved {name}" if name else f"{ds.id}: unchanged since the newest saved copy")
    return 0
