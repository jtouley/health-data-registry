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
    for var in ("GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_WORKFLOW"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(mod, "untracked", lambda patterns: [])
    return mod


def recorder(calls: list[dict[str, Any]], code: int = 0, stdout: str = "", stderr: str = "") -> Any:
    def run(cmd: list[str], **kwargs: Any) -> Any:
        calls.append({"cmd": cmd, **kwargs})
        if cmd[:2] == ["git", "merge-base"]:
            return SimpleNamespace(returncode=0, stdout="c" * 40 + "\n", stderr="")
        return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)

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
        assert cmd[:2] == ["git", "merge-base"], "nothing runs without a merge base"
        return SimpleNamespace(returncode=1, stdout="", stderr="fatal: Not a valid object name origin/main")

    monkeypatch.setattr(cc.subprocess, "run", no_base)
    assert cc.main(["contract-versions"]) == 1
    assert "git fetch origin main" in capsys.readouterr().err
    monkeypatch.setenv(
        "GITHUB_ACTIONS", "true"
    )  # alone, as act or a copied devcontainer sets it: still refuses
    assert cc.main(["ci-budgets"]) == 1
    capsys.readouterr()
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_WORKFLOW", "CI")
    assert cc.main(["ci-budgets"]) == 0
    assert "the job's own step checks this run" in capsys.readouterr().out


def test_untracked_lists_only_untracked_files_where_the_checks_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = importlib.util.spec_from_file_location("commit_checks_real", ROOT / "scripts" / "commit_checks.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def ls(cmd: list[str], **kwargs: Any) -> Any:
        assert cmd == ["git", "ls-files", "--others", "--exclude-standard"]
        return SimpleNamespace(returncode=0, stdout="catalog/new.yaml\nnotes.txt\nplugin/skills/x/SKILL.md\n")

    monkeypatch.setattr(mod.subprocess, "run", ls)
    assert mod.untracked([mod.READS["contract versions"]]) == ["catalog/new.yaml"]
    pattern = mod.GENERATED["make docs would change nothing"][0]
    assert mod.untracked([pattern]) == ["catalog/new.yaml", "plugin/skills/x/SKILL.md"]
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=128, stderr="no"))
    assert mod.untracked([pattern]) == ["(git ls-files failed: no)"]  # fails closed


def test_an_untracked_file_where_a_check_reads_refuses_the_commit(
    cc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # make docs wrote a new skill folder that nobody staged: the tree passes, the commit would not.
    seen: list[list[Any]] = []

    def untracked(patterns: list[Any]) -> list[str]:
        seen.append(patterns)
        return ["plugin/skills/new/SKILL.md"]

    monkeypatch.setattr(cc, "untracked", untracked)
    monkeypatch.setattr(cc.subprocess, "Popen", lambda *a, **k: pytest.fail("no check runs"))
    monkeypatch.setattr(cc.subprocess, "run", lambda *a, **k: pytest.fail("no check runs"))
    assert cc.main(["generated", "src/health_data_registry/helpers.py"]) == 1
    assert len(seen[0]) == 3  # the patterns of the three checks the staged file starts
    err = capsys.readouterr().err
    assert "plugin/skills/new/SKILL.md" in err and "git add" in err
    assert cc.main(["contract-versions"]) == 1
    assert seen[1] == [cc.READS["contract versions"]]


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
