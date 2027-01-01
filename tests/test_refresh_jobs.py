"""The weekly refresh's own commands, in order, offline (#1150): the run scripts are read from refresh.yml, so an
edit there that breaks a later step fails here. Not run: dbt and the release gate (tests/test_ingest_smoke.py runs
them; a recorded passing build stands in), the gate's state, and the raw archive's upload."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry.registry import load_registry
from tests.conftest import CATALOG, CONTRACT, SEMANTIC, pass_toy_build
from tests.publish_helpers import write_hub_registry
from tests.refresh_helpers import CLIENT, ROOT, serve

WORKFLOW: dict[str, Any] = yaml.safe_load((ROOT / ".github" / "workflows" / "refresh.yml").read_text("utf-8"))
# Steps that set up the runner, or need what this test leaves out. Every other `run` step is run, in order.
NOT_RUN = (
    "Install dependencies",
    "Set the time for trying again",
    "Fix the run date",
    "Can the private raw archive be written?",
    "Upload raw bytes and fetch logs",
    "Restore the release gate's state",
    "Release gate",
    "Name the data checks that failed",
    "Keep the release gate's state",
)
FAILS = "toy_c"
COMMON = {"HF_TOKEN": "fake", "HDR_PRIVATE_HF_OWNER": "", "HDR_HF_OWNER": "", "OPS_REPO": ""}


@pytest.fixture
def world(tmp_path: Path) -> Iterator[dict[str, str]]:
    """Three made-up public sources (and a private one), a `uv` that runs the real commands, and the fake Hub."""
    registry = write_hub_registry(tmp_path / "registry")
    (registry / "control_plane").mkdir()
    for name in ("golive.yaml", "research_tags.yaml"):  # `validate` reads them
        (registry / "control_plane" / name).write_text((ROOT / "control_plane" / name).read_text("utf-8"))
    for name, dataset in (("toy_b", "toyb-toyb"), (FAILS, "toyc-toyc")):
        for folder, text, ending in (
            ("catalog", CATALOG, "yaml"),
            ("contracts", CONTRACT, "odcs.yaml"),
            ("semantic", SEMANTIC, "yaml"),
        ):
            made = text.replace("toy_cases", name).replace("toy0-toy0", dataset)
            if folder == "catalog":
                made = made.replace("research_areas: [infectious_disease]\n",
                                    "research_areas: [infectious_disease]\nid_areas: [respiratory]\n")  # fmt: skip
            (registry / folder / f"{name}.{ending}").write_text(made)
    with tempfile.TemporaryDirectory() as sockets:  # a unix socket's path has to be short
        address = f"{sockets}/uv"
        shim = tmp_path / "bin" / "uv"
        shim.parent.mkdir()
        shim.write_text(CLIENT.format(python=sys.executable, socket=address))
        shim.chmod(0o755)
        fresh = multiprocessing.get_context("spawn")
        ready = fresh.Event()
        server = fresh.Process(target=serve, args=(address, ready), daemon=True)
        server.start()
        try:
            assert ready.wait(60), "the command server didn't start"
            yield {
                "PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(tmp_path),
                "HDR_REGISTRY": str(registry),
                "FAKE_HUB": str(tmp_path / "hub"),
            }
        finally:
            server.kill()
            server.join()


class Run:
    """One refresh run: each job in its own empty workspace, with the values GitHub would fill in."""

    def __init__(self, world: dict[str, str], tmp: Path, number: str, date: str) -> None:
        self.world, self.root = world, tmp / f"run-{number}"
        self.values = {"GITHUB_RUN_ID": number, "RUN_DATE": date}
        self.failed: list[str] = []

    def _env(self, spec: Any, step: Any, ws: Path, values: dict[str, str], status: str) -> dict[str, str]:
        """The step's environment; a `${{ }}` this test doesn't fill in fails, so a new one can't pass unseen."""
        env = {**self.world, **self.values, "GITHUB_OUTPUT": str(ws / "outputs"), "RUNNER_TEMP": str(ws)}
        env["GITHUB_ENV"] = str(ws / "env")  # what a step sets for the steps after it
        if (ws / "env").is_file():
            env.update(line.split("=", 1) for line in (ws / "env").read_text("utf-8").splitlines())
        for key, value in {**spec.get("env", {}), **step.get("env", {})}.items():
            value = str(value).replace("${{ github.workspace }}", str(ws))
            if key == "KIND":  # test_refresh_workflow.py holds the expression itself
                value = "pull" if status == "success" else "blocked"
            if key == "FETCHED":
                value = "success" if status == "success" else "failure"
            value = values.get(key, value)
            assert "${{" not in value, f"{step['name']!r} needs a value for {key}"
            env[key] = value
        return env

    def job(self, name: str, values: dict[str, str], *, workspace: str = "", merged: Any = None) -> Path:
        ws = self.root / (workspace or name)
        ws.mkdir(parents=True)
        spec, status = WORKFLOW["jobs"][name], "success"
        if "uses" in spec:  # the fetch job calls a workflow whose job of the same name runs one source
            spec = yaml.safe_load((ROOT / spec["uses"]).read_text("utf-8"))["jobs"][name]
        for step in spec["steps"]:
            title = step.get("name", "")
            after_a_failure = status != "success" and "!cancelled()" not in step.get("if", "")
            if "run" not in step or title.startswith(NOT_RUN) or after_a_failure:
                continue
            if merged is not None and title.startswith("Every public source"):
                merged(ws)  # where the transform job's build and the release gate come between
            (ws / "step.sh").write_text(step["run"], encoding="utf-8")
            done = subprocess.run(
                ["/bin/bash", "-e", "step.sh"],
                cwd=ws,
                env=self._env(spec, step, ws, values, status),
                check=False,
            )
            if done.returncode:  # pytest shows what the step printed
                assert name == "fetch" and values["SOURCE"] in self.failed, f"{title!r} failed"
                status = "failure"
        return ws

    def refresh(self, *, down: str = "") -> Path:
        """plan, a fetch per source, last-good, raw, publish and clear. Returns the publish job's workspace."""
        self.failed = [down] if down else []
        plan = self.job("plan", {"ONLY": ""})
        out = dict(line.split("=", 1) for line in (plan / "outputs").read_text().splitlines())
        common = COMMON
        for source in [s for group in json.loads(out["groups"]).values() for s in group]:
            fails = {"FAKE_DOWN": "toyc-toyc"} if source in self.failed else {}
            self.world.update(fails)
            self.job("fetch", {**common, "SOURCE": source}, workspace=f"fetch-{source}")
            self.world.pop("FAKE_DOWN", None)
        listed = {**common, "PUBLIC": out["public"], "SOURCES": out["public"]}
        found = self.job("last-good", listed)
        left_out = dict(line.split("=", 1) for line in (found / "outputs").read_text().splitlines())[
            "left_out"
        ]
        listed["HDR_LEFT_OUT"] = left_out
        self.job("raw", common)

        def passed(ws: Path) -> None:
            pass_toy_build(load_registry(Path(self.world["HDR_REGISTRY"])), ws / "lake")

        publish = self.job("publish", listed, merged=passed)
        self.job("clear", {**common, "DONE": "false" if down else "true"})
        return publish


