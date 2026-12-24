"""A second build of the same fixtures, reading their rows in the opposite order, gives the same tables as the first.

`make transform` runs this after the fixture build, beside its other checks. It copies the synthetic fixture lake,
writes the lines of every raw records file and private store partition in reverse, pins that copy and runs `dbt run`
on it with the fixture build's vars, into a database of its own. It digests that database as `digest-build` does and
compares it table by table with transform/target/build-outputs.json. The reversal is what changes the order: dbt's
--threads only sets how many models run at once, and on fixtures this small DuckDB reads them in file order every
time. So a model that keeps whichever tied row comes first, strings values together unordered, or writes the clock
or a random value differs. It only shows a tie the fixtures hold. Views are queries over the tables, so only tables
are compared.

A private store has no publisher bytes apart from its own files, so its version and sha256 columns are hashes of the
partition files, which the reversal rewrites. In the private-tier tables those columns (BY_DESIGN) are left out of
the comparison; every other column of them is compared.

Everything it writes is under transform/target/repeat-build/ (ignored). Exit 1, naming each table that differs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import build_manifest

TRANSFORM = Path(__file__).resolve().parent.parent / "transform"
TARGET = TRANSFORM / "target"
FIRST = TARGET / build_manifest.OUTPUTS_FILE
FIRST_DB = TARGET / "ci.duckdb"  # the fixture build's, which FIRST digests
PRIVATE_SCHEMAS = ("private", "private_raw")
# The columns of a private-tier table that are hashes of its store's files, so differ when their lines are reversed.
BY_DESIGN = ("_snapshot_id", "_raw_sha256", "store_version", "store_sha256")
LAKE = TRANSFORM.parent / "tests" / "fixtures" / "transform"
VARS = "{live_only_models: true, private_tier: true}"  # as the fixture build in the Makefile


def differing(first: Mapping[str, Any], second: Mapping[str, Any]) -> list[str]:
    """One line for each table the two builds don't agree on: missing from one, or other rows or columns."""
    out = []
    for name in sorted(first.keys() | second.keys()):
        a, b = first.get(name), second.get(name)
        if a is None or b is None:
            out.append(f"{name}: only the {'second' if a is None else 'first'} build made it")
        elif a != b:
            what = "columns" if a["columns_sha256"] != b["columns_sha256"] else "rows"
            out.append(f"{name}: its {what} differ ({a['rows']} rows, then {b['rows']})")
    return out


def same_but_by_design(first: Path, second: Path, name: str) -> bool:
    """Whether a private-tier table holds the same rows in both databases once the BY_DESIGN columns are left out."""
    schema, table = name.split(".", 1)
    if schema not in PRIVATE_SCHEMAS:
        return False
    with duckdb.connect() as con:
        for alias, db in (("a", first), ("b", second)):
            con.execute(f"ATTACH '{str(db).replace(chr(39), chr(39) * 2)}' AS {alias} (READ_ONLY)")
        held = con.execute(
            "SELECT column_name FROM duckdb_columns() WHERE database_name = 'a' AND schema_name = ? AND "
            "table_name = ?",
            [schema, table],
        ).fetchall()
        kept = ", ".join('"' + c.replace('"', '""') + '"' for (c,) in held if c not in BY_DESIGN)
        a, b = (f'SELECT {kept} FROM {db}."{schema}"."{table}"' for db in ("a", "b"))  # noqa: S608 - dbt's own names
        (rows,) = con.execute(
            f"SELECT count(*) FROM (({a} EXCEPT ALL {b}) UNION ALL ({b} EXCEPT ALL {a}))"  # noqa: S608
        ).fetchone() or (None,)
    return rows == 0


def reverse_rows(lake: Path) -> None:
    """Every raw records file and private store partition under `lake` with its lines in the opposite order, and each
    partition's manifest naming the sha256 of its new bytes."""
    stores = sorted(lake.glob("private/*/*.jsonl"))
    for path in [*sorted(lake.glob("raw_records/*/*.ndjson")), *stores]:
        lines = path.read_bytes().split(b"\n")
        path.write_bytes(b"".join(line + b"\n" for line in reversed(lines) if line))
    for path in stores:
        manifest = path.with_suffix(".manifest.json")
        doc = json.loads(manifest.read_text(encoding="utf-8"))
        doc["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(doc), encoding="utf-8")


def main() -> int:
    if not FIRST.is_file():
        print(f"run the fixture build first (make transform): {FIRST.name} is missing")
        return 1
    work = TARGET / "repeat-build"
    shutil.rmtree(work, ignore_errors=True)
    lake, pin = work / "lake", work / build_manifest.PIN_FILE
    db, run_dir = work / "repeat.duckdb", work / "target"
    shutil.copytree(LAKE, lake)
    reverse_rows(lake)
    env = {**os.environ, "HDR_LAKE": str(lake), "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"}
    pinned = subprocess.run(
        ["health-data-registry", "pin-build", "--id-only", "--live-only-fixtures", "--private-tier",
         "--out", str(pin)],
        env=env, check=False, capture_output=True, text=True,
    )  # fmt: skip
    if pinned.returncode:
        print(f"the reversed fixtures could not be pinned:\n{(pinned.stdout + pinned.stderr)[-3000:]}")
        return 1
    env |= {
        "HDR_BUILD_PIN": str(pin),
        "DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID": pinned.stdout.strip(),
        "HDR_TRANSFORM_DB": str(db),
    }
    cmd = ["dbt", "run", "--profiles-dir", ".", "--project-dir", ".", "--target-path", str(run_dir),
           "--log-path", str(work / "logs"), "--vars", VARS]  # fmt: skip
    done = subprocess.run(cmd, cwd=TRANSFORM, env=env, check=False, capture_output=True, text=True)
    if done.returncode:
        said = (done.stdout + done.stderr)[-3000:]
        print(f"the second build failed (dbt exit {done.returncode}):\n{said}")
        return 1
    first = build_manifest.read_outputs(FIRST)["tables"]
    second = build_manifest.output_digest(db, **build_manifest.run_identity(run_dir))["tables"]
    for name in [n for n in first.keys() & second.keys() if first[n] != second[n]]:
        a, b = first[name], second[name]
        if (a["rows"], a["columns_sha256"]) == (b["rows"], b["columns_sha256"]) and same_but_by_design(
            FIRST_DB, db, name
        ):
            second[name] = a
    if found := differing(first, second):
        print("reading the rows in reverse gave different tables:\n  " + "\n  ".join(found))
        return 1
    print(f"ok  repeat build: all {len(second)} tables are the same with the rows read in reverse")
    return 0


if __name__ == "__main__":
    sys.exit(main())
