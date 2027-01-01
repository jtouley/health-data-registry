"""refresh.yml: a blocked load's lake is kept for the private raw archive (#152), and still never published."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import registry
from health_data_registry.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / ".github" / "workflows"
JOBS: dict[str, Any] = yaml.safe_load((FLOWS / "refresh.yml").read_text("utf-8"))["jobs"]
# The job of one source, in the workflow the fetch job calls for each group.
FETCH: dict[str, Any] = yaml.safe_load((ROOT / JOBS["fetch"]["uses"]).read_text("utf-8"))["jobs"]["fetch"]


def step(job: str, start: str) -> dict[str, Any]:
    steps = (FETCH if job == "fetch" else JOBS[job])["steps"]
    return next(s for s in steps if s.get("name", "").startswith(start))


def test_a_blocked_loads_lake_is_kept_for_the_raw_archive() -> None:
    names = [s.get("name", "") for s in FETCH["steps"]]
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
        for name, job in [*JOBS.items(), ("fetch", FETCH)]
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


def test_a_run_whose_every_load_is_blocked_still_builds_and_publishes_from_the_last_good_pulls() -> None:
    for job in ("transform", "publish"):
        take = step(job, "Take the build's lake")
        assert "--require" not in take["run"] and "[ ! -d lake/datasets ]" in take["run"], job
        # The build and its pin see the same setting: it is the whole job's, never one step's.
        assert JOBS[job]["env"]["HDR_CHECKS_QUALIFY"] == "1", job
        assert not any("HDR_CHECKS_QUALIFY" in (s.get("env") or {}) for s in JOBS[job]["steps"]), job


def test_the_hand_off_is_cleared_only_when_every_job_that_reads_it_is_done() -> None:
    assert "notes" in JOBS["clear"]["needs"] and "'skipped'" in yaml.safe_dump(JOBS["clear"])


def test_the_publish_job_takes_the_lake_with_the_read_only_token_first() -> None:
    token = step("publish", "Take the build's lake")["env"]["HF_TOKEN"]
    assert token.startswith("${{ secrets.HF_HANDOFF_READ_TOKEN || ")


def test_no_two_sources_on_one_host_are_fetched_at_once(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The plan step's own script, on the real catalog: one group per host (a Socrata source alone), and the called
    # workflow runs a group's sources one at a time.
    script = step("plan", "List sources")["run"].split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]
    (tmp_path / "plan.py").write_text(script, encoding="utf-8")
    monkeypatch.setattr(registry, "load_registry", lambda: catalogue)
    monkeypatch.setenv("ONLY", "")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    runpy.run_path(str(tmp_path / "plan.py"))
    out = dict(line.split("=", 1) for line in (tmp_path / "outputs").read_text().splitlines())
    groups = json.loads(out["groups"])
    assert json.loads(out["hosts"]) == list(groups)
    assert sorted(s for group in groups.values() for s in group) == sorted(json.loads(out["sources"]))
    for name, group in groups.items():
        for source in group:
            read = catalogue.get(source).entry.source
            if read.kind == "socrata":
                assert group == [source]
            else:
                assert name == read.host, f"{source} is apart from its host"
    assert any(len(group) > 1 for group in groups.values())

    assert JOBS["fetch"]["strategy"] == {
        "fail-fast": False,
        "matrix": {"host": "${{ fromJSON(needs.plan.outputs.hosts) }}"},
    }
    assert FETCH["strategy"]["max-parallel"] == 1 and FETCH["strategy"]["fail-fast"] is False
    assert JOBS["fetch"]["with"]["sources"].count("[matrix.host]") == 1
    assert (
        FETCH["name"] == "Fetch"
    )  # GitHub adds "(<source>)", and scripts/crawl_slo.py finds the job by both
    assert set(JOBS["fetch"]["secrets"]) == {"HF_TOKEN", "HF_CRAWL_TOKEN"}  # by name, never `inherit`


def test_the_failure_streak_is_taken_before_the_fetch_and_never_stored_over_what_wasnt_read() -> None:
    names = [s.get("name", "") for s in FETCH["steps"]]
    take, read = step("fetch", "Take this source's failure streak"), step("fetch", "Fetch the source")
    assert names.index(take["name"]) < names.index(read["name"])
    # Only main carries it, and the step that reads the publisher holds no token.
    assert take["if"] == "${{ github.ref == 'refs/heads/main' }}" and "env" not in read
    assert (
        'echo "STREAK_READ=true"' in take["run"] and "::warning::" in take["run"]
    )  # unreadable: fetch anyway
    kept = step("fetch", "Hand this source's lake")
    assert kept["env"]["FETCHED"] == "${{ steps.fetch.outcome }}"
    assert '--read "${STREAK_READ:-false}" --fetched "$FETCHED"' in kept["run"]


def test_the_private_text_report_stops_nothing_and_keeps_its_copies_out_of_the_lake() -> None:
    names = [s.get("name", "") for s in JOBS["publish"]["steps"]]
    report = step("publish", "Report possible private text")
    assert names.index(report["name"]) == names.index(step("publish", "Stage the release")["name"]) + 1
    assert report["continue-on-error"] is True
    assert "held=$(mktemp -d)" in report["run"] and "trap 'rm -rf \"$held\"' EXIT" in report["run"]
    assert '--lake "$held"' in report["run"] and "HDR_LAKE" not in report["run"]


@pytest.mark.parametrize(
    ("left_out", "named"), [('["a","b"]', "leaves them out: a, b."), ("[]", ""), ("", "")]
)
def test_the_failure_issue_names_the_sources_left_out(tmp_path: Path, left_out: str, named: str) -> None:
    (tmp_path / "scripts").mkdir()
    alert = tmp_path / "scripts" / "alert_issue.sh"
    alert.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > said\n')
    alert.chmod(0o755)
    told = step("report-failure", "Open or comment")
    assert told["env"]["LEFT_OUT"] == "${{ needs.last-good.outputs.left_out }}"
    (tmp_path / "step.sh").write_text(told["run"])
    env = {"PATH": os.environ["PATH"], "LEFT_OUT": left_out, "RUN_URL": "url"}
    subprocess.run(["/bin/bash", "-eo", "pipefail", "step.sh"], cwd=tmp_path, env=env, check=True)
    said = (tmp_path / "said").read_text()
    assert (named in said) if named else ("Never published" not in said)


def test_every_export_and_both_build_jobs_are_told_what_was_left_out() -> None:
    exports = [s["run"] for s in JOBS["publish"]["steps"] if "export-public" in s.get("run", "")]
    assert len(exports) == 2 and all('--left-out "$HDR_LEFT_OUT"' in run for run in exports)
    for job in ("transform", "publish"):
        assert JOBS[job]["env"]["HDR_LEFT_OUT"] == "${{ needs.last-good.outputs.left_out }}", job
        assert "last-good" in JOBS[job]["needs"], job


@pytest.mark.parametrize(("left_out", "code"), [('["two"]', 0), ("[]", 1), ("", 1), ("two", 1)])
def test_the_snapshot_check_never_passes_on_a_list_it_cant_read(
    tmp_path: Path, left_out: str, code: int
) -> None:
    held = step("publish", "Every public source has a snapshot")
    assert held["shell"] == "bash"  # GitHub then runs it with pipefail
    (tmp_path / "lake" / "datasets" / "one").mkdir(parents=True)
    (tmp_path / "lake" / "datasets" / "one" / "LATEST").write_text("x")
    (tmp_path / "step.sh").write_text(held["run"])
    env = {"PATH": os.environ["PATH"], "SOURCES": '["one","two"]', "HDR_LEFT_OUT": left_out}
    ran = subprocess.run(["/bin/bash", "-eo", "pipefail", "step.sh"], cwd=tmp_path, env=env, check=False)
    assert (ran.returncode != 0) == bool(code)
