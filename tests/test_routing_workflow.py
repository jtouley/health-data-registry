""".github/workflows/routing.yml and scripts/routing_container.sh: a pull request gets the public DEV set only, on
pull_request, and the sealed set runs only on main's own commits after merge, so these pin the parts that keep the
sealed set and the key away from a pull request."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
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


def test_triggers_are_pull_requests_pushes_to_main_and_the_nightly_run_only() -> None:
    on = DATA[True]  # YAML reads the key `on` as True
    # Never pull_request_target, and never by hand: a manual run can't be told apart from probing the sealed set.
    assert set(on) == {"pull_request", "push", "schedule"}
    assert on["pull_request"]["branches"] == ["main"]
    assert on["push"] == {"branches": ["main"]}
    assert len(on["schedule"]) == 1 and on["schedule"][0]["cron"].split()[0] != "0"  # off the hour


def test_nothing_is_granted_by_default_and_every_token_is_read_only() -> None:
    assert DATA["permissions"] == {}
    assert JOBS["notify"]["permissions"] == {"issues": "write"}  # the one write, and nothing else
    for name, job in JOBS.items():
        if name == "notify":
            continue
        perms = job["permissions"]
        assert perms["contents"] == "read", name
        assert set(perms) <= {"contents", "actions"} and all(v == "read" for v in perms.values()), name


def test_every_checkout_is_the_runs_own_commit_without_credentials() -> None:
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
    assert "secrets." not in yaml.safe_dump(JOBS["plan"])
    # The DEV job names the two secrets only in its canary, which reads whether each is set, never its value.
    dev = [s for s in steps("dev") if "secrets." in yaml.safe_dump(s)]
    assert [s["name"] for s in dev] == [
        "Fail if the sealed set's secrets are visible outside the eval environment"
    ]
    assert "environment" not in JOBS["dev"]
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
    assert "(github.event_name == 'push' || github.event_name == 'schedule')" in cond
    assert "github.ref == 'refs/heads/main'" in cond
    run = steps("plan")[step_index("plan", "Is a sealed set registered")]["run"]
    # Anything but a push to main or the nightly run is turned away before the sealed set is even looked up.
    assert run.index('[ "$EVENT" != "push" ] && [ "$EVENT" != "schedule" ]') < run.index(
        "eval.routing sealed"
    )
    assert "environments/eval" in run and "branch:main" in run
    assert "required_reviewers" not in run  # no human approval: the sealed set reads only reviewed code
    # An unreadable policy list has its own message, not "allows branches other than main".
    assert "|| echo unreadable" not in run and "can't read the eval environment's deployment branches" in run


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


def test_no_input_reaches_the_run() -> None:
    assert "inputs." not in TEXT and "workflow_dispatch" not in yaml.safe_dump(DATA[True])
    s = steps("plan")[step_index("plan", "Pick the two commits")]
    assert s["env"] == {
        "EVENT": "${{ github.event_name }}",
        "BEFORE": "${{ github.event.before }}",
        "FORCED": "${{ github.event.forced }}",
    }


def test_a_push_is_compared_whole_and_falls_back_to_the_tip_only_when_before_cant_be_used() -> None:
    run = steps("plan")[step_index("plan", "Pick the two commits")]["run"]
    push = run[run.index('if [ "$EVENT" = "push" ]') : run.index('if [ -z "$base" ]')]
    # `before` is used only when it is a full sha, not a new branch's all-zero sha, the push was not forced, it is
    # not the tip itself, and it is on the tip's first-parent line (an earlier tip of main, never a branch commit).
    for guard in (
        '[[ "$BEFORE" =~ ^[0-9a-f]{40}$ ]]',
        '[ "$BEFORE" != "0000000000000000000000000000000000000000" ]',
        '[ "$FORCED" != "true" ]',
        '[ "$BEFORE" != "$head" ]',
        'git rev-list --first-parent "$head" > "$RUNNER_TEMP/main-line.txt"',
        'grep -qx "$BEFORE" "$RUNNER_TEMP/main-line.txt"',
    ):
        assert guard in push, guard
    assert 'base="$BEFORE"' in push and "::notice::" in push  # a fallback is said, never silent
    # Every other case, and a push whose `before` fails a guard, compares the tip with its first parent.
    assert 'if [ -z "$base" ] && ! base=$(git rev-parse --verify --quiet "${head}^1")' in run
    assert "head=$(git rev-parse HEAD)" in run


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
    # The Space's Dockerfile decides the Python version and digest (Dependabot bumps it); the routing container
    # follows it, so the routing check runs the interpreter the hosted server runs.
    space = (ROOT / "space" / "Dockerfile").read_text(encoding="utf-8")
    froms = set(re.findall(r"^FROM (python:(\d+\.\d+)-slim@sha256:[0-9a-f]{64})", space, flags=re.MULTILINE))
    assert len(froms) == 1, "both stages of space/Dockerfile use one python slim image, pinned by digest"
    ((space_image, version),) = froms
    script = SCRIPT.read_text(encoding="utf-8")
    image = re.search(r'IMAGE="(python:\d+\.\d+-slim@sha256:[0-9a-f]{64})"', script)
    assert image, "routing_container.sh pins the image by digest"
    assert image.group(1) == space_image
    assert f"-e UV_PYTHON=/usr/local/bin/python{version} " in script


def test_the_dev_job_fails_first_if_either_secret_is_visible_outside_the_environment() -> None:
    # The DEV job runs on every event, the pull request's included, with no environment, so both secrets must be
    # empty there. Only whether each is set reaches the step, as "true" or "false", never its value.
    assert JOBS["dev"]["if"] == "needs.plan.outputs.run == 'true'"
    for name in ("plan", "dev", "notify"):
        assert "environment" not in JOBS[name], name
    canary = steps("dev")[0]
    assert canary["name"] == "Fail if the sealed set's secrets are visible outside the eval environment"
    assert canary["env"] == {
        "KEY_VISIBLE": "${{ secrets.EVAL_TEST_KEY != '' }}",
        "TOKEN_VISIBLE": "${{ secrets.EVAL_HF_TOKEN != '' }}",
    }
    # Anything but "false" fails, so a missing or odd value fails closed.
    run = canary["run"]
    assert 'if [ "${pair#*:}" != "false" ]; then' in run and 'exit "$bad"' in run
    assert '"EVAL_TEST_KEY:$KEY_VISIBLE"' in run and '"EVAL_HF_TOKEN:$TOKEN_VISIBLE"' in run


def test_a_failed_run_on_main_is_reported_on_one_issue_with_no_results() -> None:
    notify = JOBS["notify"]
    assert notify["needs"] == ["plan", "dev", "sealed"]
    assert notify["if"].startswith("failure() &&") and "github.ref == 'refs/heads/main'" in notify["if"]
    assert "pull_request" not in notify["if"]
    (step,) = notify["steps"]
    assert "Routing check failures on main" in step["run"] and "secrets." not in yaml.safe_dump(step)
    # It reports which jobs failed and where, never a count or a question: those stay in the run summary.
    assert set(step["env"]) == {"GH_TOKEN", "EVENT", "BASE", "HEAD_SHA", "PLAN", "DEV", "SEALED", "RUN_URL"}


def test_every_main_commit_gets_a_run_of_its_own() -> None:
    # A newer push to a pull request cancels its older run; a push to main or the nightly run never shares a
    # group, so no run on main is cancelled or replaced by the next.
    group = DATA["concurrency"]["group"]
    assert group == "routing-${{ github.event.pull_request.number || github.run_id }}"


_KEY = "AGE-SECRET-KEY-1QYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQS0SYNTH"
_KEYGEN_FILE = f"# created: 2026-12-01T10:00:00Z\n# public key: age1synthetic\n{_KEY}\n"


@pytest.mark.parametrize(
    ("key", "ok"),
    [
        (_KEY, True),
        (_KEYGEN_FILE, True),
        (_KEYGEN_FILE.replace("\n", "\r\n"), True),
        ("", False),
        ("# created: only comments\n", False),
        (f"{_KEY}\n{_KEY}\n", False),
        (f"{_KEY}\nnot a key\n", False),
        (f"  {_KEY}  \n\n", True),
        ("AGE-SECRET-KEY-1lowercase", False),
        (f"# created: x\r{_KEY}\r", False),  # a lone CR is not a line break, as in eval.sealed_run
    ],
)
def test_the_sealed_secrets_check_takes_the_same_key_forms_as_sealed_test(
    tmp_path: Path, key: str, ok: bool
) -> None:
    # The routing check and TEST share EVAL_TEST_KEY, and both decrypt through eval.sealed_run, so the early check
    # here accepts what that decrypt accepts: the key line alone or the file age-keygen writes.
    run = next(s for s in steps("sealed") if s.get("name") == "Check the eval environment's secrets are set")[
        "run"
    ]
    (tmp_path / "step.sh").write_text(run, encoding="utf-8")
    proc = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        env={"PATH": "/usr/bin:/bin", "EVAL_TEST_KEY": key, "EVAL_HF_TOKEN": "x"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (proc.returncode == 0) == ok, proc.stdout
    assert "AGE-SECRET-KEY-1" + "Q" not in proc.stdout + proc.stderr  # the value is never printed


def _key_loop(run: str) -> str:
    """The lines of a step's script from `keys=0` to the end of its `while` loop: the key-counting rule."""
    start = run.index("keys=0\n")
    end = run.index("done < <(printf '%s\\n' \"$EVAL_TEST_KEY\")", start)
    return run[start:end]


