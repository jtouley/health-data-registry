"""`health-data-registry context-pack <dataset>`: what the question writer of a go-live run reads (hard rule 17).

The writer (eval/golive/prompts/writer.md) writes physician questions with expected answers computed from the
data itself, never through the MCP tools. This pack is all it is given, retrieved from the declarations and the
lake, with nothing about any dataset written here:

    the catalog entry, the ODCS contract and the semantic model, as committed (their files, verbatim);
    the dbt schema of each model layer control_plane/golive.yaml requires (the .yml beside each model), when present;
    the GBD alignment the catalog declares;
    every catalogued source in one line (catalog_list), so a decline is never written for what another serves;
    the lake's LATEST snapshot of the dataset: its manifest, every column's type, count, empty cells and distinct
    values, the most frequent values of each column with few distinct values, the range of each numeric column,
    and a repeatable sample of rows. A dataset with no snapshot says so; nothing is fetched.

Read-only: the snapshot's data.duckdb is opened read-only, and nothing is written but the pack itself.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import golive
from health_data_registry.registry import Dataset, Registry
from health_data_registry.store import latest_snapshot

SAMPLE_ROWS = 12
TOP_VALUES = 40  # a column with at most this many distinct values is listed value by value, with counts
NUMERIC = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "FLOAT", "DOUBLE", "DECIMAL", "REAL")


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def profile(db: Path) -> dict[str, Any]:
    """Every column of the snapshot's one table: type, rows, empty cells, distinct values, and its values or range."""
    con = duckdb.connect(str(db), read_only=True)
    try:
        tables = [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()]
        if len(tables) != 1:
            return {"error": f"the snapshot holds {len(tables)} tables; expected one"}
        table = _q(tables[0])
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
            [tables[0]],
        ).fetchall()
        total = con.execute(" ".join(("SELECT count(*) FROM", table))).fetchone()
        rows = int(total[0]) if total else 0
        out: dict[str, Any] = {"table": tables[0], "rows": rows, "columns": {}}
        for name, dtype in cols:
            c = _q(name)
            # Quoted identifiers from the snapshot's own schema only; no value is ever spliced in.
            empty, distinct = con.execute(
                " ".join(("SELECT count(*) FILTER (WHERE", c, "IS NULL), count(DISTINCT", c, ") FROM", table))
            ).fetchone() or (0, 0)
            col: dict[str, Any] = {"type": dtype, "empty": int(empty), "distinct": int(distinct)}
            if int(distinct) <= TOP_VALUES:
                col["values"] = [
                    {"value": v, "rows": int(n)}
                    for v, n in con.execute(
                        " ".join(
                            (
                                "SELECT",
                                c,
                                ", count(*) AS n FROM",
                                table,
                                "GROUP BY 1 ORDER BY n DESC, 1 NULLS LAST",
                            )
                        )
                    ).fetchall()
                ]
            if str(dtype).split("(")[0] in NUMERIC:
                lo, hi = con.execute(
                    " ".join(("SELECT min(", c, "), max(", c, ") FROM", table))
                ).fetchone() or (None, None)
                col["min"], col["max"] = lo, hi
            out["columns"][name] = col
        cur = con.execute(
            " ".join(("SELECT * FROM", table, f"USING SAMPLE reservoir({SAMPLE_ROWS} ROWS) REPEATABLE (17)"))
        )
        names = [d[0] for d in cur.description or []]
        out["sample_rows"] = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
        return out
    finally:
        con.close()


def catalog_list(registry: Registry) -> list[dict[str, Any]]:
    """Every catalogued source in one line each (id, title, publisher, years, places, conditions), so the writer
    never writes a decline for something another source serves."""
    return [
        {
            "id": d.id,
            "title": d.entry.title,
            "publisher": d.entry.publisher,
            "years": f"{d.entry.years.start}-{d.entry.years.end or 'present'}",
            "geography": list(d.entry.geography),
            "research_areas": list(d.entry.research_areas),
            "conditions": list(d.entry.conditions.labels),
        }
        for d in registry
    ]


def build(registry: Registry, ds: Dataset, lake: Path) -> dict[str, Any]:
    root = registry.root
    pack: dict[str, Any] = {
        "dataset_id": ds.id,
        "contract_version": ds.contract.version,
        "contract_sha256": ds.contract_sha256,
        "files": {},
        "dbt_models": {},
        "gbd_alignment": ds.entry.gbd.model_dump(mode="json") if ds.entry.gbd else None,
        "catalog_list": catalog_list(registry),
    }
    for label, rel in (
        ("catalog", Path("catalog") / f"{ds.id}.yaml"),
        ("contract", Path(ds.entry.contract)),
        ("semantic_model", Path(ds.entry.semantic_model)),
    ):
        p = root / rel
        pack["files"][label] = {
            "path": rel.as_posix(),
            "text": p.read_text(encoding="utf-8") if p.is_file() else None,
        }
    try:
        cfg = golive.load_config(root)
        for layer, path in cfg.model_paths(ds.id).items():
            schema = (root / path).with_suffix(".yml")
            pack["dbt_models"][layer] = {
                "model": path.as_posix(),
                "exists": (root / path).is_file(),
                "schema": schema.read_text(encoding="utf-8") if schema.is_file() else None,
            }
    except golive.GoLiveError as e:
        pack["dbt_models"] = {"error": str(e)}
    found = latest_snapshot(lake, ds.id)
    if found is None:
        pack["lake"] = {"error": f"no snapshot of {ds.id} in the lake at {lake}; refresh it first"}
    else:
        snap_dir, manifest = found
        pack["lake"] = {
            "snapshot_id": manifest.snapshot_id,
            "retrieved_at": manifest.retrieved_at,
            "row_count": manifest.row_count,
            "contract_version": manifest.contract_version,
            "profile": profile(snap_dir / "data.duckdb"),
        }
    return pack


def render(pack: dict[str, Any]) -> str:
    return json.dumps(pack, indent=1, ensure_ascii=False, default=str)
