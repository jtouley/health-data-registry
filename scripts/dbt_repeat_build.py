"""A second build of the same pin gives the same tables as the first.

`make transform` runs this after the fixture build, beside its other checks. It runs `dbt run` with the fixture
build's pin and vars into a database of its own, with a different number of threads, digests that database as
`digest-build` does, and compares it table by table with transform/target/build-outputs.json. A model that depends
on the order rows arrive in, an arbitrary pick between tied rows or the clock differs. Views are queries over the
tables, so only tables are compared.

Everything it writes is under transform/target/repeat-build/ (ignored). Exit 1, naming each table that differs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from health_data_registry import build_manifest

TRANSFORM = Path(__file__).resolve().parent.parent / "transform"
TARGET = TRANSFORM / "target"
PIN = TARGET / build_manifest.PIN_FILE
FIRST = TARGET / build_manifest.OUTPUTS_FILE
LAKE = TRANSFORM.parent / "tests" / "fixtures" / "transform"
THREADS = "2"  # the fixture build has the profile's 4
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


def main() -> int:
    if not FIRST.is_file() or not PIN.is_file():
        print(f"run the fixture build first (make transform): {FIRST.name} or {PIN.name} is missing")
        return 1
    work = TARGET / "repeat-build"
    shutil.rmtree(work, ignore_errors=True)
    db, run_dir = work / "repeat.duckdb", work / "target"
    work.mkdir(parents=True)
    build_id = build_manifest.build_id_of(build_manifest.read_pin(PIN))
    env = {
        **os.environ,
        "HDR_LAKE": str(LAKE),
        "HDR_BUILD_PIN": str(PIN),
        "DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID": build_id,
        "HDR_TRANSFORM_DB": str(db),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    cmd = ["dbt", "run", "--profiles-dir", ".", "--project-dir", ".", "--target-path", str(run_dir),
           "--log-path", str(work / "logs"), "--threads", THREADS, "--vars", VARS]  # fmt: skip
    done = subprocess.run(cmd, cwd=TRANSFORM, env=env, check=False, capture_output=True, text=True)
    if done.returncode:
        print(f"the second build failed (dbt exit {done.returncode}):\n{done.stdout[-3000:]}")
        return 1
    first = build_manifest.read_outputs(FIRST)["tables"]
    second = build_manifest.output_digest(db, **build_manifest.run_identity(run_dir))["tables"]
    if found := differing(first, second):
        print("a second build of the same pin gave different tables:\n  " + "\n  ".join(found))
        return 1
    print(f"ok  repeat build: all {len(second)} tables are the same as the first build's")
    return 0


if __name__ == "__main__":
    sys.exit(main())
