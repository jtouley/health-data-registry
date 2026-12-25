""".github/workflows/sealed-test.yml keeps the sealed TEST set sealed: what the workflow file must always say.

These are the rules a later edit could drop without any run failing: started only by a finished refresh, never by
hand or on a timer, no token by default,
secrets only in the eval environment and only on the steps that need them, no artifacts or caches, actions
pinned by commit sha, and checkouts without credentials."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from eval.sealed_gate import already

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "sealed-test.yml"
SECRET_STEPS = {
    "EVAL_TEST_KEY": {
        "Check the eval environment's secrets are set",
        "Decrypt the labels into the runner's temporary directory",
    },
    "ANTHROPIC_API_KEY": {
        "Check the eval environment's secrets are set",
        "Check the driver can ask one DEV question through the server",
        "Ask every question through the server",
    },
    "EVAL_HF_TOKEN": {"Check the eval environment's secrets are set", "Fetch the ciphertext"},
}
# Environment variables (vars.*, not secrets) and the steps that read them. GitHub hands a step none unless its
# env names it.
# The answering model is read from control_plane/golive.yaml (ci.answerer_model, #720), not a repository variable.
VAR_STEPS: dict[str, set[str]] = {"HDR_HF_OWNER": {"Decide whether TEST runs"}}
MODEL_STEPS = {
    "Check the eval environment's secrets are set",
    "Check the driver can ask one DEV question through the server",
    "Ask every question through the server",
    "Score the run and write the aggregate tables",
}
DRIVER_STEPS = {
    "Check the driver can ask one DEV question through the server",
    "Ask every question through the server",
}


@pytest.fixture(scope="module")
def wf() -> dict[Any, Any]:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def steps(wf: dict[Any, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [(job, s) for job, j in wf["jobs"].items() for s in j.get("steps", [])]


def test_only_a_finished_refresh_on_main_starts_it(wf: dict[Any, Any]) -> None:
    on = wf[True]  # YAML reads the key `on` as true
    assert set(on) == {"workflow_run"}  # no manual start, push or timer
    refresh = yaml.safe_load((ROOT / ".github" / "workflows" / "refresh.yml").read_text(encoding="utf-8"))
    assert on["workflow_run"] == {
        "workflows": [refresh["name"]],
        "types": ["completed"],
        "branches": ["main"],
    }
    check = wf["jobs"]["gate"]["if"]
    assert "github.ref == 'refs/heads/main'" in check
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in check
    assert "github.event.workflow_run.head_branch == 'main'" in check
    assert wf["concurrency"] == {"group": "sealed-test", "cancel-in-progress": False}


def test_nothing_from_the_event_is_run_or_checked_out(wf: dict[Any, Any]) -> None:
    for job, s in steps(wf):
        assert "github.event" not in s.get("run", ""), job
        assert not set(s.get("with", {})) & {"ref", "repository"}, job  # main's own commit only
    used = set(
        re.findall(r"github\.event\.[\w.]+", yaml.safe_dump([j.get("steps") for j in wf["jobs"].values()]))
    )
    assert used == {"github.event.workflow_run.id"}
    read = next(
        s for s in wf["jobs"]["gate"]["steps"] if s.get("name", "").startswith("Read the refresh run")
    )
    assert read["env"]["REFRESH_RUN"] == "${{ github.event.workflow_run.id }}"


@pytest.mark.parametrize("bad", ["", "1; echo x", "-1", "12a"])
def test_a_run_id_that_is_not_a_number_calls_nothing(wf: dict[Any, Any], tmp_path: Path, bad: str) -> None:
    read = next(
        s for s in wf["jobs"]["gate"]["steps"] if s.get("name", "").startswith("Read the refresh run")
    )
    proc = _with_gh(read["run"], tmp_path, "USE_LOG_ISSUE: int | None = 1234", REFRESH_RUN=bad,
                    RUNNER_TEMP=str(tmp_path))  # fmt: skip
    assert proc.returncode != 0 and not (tmp_path / "calls").exists()


@pytest.mark.parametrize(("found", "asks"), [("", False), ("999\n", True)])
def test_reading_the_use_log_creates_none(wf: dict[Any, Any], tmp_path: Path, found: str, asks: bool) -> None:
    read = next(
        s for s in wf["jobs"]["gate"]["steps"] if s.get("name", "").startswith("Read the refresh run")
    )
    (tmp_path / "found").write_text(found, encoding="utf-8")
    (tmp_path / "comments").write_text('"a use"\n', encoding="utf-8")
    proc = _with_gh(read["run"], tmp_path, "USE_LOG_ISSUE: int | None = None", REFRESH_RUN="5",
                    RUNNER_TEMP=str(tmp_path))  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert "-f title=" not in (tmp_path / "calls").read_text()
    assert bool((tmp_path / "gate" / "comments.jsonl").read_text()) == asks


def test_everything_that_spends_waits_for_the_gates_yes(wf: dict[Any, Any]) -> None:
    yes = "needs.gate.outputs.run == 'true'"
    assert wf["jobs"]["intent"]["if"] == yes
    assert yes in wf["jobs"]["evaluate"]["if"]
    env_check = wf["jobs"]["gate"]["steps"][-1]
    assert env_check["if"] == "steps.decide.outputs.run == 'true'"


def test_no_token_by_default_and_least_privilege_per_job(wf: dict[Any, Any]) -> None:
    assert wf["permissions"] == {}
    assert {job: j.get("permissions") for job, j in wf["jobs"].items()} == {
        "gate": {"actions": "read", "contents": "read", "issues": "read"},
        "evaluate": {"contents": "read"},
        "intent": {"contents": "read", "issues": "write"},
        "use-log": {"contents": "read", "issues": "write"},
    }


def test_only_the_eval_environment_jobs_read_secrets_and_only_on_main(wf: dict[Any, Any]) -> None:
    for job, j in wf["jobs"].items():
        uses_secrets = "secrets." in yaml.safe_dump(j)
        assert uses_secrets == (j.get("environment") == "eval"), job
        if uses_secrets:
            assert "github.ref == 'refs/heads/main'" in j["if"], job
            assert j["needs"] == ["gate", "intent"], job  # the intent entry is logged first (#145)


def test_each_secret_is_set_only_on_the_steps_that_need_it(wf: dict[Any, Any]) -> None:
    for job, j in wf["jobs"].items():
        assert "secrets." not in yaml.safe_dump(j.get("env", {})), f"{job}: no job-wide secret"
    for name, allowed in SECRET_STEPS.items():
        seen = {s.get("name") for _, s in steps(wf) if f"secrets.{name}" in yaml.safe_dump(s)}
        assert seen and seen <= allowed, (name, seen)
    every = set(re.findall(r"secrets\.(\w+)", WORKFLOW.read_text(encoding="utf-8")))
    assert every == set(SECRET_STEPS)


def test_no_artifacts_caches_or_untrusted_triggers(wf: dict[Any, Any]) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for banned in (
        "upload-artifact",
        "actions/cache",
        "pull_request_target",
        "set -x",
        'cat "$RUNNER_TEMP/sealed/test.jsonl"',
    ):
        assert banned not in text, banned
    for _, s in steps(wf):
        if str(s.get("uses", "")).startswith("astral-sh/setup-uv"):
            assert s["with"]["enable-cache"] is False


def test_actions_pinned_by_sha_and_checkouts_drop_credentials(wf: dict[Any, Any]) -> None:
    for job, s in steps(wf):
        uses = s.get("uses")
        if not uses:
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", uses), (job, uses)
        if uses.startswith("actions/checkout@"):
            assert s["with"]["persist-credentials"] is False, job


def test_the_plaintext_is_removed_whatever_happens(wf: dict[Any, Any]) -> None:
    last = wf["jobs"]["evaluate"]["steps"][-1]
    assert last["if"] == "always()"
    assert last["run"].strip() == 'rm -rf "$RUNNER_TEMP/sealed"'


DECRYPT = "Decrypt the labels into the runner's temporary directory"
MARK = "Record that the labels are about to be decrypted"


def names(wf: dict[Any, Any], job: str) -> list[str]:
    return [s.get("name", s.get("uses", "")) for s in wf["jobs"][job]["steps"]]


def test_every_cheap_check_comes_before_the_decrypt(wf: dict[Any, Any]) -> None:
    n = names(wf, "evaluate")
    assert (
        n.index("Fetch the ciphertext")
        < n.index("Check which labels the ciphertext must hold")
        < n.index("Build a fresh lake of the public sources at the commit")
        < n.index("Check the driver can ask one DEV question through the server")
        < n.index(MARK)
        == n.index(DECRYPT) - 1
    )


def test_the_driver_gets_the_questions_alone(wf: dict[Any, Any]) -> None:
    ask = next(
        s for s in wf["jobs"]["evaluate"]["steps"] if s.get("name") == "Ask every question through the server"
    )
    assert '--questions "$RUNNER_TEMP/sealed/questions.jsonl"' in ask["run"]
    assert "test.jsonl" not in ask["run"]


def test_only_the_harness_installs_the_drivers_eval_group_from_the_lock(wf: dict[Any, Any]) -> None:
    # eval is not a default group, so the harness must ask for it or the driver can't import its SDK
    install = next(
        s
        for s in wf["jobs"]["evaluate"]["steps"]
        if s.get("name") == "Install age and the locked dependencies"
    )
    assert "uv sync --locked --no-dev --group eval" in install["run"]


def test_the_gate_checks_the_environment_is_main_only(wf: dict[Any, Any]) -> None:
    run = wf["jobs"]["gate"]["steps"][-1]["run"]
    assert "custom_branch_policies" in run and '"branch:main"' in run


def test_use_log_runs_whenever_a_decrypt_was_started(wf: dict[Any, Any]) -> None:
    j = wf["jobs"]["use-log"]
    assert j["needs"] == ["gate", "intent", "evaluate"]
    assert j["if"].startswith("always() && (")
    assert "needs.evaluate.outputs.decrypt_started == 'true'" in j["if"]
    outputs = wf["jobs"]["evaluate"]["outputs"]
    assert outputs["decrypt_started"] == "${{ steps.mark.outputs.decrypt_started }}"
    step = j["steps"][-1]
    run = step["run"]
    assert "| head" not in run
    assert run.index('issues/$issue/comments" -f body') < run.index("/lock")
    assert "outputs.attempt" in step["env"]["RUN_URL"]  # the decrypting job's attempt, as its intent's
    assert "issue=$(use_log_issue)" in run  # the pinned issue, never one found afresh by title (#145)


def test_the_intent_is_logged_before_any_decrypt_with_no_secret(wf: dict[Any, Any]) -> None:
    j = wf["jobs"]["intent"]
    assert j["needs"] == "gate"
    assert "environment" not in j and "secrets." not in yaml.safe_dump(j)
    assert "intent" in wf["jobs"]["evaluate"]["needs"]
    assert "run_attempt" in j["steps"][-1]["env"]["RUN_URL"]


def test_the_use_log_issue_is_pinned_where_the_workflow_reads_it() -> None:
    from eval import sealed_run

    source = (ROOT / "eval" / "sealed_run.py").read_text(encoding="utf-8")
    line = next(x for x in source.splitlines() if x.startswith("USE_LOG_ISSUE"))
    assert line == f"USE_LOG_ISSUE: int | None = {sealed_run.USE_LOG_ISSUE}"


# A `gh` that answers from files in the working directory: STUB_FAIL names the call that fails.
GH_STUB = """#!/bin/bash
echo "$*" >> calls
case "$*" in
  *"$STUB_FAIL"*) echo "HTTP 502" >&2; exit 1 ;;
  *"-f title="*) echo 999 ;;
  *--paginate*comments*) cat comments ;;
  *repos/o/r/actions/runs*) echo '{}' ;;
  *--paginate*creator=*) cat found 2>/dev/null || true ;;
  *"-f body="*) for a in "$@"; do case "$a" in body=*) echo "${a#body=}" >> posted ;; esac; done ;;
  *.locked*) echo true ;;
  *) echo "Sealed TEST use log" ;;