def test_every_copy_of_the_key_check_counts_the_same_way() -> None:
    # Three jobs check EVAL_TEST_KEY before checkout, so each holds its own copy of the loop; they must not drift.
    # Making it one script is a follow-up (the review of #385).
    sealed_test = yaml.safe_load((WORKFLOW.parent / "sealed-test.yml").read_text(encoding="utf-8"))["jobs"]
    name = "Check the eval environment's secrets are set"
    runs = [next(s for s in steps("sealed") if s.get("name") == name)["run"]]
    runs += [
        next(s for s in sealed_test[job]["steps"] if s.get("name") == name)["run"]
        for job in ("evaluate", "label-check")
    ]
    loops = {_key_loop(r) for r in runs}
    assert len(loops) == 1, loops


def test_the_rank_containers_output_folder_is_a_size_capped_tmpfs() -> None:
    # Code under test can't fill the runner's disk through /out (#484): the folder is a tmpfs, capped above the
    # most the harness reads.
    from eval import routing

    script = SCRIPT.read_text(encoding="utf-8")
    cap = re.search(r'^OUT_CAP="(\d+)m"$', script, flags=re.MULTILINE)
    assert cap, "routing_container.sh names the output folder's cap in MiB"
    assert int(cap.group(1)) * 1024 * 1024 > routing.MAX_RUN_BYTES
    rank = script[script.index("  rank)") :]
    mount = 'sudo mount -t tmpfs -o "size=$OUT_CAP,mode=0700,uid=$(id -u),gid=$(id -g),nosuid,nodev,noexec" tmpfs "$out"'
    assert mount in rank and rank.index(mount) < rank.index("docker run")
    assert '-v "$out:/out"' in rank


