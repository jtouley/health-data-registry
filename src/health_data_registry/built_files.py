"""A private store's checked table as one Parquet file, which each query reads instead of being handed every row.

The hosted server runs each query in a child process (isolation.py). A table held in the server's memory is copied
to the child for every query, which for a private store of tens of thousands of case reports took seconds each
time. Written once as Parquet after it is built and checked, the child opens the file and reads only the columns the
query names. The file holds nothing the store's own files (lake/private/) don't, is readable by the server's user
only, and is written again by every new build: nothing is ever read from a file an earlier process left.
"""

from __future__ import annotations

import functools
import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from health_data_registry import private

log = logging.getLogger("health_data_registry.ops")  # its lines pass the hosted privacy filter


def load_search_stores(engine: Any, run: Callable[[Callable[[], object]], None]) -> None:
    """Read, build and check each private store find_prior_work searches, ahead of the question that would, so it
    doesn't wait for tens of thousands of records. ``run`` runs one store's work (the hosted server: under its engine
    lock and one call's deadline). A store that can't be read now is read, and says why, when asked."""
    try:
        stores = engine.search_stores()
    except Exception as e:  # noqa: BLE001 - a start never fails on this
        log.warning("search stores not loaded at start-up: %s", e.__class__.__name__)
        return
    for dataset_id in stores:
        try:
            run(functools.partial(engine.load_store, dataset_id))
        except Exception as e:  # noqa: BLE001 - the question that needs it says why, in plain words
            log.info(
                "a search store was not loaded at start-up: %s", getattr(e, "code", e.__class__.__name__)
            )


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def write(con: Any, lake: Path, source_id: str) -> Path:
    """The table `source_id` on `con`, written as a new Parquet file in its private folder, which then holds that
    file only: a server that was reading an older one sees it gone and builds its table again."""
    folder = private.built_folder(lake, source_id)
    for part in (folder.parent.parent, folder.parent, folder):
        part.mkdir(parents=True, exist_ok=True)
        part.chmod(0o700)
    fd, name = tempfile.mkstemp(dir=folder, suffix=".parquet")  # mode 0600
    os.close(fd)
    path = Path(name)
    literal = name.replace("'", "''")
    try:
        con.execute(f"COPY {_q(source_id)} TO '{literal}' (FORMAT parquet, COMPRESSION zstd)")
        path.chmod(0o600)  # DuckDB may have replaced the file with its own
    except BaseException:
        path.unlink(missing_ok=True)  # never a partial copy of private rows left behind
        raise
    for old in folder.iterdir():
        if old.name != path.name:  # mkstemp gives a full path whatever the folder was given as
            old.unlink(missing_ok=True)
    return path


def view(con: Any, source_id: str, path: Path) -> None:
    """`source_id` on `con` as a view over its file."""
    literal = str(path).replace("'", "''")
    con.execute(f"CREATE TEMP VIEW {_q(source_id)} AS SELECT * FROM read_parquet('{literal}')")  # noqa: S608 - quoted identifier, our own file


def columns(con: Any, relation: str) -> list[tuple[str, str]]:
    """The (name, type) of each column of `relation`: a quoted table name or a bracketed query."""
    return [(str(r[0]), str(r[1])) for r in con.execute(f"DESCRIBE {relation}").fetchall()]


def replace_table(con: Any, lake: Path, source_id: str) -> Path | None:
    """Swap the built table on `con` for a view over its file. None, leaving the table as it was, when the file
    wouldn't give the same column names and types back."""
    declared = columns(con, _q(source_id))
    path = write(con, lake, source_id)
    literal = str(path).replace("'", "''")
    swapped = False
    try:
        if columns(con, f"SELECT * FROM read_parquet('{literal}')") == declared:  # noqa: S608 - our own file
            con.execute(f"DROP TABLE {_q(source_id)}")
            view(con, source_id, path)
            swapped = True
    finally:
        if not swapped:
            path.unlink(missing_ok=True)
    return path if swapped else None
