"""Every workflow runs the one uv that pyproject.toml pins (#521).

setup-uv reads `[tool.uv] required-version` from the pyproject.toml in its working directory, and falls back to the
newest uv when there is none there; uv then refuses to run against the exact pin. So a job that checks the repository
out into a subfolder must point setup-uv at that folder.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def _setup_uv_steps() -> list[tuple[str, str, dict[str, Any], set[str | None]]]:
    found = []
    for path in WORKFLOWS:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (workflow.get("jobs") or {}).items():
            steps = job.get("steps") or []
            for index, step in enumerate(steps):
                if not str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                    continue
                checkouts = {
                    (earlier.get("with") or {}).get("path")
                    for earlier in steps[:index]
                    if str(earlier.get("uses", "")).startswith("actions/checkout@")
                }
                found.append((path.name, job_name, step.get("with") or {}, checkouts))
    return found


def test_pyproject_pins_one_exact_uv() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert re.fullmatch(r"==\d+\.\d+\.\d+", pyproject["tool"]["uv"]["required-version"])


@pytest.mark.parametrize(
    ("workflow", "job", "inputs", "checkouts"),
    _setup_uv_steps(),
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_setup_uv_reads_the_pin_from_the_checkout(
    workflow: str, job: str, inputs: dict[str, Any], checkouts: set[str | None]
) -> None:
    assert "version" not in inputs, (
        f"{workflow} {job}: the uv version comes from pyproject.toml, not the workflow"
    )
    assert checkouts, f"{workflow} {job}: setup-uv runs before any checkout, so it can't read the pin"
    if None in checkouts:
        assert "working-directory" not in inputs, f"{workflow} {job}: the checkout is at the workspace root"
    else:
        assert inputs.get("working-directory") in checkouts, (
            f"{workflow} {job}: the checkout is in {sorted(c for c in checkouts if c)}; point setup-uv's "
            "working-directory there so it reads the pinned uv"
        )
