"""crawl-croi.yml: a run off main ends before anything is restored or crawled (#941), since only main's runs keep
the crawl's pace, and a lost pace could cut CROI's 120 s crawl delay short for the next main run."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DATA: dict[Any, Any] = yaml.safe_load((ROOT / ".github" / "workflows" / "crawl-croi.yml").read_text("utf-8"))
STEPS: list[dict[str, Any]] = DATA["jobs"]["crawl"]["steps"]


def test_the_main_only_check_is_the_first_step() -> None:
    first = STEPS[0]
    assert first["name"] == "Refuse a run off main"
    assert "if" not in first and "env" not in first and "${{" not in first["run"]
    names = [s.get("name", "") for s in STEPS]
    assert "Crawl one slice" in names


@pytest.mark.parametrize(
    ("ref", "code"),
    [("refs/heads/main", 0), ("refs/heads/feature", 1), ("refs/heads/main-copy", 1), ("refs/tags/v1.0.0", 1)],
)
def test_only_main_gets_past_the_check(tmp_path: Path, ref: str, code: int) -> None:
    summary = tmp_path / "summary.md"
    (tmp_path / "step.sh").write_text(STEPS[0]["run"], encoding="utf-8")
    proc = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-e", "step.sh"],
        env={"GITHUB_REF": ref, "GITHUB_STEP_SUMMARY": str(summary), "PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == code, proc.stdout + proc.stderr
    if code:
        assert "::error::" in proc.stdout and "Nothing was crawled" in summary.read_text("utf-8")


def test_nothing_after_the_check_runs_once_it_has_failed() -> None:
    """The crawl keeps what it reads as it goes, so no later step may run after a refusal (no `if: always()`)."""
    assert not any("if" in s for s in STEPS)
