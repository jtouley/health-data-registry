"""refresh.yml: a blocked load's lake is kept for the private raw archive (#152), and still never published."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
JOBS: dict[str, Any] = yaml.safe_load((ROOT / ".github" / "workflows" / "refresh.yml").read_text("utf-8"))[
    "jobs"
]


def step(job: str, start: str) -> dict[str, Any]:
    return next(s for s in JOBS[job]["steps"] if s.get("name", "").startswith(start))


def test_a_blocked_loads_lake_is_kept_for_the_raw_archive() -> None:
    names = [s.get("name", "") for s in JOBS["fetch"]["steps"]]
    keep = step("fetch", "Hand this source's lake")
    assert names.index("Fetch the source into a fresh lake") < names.index(keep["name"])
    # Not always(): a cancelled run uploads nothing. Not the default success(): a failed fetch's lake is the one a
    # maintainer most needs to inspect.
    assert keep["if"] == "${{ !cancelled() && github.ref == 'refs/heads/main' }}"
    assert JOBS["raw"]["needs"] == ["plan", "fetch", "last-good", "verify"]
    assert JOBS["raw"]["if"].startswith("${{ !cancelled() && needs.verify.result == 'success' &&")


def test_a_blocked_load_is_never_built_published_or_taken_for_a_good_pull() -> None:
    keep = step("fetch", "Hand this source's lake")
    # The build takes pull/ and kept/ only, so only a good load may be under pull/.
    assert keep["env"]["KIND"] == "${{ job.status == 'success' && 'pull' || 'blocked' }}"
    for job in ("transform", "publish"):
        take = step(job, "Take the build's lake")["run"]
        assert "/pull" in take and "/kept" in take and "blocked" not in take, job
    assert "for kind in pull blocked" in step("raw", "Take this run's pulls")["run"]


def test_every_job_that_holds_the_hand_offs_token_runs_only_a_verified_commit_of_main() -> None:
    for name in ("fetch", "last-good", "raw", "clear"):
        assert "verify" in JOBS[name]["needs"] or name == "clear", name
        assert "needs.verify.result == 'success'" in JOBS[name]["if"], name
    assert JOBS["transform"]["needs"] == ["plan", "last-good"]  # which waits for verify


def test_only_an_uploaded_release_sets_a_sources_last_good_pull() -> None:
    keep = step("publish", "Keep each source's last good pull")
    assert keep["if"] == "${{ steps.served.outputs.tag != '' }}" and "keep-good" in keep["run"]
    others = [
        s["run"]
        for name, job in JOBS.items()
        if name != "publish"
        for s in job.get("steps", [])
        if "run" in s
    ]
    assert not any("keep-good" in run or "good/" in run for run in others)


def test_the_transforms_only_token_is_on_the_step_before_any_third_party_code() -> None:
    steps = JOBS["transform"]["steps"]
    holding = [i for i, s in enumerate(steps) if "secrets." in yaml.safe_dump(s)]
    assert holding == [
        i for i, s in enumerate(steps) if s.get("name") == "Take the build's lake (private bucket)"
    ]
    assert holding[0] < next(i for i, s in enumerate(steps) if "dbt deps" in s.get("name", ""))


def test_the_transform_and_the_publish_need_a_pull_of_every_source_and_a_verified_commit() -> None:
    assert "needs.last-good.result == 'success'" in JOBS["transform"]["if"]
    for name in ("last-good", "transform", "verify"):
        assert f"needs.{name}.result == 'success'" in JOBS["publish"]["if"], name


def test_verify_runs_for_single_source_refresh_so_raw_can_archive() -> None:
    assert "inputs.source" not in JOBS["verify"]["if"]
