"""scripts/commit_checks.py: the commit hooks that compare with the merge base, and validate on an empty lake."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cc(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("commit_checks", ROOT / "scripts" / "commit_checks.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "commit_checks", mod)
    spec.loader.exec_module(mod)
    for name in ("GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_WORKFLOW"):
        monkeypatch.delenv(name, raising=False)
    return mod


def recorder(
    calls: list[dict[str, Any]],
    code: int = 0,
    changed: tuple[str, ...] = ("contracts/x.odcs.yaml", "ci/budgets.yml"),
    untracked: tuple[str, ...] = (),
) -> Any:
    """subprocess.run for the merge-base checks: the branch changes `changed` (tracked) and `untracked`."""

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[:2] == ["git", "rev-parse"]:  # no merge in progress
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if cmd[:2] == ["git", "merge-base"]:
            calls.append({"cmd": cmd, **kwargs})
            return SimpleNamespace(returncode=0, stdout="c" * 40 + "\n", stderr="")
        if cmd[:2] == ["git", "diff"]:
            assert cmd[2:] == ["--name-only", "c" * 40]
            return SimpleNamespace(returncode=0, stdout="".join(f"{f}\n" for f in changed), stderr="")
        if cmd[:2] == ["git", "ls-files"]:
            return SimpleNamespace(returncode=0, stdout="".join(f"{f}\n" for f in untracked), stderr="")
        calls.append({"cmd": cmd, **kwargs})
        return SimpleNamespace(returncode=code, stdout="", stderr="")

    return run


def test_contract_versions_compare_with_the_merge_base(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cc.subprocess, "run", recorder(calls, code=1))
    assert cc.main(["contract-versions"]) == 1
    assert calls[0]["cmd"] == ["git", "merge-base", "origin/main", "HEAD"]
    assert calls[1]["cmd"][1:3] == ["-m", "health_data_registry.contract_check"]
    assert calls[1]["cmd"][-2:] == ["--base", "c" * 40]


def test_ci_budgets_compare_with_the_merge_base(cc: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cc.subprocess, "run", recorder(calls))
    assert cc.main(["ci-budgets"]) == 0
    assert calls[1]["cmd"][1:] == ["scripts/ci_budget.py", "ratchet", "--base", "c" * 40]


def test_no_merge_base_refuses_locally_and_defers_to_ci_s_own_step(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_base(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[:2] == ["git", "rev-parse"]:  # no merge in progress
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        assert cmd[:2] == ["git", "merge-base"], "nothing runs without a merge base"
        return SimpleNamespace(returncode=1, stdout="", stderr="fatal: Not a valid object name origin/main")

    monkeypatch.setattr(cc.subprocess, "run", no_base)
    assert cc.main(["contract-versions"]) == 1
    assert "git fetch origin main" in capsys.readouterr().err
    monkeypatch.setenv("GITHUB_ACTIONS", "true")  # a shell exporting it (act, a devcontainer) is not CI
    assert cc.main(["ci-budgets"]) == 1
    capsys.readouterr()
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_WORKFLOW", "CI")
    assert cc.main(["ci-budgets"]) == 0
    assert "the job's own step checks this run" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("check", "changed", "untracked", "runs"),
    [
        ("contract-versions", ("src/health_data_registry/tools.py",), (), False),
        (
            "contract-versions",
            ("src/health_data_registry/tools.py", "control_plane/owner_decisions/x"),
            (),
            True,
        ),
        ("contract-versions", (), ("catalog/new.yaml",), True),
        ("contract-versions", ("contracts/_change_classes.yaml",), (), True),
        ("ci-budgets", ("src/health_data_registry/tools.py",), (), False),
        ("ci-budgets", ("ci/budgets.yml", "src/health_data_registry/tools.py"), (), True),
        ("ci-budgets", ("scripts/ci_budget.py",), (), True),
        ("ci-budgets", (".github/workflows/ci.yml",), (), False),
    ],
)
def test_the_merge_base_checks_judge_the_whole_branch_not_the_staged_files(
    cc: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    check: str,
    changed: tuple[str, ...],
    untracked: tuple[str, ...],
    runs: bool,
) -> None:
    # The hook runs on every commit (always_run): a commit of tools.py after a lone ci/budgets.yml change still
    # runs the ratchet, which then sees the budget change is no longer alone. A branch that changes nothing the
    # check reads costs only the git calls.
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cc.subprocess, "run", recorder(calls, code=1, changed=changed, untracked=untracked))
    assert cc.main([check]) == (1 if runs else 0)
    assert len(calls) == (2 if runs else 1)


@pytest.fixture
def forked(cc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A repo, set as the script's root, where main changed a contract after the branch forked:
    fork (main) <- branch; fork <- main_tip. Git runs through the script's own helper, isolated from the
    caller's git config and from a hook's GIT_ variables."""
    for k in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(k)
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(cc, "ROOT", repo)

    def git(*args: str) -> str:
        return "\n".join(cc._git_lines(*args))

    git("init", "-q", "-b", "main")
    (repo / "contracts").mkdir()
    (repo / "contracts" / "a.odcs.yaml").write_text("version: 0.1.0\n")
    git("add", "-A")
    git("commit", "-q", "-m", "fork")
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "branch")
    (repo / "catalog").mkdir()
    (repo / "catalog" / "b.yaml").write_text("id: b\n")
    git("add", "-A")
    git("commit", "-q", "-m", "branch work")
    git("checkout", "-q", "-b", "other", fork)
    (repo / "other.txt").write_text("other\n")
    git("add", "-A")
    git("commit", "-q", "-m", "another branch's work")
    other_tip = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    (repo / "contracts" / "a.odcs.yaml").write_text("version: 0.2.0\n")  # main's own contract change
    git("commit", "-q", "-am", "main's contract change")
    main_tip = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", main_tip)  # the hook's own BASE, as last fetched
    git("checkout", "-q", "branch")
    return {"fork": fork, "main_tip": main_tip, "other_tip": other_tip}


