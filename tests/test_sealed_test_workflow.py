""".github/workflows/sealed-test.yml keeps the sealed TEST set sealed: what the workflow file must always say.

These are the rules a later edit could drop without any run failing: manual dispatch only, no token by default,
secrets only in the eval environment and only on the steps that need them, no artifacts or caches, actions
pinned by commit sha, and checkouts without credentials."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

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
VAR_STEPS: dict[str, set[str]] = {}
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


def test_manual_dispatch_only_with_the_agreed_inputs(wf: dict[Any, Any]) -> None:
    on = wf[True]  # YAML reads the key `on` as true
    assert set(on) == {"workflow_dispatch"}
    assert set(on["workflow_dispatch"]["inputs"]) == {
        "confirm",
        "mode",
        "ciphertext",
        "commit",
        "base_commit",
        "wave",
        "reaudited_labels",
    }


def test_no_token_by_default_and_least_privilege_per_job(wf: dict[Any, Any]) -> None:
    assert wf["permissions"] == {}
    assert {job: j.get("permissions") for job, j in wf["jobs"].items()} == {
        "inputs": {"actions": "read", "contents": "read"},
        "evaluate": {"contents": "read"},
        "label-check": {"contents": "read"},
        "intent": {"contents": "read", "issues": "write"},
        "use-log": {"contents": "read", "issues": "write"},
    }


def test_only_the_eval_environment_jobs_read_secrets_and_only_on_main(wf: dict[Any, Any]) -> None:
    for job, j in wf["jobs"].items():
        uses_secrets = "secrets." in yaml.safe_dump(j)
        assert uses_secrets == (j.get("environment") == "eval"), job
        if uses_secrets:
            assert "github.ref == 'refs/heads/main'" in j["if"], job
            assert j["needs"] == ["inputs", "intent"], job  # the intent entry is logged first (#145)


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
    for job in ("evaluate", "label-check"):
        last = wf["jobs"][job]["steps"][-1]
        assert last["if"] == "always()"
        assert last["run"].strip() == 'rm -rf "$RUNNER_TEMP/sealed"'


DECRYPT = "Decrypt the labels into the runner's temporary directory"
MARK = "Record that the labels are about to be decrypted"


def names(wf: dict[Any, Any], job: str) -> list[str]:
    return [s.get("name", s.get("uses", "")) for s in wf["jobs"][job]["steps"]]


def test_every_cheap_check_comes_before_the_decrypt(wf: dict[Any, Any]) -> None:
    n = names(wf, "evaluate")
    assert (
        n.index("Check the commit is on main and the driver is here")
        < n.index("Fetch the ciphertext")
        < n.index("Check which labels the ciphertext must hold")
        < n.index("Build a fresh lake of the public sources at the commit")
        < n.index("Check the driver can ask one DEV question through the server")
        < n.index(MARK)
        == n.index(DECRYPT) - 1
    )
    n = names(wf, "label-check")
    assert (
        n.index("Check both commits are on main, base before commit")
        < n.index("Fetch the ciphertext")
        < n.index(MARK)
        == n.index(DECRYPT) - 1
    )


def test_label_check_takes_commits_from_main_only(wf: dict[Any, Any]) -> None:
    step = next(
        s for s in wf["jobs"]["label-check"]["steps"] if s.get("name", "").startswith("Check both commits")
    )
    assert 'git merge-base --is-ancestor "$c" HEAD' in step["run"]
    assert 'git merge-base --is-ancestor "$BASE" "$HEAD_COMMIT"' in step["run"]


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
    assert "(cd harness && uv sync --locked --no-dev --group eval)" in install["run"]
    assert "(cd server && uv sync --locked --no-dev)" in install["run"]


def test_the_inputs_job_checks_the_environment_is_main_only(wf: dict[Any, Any]) -> None:
    run = wf["jobs"]["inputs"]["steps"][-1]["run"]
    assert "custom_branch_policies" in run and '"branch:main"' in run


def test_use_log_runs_whenever_a_decrypt_was_started(wf: dict[Any, Any]) -> None:
    j = wf["jobs"]["use-log"]
    assert j["needs"] == ["inputs", "intent", "evaluate", "label-check"]
    assert j["if"].startswith("always() && (")
    for job in ("evaluate", "label-check"):
        assert f"needs.{job}.outputs.decrypt_started == 'true'" in j["if"]
        assert wf["jobs"][job]["outputs"]["decrypt_started"] == "${{ steps.mark.outputs.decrypt_started }}"
    step = j["steps"][-1]
    run = step["run"]
    assert "| head" not in run
    assert run.index('issues/$issue/comments" -f body') < run.index("/lock")
    assert "outputs.attempt" in step["env"]["RUN_URL"]  # the decrypting job's attempt, as its intent's
    assert "issue=$(use_log_issue)" in run  # the pinned issue, never one found afresh by title (#145)
    assert "unmatched evaluate" in run  # an intent with no logged use still counts


def test_the_intent_is_logged_before_any_decrypt_with_no_secret(wf: dict[Any, Any]) -> None:
    j = wf["jobs"]["intent"]
    assert j["needs"] == "inputs"
    assert "github.ref == 'refs/heads/main'" in j["if"]
    assert "environment" not in j and "secrets." not in yaml.safe_dump(j)
    for job in ("evaluate", "label-check"):
        assert "intent" in wf["jobs"][job]["needs"], job
    run = j["steps"][-1]["run"]
    assert "issue=$(use_log_issue)" in run
    assert 'entry="sealed-test-intent kind=$MODE ' in run and "run=$RUN_URL" in run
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
  *--paginate*) cat found 2>/dev/null || true ;;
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


def _intent(run: str, kind: str = "evaluate", label_set: str = "v1") -> str:
    return f"sealed-test-intent kind={kind} set={label_set} date=2026-01-01 actor=a run={RUNS}/{run}"


def _use(run: str, kind: str = "evaluate") -> str:
    return f'sealed-test-use kind={kind} labels={PLAIN} date=2026-01-01 wave="w 1" run={RUNS}/{run}'


def _use_log(wf: dict[Any, Any], tmp_path: Path, comments: list[str], **env: str) -> tuple[str, str]:
    (tmp_path / "comments").write_text("".join(f"{c}\n" for c in comments), encoding="utf-8")
    run = wf["jobs"]["use-log"]["steps"][-1]["run"]
    step_env = {"MODE": "evaluate", "WAVE": "w", "COMMIT": "c", "HARNESS": "h", "ACTOR": "a", "PRIOR": "0",
                "CIPHER_SHA": "d", "PLAIN_SHA": PLAIN, "REAUDITED": "", "STARTED": "true",
                "RUN_URL": f"{RUNS}/9/attempts/1", **env}  # fmt: skip
    out = _with_gh(run, tmp_path, "USE_LOG_ISSUE: int | None = 1234", **step_env)
    assert out.returncode == 0, out.stderr
    posted = (tmp_path / "posted").read_text(encoding="utf-8")
    summary = tmp_path / "summary"
    return posted, summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_a_rerun_never_hides_the_attempt_that_was_lost(wf: dict[Any, Any], tmp_path: Path) -> None:
    # Attempt 1 logged its intent and was lost; attempt 2 logged its own intent and its use: two uses.
    comments = [_intent("7/attempts/1"), _intent("7/attempts/2"), _use("7/attempts/2")]
    _posted, summary = _use_log(wf, tmp_path, comments)
    assert "**2** (0 before the log; 1 of them intents" in summary


def test_the_count_takes_lost_label_checks_and_leaves_out_what_never_decrypted(
    wf: dict[Any, Any], tmp_path: Path
) -> None:
    comments = [
        _intent("1/attempts/1"),
        f"sealed-test-unused kind=evaluate date=2026-01-01 run={RUNS}/1/attempts/1",
        _intent("2/attempts/1", kind="label-check"),
        _intent("3/attempts/1", label_set="f" * 64),  # another label set's lost run
        _intent("4/attempts/1"),
        _use("4/attempts/1"),
    ]
    _posted, summary = _use_log(wf, tmp_path, comments)
    assert "**1** (0 before the log; 0 of them intents" in summary
    assert "label-check decryptions of these labels: **1** (1 of them lost attempts)" in summary


def test_a_job_that_stopped_before_decrypting_logs_that_and_no_use(
    wf: dict[Any, Any], tmp_path: Path
) -> None:
    posted, summary = _use_log(wf, tmp_path, [], STARTED="")
    assert posted.startswith("sealed-test-unused kind=evaluate ") and "sealed-test-use " not in posted
    assert posted.strip().endswith(f"run={RUNS}/9/attempts/1") and summary == ""


def test_a_decrypting_attempt_needs_its_own_intent(wf: dict[Any, Any], tmp_path: Path) -> None:
    for job in ("evaluate", "label-check"):
        first, last_but_one = wf["jobs"][job]["steps"][0], wf["jobs"][job]["steps"][-2]
        assert _run_step(first["run"], {"INTENT_ATTEMPT": "1", "ATTEMPT": "1"}, tmp_path).returncode == 0
        assert _run_step(first["run"], {"INTENT_ATTEMPT": "1", "ATTEMPT": "2"}, tmp_path).returncode == 1
        assert last_but_one["if"] == "always() && steps.mark.outcome == 'skipped'"
        assert wf["jobs"][job]["outputs"]["not_decrypted"] == "${{ steps.unused.outputs.not_decrypted }}"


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


# ------------------------------------------------------------------------------------------ defaults and the key


def test_every_input_but_mode_and_confirm_is_optional_and_blank_by_default(wf: dict[Any, Any]) -> None:
    inputs = wf[True]["workflow_dispatch"]["inputs"]
    for name, spec in inputs.items():
        if name == "confirm":
            continue
        assert spec.get("required", False) is False, name
        if name != "mode":
            assert spec["default"] == "", name


def test_later_jobs_read_the_resolved_inputs_never_the_typed_ones(wf: dict[Any, Any]) -> None:
    outputs = wf["jobs"]["inputs"]["outputs"]
    assert set(outputs) == {"ciphertext", "commit", "wave"}
    for job, j in wf["jobs"].items():
        if job == "inputs":
            continue
        # Every string in the job, unwrapped; `\b` before `inputs` keeps needs.inputs.outputs.* out.
        texts = list(_strings(j))
        for name in outputs:
            typed = re.compile(rf"(?<![.\w])inputs\.{name}\b")
            assert not any(typed.search(t) for t in texts), (job, name)
        needs = j["needs"] if isinstance(j["needs"], list) else [j["needs"]]
        assert "inputs" in needs, job  # the resolved values come from the inputs job


def _strings(node: Any) -> Any:
    """Every string key and value in a parsed YAML node, so no line wrapping hides an expression."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)
    elif isinstance(node, str):
        yield node