def test_the_rank_step_mounts_the_cap_before_the_container_runs(tmp_path: Path) -> None:
    # Stand-ins for sudo, mountpoint, docker and uv record what the script asks for, in order.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    for tool, code in (("sudo", 0), ("docker", 0), ("uv", 0), ("mountpoint", 1)):
        (bin_dir / tool).write_text(
            f'#!/bin/bash\necho "{tool} $*" >> "$CALLS"\nexit {code}\n', encoding="utf-8"
        )
        (bin_dir / tool).chmod(0o755)
    for name in ("checkout", "venv", "out"):
        (tmp_path / name).mkdir()
    (tmp_path / "rank.py").write_text("", encoding="utf-8")
    (tmp_path / "q.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "rank.sh").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    proc = subprocess.run(
        ["/bin/bash", "rank.sh", "rank", "checkout", "venv", "rank.py", "q.jsonl", "out", "quiet"],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CALLS": str(log)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    tools = [c.split()[0] for c in calls if not c.startswith("uv ")]
    assert tools == ["mountpoint", "sudo", "docker"], calls
    sudo = calls[[c.split()[0] for c in calls].index("sudo")]
    assert sudo.startswith("sudo mount -t tmpfs -o size=16m,mode=0700,uid=") and sudo.endswith(
        f"tmpfs {(tmp_path / 'out').resolve()}"
    )


def test_the_sealed_cleanup_unmounts_the_output_folders_before_removing_them() -> None:
    run = steps("sealed")[-1]["run"]
    assert 'for d in "$RUNNER_TEMP"/sealed/out-*; do' in run
    assert run.index('sudo umount "$d"') < run.index('rm -rf "$RUNNER_TEMP/sealed"')
