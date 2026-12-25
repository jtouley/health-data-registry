"""scripts/mutation_nightly.py: the manual mutation run's base and its survivor issues (mutation tests gate nothing)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
reads_workflows = pytest.mark.skipif("MUTANT_UNDER_TEST" in os.environ, reason=".github/ is not in mutants/")
SHA = "a" * 40
OLD = "b" * 40
REPO = "owner/repo"
RUN_URL = "https://github.com/owner/repo/actions/runs/42"


@pytest.fixture
def mn(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "mutation_nightly", ROOT / "scripts" / "mutation_nightly.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "mutation_nightly", mod)
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    done = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True)  # noqa: S603,S607
    return done.stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


MODULE_V1 = "def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x * 2\n"
MODULE_V2 = "def f(x):\n    return x + 2\n\n\ndef g(x):\n    return x * 2\n"
MODULE_V3 = "def f(x):\n    return x + 2\n\n\ndef g(x):\n    return x * 3\n"
PATH = "src/health_data_registry/m.py"


@pytest.fixture
def repo(tmp_path: Path, mn: ModuleType, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A main with: the workflow added (base), f changed in PR #12, g changed in a commit naming no PR."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    before = _commit(r, {"README.md": "x\n"}, "start")
    added = _commit(
        r, {".github/workflows/mutation.yml": "name: Mutation\n", PATH: MODULE_V1}, "nightly (#9)"
    )
    pr = _commit(r, {PATH: MODULE_V2}, "make f add two (#12)")
    loose = _commit(r, {PATH: MODULE_V3}, "make g triple")
    monkeypatch.setattr(mn, "ROOT", r)
    monkeypatch.setattr(mn.mc, "ROOT", r)
    return {"before": before, "added": added, "pr": pr, "loose": loose, "root": str(r)}


# base ------------------------------------------------------------------------------------------------------------


def test_the_base_is_the_last_green_runs_commit(mn: ModuleType) -> None:
    runs = {
        "workflow_runs": [
            {"head_sha": "c" * 40, "conclusion": "failure", "path": mn.WORKFLOW},
            {"head_sha": "d" * 40, "conclusion": "success", "path": ".github/workflows/other.yml"},
            {"head_sha": SHA, "conclusion": "success", "path": mn.WORKFLOW},
            {"head_sha": OLD, "conclusion": "success", "path": mn.WORKFLOW},
        ]
    }
    paths: list[str] = []
    assert mn.last_green_sha(lambda p: paths.append(p) or runs, REPO) == SHA
    assert paths[0].startswith(
        f"/repos/{REPO}/actions/workflows/mutation.yml/runs?branch=main&status=success"
    )
    assert mn.last_green_sha(lambda p: {"workflow_runs": []}, REPO) is None


def test_choose_base_never_skips_a_change(mn: ModuleType, repo: dict[str, str]) -> None:
    head = repo["loose"]
    assert mn.choose_base(repo["pr"], "", head)[0] == repo["pr"]  # the last green run
    assert mn.choose_base(None, "", head)[0] == repo["added"]  # none yet: since the workflow was added
    assert mn.choose_base("e" * 40, "", head)[0] == repo["added"]  # not on this history: the same
    assert mn.choose_base(repo["pr"], repo["before"], head)[0] == repo["before"]  # a dispatch may widen
    with pytest.raises(ValueError, match="only widen"):
        mn.choose_base(repo["added"], repo["pr"], head)  # never narrow
    with pytest.raises(ValueError, match="full commit SHA"):
        mn.choose_base(None, "main", head)


def test_the_base_command_writes_the_step_output(
    mn: ModuleType, repo: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"

    def get(path: str) -> Any:
        if path.endswith("artifacts?name=left-out-modules"):
            return {"artifacts": [{"name": "left-out-modules", "expired": False}]}
        return {"workflow_runs": [{"id": 7, "head_sha": repo["pr"], "conclusion": "success"}]}

    assert mn.main(["base", "--repo", REPO, "--github-output", str(out)], get, lambda *a: None) == 0
    assert out.read_text(encoding="utf-8") == f"base={repo['pr']}\nqueue_run=7\n"
    assert capsys.readouterr().out.strip() == repo["pr"]


def test_the_queue_comes_from_the_newest_run_that_left_a_record(mn: ModuleType) -> None:
    runs = [
        {"id": 5, "path": ".github/workflows/other.yml"},
        {"id": "5/../x", "path": mn.WORKFLOW},
        {"id": 4, "path": mn.WORKFLOW},  # cancelled before its shards: no record
        {"id": 3, "path": mn.WORKFLOW},  # its record expired
        {"id": 2, "path": mn.WORKFLOW},
        {"id": 1, "path": mn.WORKFLOW},
    ]
    records = {"3": True, "2": False, "1": False}
    asked: list[str] = []

    def get(path: str) -> Any:
        asked.append(path)
        if "/workflows/" in path:
            return {"workflow_runs": runs}
        run = path.split("/runs/")[1].split("/")[0]
        if run not in records:
            return {"artifacts": []}
        return {"artifacts": [{"name": "left-out-modules", "expired": records[run]}]}

    assert mn.last_queue_run(get, REPO) == "2"
    assert "branch=main&status=completed" in asked[0]
    assert [p.split("/runs/")[1].split("/")[0] for p in asked[1:]] == ["4", "3", "2"]
    assert mn.last_queue_run(lambda p: {"workflow_runs": []}, REPO) == ""


# issues ----------------------------------------------------------------------------------------------------------


def _report(mn: ModuleType, survivors: list[str]) -> Any:
    return mn.mc.ShardResult(modules=["health_data_registry.m#1of1@abcdefabcdef"], survivors=survivors)


def test_survivors_go_to_the_pr_or_commit_that_last_changed_their_function(
    mn: ModuleType, repo: dict[str, str]
) -> None:
    survivors = [
        "health_data_registry.m.x_f__mutmut_1",
        "health_data_registry.m.x_g__mutmut_2",
        "health_data_registry.m.x_f__mutmut_3",
        "elsewhere.x_h__mutmut_1",
    ]
    grouped = mn.group_survivors([_report(mn, survivors)], repo["added"])
    assert grouped == {
        "Mutation survivors (origin not found)": ["elsewhere.x_h__mutmut_1"],
        "Mutation survivors from #12": [
            "health_data_registry.m.x_f__mutmut_1",
            "health_data_registry.m.x_f__mutmut_3",
        ],
        f"Mutation survivors from commit {repo['loose'][:12]}": ["health_data_registry.m.x_g__mutmut_2"],
    }
    # Since #12, only g changed: f's survivor falls back to the newest commit that changed the file.
    later = mn.group_survivors([_report(mn, ["health_data_registry.m.x_f__mutmut_1"])], repo["pr"])
    assert list(later) == [f"Mutation survivors from commit {repo['loose'][:12]}"]


def test_issues_are_updated_left_closed_or_opened(mn: ModuleType) -> None:
    grouped = {
        "Mutation survivors from #12": ["a.x_f__mutmut_1"],
        "Mutation survivors from #13": ["b"],
        "Mutation survivors from #14": ["c"],
    }
    existing = [
        {"number": 5, "title": "Mutation survivors from #12", "state": "open", "body": ""},
        {
            "number": 6,
            "title": "Mutation survivors from #13",
            "state": "closed",
            "body": "- [ ] `b` equivalent",
        },
        {"number": 7, "title": "Mutation survivors from #14", "state": "closed", "body": "- [ ] `other`"},
        {
            "number": 8,
            "title": "Mutation survivors from #14",
            "state": "open",
            "pull_request": {},
            "body": "",
        },
    ]
    sent: list[tuple[str, str, dict[str, Any]]] = []

    def send(method: str, path: str, body: dict[str, Any]) -> Any:
        sent.append((method, path, body))
        return {"number": 9}

    done = mn.sync_issues(lambda p: existing, send, REPO, grouped, RUN_URL, SHA)
    assert done == [
        "updated #5: Mutation survivors from #12",
        "left closed (already explained): Mutation survivors from #13",
        "opened #9: Mutation survivors from #14",
    ]
    assert [(m, p) for m, p, _ in sent] == [
        ("PATCH", f"/repos/{REPO}/issues/5"),
        ("POST", f"/repos/{REPO}/issues"),
    ]
    assert "`a.x_f__mutmut_1`" in sent[0][2]["body"] and RUN_URL in sent[0][2]["body"]
    assert (
        sent[1][2]["labels"] == ["mutation-survivors", "needs-triage"]
        and sent[1][2]["title"] == "Mutation survivors from #14"
    )


def test_the_issues_command_checks_its_arguments_and_opens_nothing_without_survivors(
    mn: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["issues", "--repo", REPO, "--reports", str(tmp_path), "--base", SHA, "--run-url"]
    with pytest.raises(SystemExit):
        mn.main([*args, "http://evil.example/x"], lambda p: None, lambda *a: None)
    assert mn.main([*args, RUN_URL], lambda p: None, lambda *a: None) == 0
    assert "No survivors" in capsys.readouterr().out


def test_the_script_fails_closed_on_any_error(
    mn: ModuleType, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(path: str) -> Any:
        raise OSError("api down")

    assert mn.main(["base", "--repo", REPO], broken, lambda *a: None) == 1
    assert "::error::" in capsys.readouterr().out
    monkeypatch.setattr(mn, "group_survivors", lambda reports, base: {"Mutation survivors from #12": ["x"]})
    monkeypatch.setattr(mn.mc, "load_reports", lambda path: [])
    args = ["issues", "--repo", REPO, "--reports", "r", "--base", SHA, "--run-url", RUN_URL]
    assert (
        mn.main(args, broken, lambda *a: None) == 1
    )  # the write path: an API error is a refusal, not a traceback
    assert "::error::" in capsys.readouterr().out


# wiring ----------------------------------------------------------------------------------------------------------


@reads_workflows
def test_no_release_path_waits_for_mutation_tests() -> None:
    # Mutation tests gate nothing (hard rule 13; the maintainer's decision of 12 Dec 2026): the hub publish, the
    # v-tag release and the Space deploy never wait for a mutation run, and no workflow but the manual one, and no
    # local check but `make mutate` itself, runs mutation tests.
    wf = ROOT / ".github" / "workflows"
    for path in sorted(wf.glob("*.y*ml")):
        if path.name != "mutation.yml":
            text = path.read_text(encoding="utf-8")
            for runs_mutation in (
                "scripts/mutate_changed.py",
                "scripts/mutation_nightly.py",
                "make mutate",
                "mutmut run",
            ):
                assert runs_mutation not in text, (path.name, runs_mutation)
    make = (ROOT / "Makefile").read_text(encoding="utf-8")
    (check,) = [line for line in make.splitlines() if line.startswith("check:")]
    assert "mutate" not in check.split("##")[0]
    for name, job in [("release.yml", "build"), ("deploy-space.yml", "deploy"), ("refresh.yml", "publish")]:
        text = (wf / name).read_text(encoding="utf-8")
        jobs = yaml.safe_load(text)["jobs"]
        assert job in jobs, name
        assert "mutation_nightly.py" not in text, name
        for job_id, body in jobs.items():
            needs = body.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            assert not any("mutation" in n for n in needs), (name, job_id)
            assert "mutation" not in job_id, (name, job_id)
    # Without the mutation gate, each path still publishes nothing until its commit is checked to be on main and
    # green in CI, by the one shared workflow, so the three can't disagree on what "passed CI" means.
    for name, job, tag in [
        ("release.yml", "build", True),
        ("deploy-space.yml", "deploy", True),
        ("refresh.yml", "publish", False),
    ]:
        jobs = yaml.safe_load((wf / name).read_text(encoding="utf-8"))["jobs"]
        needs = jobs[job]["needs"]
        assert "verify" in ([needs] if isinstance(needs, str) else needs), name
        verify = jobs["verify"]
        assert verify["uses"] == "./.github/workflows/verify-main-ci.yml", name
        assert verify["with"]["tag"] is tag, name
        assert verify["permissions"] == {"actions": "read", "contents": "read"}, name
        if tag:
            assert verify["if"] == "github.ref_type == 'tag' && startsWith(github.ref, 'refs/tags/v')", name
        else:
            assert "github.ref == 'refs/heads/main'" in verify["if"], name
    refresh = yaml.safe_load((wf / "refresh.yml").read_text(encoding="utf-8"))["jobs"]
    assert "verify" in refresh["report-failure"]["needs"]  # a refused commit opens the failure issue
    shared = yaml.safe_load((wf / "verify-main-ci.yml").read_text(encoding="utf-8"))
    assert shared["permissions"] == {"contents": "read"}
    (check,) = shared["jobs"].values()
    assert check["permissions"] == {"actions": "read", "contents": "read"}
    run = check["steps"][-1]["run"]
    assert 'compare/main...$GITHUB_SHA" --jq .status' in run
    assert "identical|behind) ;;" in run and "*) echo" in run and "exit 1 ;;" in run
    assert "actions/workflows/ci.yml/runs?head_sha=$GITHUB_SHA&branch=main&event=push&status=success" in run
    assert '[ "${passed:-0}" -lt 1 ]' in run
    assert "^v[0-9]+\\.[0-9]+\\.[0-9]+$" in run
    assert "${{" not in run  # inputs reach the shell only through env


@reads_workflows
def test_the_nightly_workflow_is_main_only_and_writes_issues_in_one_job() -> None:
    data = yaml.safe_load((ROOT / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8"))
    # An optional manual run, no schedule (the maintainer's decision of 12 Dec 2026). PyYAML reads `on:` as True.
    assert set(data[True]) == {"workflow_dispatch"}
    assert data["permissions"] == {"contents": "read"}
    assert data["concurrency"]["cancel-in-progress"] is False
    jobs = data["jobs"]
    assert jobs["plan"]["if"] == "github.ref == 'refs/heads/main'"
    # A dispatch from another branch fails, rather than ending green with every job skipped.
    assert jobs["not-main"]["if"] == "github.ref != 'refs/heads/main'"
    assert "exit 1" in jobs["not-main"]["steps"][-1]["run"]
    assert "github.ref == 'refs/heads/main'" in jobs["result"]["if"] and "always()" in jobs["result"]["if"]
    writers = [n for n, j in jobs.items() if "write" in str(j.get("permissions", {}))]
    assert writers == ["result"] and jobs["result"]["permissions"]["issues"] == "write"
    for job in jobs.values():
        for step in job.get("steps", []):
            assert "${{" not in step.get("run", ""), step  # values reach the shell only through env