esac
"""


def _with_gh(run: str, tmp_path: Path, pin: str, **env: str) -> subprocess.CompletedProcess[str]:
    """A step's script beside the real use_log_issue.sh, with the pin line given and `gh` stubbed."""
    (tmp_path / "eval").mkdir(exist_ok=True)
    (tmp_path / "eval" / "use_log_issue.sh").write_bytes((ROOT / "eval" / "use_log_issue.sh").read_bytes())
    (tmp_path / "eval" / "sealed_run.py").write_text(f"{pin}\n", encoding="utf-8")
    (tmp_path / "bin").mkdir(exist_ok=True)
    (tmp_path / "bin" / "gh").write_text(GH_STUB, encoding="utf-8")
    (tmp_path / "bin" / "gh").chmod(0o755)
    base = {
        "GITHUB_REPOSITORY": "o/r",
        "STUB_FAIL": "@no-call",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    (tmp_path / "step.sh").write_text(run, encoding="utf-8")
    return subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        env={"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", **base, **env},
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )  # fmt: skip


ASK = '. eval/use_log_issue.sh\nissue=$(use_log_issue)\necho "got=$issue"\n'


@pytest.mark.parametrize(
    ("pin", "want"),
    [("USE_LOG_ISSUE: int | None = 1234", "got=1234"), ("USE_LOG_ISSUE: int | None = None", "got=999")],
)
def test_the_use_log_issue_is_the_pinned_one_or_a_new_one(tmp_path: Path, pin: str, want: str) -> None:
    out = _with_gh(ASK, tmp_path, pin)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == want


