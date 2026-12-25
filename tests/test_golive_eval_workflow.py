""".github/workflows/golive-eval.yml: the rules a later edit could drop without any run failing (#721, #831, #832)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "golive-eval.yml"


@pytest.fixture(scope="module")
def jobs() -> dict[str, Any]:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    jobs = doc["jobs"]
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