def test_the_typed_inputs_guard_catches_every_form() -> None:
    typed = re.compile(r"(?<![.\w])inputs\.commit\b")
    for text in ("${{ inputs.commit }}", "${{inputs.commit}}", "format('{0}', inputs.commit)",
                 "inputs.commit != '' &&", "x\ninputs.commit"):  # fmt: skip
        assert typed.search(text), text
    assert not typed.search("${{ needs.inputs.outputs.commit }}")


def _default_ciphertext() -> str:
    import tomllib

    value = tomllib.loads((ROOT / "eval" / "sealed_test.toml").read_text(encoding="utf-8"))["ciphertext"]
    assert isinstance(value, str)
    return value.strip()


def _run_step(run: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """A step's script under bash -eo pipefail (the workflow's shell), with only `env` and a minimal PATH."""
    (cwd / "step.sh").write_text(run, encoding="utf-8")
    return subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
        env={"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", **env},  # python3 with tomllib
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _resolve(wf: dict[Any, Any], tmp_path: Path, **typed: str) -> tuple[int, str, dict[str, str]]:
    """The inputs job's check step on `typed`, with eval/sealed_test.toml as committed unless the test wrote one."""
    step = next(s for s in wf["jobs"]["inputs"]["steps"] if s.get("id") == "check")
    toml = tmp_path / "eval" / "sealed_test.toml"
    if not toml.exists():
        toml.parent.mkdir(exist_ok=True)
        toml.write_bytes((ROOT / "eval" / "sealed_test.toml").read_bytes())
    out = tmp_path / "out"
    out.write_text("", encoding="utf-8")
    env = {"REF": "refs/heads/main", "SHA": "a" * 40, "MODE": "evaluate", "CIPHERTEXT": "", "COMMIT": "",
           "BASE": "", "WAVE": "", "REAUDITED": "", "GITHUB_OUTPUT": str(out)}  # fmt: skip
    env.update({k.upper(): v for k, v in typed.items()})
    proc = _run_step(step["run"], env, tmp_path)
    values = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
    return proc.returncode, proc.stdout, values


def test_blank_inputs_take_their_defaults(wf: dict[Any, Any], tmp_path: Path) -> None:
    from eval.sealed_run import parse_source

    code, out, values = _resolve(wf, tmp_path)
    assert code == 0, out
    assert values["ciphertext"] == _default_ciphertext()  # the declared config, not the workflow
    assert parse_source(values["ciphertext"]).kind in ("hf", "release")  # and a source the run can fetch
    assert values["commit"] == "a" * 40
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}-aaaaaaa", values["wave"])


