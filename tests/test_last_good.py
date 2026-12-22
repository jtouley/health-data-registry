"""scripts/last_good.py: which earlier pull stands in for a source this refresh didn't pull."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
REFRESH = ".github/workflows/refresh.yml"


@pytest.fixture
def lg(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("last_good", ROOT / "scripts" / "last_good.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def art(number: int, day: int, *, run: int, **changed: Any) -> dict[str, Any]:
    made: dict[str, Any] = {"id": number, "expired": False, "created_at": f"2026-12-{day:02}T07:00:00Z"}
    made["workflow_run"] = {"id": run, "head_branch": "main", "head_repository_id": 7, "repository_id": 7}
    for key, value in changed.items():
        (made if key == "expired" else made["workflow_run"])[key] = value
    return made


def find(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], *found: dict[str, Any], path: str = REFRESH
) -> Any:
    def get(url: str) -> Any:
        return {"path": path} if "/runs/" in url else {"artifacts": list(found)}

    code = lg.main(["--repo", "o/r", "--run-id", "50", "--sources", '["one"]'], get)
    out = capsys.readouterr()
    return code, out.out.strip(), out.err


def test_the_newest_earlier_pull_stands_in(lg: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45))
    assert (code, out) == (0, "one 2 2026-12-15T07:00:00Z")


def test_a_source_this_run_pulled_needs_no_stand_in(
    lg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert find(lg, capsys, art(1, 15, run=45), art(2, 22, run=50))[:2] == (0, "")


@pytest.mark.parametrize("changed", [{"head_repository_id": 9}, {"head_branch": "topic"}, {"expired": True}])
def test_a_fork_a_branch_or_an_expired_pull_is_never_used(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], changed: dict[str, Any]
) -> None:
    code, out, _ = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45, **changed))
    assert (code, out.split()[1]) == (0, "1")
    code, out, err = find(lg, capsys, art(2, 15, run=45, **changed))
    assert (code, out) == (1, "") and "Never pulled" in err and "one" in err


def test_another_workflows_artifact_is_never_used(lg: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert find(lg, capsys, art(1, 8, run=40), path=".github/workflows/ci.yml")[0] == 1