def released(world: dict[str, str], tag: str) -> dict[str, Any]:
    manifest = Path(world["FAKE_HUB"]) / "data" / "tags" / tag / "manifest.json"
    sources: dict[str, Any] = json.loads(manifest.read_text())["sources"]
    return sources


def test_a_new_source_that_fails_is_left_out_until_a_run_downloads_it(
    world: dict[str, str], tmp_path: Path
) -> None:
    run = Run(world, tmp_path, "1", "2026-12-15")
    run.refresh(down=FAILS)
    first = released(world, "release-2026-12-15")
    assert [first[s]["hosted"] for s in ("toy_b", FAILS, "toy_cases")] == [True, False, True]
    assert first[FAILS]["snapshot"] is None and first[FAILS]["not_published"]
    assert not (Path(world["FAKE_HUB"]) / "bucket" / "good" / FAILS).exists()

    Run(world, tmp_path, "2", "2026-12-22").refresh()
    assert released(world, "release-2026-12-22")[FAILS]["hosted"]
    # Once released, a failure falls back on its last good pull as any other source does.
    Run(world, tmp_path, "3", "2026-12-29").refresh(down=FAILS)
    assert released(world, "release-2026-12-29")[FAILS]["hosted"]


def test_a_source_that_fails_is_published_at_its_earlier_pull(world: dict[str, str], tmp_path: Path) -> None:
    Run(world, tmp_path, "1", "2026-12-15").refresh()
    first = released(world, "release-2026-12-15")
    # Between the runs that source's contract moves on, so its kept pull has to be rebuilt from its own raw bytes.
    contract = Path(world["HDR_REGISTRY"]) / "contracts" / f"{FAILS}.odcs.yaml"
    contract.write_text(contract.read_text().replace("version: 0.1.0\n", "version: 0.1.1\n", 1))

    run = Run(world, tmp_path, "2", "2026-12-22")
    publish = run.refresh(down=FAILS)
    second = released(world, "release-2026-12-22")

    assert sorted(first) == sorted(second) and {"toy_b", FAILS, "toy_cases"} <= set(second)
    assert second[FAILS]["snapshot"]["retrieved_at"] == first[FAILS]["snapshot"]["retrieved_at"]
    assert second[FAILS]["snapshot"]["contract_version"] == "0.1.1"
    for other in ("toy_b", "toy_cases"):
        assert second[other]["snapshot"]["retrieved_at"] > first[other]["snapshot"]["retrieved_at"]
    log = (run.root / "last-good" / "kept.txt").read_text()
    assert log.startswith(f"{FAILS} ")
    assert (run.root / "last-good" / "again" / "datasets" / FAILS / "LATEST").is_file()
    assert (publish / "release-tag").read_text() == "release-2026-12-22\n"
    # The failure is on record for the next run, though every fetch starts from an empty lake.
    streaks = Path(world["FAKE_HUB"]) / "bucket" / "streaks"
    assert [p.name for p in streaks.iterdir()] == [f"{FAILS}.json"]
    # Eight weeks of that and the source is dormant: not asked even with its publisher back, and the record kept.
    held = json.loads((streaks / f"{FAILS}.json").read_text())
    held["first_failure_at"] = "2026-01-01T00:00:00+00:00"
    (streaks / f"{FAILS}.json").write_text(json.dumps(held))
    dormant = Run(world, tmp_path, "3", "2026-12-29")
    dormant.failed = [FAILS]
    ws = dormant.job("fetch", {**COMMON, "SOURCE": FAILS})
    assert not (ws / "lake" / "datasets").exists()
    assert json.loads((streaks / f"{FAILS}.json").read_text()) == held
    # A recent failure doesn't stop the fetch, and a success ends the streak.
    held["first_failure_at"] = held["last_failure_at"] = datetime.now(UTC).isoformat()
    (streaks / f"{FAILS}.json").write_text(json.dumps(held))
    Run(world, tmp_path, "4", "2027-01-05").job("fetch", {**COMMON, "SOURCE": FAILS})
    assert not list(streaks.iterdir())
    # The failed run keeps its own hand-off folder, for a rerun of its failed jobs.
    assert (Path(world["FAKE_HUB"]) / "bucket" / "runs" / "2").is_dir()
