"""scripts/impacted_tests.py and the impacted-tests commit hook, on a small made-up checkout."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name: str) -> ModuleType:
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up by name
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def impacted() -> Iterator[ModuleType]:
    yield load("impacted_tests")


PKG = "src/health_data_registry"
# Twelve test files, so a change reaching two (a fifth of them) is over the share below.
CHECKOUT = {
    "pyproject.toml": "[tool.impacted-tests]\nbroad-share = 0.15\n",
    f"{PKG}/__init__.py": "",
    f"{PKG}/narrow.py": "",
    f"{PKG}/wide.py": "",
    "catalog/cdc_a.yaml": "",
    "catalog/cdc_b.yaml": "",
    "tests/__init__.py": "",
    "tests/conftest.py": "",
    "tests/helpers_x.py": "",
    "tests/test_uses_narrow.py": "from health_data_registry import narrow\nfrom tests import helpers_x\n",
    "tests/test_wide.py": "from health_data_registry import wide\n",
    "tests/test_also_wide.py": "from health_data_registry import wide\n",
    "tests/test_source_cdc_a.py": "",
    "tests/test_quotes_b.py": 'ID = "cdc_b"\nMART = "fct_b"\n',
    "tests/test_rows.py": 'PATHS = ["rows.csv", ".github/allow.txt", "_classes.yaml"]\n',
    "tests/test_dbt_thing.py": "from dbt.cli.main import dbtRunner\nfrom health_data_registry import narrow\n",
    "tests/integration/test_live_narrow.py": "from health_data_registry import narrow\n",
    "tests/test_one.py": "from health_data_registry import gone\n",
    "tests/test_two.py": 'ROWS = "by_id"  # loads tests/by_id/<id>.py by name\n',
    "tests/by_id/cdc_c.py": "",
    "tests/test_dim_x.py": "",
    "tests/test_claude_md.py": "",
}


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    for path, text in CHECKOUT.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("changed", "runs"),
    [
        (f"{PKG}/narrow.py", ["uses_narrow"]),  # neither the dbt test nor the live one
        (f"{PKG}/wide.py", ["wide"]),  # imported by too many: only the test named for it
        ("tests/test_one.py", ["one"]),
        ("tests/test_dbt_thing.py", []),
        ("tests/helpers_x.py", ["uses_narrow"]),
        ("tests/by_id/cdc_c.py", ["two"]),
        ("tests/conftest.py", []),
        (f"{PKG}/gone.py", ["one"]),  # deleted, still imported
        ("contracts/_classes.yaml", ["rows"]),  # a config beside the contracts, not a source's
        ("transform/models/marts/dim_x.sql", ["dim_x"]),
        ("transform/models/marts/fct_b.sql", ["quotes_b"]),
        ("catalog/cdc_a.yaml", ["source_cdc_a"]),
        ("semantic/cdc_a.yaml", ["source_cdc_a"]),
        ("contracts/cdc_a.odcs.yaml", ["source_cdc_a"]),
        ("contracts/cdc_b.odcs.yaml", ["quotes_b"]),
        ("tests/fixtures/cdc_a/page.json", ["source_cdc_a"]),
        ("tests/fixtures/other/rows.csv", ["rows"]),
        ("docs/setup.md", []),
        (".claude/rules/scope.md", ["claude_md"]),
        (".claude/skills/land-pr/SKILL.md", ["claude_md"]),
        (".claude/skills/add-source/SKILL.md", []),
        (".github/allow.txt", ["rows"]),
    ],
)
def test_each_change_selects_its_tests(
    impacted: ModuleType, checkout: Path, changed: str, runs: list[str]
) -> None:
    assert sorted(impacted.select([changed], checkout).tests) == [f"tests/test_{n}.py" for n in runs]


def test_what_is_left_to_ci_is_said(impacted: ModuleType, checkout: Path) -> None:
    said = impacted.select([f"{PKG}/wide.py", "tests/conftest.py"], checkout).broad
    assert said[0] == f"{PKG}/wide.py reaches 2 of 12 test files: running the 1 named for it"
    assert said[1] == "tests/conftest.py reaches every test under it: running none for it"


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ModuleType, list[Any]]]:
    cc = load("commit_checks")
    ran: list[Any] = []

    def run(cmd: list[str], **kwargs: Any) -> Any:
        ran.append((cmd, kwargs["env"]))
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(cc.subprocess, "run", run)
    monkeypatch.setattr(cc, "staged_changes", lambda: ["tests/test_impacted_tests.py"])
    monkeypatch.setattr(cc, "untracked", list)
    monkeypatch.setattr(cc, "in_github_actions", lambda: False)
    monkeypatch.setenv("GIT_INDEX_FILE", "x")
    yield cc, ran


def test_the_hook_runs_the_selection_without_the_commits_git_variables(
    hook: tuple[ModuleType, list[Any]],
) -> None:
    cc, ran = hook
    assert cc.main(["impacted-tests"]) == 0  # 5, every test deselected, is not a failure
    [(cmd, env)] = ran
    assert cmd[-1] == "tests/test_impacted_tests.py" and "not network" in cmd
    assert not [k for k in env if k.startswith("GIT_")]


@pytest.mark.parametrize(
    ("name", "value", "code"),
    [
        ("in_github_actions", lambda: True, 0),
        ("untracked", lambda: ["tests/test_new.py"], 1),
        ("untracked", lambda: ["transform/models/marts/new.sql"], 1),
    ],
)
def test_the_hook_runs_nothing_in_ci_or_beside_untracked_inputs(
    hook: tuple[ModuleType, list[Any]], monkeypatch: pytest.MonkeyPatch, name: str, value: Any, code: int
) -> None:
    cc, ran = hook
    monkeypatch.setattr(cc, name, value)
    assert cc.main(["impacted-tests"]) == code and ran == []


@pytest.mark.parametrize(("merging", "staged"), [([], ["a.py", "b.py"]), (["m"], ["b.py"])])
def test_a_merge_commit_looks_only_at_what_differs_from_every_parent(
    monkeypatch: pytest.MonkeyPatch, merging: list[str], staged: list[str]
) -> None:
    cc = load("commit_checks")
    monkeypatch.setattr(cc, "merge_heads", lambda: merging)
    monkeypatch.setattr(cc, "_git_lines", lambda *a: ["b.py", "c.py"] if a[-1] == "m" else ["a.py", "b.py"])
    assert cc.staged_changes() == staged
