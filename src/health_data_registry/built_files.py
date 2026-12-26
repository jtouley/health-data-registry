"""A private store's checked table as one Parquet file, which each query reads instead of being handed every row.

The hosted server runs each query in a child process (isolation.py). A table held in the server's memory is copied
to the child for every query, which for a private store of tens of thousands of case reports took seconds each
time. Written once as Parquet after it is built and checked, the child opens the file and reads only the columns the
query names. The harvest job builds the same file and keeps it in the store's private dataset (save_for_server);
the server starts from that one only when it was built from the same rows, contract, catalog entry and code
(prebuilt). The file holds nothing the store's own files (lake/private/) don't, is readable by the server's user
only, and is written again by every new build: nothing is ever read from a file an earlier process left.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import duckdb

from health_data_registry import private
from health_data_registry.deadline import DeadlineExceeded
from health_data_registry.registry import Dataset, Registry
from health_data_registry.sql_quoting import quote_ident

log = logging.getLogger("health_data_registry.ops")  # its lines pass the hosted privacy filter


# What reading, building or writing a store raises when it can't: anything else is a bug and is left to show.
LOAD_FAILURES: Final = (
    DeadlineExceeded, duckdb.Error, OSError, ValueError, LookupError, AttributeError, RuntimeError,
)  # fmt: skip


def search_stores(registry: Registry) -> list[str]:
    """The private stores of rows find_prior_work reads: the sources it searches (the research area) and the text
    stores kept apart from them."""
    from health_data_registry import research_tags

    area = research_tags.tables()["PRIOR_WORK_AREA"]
    return [
        d.id
        for d in registry
        if d.entry.private_store == "rows"
        and (area in d.entry.research_areas or d.entry.research_columns is not None)
    ]


def load_search_stores(engine: Any, run: Callable[[Callable[[], object]], None]) -> None:
    """Read, build and check each private store find_prior_work searches, ahead of the question that would, so it
    doesn't wait for tens of thousands of records. ``run`` runs one store's work (the hosted server: under its engine
    lock and one call's deadline). A store that can't be read now is read, and says why, when asked."""
    try:
        stores = engine.search_stores()
    except LOAD_FAILURES as e:
        log.warning("search stores not loaded at start-up: %s", e.__class__.__name__)
        return
    for dataset_id in stores:
        try:
            run(functools.partial(engine.load_store, dataset_id))
        except LOAD_FAILURES as e:
            log.warning(
                "a search store was not loaded at start-up: %s", getattr(e, "code", e.__class__.__name__)
            )


def _new_file(lake: Path, source_id: str) -> Path:
    """An empty file, readable by the server's user only, in the source's private folder."""
    folder = private.built_folder(lake, source_id)
    for part in (folder.parent.parent, folder.parent, folder):
        part.mkdir(parents=True, exist_ok=True)
        part.chmod(0o700)
    fd, name = tempfile.mkstemp(dir=folder, suffix=".parquet")  # mode 0600
    os.close(fd)
    return Path(name)


def _only(path: Path) -> Path:
    """`path`, alone in its folder: a server that was reading an older file sees it gone and builds its table
    again."""
    for old in path.parent.iterdir():
        if old.name != path.name:  # mkstemp gives a full path whatever the folder was given as
            old.unlink(missing_ok=True)
    return path


def _copy_to(con: Any, source_id: str, path: Path) -> None:
    literal = str(path).replace("'", "''")
    con.execute(f"COPY {quote_ident(source_id)} TO '{literal}' (FORMAT parquet, COMPRESSION zstd)")
    path.chmod(0o600)  # DuckDB may have replaced the file with its own


def write(con: Any, lake: Path, source_id: str) -> Path:
    """The table `source_id` on `con`, written as a new Parquet file in its private folder, which then holds that
    file only."""
    path = _new_file(lake, source_id)
    try:
        _copy_to(con, source_id, path)
    except BaseException:
        path.unlink(missing_ok=True)  # never a partial copy of private rows left behind
        raise
    return _only(path)


def recipe(ds: Dataset) -> str:
    """A digest of everything beside the rows and the contract that decides what a built table holds: this package's
    code and config files, the source's catalog entry and DuckDB's version. A file built by anything else is not
    used."""
    root = Path(__file__).parent
    digest = hashlib.sha256(duckdb.__version__.encode())
    digest.update(json.dumps(ds.entry.model_dump(mode="json"), sort_keys=True).encode())
    for path in sorted(p for p in root.rglob("*") if p.suffix in (".py", ".yaml", ".yml", ".json")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@dataclass(frozen=True)
class Prebuilt:
    path: Path
    quality: dict[str, Any]
    silver: dict[str, Any]
    notes: list[str]


def prebuilt(lake: Path, ds: Dataset, snapshot_id: str) -> Prebuilt | None:
    """The harvest job's table for exactly the rows `snapshot_id` names, built from this contract text by this code,
    with every data check run, copied into the private folder. None when there is no such file: a missing, stale or
    damaged one changes nothing but how long the first question takes."""
    from health_data_registry.quality import expected_ids, unchecked_message

    folder = private.store_folder(lake, ds.id)
    table, record = folder / private.PREBUILT_TABLE, folder / private.PREBUILT_RECORD
    try:
        said = json.loads(record.read_text(encoding="utf-8"))
        wanted = (snapshot_id, ds.contract_sha256, recipe(ds))
        if (said["snapshot_id"], said["contract_sha256"], said["recipe"]) != wanted:
            return None
        if unchecked_message(ds.id, said["quality"], expected=expected_ids(ds.contract)):
            return None
        path = _new_file(lake, ds.id)
        try:
            shutil.copyfile(table, path)
            if _sha256(path) != said["table_sha256"]:
                raise ValueError("the table is not the one its record names")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return Prebuilt(_only(path), said["quality"], said["silver"], [str(n) for n in said["notes"]])
    except FileNotFoundError:
        return None
    except (*LOAD_FAILURES, TypeError) as e:  # a record of another shape is a damaged one
        log.warning("the built file of %s couldn't be used (%s)", ds.id, e.__class__.__name__)
        return None


def save_for_server(registry: Registry, lake: Path, stores: Sequence[Dataset]) -> tuple[list[str], list[str]]:
    """The harvest job's part: build each store find_prior_work searches, run its checks, and keep the table and a
    record of what it was built from beside the store's partitions, in its private area. Returns the lines of the
    tables built and of those that weren't; a store that can't be built is left to the server."""
    searched = set(search_stores(registry))
    built: list[str] = []
    missed: list[str] = []
    for ds in (d for d in stores if d.id in searched):
        try:
            rows = _save_one(lake, ds)
        except LOAD_FAILURES as e:
            missed.append(f"{ds.id}: its table wasn't built for the server ({e.__class__.__name__})")
            continue
        if rows is None:
            missed.append(
                f"{ds.id}: no table was built for the server (nothing stored, or a check did not run)"
            )
        else:
            built.append(f"{ds.id}: table of {rows} rows built for the server")
    return built, missed


def _save_one(lake: Path, ds: Dataset) -> int | None:
    """The rows in the table built, or None when none was: nothing stored, or a check or the file failed."""
    from health_data_registry.live import load_live
    from health_data_registry.quality import expected_ids, unchecked_message
    from health_data_registry.query import store_records

    folder = private.area(lake, ds.id)
    table, record = folder / private.PREBUILT_TABLE, folder / private.PREBUILT_RECORD
    record.unlink(missing_ok=True)  # an earlier record must never stand beside a newer table
    table.unlink(missing_ok=True)  # nor an earlier table outlive the rows it was built from
    got = private.read_rows(lake, ds)
    if got is None:
        return None
    con = duckdb.connect(":memory:")
    try:
        staged = load_live(con, ds, store_records(ds, got.rows))
        quality = staged.quality.as_dict()
        if unchecked_message(ds.id, quality, expected=expected_ids(ds.contract)):
            return None
        _copy_to(con, ds.id, table)
        if columns(con.read_parquet(str(table))) != columns(con.table(ds.id)):
            table.unlink()
            return None
    finally:
        con.close()
    said = {
        "snapshot_id": f"private-{got.version}",
        "contract_sha256": ds.contract_sha256,
        "recipe": recipe(ds),
        "table_sha256": _sha256(table),
        "quality": quality,
        "silver": staged.staging.as_dict(),
        "notes": staged.notes(),
    }
    record.write_text(json.dumps(said, sort_keys=True) + "\n", encoding="utf-8")
    record.chmod(0o600)
    return len(got.rows)


def view(con: Any, source_id: str, path: Path) -> None:
    """`source_id` on `con` as a view over its file."""
    con.read_parquet(str(path)).create_view(source_id)


def columns(relation: Any) -> list[tuple[str, str]]:
    """The (name, type) of each column of a DuckDB relation."""
    return [(str(n), str(t)) for n, t in zip(relation.columns, relation.types, strict=True)]


def replace_table(con: Any, lake: Path, source_id: str) -> Path | None:
    """Swap the built table on `con` for a view over its file. None, leaving the table as it was, when the file
    wouldn't give the same column names and types back."""
    declared = columns(con.table(source_id))
    path = write(con, lake, source_id)
    swapped = False
    try:
        if columns(con.read_parquet(str(path))) == declared:
            con.execute(f"DROP TABLE {quote_ident(source_id)}")
            view(con, source_id, path)
            swapped = True
    finally:
        if not swapped:
            path.unlink(missing_ok=True)
    return path if swapped else None
