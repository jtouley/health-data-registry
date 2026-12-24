"""The release gate passes the build the weekly refresh makes: a normal lake build, on the synthetic fixtures.

`make transform` runs this beside its own fixture build, which turns the live-only and private-tier models on and so
never shows what the gate expects of a build that leaves them off. This pins a copy of the fixture lake, runs a plain
`dbt build` (no vars) as the transform job of refresh.yml does, digests its tables and gives the run record to
release_gate.read_build with the models and checks expected_from names, so a gate that waits for something a normal
build never makes fails here before it holds a refresh. A failed data check only qualifies, as on the refresh.

The `gate` command itself is not run: it also holds a build of uncommitted code, which is every build made while
developing. release_gate.run, which the command calls, is.

It is also the ingest smoke test (tests/ingest_smoke_helpers.py), so the steps are proven joined up and not only
one by one: before the pin, a made-up partial per adapter type is taken into the copy of the lake by the real refresh
or ingest, from a fake publisher (offline, so a publisher outage fails nothing); after the gate, dbt's staging models
hold those snapshots, the lake is exported as a release, and the MCP server answers from that release for public
sources and from the lake for private-tier and live ones, none of whose data is in the release. Last, every tool the
server lists is called on that lake.

Everything it writes is under transform/target/gate-normal/ (ignored). Exit 1, with the gate's reason and the end of
dbt's output, when the gate would hold the build.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # the smoke test's samples are under tests/

from health_data_registry import build_manifest, release_gate  # noqa: E402
from health_data_registry.publish import export_public  # noqa: E402
from health_data_registry.registry import load_registry  # noqa: E402
from tests import ingest_smoke_helpers as smoke  # noqa: E402

TRANSFORM = ROOT / "transform"
WORK = TRANSFORM / "target" / "gate-normal"
LAKE = ROOT / "tests" / "fixtures" / "transform"


def _run(cmd: list[str], env: dict[str, str], cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env=env, check=False, capture_output=True, text=True)


def main() -> int:
    shutil.rmtree(WORK, ignore_errors=True)
    lake, target, db = WORK / "lake", WORK / "target", WORK / "normal.duckdb"
    shutil.copytree(LAKE, lake)
    registry = load_registry(ROOT)
    if missing := smoke.uncovered(registry):
        print(
            "the ingest smoke test (tests/ingest_smoke_helpers.py) is incomplete:\n  " + "\n  ".join(missing)
        )
        return 1
    served = {sample.source: smoke.take_in(registry, sample, lake) for sample in smoke.SAMPLES}
    pin = target / build_manifest.PIN_FILE
    env = {
        **os.environ,
        "HDR_LAKE": str(lake),
        "HDR_CHECKS_QUALIFY": "1",  # as refresh.yml's transform job: a failed data check is reported as a warning
        "HDR_BUILD_PIN": str(pin),
        "HDR_TRANSFORM_DB": str(db),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    pinned = _run(["health-data-registry", "pin-build", "--id-only", "--out", str(pin)], env)
    if pinned.returncode:
        print(f"the normal build's inputs could not be pinned:\n{pinned.stderr[-3000:]}")
        return 1
    env["DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID"] = pinned.stdout.strip()
    cmd = ["dbt", "build", "--profiles-dir", ".", "--project-dir", ".", "--target-path", str(target),
           "--log-path", str(WORK / "logs")]  # fmt: skip
    built = _run(cmd, env, TRANSFORM)  # its exit status is not used: the gate reads its run record
    outputs_file = target / build_manifest.OUTPUTS_FILE
    digest = ["health-data-registry", "digest-build", "--db", str(db), "--target", str(target),
              "--out", str(outputs_file)]  # fmt: skip
    digested = _run(digest, env)
    if digested.returncode:
        print(f"the normal build was not digested:\n{digested.stderr[-3000:]}")
        print(
            f"dbt exited {built.returncode}; the end of its output:\n{built.stdout[-3000:]}\n{built.stderr[-3000:]}"
        )
        return 1
    inputs = build_manifest.read_pin(pin)
    outputs = build_manifest.read_outputs(outputs_file)
    build_id = build_manifest.build_id_of(inputs)
    passed, said = release_gate.run(
        target,
        lake / "ops",
        expected=release_gate.expected_from(registry),
        inputs=inputs,
        problems=release_gate.digest_problems(target, outputs, build_id),
        lake=lake,
        outputs=outputs,
    )
    if not passed:
        print(f"the release gate would hold a normal lake build: {said}")
        print(f"the end of dbt's output:\n{built.stdout[-3000:]}")
        return 1
    print(f"ok  normal lake build: {said}")
    for sample in smoke.SAMPLES:
        if sample.route == smoke.REFRESH:
            smoke.staged(db, lake, sample)
    release = WORK / "release"
    export_public(smoke.sampled(registry), lake, str(release), build=build_id)
    smoke.answers_from_release(registry, release, WORK, served)
    smoke.answers_from_lake(registry, lake, served)
    smoke.every_tool(registry, lake)
    print(f"ok  ingest smoke test: {len(smoke.SAMPLES)} samples, from the publisher's bytes to an MCP answer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
