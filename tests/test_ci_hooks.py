"""Every check in CI's Checks job has a local twin, a pre-commit hook at commit, or a stated reason it has none.

The maintainer's decision (2 Dec 2026): "Pre-commit should block the other failures." So a CI failure the hooks
could have stopped is a missing hook. This test reads the Checks job's steps from .github/workflows/ci.yml and the
hooks from .pre-commit-config.yaml, and fails when a step has neither a local check nor a stated reason it has none,
or when a hook named here no longer exists.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# Under mutmut the suite runs in mutants/, which has no copy of the hook config; read the checkout's own.
SOURCE = ROOT.parent if ROOT.name == "mutants" else ROOT

# CI's Checks step -> the local checks that stop the same failure. "all hooks" is every pre-commit hook, which runs
# at commit. The Projects kit in that last step, and the dbt job, have no local hook: they take too long for a
# commit, and there is no push gate (the maintainer's decision, 9 Dec 2026), so they run only in CI.
LOCAL: dict[str, list[str]] = {
    "Install dependencies (locked)": ["uv-lock"],
    "Contract versions bumped": ["contract-versions"],
    "Hooks and kit (in parallel)": ["all hooks"],
}
# Steps that check nothing in the change, so no hook could stop a failure of theirs.
NOT_A_CHECK: dict[str, str] = {
    "actions/checkout": "fetches the commit",
    "astral-sh/setup-uv": "installs uv and Python",
    "actions/upload-artifact": "uploads the kit the step before built",
}


def _step_key(step: dict[str, Any]) -> str:
    # An unnamed run: step gets a key no list here names, so the test below names it instead of raising KeyError.
    return str(step.get("name") or step.get("uses", "<unnamed run step>").split("@")[0])


@pytest.fixture(scope="module")
def checks_steps() -> list[str]:
    ci = yaml.safe_load((SOURCE / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return [_step_key(s) for s in ci["jobs"]["checks"]["steps"]]


@pytest.fixture(scope="module")
def hooks() -> dict[str, dict[str, Any]]:
    config = yaml.safe_load((SOURCE / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    return {h["id"]: h for repo in config["repos"] for h in repo["hooks"]}


def test_every_checks_step_has_a_local_check_or_a_reason(checks_steps: list[str]) -> None:
    missing = [s for s in checks_steps if s not in LOCAL and s not in NOT_A_CHECK]
    assert not missing, (
        "CI's Checks job has steps with no local hook: add a pre-commit hook (.pre-commit-config.yaml) and name it"
        f" in LOCAL here, or a reason in NOT_A_CHECK: {missing}"
    )


def test_every_step_named_here_is_still_in_ci(checks_steps: list[str]) -> None:
    stale = sorted(set(LOCAL) - set(checks_steps)) + sorted(set(NOT_A_CHECK) - set(checks_steps))
    assert not stale, f"no longer steps of CI's Checks job; take them out of this test: {stale}"


def test_every_local_check_named_here_exists(hooks: dict[str, dict[str, Any]]) -> None:
    for step, local in LOCAL.items():
        for name in local:
            if name == "all hooks":
                continue
            assert name in hooks, f"{step}: no hook {name} in .pre-commit-config.yaml"
            # Stated, not left to the default: with no stages a hook runs at every installed stage.
            assert hooks[name].get("stages") == ["pre-commit"], f"{name}: give it stages: [pre-commit]"


@pytest.mark.parametrize(
    ("hook", "path", "runs"),
    [
        ("generated-current", "contracts/models/mmwr_calendar.odcs.yaml", True),
        ("generated-current", "transform/models/staging/stg_x.sql", True),
        ("generated-current", "src/health_data_registry/transform_gen.py", True),
        ("generated-current", "plugin/skills/x/SKILL.md", True),
        ("generated-current", "README.md", True),
        ("generated-current", "semantic/x.yaml", True),
        ("generated-current", "control_plane/owner_decisions/events.ndjson", True),
        ("generated-current", "docs/setup.md", True),
        ("generated-current", "tests/test_x.py", False),
        ("uv-lock", "uv.lock", True),
        ("uv-lock", "pyproject.toml", True),
        ("model-completeness", "catalog/cdc_x.yaml", True),
        ("model-completeness", "contracts/models/fct_x.odcs.yaml", True),
        ("model-completeness", "transform/models/marts/fct_x.sql", True),
        ("model-completeness", "semantic/x.yaml", True),
        ("model-completeness", "control_plane/owner_decisions/events.ndjson", True),
        ("model-completeness", "src/health_data_registry/registry.py", True),
        ("model-completeness", "src/health_data_registry/transform_gen.py", True),
        ("model-completeness", "tests/test_model_completeness.py", True),
        ("model-completeness", "src/health_data_registry/decisions.py", True),
        ("model-completeness", "transform/dbt_project.yml", False),
        ("model-completeness", "docs/setup.md", False),
        ("sprawl", "tests/test_x.py", True),
        ("sprawl", "src/health_data_registry/tools.py", True),
        ("sprawl", ".sprawl-baseline.json", True),
        ("sprawl", "pyproject.toml", True),
        ("sprawl", ".jscpd.json", True),
        ("sprawl", "docs/setup.md", False),
        ("jscpd", "tests/adapters/test_x.py", True),
        ("jscpd", ".jscpd-baseline.json", True),
        ("jscpd", "catalog/cdc_x.yaml", False),
        ("jscpd", "tools/jscpd/package-lock.json", True),
        ("jscpd-baseline", "tests/test_x.py", True),
        ("jscpd-baseline", ".jscpd-baseline.json", True),
        ("jscpd-baseline", "tools/jscpd/package.json", True),
        ("jscpd-baseline", "docs/setup.md", False),
    ],
)
def test_each_hook_runs_when_its_inputs_change(
    hooks: dict[str, dict[str, Any]], hook: str, path: str, runs: bool
) -> None:
    assert bool(re.search(hooks[hook]["files"], path)) is runs


def test_the_generated_hook_runs_for_exactly_the_files_its_checks_read(
    hooks: dict[str, dict[str, Any]],
) -> None:
    # The hook's own files: pattern and the patterns commit_checks.py picks its checks by must agree, or a file
    # would start the hook and run nothing, or change what a check reads without starting the hook.
    spec = importlib.util.spec_from_file_location(
        "commit_checks_for_sync", SOURCE / "scripts/commit_checks.py"
    )
    assert spec and spec.loader
    cc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cc)
    paths = [
        "contracts/x.odcs.yaml", "catalog/x.yaml", "semantic/x.yaml", "control_plane/owner_decisions/x.json",
        "transform/models/marts/x.sql", "transform/dbt_project.yml", "src/health_data_registry/tools.py",
        "scripts/write_template.py", "scripts/write_template.pyc", "docs/helpers.md", "docs/tools.md",
        "docs/data-conventions.md", "docs/setup.md", "README.md", "READMEX.md", "CLAUDE.md", "template/x",
        "plugin/x", ".claude-plugin/marketplace.json", "pyproject.toml", "tests/test_x.py", "eval/x.py",
    ]  # fmt: skip
    hook = re.compile(hooks["generated-current"]["files"])
    for path in paths:
        assert bool(hook.search(path)) is bool(cc.checks_for([path])), path


def test_the_commit_hooks_write_nothing_and_read_the_tree(hooks: dict[str, dict[str, Any]]) -> None:
    # A hook that wrote the generated files would hide drift from a commit made without the hooks; each one is a
    # check that writes nothing. The merge-base ones read the whole tree, not the file list.
    assert hooks["generated-current"]["entry"].endswith("commit_checks.py generated")
    for name in ("contract-versions", "uv-lock"):
        assert hooks[name]["pass_filenames"] is False


def test_the_merge_base_hook_runs_on_every_commit(hooks: dict[str, dict[str, Any]]) -> None:
    # CI judges the whole branch: a commit of other files can break "Contract versions bumped" (a decision export
    # no longer alone), so a files: filter on the staged files would miss it. commit_checks.py BRANCH_PATHS
    # decides, from the branch's own diff.
    hook = hooks["contract-versions"]
    assert hook.get("always_run") is True and "files" not in hook


def test_no_push_hook_can_come_back_unnoticed(hooks: dict[str, dict[str, Any]]) -> None:
    # The maintainer's decision of 9 Dec 2026: the commit hooks are the only local gate, and there is no push hook.
    config = yaml.safe_load((SOURCE / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    assert config.get("default_install_hook_types") == ["pre-commit"]
    staged = {name: h["stages"] for name, h in hooks.items() if h.get("stages")}
    assert all("pre-push" not in stages for stages in staged.values()), staged
    makefile = (SOURCE / "Makefile").read_text(encoding="utf-8")
    assert "pre-commit install --hook-type pre-commit\n" in makefile and "pre-push" not in makefile


def test_the_file_hygiene_hooks_are_on(hooks: dict[str, dict[str, Any]]) -> None:
    # pre-commit-hooks checks added on 11 Dec 2026, so CI stops failing on what a commit could catch.
    for name in (
        "check-json",
        "check-case-conflict",
        "check-symlinks",
        "check-executables-have-shebangs",
        "check-shebang-scripts-are-executable",
    ):
        assert name in hooks, name
    assert hooks["mixed-line-ending"]["args"] == ["--fix=lf"]
    # pre-commit-hooks' no-commit-to-branch would fail CI's own run of every hook on a checkout of main.
    assert "no-commit-to-branch" not in hooks


@pytest.mark.parametrize(("hook", "check"), [("not-on-main", "not-on-main")])
def test_the_git_reading_hooks_run_on_every_commit(
    hooks: dict[str, dict[str, Any]], hook: str, check: str
) -> None:
    # It reads git itself (the branch), so it runs on every commit and returns at once when there is nothing to
    # judge.
    h = hooks[hook]
    assert h["entry"] == f"uv run --frozen python scripts/commit_checks.py {check}"
    assert h["stages"] == ["pre-commit"] and h["always_run"] is True and h["pass_filenames"] is False
    assert "files" not in h


def test_the_model_completeness_hook_runs_that_test_only(hooks: dict[str, dict[str, Any]]) -> None:
    h = hooks["model-completeness"]
    # Through commit_checks.py, which refuses while an untracked file sits where the test reads.
    assert h["entry"] == "uv run --frozen python scripts/commit_checks.py model-completeness"
    assert h["stages"] == ["pre-commit"] and h["pass_filenames"] is False


def test_the_impacted_tests_hook_reads_git_itself_on_every_commit(hooks: dict[str, dict[str, Any]]) -> None:
    # A files: pattern would miss a deleted file, which pre-commit never passes to a hook.
    h = hooks["impacted-tests"]
    assert h["entry"] == "uv run --frozen python scripts/commit_checks.py impacted-tests"
    assert h["stages"] == ["pre-commit"] and h["always_run"] is True and h["pass_filenames"] is False
    assert "files" not in h