@pytest.mark.parametrize(
    ("pin", "fail"),
    [
        ("USE_LOG_ISSUE: int | None = 142  # pinned", "@no-call"),
        ("USE_LOG_ISSUE: int | None = 1_42", "@no-call"),
        ("USE_LOG_ISSUE = 142", "@no-call"),
        ("USE_LOG_ISSUE: int | None = None", "--paginate"),
        ("USE_LOG_ISSUE: int | None = None", "-f title="),
        ("USE_LOG_ISSUE: int | None = 1234", "issues/1234"),
    ],
)
def test_an_unread_pin_or_a_failed_call_stops_the_step_and_starts_no_new_log(
    tmp_path: Path, pin: str, fail: str
) -> None:
    out = _with_gh(ASK, tmp_path, pin, STUB_FAIL=fail)
    assert out.returncode != 0 and "got=" not in out.stdout, out.stdout
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    assert "-f title=" not in calls or fail == "-f title="


PLAIN = "b" * 64
RUNS = "https://github.com/o/r/actions/runs"


def _intent(run: str, label_set: str = "v1") -> str:
    return f"sealed-test-intent kind=evaluate set={label_set} date=2026-01-01 refresh=1 run={RUNS}/{run}"


def _use(run: str) -> str:
    return f"sealed-test-use kind=evaluate labels={PLAIN} date=2026-01-01 run={RUNS}/{run}"


