"""refresh.yml: a blocked load's lake is kept for the private raw archive (#152), and still never published."""

from __future__ import annotations

import json
import runpy
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import registry
from health_data_registry.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / ".github" / "workflows"
JOBS: dict[str, Any] = yaml.safe_load((FLOWS / "refresh.yml").read_text("utf-8"))["jobs"]


def step(job: str, start: str) -> dict[str, Any]:
    return next(s for s in JOBS[job]["steps"] if s.get("name", "").startswith(start))


def test_a_blocked_loads_lake_is_kept_for_the_raw_archive() -> None:
    names = [s.get("name", "") for s in JOBS["fetch"]["steps"]]
    keep = step("fetch", "Hand each source's lake")
    assert names.index("Fetch each source into its own fresh lake") < names.index(keep["name"])
    # Not always(): a cancelled run uploads nothing. Not the default success(): a failed fetch's lake is the one a
    # maintainer most needs to inspect.
    assert keep["if"] == "${{ !cancelled() && github.ref == 'refs/heads/main' }}"
    assert JOBS["raw"]["needs"] == ["plan", "fetch", "last-good", "verify"]
    assert JOBS["raw"]["if"].startswith("${{ !cancelled() && needs.verify.result == 'success' &&")


def test_a_blocked_load_is_never_built_published_or_taken_for_a_good_pull() -> None:
    # The build takes pull/ and kept/ only; tests/test_fetch_group.py holds that only a good load goes under pull/.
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
    # The plan step's own script, on the real catalog: one job per host, which reads its sources one at a time, but
    # for the hosts in SPLIT, which allow several readers at once.
    plan = step("plan", "List sources")
    script = plan["run"].split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]
    (tmp_path / "plan.py").write_text(script, encoding="utf-8")
    monkeypatch.setattr(registry, "load_registry", lambda: catalogue)
    monkeypatch.setenv("ONLY", "")
    monkeypatch.setenv("SPLIT", plan["env"]["SPLIT"])
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    runpy.run_path(str(tmp_path / "plan.py"))
    out = dict(line.split("=", 1) for line in (tmp_path / "outputs").read_text().splitlines())
    groups, split = json.loads(out["groups"]), json.loads(plan["env"]["SPLIT"])
    assert json.loads(out["names"]) == list(groups)
    assert sorted(s for group in groups.values() for s in group) == sorted(json.loads(out["sources"]))
    readers: dict[str, int] = {}
    for name, group in groups.items():
        (host,) = {catalogue.get(source).entry.source.host for source in group}
        readers[host] = readers.get(host, 0) + 1
        assert name.startswith(host)
    assert readers.items() >= split.items()
    assert all(n == 1 for host, n in readers.items() if host not in split)
    shared = sorted(len(group) for name, group in groups.items() if name not in readers)
    assert shared[-1] - shared[0] <= 1  # shared out evenly

    fetch = JOBS["fetch"]
    assert fetch["strategy"] == {
        "fail-fast": False,
        "matrix": {"host": "${{ fromJSON(needs.plan.outputs.names) }}"},
    }
    assert fetch["env"]["SOURCES"] == "${{ toJSON(fromJSON(needs.plan.outputs.groups)[matrix.host]) }}"
    assert fetch["name"] == "Fetch"  # GitHub adds "(<host>)", and scripts/crawl_slo.py finds the job by both


def test_the_step_that_reads_publishers_holds_no_token_and_leaves_time_to_hand_on() -> None:
    names = [s.get("name", "") for s in JOBS["fetch"]["steps"]]
    take, read = step("fetch", "Take each source's failure streak"), step("fetch", "Fetch each source")
    kept, said = step("fetch", "Hand each source's lake"), step("fetch", "Say which sources")
    assert [s["name"] for s in (take, read, kept, said)] == names[-4:]
    assert take["if"] == "${{ github.ref == 'refs/heads/main' }}" and "env" not in read
    assert "secrets." not in yaml.safe_dump([JOBS["fetch"]["env"], read, said])
    # The step's limit ends it as failed, not cancelled, so what was pulled is still handed on.
    assert read["timeout-minutes"] < JOBS["fetch"]["timeout-minutes"]
    assert said["if"] == "${{ !cancelled() }}"


def test_the_private_text_report_stops_nothing_and_keeps_its_copies_out_of_the_lake() -> None:
    names = [s.get("name", "") for s in JOBS["publish"]["steps"]]
    report = step("publish", "Report possible private text")
    assert names.index(report["name"]) == names.index(step("publish", "Stage the release")["name"]) + 1
    assert report["continue-on-error"] is True
    assert "held=$(mktemp -d)" in report["run"] and "trap 'rm -rf \"$held\"' EXIT" in report["run"]
    assert '--lake "$held"' in report["run"] and "HDR_LAKE" not in report["run"]
