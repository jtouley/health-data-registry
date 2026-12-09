""".github/workflows/routing.yml and scripts/routing_container.sh: a pull request gets the public DEV set only, on
pull_request, and the sealed set runs only on main's own commits after merge, so these pin the parts that keep the
sealed set and the key away from a pull request."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "routing.yml"
SCRIPT = ROOT / "scripts" / "routing_container.sh"

TEXT = WORKFLOW.read_text(encoding="utf-8")
DATA: dict[Any, Any] = yaml.safe_load(TEXT)
JOBS: dict[str, Any] = DATA["jobs"]


def steps(job: str) -> list[dict[str, Any]]:
    return list(JOBS[job]["steps"])


def step_index(job: str, name_start: str) -> int:
    return next(i for i, s in enumerate(steps(job)) if s.get("name", "").startswith(name_start))


def test_triggers_are_pull_requests_pushes_to_main_and_manual_runs_only() -> None:
    on = DATA[True]  # YAML reads the key `on` as True
    assert set(on) == {"pull_request", "push", "workflow_dispatch"}  # never pull_request_target
    assert on["pull_request"]["branches"] == ["main"]
    assert on["push"] == {"branches": ["main"]}


def test_nothing_is_granted_by_default_and_every_token_is_read_only() -> None:
    assert DATA["permissions"] == {}
    for name, job in JOBS.items():
        perms = job["permissions"]
        assert perms["contents"] == "read", name
        assert set(perms) <= {"contents", "actions"} and all(v == "read" for v in perms.values()), name


def test_every_checkout_is_mains_own_commit_without_credentials() -> None:
    for name in JOBS:
        for s in steps(name):
            if str(s.get("uses", "")).startswith("actions/checkout@"):
                assert "ref" not in s["with"], name  # github.sha: the test merge commit, or main
                assert s["with"]["persist-credentials"] is False, name
            if str(s.get("uses", "")).startswith("astral-sh/setup-uv@"):
                assert s["with"]["enable-cache"] is False, name


def test_no_expression_is_expanded_inside_a_run_block() -> None:
    for name in JOBS:
        for s in steps(name):
            assert "${{" not in s.get("run", ""), (name, s.get("name"))


def test_secrets_are_read_only_by_the_sealed_job_and_only_where_needed() -> None:
    for name in ("plan", "dev"):
        assert "secrets." not in yaml.safe_dump(JOBS[name])
    assert JOBS["sealed"]["environment"] == "eval"  # the environment sealed-test.yml already uses
    assert "routing" not in yaml.safe_dump({k: j.get("environment") for k, j in JOBS.items()})
    where = {
        "EVAL_TEST_KEY": {"Check the eval environment's secrets are set", "Decrypt the labels"},
        "EVAL_HF_TOKEN": {"Check the eval environment's secrets are set", "Fetch the ciphertext"},
    }
    for secret, allowed in where.items():
        users = {
            s["name"] for s in steps("sealed") if f"secrets.{secret}" in yaml.safe_dump(s.get("env", {}))
        }
        assert {u for u in users if not any(u.startswith(a) for a in allowed)} == set(), secret
        assert len(users) == 2, secret


def test_the_sealed_job_runs_after_merge_only_and_needs_a_registered_set() -> None:
    cond = JOBS["sealed"]["if"]
    assert "needs.plan.outputs.sealed == 'true'" in cond
    assert "github.event_name != 'pull_request'" in cond and "github.ref == 'refs/heads/main'" in cond
    run = steps("plan")[step_index("plan", "Is a sealed set registered")]["run"]
    # A pull request is turned away before the sealed set is even looked up.
    assert run.index('"$EVENT" = "pull_request"') < run.index("eval.routing sealed")
    assert "environments/eval" in run and "branch:main" in run
    assert "required_reviewers" not in run  # no human approval: the sealed set reads only reviewed code


def test_the_change_is_installed_before_anything_is_decrypted_and_ranks_quietly() -> None:
    install = step_index("sealed", "Install each commit's dependencies in a container")
    fetch = step_index("sealed", "Fetch the ciphertext")
    decrypt = step_index("sealed", "Decrypt the labels")
    rank = step_index("sealed", "Rank the sealed questions")
    assert install < fetch < decrypt < rank
    run = steps("sealed")[rank]["run"]
    assert "routing_container.sh rank" in run and run.count("quiet") == 1
    assert "questions.jsonl" in run and "labels.jsonl" not in run  # the change never sees a label
    assert (
        steps("sealed")[-1]["if"] == "always()"
        and 'rm -rf "$RUNNER_TEMP/sealed"' in steps("sealed")[-1]["run"]
    )


def test_the_comparison_runs_with_mains_code_and_aggregates_only_on_the_sealed_set() -> None:
    run = steps("sealed")[step_index("sealed", "Compare")]["run"]
    assert "--split sealed" in run and "--questions" not in run
    dev = steps("dev")[step_index("dev", "Compare")]["run"]
    assert "--split dev" in dev and "--questions" in dev


def test_workflow_calls_use_known_routing_commands() -> None:
    from eval import routing

    for cmd in re.findall(r"python -m eval\.routing ([a-z-]+)", TEXT):
        assert cmd in {"sealed", "questions", "compare", "check-labels"}, cmd
    assert routing.main(["sealed"]) == 0


def test_the_container_has_no_network_and_reads_the_checkout_read_only() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    rank = script[script.index("  rank)") :]
    for flag in (
        "--network none",
        "--read-only",
        '"$checkout:/src:ro"',
    ):
        assert flag in rank, flag
    install = script[script.index("  install)") : script.index("  rank)")]
    assert "--no-install-project" in install and '"$checkout:/src:ro"' in install and "--locked" in install
    # Wheels only: no build backend of the project or of any dependency runs, and the container is confined.
    assert "--no-build" in install and '"${confine[@]}"' in install and "--pids-limit" in install
    assert '"${confine[@]}"' in rank
    confine = script[script.index("confine=(") : script.index("\n", script.index("confine=("))]
    for flag in ("--cap-drop ALL", "no-new-privileges", '--user "$(id -u):$(id -g)"'):
        assert flag in confine, flag


def test_dev_output_is_shown_with_workflow_commands_stopped() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    rank = script[script.index("  rank)") :]
    assert 'echo "::stop-commands::$token"' in rank and 'echo "::$token::"' in rank
    assert "/dev/urandom" in rank


def test_only_main_may_start_the_check_by_hand() -> None:
    first = steps("plan")[0]
    assert first["name"].startswith("Refuse a manual run from any branch but main")
    assert '"$GITHUB_REF" != "refs/heads/main"' in first["run"]


def test_each_commit_is_compared_with_its_first_parent_and_a_manual_one_must_be_on_main() -> None:
    s = steps("plan")[step_index("plan", "Pick the two commits")]
    run = s["run"]
    assert "head=$(git rev-parse HEAD)" in run and '"${head}^1"' in run
    assert 'git merge-base --is-ancestor "$INPUT_SHA" HEAD' in run
    assert "^[0-9a-f]{40}$" in run
    assert set(s["env"]) == {"EVENT", "INPUT_SHA"}  # nothing from a pull request's payload


def test_every_checkout_of_the_change_has_links_as_files_and_lfs_off() -> None:
    adds = 0
    for name in JOBS:
        for s in steps(name):
            run = s.get("run", "")
            if "worktree add" in run:
                adds += run.count("worktree add")
                for flag in (
                    "core.symlinks=false",
                    "filter.lfs.smudge=",
                    "filter.lfs.process=",
                    "required=false",
                ):
                    assert flag in run, (name, flag)
                assert "git worktree add" not in run, name  # every add carries the flags
    assert adds == 5


def test_the_comparison_reads_each_catalog_from_its_checkout() -> None:
    for job in ("dev", "sealed"):
        run = steps(job)[step_index(job, "Compare")]["run"]
        assert '--base-root "$RUNNER_TEMP/base"' in run and '--head-root "$RUNNER_TEMP/change"' in run, job


def test_the_image_is_the_digest_the_space_pins() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    image = re.search(r'IMAGE="(python:3\.12-slim@sha256:[0-9a-f]{64})"', script)
    assert image, "routing_container.sh pins the image by digest"
    space = (ROOT / "space" / "Dockerfile").read_text(encoding="utf-8")
    assert f"FROM {image.group(1)}" in space


def test_a_pull_request_never_reads_a_secret_or_the_eval_environment() -> None:
    # The DEV job runs on every event, the pull request's included; neither it nor the plan job names a secret or
    # an environment, so only the sealed job, after merge, reaches EVAL_TEST_KEY.
    assert JOBS["dev"]["if"] == "needs.plan.outputs.run == 'true'"
    for name in ("plan", "dev"):
        assert "environment" not in JOBS[name], name


def test_every_main_commit_gets_a_run_of_its_own() -> None:
    # A newer push to a pull request cancels its older run; a push to main or a manual run never shares a group,
    # so a waiting sealed run is never replaced by the next merge's.
    group = DATA["concurrency"]["group"]
    assert group == "routing-${{ github.event.pull_request.number || github.run_id }}"