def _post(wf: dict[Any, Any], tmp_path: Path, job: str, comments: list[str], **env: str) -> tuple[str, str]:
    (tmp_path / "comments").write_text("".join(f"{c}\n" for c in comments), encoding="utf-8")
    run = wf["jobs"][job]["steps"][-1]["run"]
    step_env = {"COMMIT": "c", "PRIOR": "0", "CIPHER_SHA": "d", "PLAIN_SHA": PLAIN, "LABEL_SET": "v1",
                "FINGERPRINT": "f" * 64, "REFRESH_RUN": "5", "OUTCOME": "scored", "STARTED": "true",
                "ATTEMPT": "1", "GITHUB_OUTPUT": str(tmp_path / "out"),
                "RUN_URL": f"{RUNS}/9/attempts/1", **env}  # fmt: skip
    out = _with_gh(run, tmp_path, "USE_LOG_ISSUE: int | None = 1234", **step_env)
    assert out.returncode == 0, out.stderr
    posted = (tmp_path / "posted").read_text(encoding="utf-8")
    summary = tmp_path / "summary"
    return posted, summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_a_rerun_never_hides_the_attempt_that_was_lost(wf: dict[Any, Any], tmp_path: Path) -> None:
    # Attempt 1 logged its intent and was lost; attempt 2 logged its own intent and its use: two uses.
    comments = [_intent("7/attempts/1"), _intent("7/attempts/2"), _use("7/attempts/2")]
    _posted, summary = _post(wf, tmp_path, "use-log", comments)
    assert "**2** (0 before the log; 1 of them intents" in summary