def test_merging_main_into_a_branch_compares_with_main_s_tip(cc: ModuleType, forked: dict[str, str]) -> None:
    # While `git merge main` is being committed, HEAD is still the branch's old tip: comparing with the fork point
    # would count main's own contract change as the branch's, and the merge commit could never pass the hook.
    cc._git_lines("merge", "-q", "--no-commit", "--no-ff", "main")
    assert cc.merge_heads() == [forked["main_tip"]]
    base = cc.merge_base()  # BASE, origin/main
    assert base == forked["main_tip"]
    assert cc.branch_changes(base) == ["catalog/b.yaml"]


def test_an_octopus_merge_counts_every_merged_head(cc: ModuleType, forked: dict[str, str]) -> None:
    # main second: `git rev-parse MERGE_HEAD` gives only the first head, which would leave the fork point as base.
    cc._git_lines("merge", "-q", "--no-commit", "other", "main")
    assert cc.merge_heads() == [forked["other_tip"], forked["main_tip"]]
    assert cc.merge_base() == forked["main_tip"]


def test_the_hook_passes_the_merge_aware_base_and_history_to_the_check(
    cc: ModuleType, forked: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cc._git_lines("merge", "-q", "--no-commit", "--no-ff", "main")
    real = cc.subprocess.run
    checks: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "git":
            return real(cmd, **kwargs)
        checks.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cc.subprocess, "run", run)
    assert cc.main(["contract-versions"]) == 0
    (cmd,) = checks
    assert cmd[-2:] == ["--base", forked["main_tip"]]
    assert f"--also-history={forked['main_tip']}" in cmd


def test_an_ordinary_commit_still_compares_with_the_fork_point(
    cc: ModuleType, forked: dict[str, str]
) -> None:
    assert cc.merge_heads() == []
    assert cc.merge_base() == forked["fork"]


class FakeProc:
    def __init__(self, cmd: list[str], out: str, code: int) -> None:
        self.cmd, self.out, self.returncode = cmd, out, code

    def communicate(self) -> tuple[str, None]:
        return self.out, None


