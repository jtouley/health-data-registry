"""Marts over sources' stored reads (model contracts with ``overStoredReads``): weekly totals, changes between reads.

Each is one SQL query, compiled by ``make contracts`` into live_models.yml from the hand-written dbt model, so dbt's
unit tests and this code run the same text. It is run two ways, from the same stored reads:

- query_sql reads it as a view over its sources' in-memory tables, which the private read path loads;
- the fill job saves it beside a source's reads (``materialize``), with a manifest naming the reads it came from. A
  mart over two sources is saved in each one's private dataset with that source's rows only, since a fill job reads
  one source.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import private
from health_data_registry.live import compiled_models_file, load_live
from health_data_registry.quality import expected_ids, unchecked_message
from health_data_registry.registry import Registry


def marts() -> Mapping[str, Mapping[str, Any]]:
    """Each mart's name and its compiled entry (sources and their columns, columns, SQL, limitations)."""
    return dict(compiled_models_file().get("derived") or {})


def create_view(con: duckdb.DuckDBPyConnection, name: str, sql: str) -> None:
    con.execute(f'CREATE TEMP VIEW "{name}" AS {sql}')


def _plain(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value


def materialize(lake: Path, registry: Registry, dataset_id: str) -> list[str]:
    """Build every mart that reads `dataset_id` from its stored reads and save it in the source's private area.
    Returns the names written; a mart whose reads and rows haven't changed is left as it is. Refused when there are
    no stored reads or a data check could not run."""
    ds = registry.get(dataset_id)
    wanted = {n: m for n, m in marts().items() if dataset_id in m["sources"]}
    if not wanted:
        return []
    got = private.read_rows(lake, ds)
    if got is None:
        raise private.PrivateRefused("no_reads", f"{ds.id}: no stored read to build its marts from")
    folder = private.area(lake, ds.id)
    reads = [
        {
            "partition": str(m["partition"]),
            "read_date": m.get("read_date"),
            "sha256": hashlib.sha256((folder / f"{m['partition']}.jsonl").read_bytes()).hexdigest(),
        }
        for m in got.manifests
    ]
    records = [{k: None if v is None else str(v) for k, v in r.items()} for r in got.rows]
    con = duckdb.connect(":memory:")
    try:
        staged = load_live(
            con, ds, records, provenance=("mart-build", " ".join(str(r["sha256"]) for r in reads))
        )
        if why := unchecked_message(
            ds.id, staged.quality.as_dict(), expected=expected_ids(ds.contract), publisher=ds.entry.publisher
        ):
            raise private.PrivateRefused("quality_not_run", why)
        written = []
        for name, mart in wanted.items():
            for other, columns in mart["sources"].items():
                if other != ds.id:  # another source's reads are in its own store: no rows from it here
                    cols = ", ".join(f'"{c}" {t}' for c, t in columns)
                    con.execute(f'CREATE TEMP TABLE IF NOT EXISTS "{other}" ({cols})')
            create_view(con, name, mart["sql"])
            found = con.execute(f'SELECT * FROM "{name}" ORDER BY ALL')  # noqa: S608 - a contract's own id
            names = [d[0] for d in found.description or []]
            rows = [{c: _plain(v) for c, v in zip(names, r, strict=True)} for r in found.fetchall()]
            body = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
            manifest = {
                "mart": name,
                "contract_version": mart["contract_version"],
                "source": ds.id,
                "reads": reads,
                "rows": len(rows),
                "sha256": hashlib.sha256(body.encode()).hexdigest(),
            }
            if private.write_mart(lake, ds.id, name, body, manifest, built_at=datetime.now(UTC).isoformat()):
                written.append(name)
        return written
    finally:
        con.close()