def test_the_count_leaves_out_what_never_decrypted(wf: dict[Any, Any], tmp_path: Path) -> None:
    comments = [
        _intent("1/attempts/1"),
        f"sealed-test-unused kind=evaluate date=2026-01-01 run={RUNS}/1/attempts/1",
        _intent("3/attempts/1", label_set="f" * 64),  # another label set's lost run
        _intent("4/attempts/1"),
        _use("4/attempts/1"),
    ]
    _posted, summary = _post(wf, tmp_path, "use-log", comments)
    assert "**1** (0 before the log; 0 of them intents" in summary


def test_a_job_that_stopped_before_decrypting_logs_that_and_no_use(
    wf: dict[Any, Any], tmp_path: Path
) -> None:
    posted, summary = _post(wf, tmp_path, "use-log", [], STARTED="")
    assert posted.startswith("sealed-test-unused kind=evaluate ") and "sealed-test-use " not in posted
    assert posted.strip().endswith(f"run={RUNS}/9/attempts/1") and summary == ""


@pytest.mark.parametrize("outcome", ["scored", "invalid", "none"])
def test_what_the_workflow_logs_is_what_the_gate_reads(
    wf: dict[Any, Any], tmp_path: Path, outcome: str
) -> None:
    fp = "f" * 64
    intent, _ = _post(wf, tmp_path, "intent", [])
    assert already([intent], "0" * 64, "5") is not None  # this refresh has had its run
    assert already([intent], "0" * 64, "6") is None
    (tmp_path / "posted").unlink()
    used, _ = _post(wf, tmp_path, "use-log", [], OUTCOME=outcome)
    assert (already([used.strip()], fp, "6") is None) == (outcome == "none")
    assert already([used.strip()], "0" * 64, "6") is None


def test_only_the_driver_and_the_scorer_name_an_outcome(wf: dict[Any, Any], tmp_path: Path) -> None:
    evaluate = wf["jobs"]["evaluate"]
    assert evaluate["outputs"]["outcome"] == "${{ steps.ask.outputs.outcome || steps.score.outputs.outcome }}"
    said = {s.get("id"): re.findall(r"outcome=(\w+)", s.get("run", "")) for s in evaluate["steps"]}
    assert {k: v for k, v in said.items() if v} == {"ask": ["invalid"], "score": ["scored"]}


def test_a_decrypting_attempt_needs_its_own_intent(wf: dict[Any, Any], tmp_path: Path) -> None:
    first, last_but_one = wf["jobs"]["evaluate"]["steps"][0], wf["jobs"]["evaluate"]["steps"][-2]
    assert _run_step(first["run"], {"INTENT_ATTEMPT": "1", "ATTEMPT": "1"}, tmp_path).returncode == 0
    assert _run_step(first["run"], {"INTENT_ATTEMPT": "1", "ATTEMPT": "2"}, tmp_path).returncode == 1
    assert last_but_one["if"] == "always() && steps.mark.outcome == 'skipped'"
    assert wf["jobs"]["evaluate"]["outputs"]["not_decrypted"] == "${{ steps.unused.outputs.not_decrypted }}"


def driver_calls(run: str) -> list[list[str]]:
    """The arguments of each `python -m eval.drive` command in a step's script, without the shell redirections."""
    calls = []
    for line in run.replace("\\\n", " ").splitlines():
        if "eval.drive" not in line:
            continue
        words = shlex.split(line.split("eval.drive", 1)[1])
        args = []
        for w in words:
            if w.startswith((">", "2>")) or w in {"||", "&&", ";", "then"}:
                break
            args.append(w)
        calls.append(args)
    return calls


