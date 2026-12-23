"""A corrupt raw object stops its staging model in a real dbt build, skips what is built on it, and holds the gate.

`make transform` runs this after the fixture build (#280). It copies the synthetic fixture lake under
transform/target/ (ignored), changes the bytes of one source's records file so its sha256 is no longer the one the
build pin names (a raw object corrupted after it was pinned), and runs `dbt build --select stg_<id>+` against a copy
of the fixture build's DuckDB file, with the same pin. It then reads the run record and checks:

    stg_<id>         status error, with the dbt_raw plugin's own refusal as its message (the copy's sha256
                     differs from the pin), so an error for any other reason doesn't count
    everything below status skipped: every node built on stg_<id>, however far down (dbt's child_map in the
                     run's manifest, walked to the end)
    the gate         release_gate.read_build names stg_<id> as the one model that failed and the children as
                     skipped. The run selects only stg_<id>+, so the gate would hold it for the models it didn't
                     build anyway; what this shows is that the gate reads the failure and the skips.

Nothing it writes is kept. Exit 1, naming what differed and printing the end of dbt's output, when any of the three
is not so or dbt could not run.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from health_data_registry import build_manifest, release_gate

TRANSFORM = Path(__file__).resolve().parent.parent / "transform"
TARGET = TRANSFORM / "target"
GOOD_DB = TARGET / "ci.duckdb"
PIN = TARGET / "build-pin.json"
LAKE = TRANSFORM.parent / "tests" / "fixtures" / "transform"
SOURCE = "cdc_haicviz_cdi"  # small, with an intermediate and a mart built on it
REFUSAL = "no longer holds the bytes the build pinned"  # dbt_raw's refusal of a changed raw object


def _downstream(child_map: dict[str, list[str]], node: str) -> set[str]:
    """Everything built on `node`, however far down (its tests, the intermediate model, the mart and theirs)."""
    seen: set[str] = set()
    todo = list(child_map.get(node, []))
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            todo += child_map.get(n, [])
    return seen


def main() -> int:
    if not GOOD_DB.is_file() or not PIN.is_file():
        print(f"run the fixture build first (make transform): {GOOD_DB.name} or {PIN.name} is missing")
        return 1
    work = TARGET / "corrupt-raw"
    shutil.rmtree(work, ignore_errors=True)
    lake = work / "lake"
    shutil.copytree(LAKE, lake)
    files = sorted((lake / "raw_records" / SOURCE).glob("*.ndjson"))
    if len(files) != 1:
        print(f"{SOURCE}: expected one records file in the fixture lake, found {len(files)}")
        return 1
    with files[0].open("a", encoding="utf-8") as f:
        f.write("\n")  # one byte more: the object's sha256 is no longer the pinned one
    db = work / "corrupt.duckdb"
    shutil.copyfile(GOOD_DB, db)
    run_dir = work / "target"
    env = {
        **os.environ,
        "HDR_LAKE": str(lake),
        "HDR_BUILD_PIN": str(PIN),
        "DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID": build_manifest.build_id_of(build_manifest.read_pin(PIN)),
        "HDR_TRANSFORM_DB": str(db),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    cmd = ["dbt", "build", "--profiles-dir", ".", "--project-dir", ".", "--target-path", str(run_dir),
           "--log-path", str(work / "logs"), "--select", f"stg_{SOURCE}+"]  # fmt: skip
    done = subprocess.run(cmd, cwd=TRANSFORM, env=env, check=False, capture_output=True, text=True)
    results_path = run_dir / "run_results.json"
    if done.returncode not in (0, 1) or not results_path.is_file():
        print(f"dbt could not run the corrupt-raw build (exit {done.returncode}):\n{done.stdout[-3000:]}")
        return 1
    run = json.loads(results_path.read_text())["results"]
    results = {r["unique_id"]: r["status"] for r in run}
    messages = {r["unique_id"]: str(r.get("message") or "") for r in run}
    manifest = json.loads((run_dir / "manifest.json").read_text())
    stg = f"model.health_data_registry.stg_{SOURCE}"
    children = _downstream(manifest["child_map"], stg) & set(results)
    problems = []
    if results.get(stg) != "error":
        problems.append(f"stg_{SOURCE} ended {results.get(stg)!r}, not 'error'")
    elif REFUSAL not in messages.get(stg, ""):
        problems.append(
            f"stg_{SOURCE} failed, but not with dbt_raw's refusal of the changed records: {messages[stg]!r}"
        )
    if not children:
        problems.append(f"stg_{SOURCE} has no children in the run, so nothing shows they are skipped")
    problems += [
        f"{c} ended {results[c]!r}, not 'skipped'" for c in sorted(children) if results[c] != "skipped"
    ]
    # The run builds only stg_<id> and its children, so the gate also lists every other model as not built; what
    # matters here is that it names this failure and these skips among its reasons to hold.
    build = release_gate.read_build(run_dir)
    failed = {e["model"] for e in build.model_errors if e.get("error") != "not built"}
    skipped = {s["node"] for s in build.skipped}
    if failed != {f"stg_{SOURCE}"}:
        problems.append(f"the gate names {sorted(failed)} as failed, not stg_{SOURCE} alone")
    want_skipped = {manifest["nodes"][c]["name"] for c in children if c in manifest["nodes"]}
    if not want_skipped <= skipped:
        problems.append(f"the gate doesn't name {sorted(want_skipped - skipped)} as skipped")
    shutil.rmtree(work, ignore_errors=True)
    if problems:
        print("a corrupt raw object did not stop the build as it should:\n  " + "\n  ".join(problems))
        print(f"the end of dbt's output:\n{done.stdout[-3000:]}")
        return 1
    print(
        f"ok  corrupt raw object: stg_{SOURCE} refused its changed records, {len(children)} nodes built on it skipped,"
        " and the gate names both"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
