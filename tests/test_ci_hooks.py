"""Every check in CI's Checks job has a local twin: a pre-commit hook at commit, or a pre-push gate step at push.

The maintainer's decision (2 Dec 2026): "Pre-commit should block the other failures." So a CI failure the hooks
could have stopped is a missing hook. This test reads the Checks job's steps from .github/workflows/ci.yml and the
hooks from .pre-commit-config.yaml, and fails when a step has neither a local check nor a stated reason it has none,
or when a hook or push step named here no longer exists.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# Under mutmut the suite runs in mutants/, which has no copy of the hook config; read the checkout's own.
SOURCE = ROOT.parent if ROOT.name == "mutants" else ROOT

# CI's Checks step -> the local checks that stop the same failure. "push:<name>" is a step of the pre-push gate
# (scripts/pre_push_gate.py PUSH_CHECKS); "all hooks" is every pre-commit hook, which runs at commit.
LOCAL: dict[str, list[str]] = {
    "Install dependencies (locked)": ["uv-lock"],
    "Budgets only tighten": ["ci-budgets"],
    "Contract versions bumped": ["contract-versions"],
    "Generated files are current": ["generated-current"],
    "Hooks, kit and dbt (in parallel)": ["all hooks", "push:dbt build", "push:Projects kit"],
}
# Steps that check nothing in the change, so no hook could stop a failure of theirs.
NOT_A_CHECK: dict[str, str] = {
    "actions/checkout": "fetches the commit",
    "astral-sh/setup-uv": "installs uv and Python",
    "actions/upload-artifact": "uploads the kit the step before built",
}


def _step_key(step: dict[str, Any]) -> str:
    # An unnamed run: step has no key of its own; name it so the assertion below says which step lacks a check.
    return str(
        step.get("name")
        or step.get("uses", f"<unnamed run step: {step.get('run', '')[:60]!r}>").split("@")[0]
    )


@pytest.fixture(scope="module")
def checks_steps() -> list[str]:
    ci = yaml.safe_load((SOURCE / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return [_step_key(s) for s in ci["jobs"]["checks"]["steps"]]


@pytest.fixture(scope="module")
def hooks() -> dict[str, dict[str, Any]]:
    config = yaml.safe_load((SOURCE / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    return {h["id"]: h for repo in config["repos"] for h in repo["hooks"]}


@pytest.fixture(scope="module")
def gate() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "pre_push_gate_for_sync", SOURCE / "scripts/pre_push_gate.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)
    return mod


def test_every_checks_step_has_a_local_check_or_a_reason(checks_steps: list[str]) -> None:
    missing = [s for s in checks_steps if s not in LOCAL and s not in NOT_A_CHECK]
    assert not missing, (
        "CI's Checks job has steps with no local hook: add a pre-commit hook (.pre-commit-config.yaml) or a pre-push"
        f" gate step (scripts/pre_push_gate.py), and name it in LOCAL here: {missing}"
    )


def test_every_step_named_here_is_still_in_ci(checks_steps: list[str]) -> None:
    stale = sorted(set(LOCAL) - set(checks_steps)) + sorted(set(NOT_A_CHECK) - set(checks_steps))
    assert not stale, f"no longer steps of CI's Checks job; take them out of this test: {stale}"


def test_every_local_check_named_here_exists(hooks: dict[str, dict[str, Any]], gate: ModuleType) -> None:
    for step, local in LOCAL.items():
        for name in local:
            if name == "all hooks":
                continue
            if name.startswith("push:"):
                assert name.removeprefix("push:") in gate.PUSH_CHECKS, f"{step}: no pre-push step {name}"
            else:
                assert name in hooks, f"{step}: no hook {name} in .pre-commit-config.yaml"
                # With no stages a hook runs at every installed stage, push included (default_install_hook_types).
                assert hooks[name].get("stages") == ["pre-commit"], (
                    f"{name}: stages: [pre-commit], commit only"
                )


def test_the_merge_base_hooks_run_on_every_commit(hooks: dict[str, dict[str, Any]]) -> None:
    # They judge the whole branch against the merge base: a later commit of other files can break what they check
    # (a budget loosened in a commit of its own, then a commit of source; the decision export, then another file).
    for name in ("ci-budgets", "contract-versions"):
        assert hooks[name].get("always_run") is True, name


def test_an_unnamed_run_step_is_named_in_the_failure() -> None:
    assert _step_key({"run": "make thing"}).startswith("<unnamed run step: 'make thing'")
    assert _step_key({"uses": "actions/checkout@abc"}) == "actions/checkout"


@pytest.mark.parametrize(
    ("hook", "path", "runs"),
    [
        ("contract-versions", "contracts/cdc_nndss_weekly.odcs.yaml", True),
        ("contract-versions", "contracts/_change_classes.yaml", True),
        ("contract-versions", "control_plane/owner_decisions/manifest.json", True),
        ("contract-versions", "catalog/cdc_nndss_weekly.yaml", True),
        ("contract-versions", "src/health_data_registry/tools.py", False),
        ("generated-current", "contracts/models/mmwr_calendar.odcs.yaml", True),
        ("generated-current", "transform/models/staging/stg_x.sql", True),
        ("generated-current", "src/health_data_registry/transform_gen.py", True),
        ("generated-current", "plugin/skills/x/SKILL.md", True),
        ("generated-current", "README.md", True),
        ("generated-current", "semantic/x.yaml", True),
        ("generated-current", "control_plane/owner_decisions/events.ndjson", True),
        ("generated-current", "docs/setup.md", False),
        ("generated-current", "tests/test_x.py", False),
        ("uv-lock", "uv.lock", True),
        ("uv-lock", "pyproject.toml", True),
        ("ci-budgets", "ci/budgets.yml", True),
        ("ci-budgets", "scripts/ci_budget.py", True),
        ("ci-budgets", ".github/workflows/ci.yml", False),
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
    for name in ("contract-versions", "uv-lock", "ci-budgets"):
        assert hooks[name]["pass_filenames"] is False