def test_generated_runs_only_the_checks_the_files_affect(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[dict[str, Any]] = []

    def popen(cmd: list[str], **kwargs: Any) -> FakeProc:
        started.append({"cmd": cmd, **kwargs})
        return FakeProc(cmd, "", 0)

    monkeypatch.setattr(cc.subprocess, "Popen", popen)
    monkeypatch.setattr(cc, "untracked", lambda: ["notes.txt", "tests/scratch.py"])
    assert cc.main(["generated", "README.md"]) == 0
    assert [s["cmd"][1:] for s in started] == [["scripts/write_template.py", "--check"]]
    started.clear()
    assert cc.main(["generated", "contracts/x.odcs.yaml"]) == 0
    assert [s["cmd"][2] for s in started] == [
        "health_data_registry.transform_gen",
        "health_data_registry.cli",
    ]
    started.clear()
    assert cc.main(["generated", "src/health_data_registry/tools.py"]) == 0
    assert len(started) == 3
    started.clear()
    assert cc.main(["generated", "tests/test_x.py"]) == 0
    assert started == []


def test_generated_reads_an_empty_lake_and_prints_only_problems(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started: list[dict[str, Any]] = []
    validate_out = "ok   a: contract 1.0.0\nwarn b: older name\nFAIL c: broken\nskip d: no snapshot\n"

    def popen(cmd: list[str], **kwargs: Any) -> FakeProc:
        started.append({"cmd": cmd, **kwargs})
        if cmd[-1] == "validate":
            return FakeProc(cmd, validate_out, 1)
        return FakeProc(cmd, "ok   x: never shown\n", 0)

    monkeypatch.setattr(cc.subprocess, "Popen", popen)
    monkeypatch.setattr(cc, "untracked", lambda: [])
    monkeypatch.setenv("HDR_LAKE", "/somewhere/real")
    assert cc.main(["generated", "semantic/x.yaml"]) == 1
    lake = Path(started[0]["env"]["HDR_LAKE"])
    assert lake.name.startswith("hdr-empty-lake-") and not lake.exists()  # a fresh, empty folder, cleaned up
    assert all(s["env"]["HDR_LAKE"] == str(lake) for s in started)
    err = capsys.readouterr().err
    assert "FAIL validate:\nwarn b: older name\nFAIL c: broken" in err
    assert "ok   a" not in err and "skip d" not in err and "never shown" not in err
    assert "make contracts would change nothing" not in err
    assert os.environ["HDR_LAKE"] == "/somewhere/real"


def test_generated_refuses_untracked_files_its_checks_would_read(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # pre-commit sets unstaged changes aside but leaves untracked files: a SKILL.md `make docs` just wrote, left
    # unstaged, would make write_template.py --check pass while the commit lacks it and CI fails.
    started: list[list[str]] = []
    monkeypatch.setattr(cc.subprocess, "Popen", lambda cmd, **_: started.append(cmd) or FakeProc(cmd, "", 0))
    monkeypatch.setattr(cc, "untracked", lambda: ["plugin/skills/new/SKILL.md", "notes.txt"])
    assert cc.main(["generated", "src/health_data_registry/helpers.py"]) == 1
    err = capsys.readouterr().err
    assert "plugin/skills/new/SKILL.md" in err and "notes.txt" not in err
    assert started == []
    # an untracked file only a check that does not run would read is no reason to refuse
    monkeypatch.setattr(cc, "untracked", lambda: ["transform/models/marts/new.sql"])
    assert cc.main(["generated", "README.md"]) == 0


@pytest.mark.parametrize(
    ("status", "runs"),
    [
        ("A\tsrc/health_data_registry/new.py\n", True),
        ("D\tsrc/health_data_registry/old.py\n", True),
        ("A\tscripts/new_tool.py\n", True),
        ("A\teval/new.py\n", True),
        ("M\tscripts/mutate_changed.py\n", True),
        ("M\tsrc/health_data_registry/tools.py\n", True),  # an edit can add functions, and so a shard
        ("M\teval/score.py\n", True),
        ("A\ttests/test_new.py\n", False),
        ("A\tsrc/health_data_registry/data.yaml\n", False),
        ("A\tdocs/x.md\nM\tREADME.md\n", False),
        ("", False),
    ],
)
def test_mutation_shards_runs_only_when_a_mutated_python_file_changes(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, status: str, runs: bool
) -> None:
    asked: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        asked.append(cmd)
        return SimpleNamespace(returncode=0, stdout=status, stderr="")

    monkeypatch.setattr(cc.subprocess, "run", run)
    monkeypatch.setattr(cc, "untracked", lambda: [])
    loaded: list[bool] = []
    fake = SimpleNamespace(
        all_modules=lambda: ["m"], list_shards=lambda mods: mods, headroom_failure=lambda s: None
    )
    monkeypatch.setattr(cc, "load_mutate_changed", lambda: loaded.append(True) or fake)
    assert cc.main(["mutation-shards"]) == 0
    assert loaded == ([True] if runs else [])
    # Renames count as a delete and an add, and deleted files are seen: pre-commit's file list leaves them out.
    assert asked == [["git", "diff", "--cached", "--name-status", "--no-renames"]]


def _tightened(cc: ModuleType, monkeypatch: pytest.MonkeyPatch, **values: int) -> None:
    """A staged new module, and the real mutate_changed with `values` set on it."""
    monkeypatch.setattr(cc, "shard_inputs_changed", lambda: ["src/health_data_registry/new.py"])
    monkeypatch.setattr(cc, "untracked", lambda: [])
    monkeypatch.delitem(sys.modules, "mutate_changed", raising=False)
    real = cc.load_mutate_changed()
    monkeypatch.delitem(sys.modules, "mutate_changed", raising=False)
    for k, v in values.items():
        setattr(real, k, v)
    monkeypatch.setattr(cc, "load_mutate_changed", lambda: real)


def test_mutation_shards_asks_mutate_changed_s_own_headroom_check(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _tightened(cc, monkeypatch, SHARD_HEADROOM=0)
    assert cc.main(["mutation-shards"]) == 0
    _tightened(cc, monkeypatch, SHARD_HEADROOM=255)
    assert cc.main(["mutation-shards"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("mutation shards: --list --all gives") and "Raise SHARD_TARGET" in err
    assert "merge main into this branch and commit again" in err


def test_mutation_shards_reports_a_split_past_the_matrix_limit(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _tightened(cc, monkeypatch, MAX_SHARDS=1)
    assert cc.main(["mutation-shards"]) == 1
    assert "more than one CI matrix runs (1); raise SHARD_TARGET" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("rc", "branch", "ci", "code"),
    [
        (0, "main\n", False, 1),
        (0, "claude/x\n", False, 0),
        (0, "mainline\n", False, 0),
        (1, "", False, 0),  # a detached HEAD: nothing is committed onto a branch
        (0, "main\n", True, 0),  # CI runs every hook on a checkout of main and commits nothing
    ],
)
def test_not_on_main_refuses_a_commit_on_main_only(
    cc: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rc: int,
    branch: str,
    ci: bool,
    code: int,
) -> None:
    asked: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        asked.append(cmd)
        return SimpleNamespace(returncode=rc, stdout=branch, stderr="")

    monkeypatch.setattr(cc.subprocess, "run", run)
    if ci:
        for name, value in (("GITHUB_ACTIONS", "true"), ("GITHUB_RUN_ID", "1"), ("GITHUB_WORKFLOW", "CI")):
            monkeypatch.setenv(name, value)
    assert cc.main(["not-on-main"]) == code
    assert asked == ([] if ci else [["git", "symbolic-ref", "--quiet", "--short", "HEAD"]])
    assert ("every change lands through a pull request" in capsys.readouterr().err) is bool(code)


def test_mutation_shards_refuses_untracked_python_it_would_count(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # It counts the working tree's modules; pre-commit stashes unstaged edits but leaves untracked files in place.
    monkeypatch.setattr(cc, "shard_inputs_changed", lambda: ["src/health_data_registry/tools.py"])
    monkeypatch.setattr(cc, "untracked", lambda: ["src/health_data_registry/stray.py", "notes.txt"])
    monkeypatch.setattr(cc, "load_mutate_changed", lambda: pytest.fail("counted with a stray module"))
    assert cc.main(["mutation-shards"]) == 1
    err = capsys.readouterr().err
    assert "src/health_data_registry/stray.py" in err and "notes.txt" not in err
    monkeypatch.setattr(cc, "untracked", lambda: ["notes.txt", "tests/test_x.py"])
    fake = SimpleNamespace(
        all_modules=lambda: ["m"], list_shards=lambda mods: mods, headroom_failure=lambda s: None
    )
    monkeypatch.setattr(cc, "load_mutate_changed", lambda: fake)
    assert cc.main(["mutation-shards"]) == 0


@pytest.mark.parametrize(
    ("stray", "code", "ran"),
    [
        ([], 0, True),
        (["docs/x.md", "tests/test_x.py"], 0, True),  # nothing the test reads
        (["catalog/cdc_new.yaml"], 1, False),
        (["src/health_data_registry/new.py"], 1, False),
        (["transform/models/marts/fct_new.sql"], 1, False),
    ],
)
def test_model_completeness_runs_the_test_unless_untracked_files_sit_where_it_reads(
    cc: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stray: list[str],
    code: int,
    ran: bool,
) -> None:
    asked: list[list[str]] = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        asked.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cc.subprocess, "run", run)
    monkeypatch.setattr(cc, "untracked", lambda: stray)
    assert cc.main(["model-completeness"]) == code
    assert asked == ([[sys.executable, *cc.MODEL_COMPLETENESS]] if ran else [])
    assert cc.MODEL_COMPLETENESS[-1] == "tests/test_model_completeness.py"
    assert ("not tracked" in capsys.readouterr().err) is not ran