def test_every_driver_call_in_the_workflow_parses_with_the_drivers_own_flags(wf: dict[Any, Any]) -> None:
    from eval.drive import parser

    seen = {}
    for _, s in steps(wf):
        for args in driver_calls(s.get("run", "")):
            seen[s.get("name")] = parser().parse_args(args)  # SystemExit here means the two have drifted
    assert set(seen) == DRIVER_STEPS
    assert seen["Check the driver can ask one DEV question through the server"].check is True
    assert seen["Ask every question through the server"].check is False


def test_every_driver_step_gets_the_key_and_the_model(wf: dict[Any, Any]) -> None:
    for _, s in steps(wf):
        if s.get("name") in DRIVER_STEPS:
            env = s.get("env", {})
            assert env.get("ANTHROPIC_API_KEY") == "${{ secrets.ANTHROPIC_API_KEY }}", s["name"]
            assert env.get("EVAL_MODEL") == "${{ steps.model.outputs.model }}", s["name"]


def test_each_variable_is_set_only_on_the_steps_that_read_it(wf: dict[Any, Any]) -> None:
    for job, j in wf["jobs"].items():
        assert "vars." not in yaml.safe_dump(j.get("env", {})), f"{job}: no job-wide variable"
    for name, allowed in VAR_STEPS.items():
        seen = {s.get("name") for _, s in steps(wf) if f"vars.{name}" in yaml.safe_dump(s)}
        assert seen == allowed, (name, seen)
    assert set(re.findall(r"vars\.(\w+)", WORKFLOW.read_text(encoding="utf-8"))) == set(VAR_STEPS)


def test_the_answering_model_comes_from_the_config(wf: dict[Any, Any]) -> None:
    evaluate = wf["jobs"]["evaluate"]["steps"]
    model = next(s for s in evaluate if s.get("id") == "model")
    assert "ci.answerer_model" in model["run"]
    seen = {s.get("name") for s in evaluate if "steps.model.outputs.model" in yaml.safe_dump(s)}
    assert seen and seen <= MODEL_STEPS, seen
    assert evaluate.index(model) < min(evaluate.index(s) for s in evaluate if s.get("name") in seen)


def _run_step(run: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """A step's script under bash -eo pipefail (the workflow's shell), with only `env` and a minimal PATH."""
    (cwd / "step.sh").write_text(run, encoding="utf-8")
    return subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        env={"PATH": "/usr/bin:/bin", **env},
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


KEY = "AGE-SECRET-KEY-1QYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQS0SYNTH"
KEYGEN_FILE = f"# created: 2026-12-01T10:00:00Z\n# public key: age1synthetic\n{KEY}\n"


@pytest.mark.parametrize(
    ("key", "ok"),
    [
        (KEY, True),
        (KEYGEN_FILE, True),
        (KEYGEN_FILE.replace("\n", "\r\n"), True),
        (f"  {KEY}  \n\n", True),
        ("", False),
        ("# created: only comments\n", False),
        (f"{KEY}\n{KEY}\n", False),
        (f"{KEY}\nnot a key\n", False),
        ("AGE-SECRET-KEY-1lowercase", False),
        (f"# created: x\r{KEY}\r", False),  # a lone CR is not a line break, as in eval.sealed_run
    ],
)
def test_the_secrets_check_takes_the_key_line_of_an_age_keygen_file(
    wf: dict[Any, Any], tmp_path: Path, key: str, ok: bool
) -> None:
    step = next(
        s
        for s in wf["jobs"]["evaluate"]["steps"]
        if s.get("name") == "Check the eval environment's secrets are set"
    )
    env = {"EVAL_TEST_KEY": key, "ANTHROPIC_API_KEY": "x", "EVAL_HF_TOKEN": "x", "EVAL_MODEL": "m",
           "CIPHERTEXT": "test/t.age"}  # fmt: skip
    proc = _run_step(step["run"], env, tmp_path)
    assert (proc.returncode == 0) == ok, proc.stdout
    assert "AGE-SECRET-KEY-1" + "Q" not in proc.stdout + proc.stderr  # the value is never printed
    if not ok:
        assert "EVAL_TEST_KEY" in proc.stdout