def test_typed_inputs_override_the_defaults_and_are_still_checked(wf: dict[Any, Any], tmp_path: Path) -> None:
    code, _, values = _resolve(wf, tmp_path, ciphertext="release:v1/t.age", commit="b" * 40, wave="v1 rc")
    assert code == 0 and values == {"ciphertext": "release:v1/t.age", "commit": "b" * 40, "wave": "v1 rc"}
    for bad in ({"commit": "main"}, {"ciphertext": "../x"}, {"wave": "a\nb"}, {"ref": "refs/heads/x"}):
        code, _, values = _resolve(wf, tmp_path, **bad)
        assert code != 0 and values == {}, bad


@pytest.mark.parametrize(
    "toml",
    [
        b"other = 1\n",
        b'ciphertext = ""\n',
        b'ciphertext = "   "\n',
        b"ciphertext = 3\n",
        b'ciphertext = "x\n',
    ],
)
def test_a_missing_blank_or_unreadable_default_gets_its_own_refusal(
    wf: dict[Any, Any], tmp_path: Path, toml: bytes
) -> None:
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / "sealed_test.toml").write_bytes(toml)
    code, out, values = _resolve(wf, tmp_path)
    assert code != 0 and values == {}
    assert "names no ciphertext, or cannot be read" in out
    assert "Traceback" not in out


