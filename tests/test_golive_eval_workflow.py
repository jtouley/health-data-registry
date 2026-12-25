""".github/workflows/golive-eval.yml: the rules a later edit could drop without any run failing (#721, #831, #832)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "golive-eval.yml"


def workflow() -> dict[Any, Any]:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


@pytest.fixture(scope="module")
def jobs() -> dict[str, Any]:
    jobs = workflow()["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in job["steps"] if str(s.get("name", "")).startswith(name))


def test_the_model_ids_are_looked_up_before_any_dataset_job(jobs: dict[str, Any]) -> None:
    models = jobs["models"]
    assert models["environment"] == "eval" and models["permissions"] == {}
    assert "models" in jobs["run"]["needs"] and "models" in jobs["export"]["needs"]
    assert "needs.models.result == 'success'" in jobs["export"]["if"]
    look = step(models, "Look up each model id")
    for role in ("WRITER", "ANSWERER", "JUDGE"):
        assert look["env"][f"{role}_MODEL"] == f"${{{{ needs.plan.outputs.{role.lower()}_model }}}}"
        assert f"{role.lower()}_model" in jobs["plan"]["outputs"]
    run = look["run"]
    # The key reaches curl on stdin, never on a command line, and a missing key fails closed.
    assert "| curl" in run and "-H @-" in run and '[ -n "$ANTHROPIC_API_KEY" ]' in run
    assert 'exit "$bad"' in run


def test_the_age_key_is_matched_to_the_configs_before_anything_is_spent(jobs: dict[str, Any]) -> None:
    names = [str(s.get("name", "")) for s in jobs["run"]["steps"]]
    check = step(jobs["run"], "The age key is the one the config names")
    write = next(i for i, n in enumerate(names) if n.startswith("Write, register, answer"))
    assert names.index(check["name"]) < write
    assert check["if"] == "env.SEAL == 'age'" and "golive_run check-recipient" in check["run"]
    assert "exit 1" in check["run"]


def test_a_timed_out_job_still_keeps_the_sets_it_finished(jobs: dict[str, Any]) -> None:
    keep = step(jobs["run"], "Keep the records")
    assert keep["if"] == "always()"
    loop = step(jobs["run"], "Write, register, answer")["run"]
    record = loop.index('cp "$d/out/record.json" "$OUT/record-$i.json"')
    assert loop.index('cp control_plane/readiness_runs/sets.jsonl "$OUT/sets.jsonl"', record) < loop.index(
        "done"
    )


def test_parallel_dataset_jobs_slow_their_pace_by_how_many_run_at_once(jobs: dict[str, Any]) -> None:
    run = jobs["run"]
    assert run["strategy"]["max-parallel"] == "${{ fromJSON(needs.plan.outputs.max_parallel) }}"
    assert run["env"]["HDR_PACE_SCALE"] == "${{ needs.plan.outputs.max_parallel }}"


def test_only_a_run_by_hand_with_named_datasets_starts_it() -> None:
    """Hard rule 17: optional, never scheduled, never started by a push or a pull request."""
    triggers = workflow()[True]  # YAML 1.1 reads the key `on` as true
    assert list(triggers) == ["workflow_dispatch"]
    datasets = triggers["workflow_dispatch"]["inputs"]["datasets"]
    assert datasets["required"] is True and datasets["type"] == "string"


def test_the_named_datasets_reach_the_shell_through_env_alone(jobs: dict[str, Any]) -> None:
    check = step(jobs["plan"], "Run from main")
    assert check["env"] == {"DATASETS": "${{ inputs.datasets }}"}
    assert not [s for j in jobs.values() for s in j["steps"] if "${{" in str(s.get("run", ""))]
    plan = step(jobs["plan"], "Plan")
    assert plan["env"]["ASKED"] == f"${{{{ steps.{check['id']}.outputs.datasets }}}}"
    assert '--datasets "$ASKED"' in plan["run"]
    assert "None of the named datasets can be run" in plan["run"]


def test_a_run_off_main_is_refused_before_any_secret(jobs: dict[str, Any]) -> None:
    plan = jobs["plan"]
    assert plan["steps"][0]["name"].startswith("Run from main") and "if" not in plan["steps"][0]
    assert "environment" not in plan and "secrets." not in yaml.safe_dump(plan)
    # Every job that can read a secret waits for plan to pass, and writes need main too.
    assert "plan" in jobs["check-env"]["needs"]
    for name in ("models", "run", "export"):
        assert jobs[name]["environment"] == "eval" and "check-env" in jobs[name]["needs"]
        assert "always()" not in str(jobs[name].get("if", ""))
    for name in ("check-env", "export", "pull-request"):
        assert "github.ref == 'refs/heads/main'" in jobs[name]["if"]


def check_datasets(jobs: dict[str, Any], tmp_path: Path, datasets: str, ref: str) -> tuple[int, str]:
    """The first plan step, run as the runner runs it: its exit code and what it wrote to GITHUB_OUTPUT."""
    out = tmp_path / "output"
    out.write_text("")
    env = {"PATH": "/usr/bin:/bin", "DATASETS": datasets, "GITHUB_REF": ref, "GITHUB_OUTPUT": str(out)}
    (tmp_path / "step.sh").write_text(step(jobs["plan"], "Run from main")["run"], encoding="utf-8")
    done = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    return done.returncode, out.read_text()


def test_the_list_of_ids_is_passed_on_comma_separated(jobs: dict[str, Any], tmp_path: Path) -> None:
    asked = "cdc_a, cdc_b\ncdc_c2,,"
    assert check_datasets(jobs, tmp_path, asked, "refs/heads/main") == (0, "datasets=cdc_a,cdc_b,cdc_c2\n")


@pytest.mark.parametrize(
    "datasets", ["", " , ", "Cdc_a", "1cdc", "cdc-a", "cdc_a;id", "cdc_a $(id)", "cdc_a *", "cdc_a\n::x"]
)
def test_an_empty_or_malformed_list_fails_closed(jobs: dict[str, Any], tmp_path: Path, datasets: str) -> None:
    assert check_datasets(jobs, tmp_path, datasets, "refs/heads/main") == (1, "")


def test_another_ref_is_refused(jobs: dict[str, Any], tmp_path: Path) -> None:
    assert check_datasets(jobs, tmp_path, "cdc_a", "refs/heads/feature") == (1, "")
