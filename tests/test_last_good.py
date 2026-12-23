"""scripts/last_good.py: which earlier pull stands in for a source this refresh didn't pull."""

from __future__ import annotations

import importlib.util
import urllib.error
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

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
    made["workflow_run"] = {"id": run, "head_branch": "main"}
    return made | changed


def find(
    lg: ModuleType,
    capsys: pytest.CaptureFixture[str],
    *found: dict[str, Any],
    path: str = REFRESH,
    compared: str = "behind",
    unpublished: tuple[int, ...] = (),
) -> Any:
    def get(url: str) -> Any:
        if "/compare/main...sha" in url:
            return {"status": compared}
        if "/jobs?" in url:
            held = int(url.split("/")[-2]) in unpublished
            return {"jobs": [{"name": lg.PUBLISH_JOB, "conclusion": "failure" if held else "success"}]}
        if "/runs/" in url:
            return {"path": path, "head_sha": "sha", "head_branch": "main"}
        return {"artifacts": list(found)}

    code = lg.main(["find", "--repo", "o/r", "--run-id", "50", "--sources", '["one"]'], get)
    out = capsys.readouterr()
    return code, out.out.strip(), out.err


def test_the_newest_earlier_pull_stands_in(lg: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45))
    assert (code, out) == (0, "one 2 2026-12-15T07:00:00Z")


def test_a_source_this_run_pulled_needs_no_stand_in(
    lg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert find(lg, capsys, art(1, 15, run=45), art(2, 22, run=50))[:2] == (0, "")


def test_a_newer_published_pull_is_used_over_this_runs_own(
    lg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    """A rerun of an old refresh must not put back a pull older than the one already published."""
    assert find(lg, capsys, art(1, 15, run=50), art(2, 22, run=60))[1].split()[1] == "2"


def test_a_pull_the_gate_held_or_an_expired_one_gives_way_to_an_older_good_one(
    lg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    held = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45), unpublished=(45,))
    gone = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45, expired=True))
    assert held[1].split()[1] == gone[1].split()[1] == "1"


@pytest.mark.parametrize("changed", [{"compared": "diverged"}, {"compared": "ahead"}, {"path": "ci.yml"},
                                     {"unpublished": (45,)}])  # fmt: skip
def test_a_pull_from_code_not_on_main_never_stands_in(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], changed: dict[str, Any]
) -> None:
    """The run's branch is named main in each case: a tag can be named main too, so only its commit counts."""
    code, out, err = find(lg, capsys, art(2, 15, run=45), **changed)
    assert (code, out) == (1, "") and "No published pull" in err and "one" in err


def test_the_publish_job_it_looks_for_exists(lg: ModuleType) -> None:
    jobs = yaml.safe_load((ROOT / REFRESH).read_text(encoding="utf-8"))["jobs"]
    assert jobs["publish"]["name"] == lg.PUBLISH_JOB


def test_a_kept_pull_that_cant_be_published_is_named(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    source = "cdc_nndss_weekly"
    assert lg.main(["stale", "--lake", str(tmp_path), "--sources", f'["{source}"]']) == 0
    assert capsys.readouterr().out.strip() == source


def test_a_brief_github_error_is_asked_again_and_a_refusal_is_not(lg: ModuleType) -> None:
    asked: list[str] = []

    def fails(code: int) -> Any:
        def get(path: str) -> Any:
            asked.append(path)
            if len(asked) < 3:
                raise urllib.error.HTTPError(path, code, "no", Message(), None)
            return "answer"

        return lg._github_api.retrying(get, waits=(0, 0))

    assert fails(502)("/x") == "answer" and len(asked) == 3
    asked.clear()
    with pytest.raises(urllib.error.HTTPError):
        fails(404)("/x")
    assert len(asked) == 1