def test_the_ciphertext_default_lives_in_eval_not_in_the_workflow(wf: dict[Any, Any]) -> None:
    assert _default_ciphertext() not in WORKFLOW.read_text(encoding="utf-8")


KEY = "AGE-SECRET-KEY-1QYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQS0SYNTH"
KEYGEN_FILE = f"# created: 2026-12-01T10:00:00Z\n# public key: age1synthetic\n{KEY}\n"


@pytest.mark.parametrize("job", ["evaluate", "label-check"])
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
    wf: dict[Any, Any], tmp_path: Path, job: str, key: str, ok: bool
) -> None:
    step = next(
        s for s in wf["jobs"][job]["steps"] if s.get("name") == "Check the eval environment's secrets are set"
    )
    env = {"EVAL_TEST_KEY": key, "ANTHROPIC_API_KEY": "x", "EVAL_HF_TOKEN": "x", "EVAL_MODEL": "m",
           "CIPHERTEXT": "test/t.age"}  # fmt: skip
    proc = _run_step(step["run"], env, tmp_path)
    assert (proc.returncode == 0) == ok, proc.stdout
    assert "AGE-SECRET-KEY-1" + "Q" not in proc.stdout + proc.stderr  # the value is never printed
    if not ok:
        assert "EVAL_TEST_KEY" in proc.stdout


# ------------------------------------------------------------------------------------------ the typed confirmation


def test_the_confirmation_is_required_and_has_no_default(wf: dict[Any, Any]) -> None:
    spec = wf[True]["workflow_dispatch"]["inputs"]["confirm"]
    assert spec["required"] is True and spec["type"] == "string" and "default" not in spec
    for words in ("decrypt TEST", "decrypts the sealed", "spends money"):
        assert words in spec["description"], words


def test_the_confirmation_is_checked_first_for_both_modes(wf: dict[Any, Any]) -> None:
    inputs = wf["jobs"]["inputs"]
    first = inputs["steps"][0]
    assert first["env"] == {"CONFIRM": "${{ inputs.confirm }}"} and "if" not in first and "if" not in inputs
    assert "inputs.confirm" not in first["run"]
    # The intent comment and every job that reads a secret wait for this job to pass.
    assert wf["jobs"]["intent"]["needs"] == "inputs" and "always()" not in wf["jobs"]["intent"]["if"]
    for job in ("evaluate", "label-check"):
        assert "intent" in wf["jobs"][job]["needs"] and "always()" not in wf["jobs"][job]["if"]


@pytest.mark.parametrize(
    ("typed", "ok"),
    [
        ("decrypt TEST", True),
        ("", False),
        ("decrypt test", False),
        ("DECRYPT TEST", False),
        (" decrypt TEST", False),
        ("decrypt TEST ", False),
        ("decrypt  TEST", False),
        ("yes", False),
        ("*", False),
    ],
)
def test_only_the_exact_words_confirm_a_run(wf: dict[Any, Any], tmp_path: Path, typed: str, ok: bool) -> None:
    proc = _run_step(wf["jobs"]["inputs"]["steps"][0]["run"], {"CONFIRM": typed}, tmp_path)
    assert (proc.returncode == 0) is ok, proc.stdout
