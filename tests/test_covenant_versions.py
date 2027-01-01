"""`covenant versions` runs beside the contract-version check (.github/workflows/covenant-versions.yml): advisory,
with covenant pinned to one full commit in tools/covenant. Nothing here needs covenant installed."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "tools" / "covenant"
REPOSITORY = "https://github.com/jtouley/covenant"


def _workflow(name: str) -> dict[Any, Any]:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def test_ci_result_does_not_wait_for_covenant() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    assert "compare" not in jobs["result"]["needs"]
    assert "covenant" not in str(jobs)


def test_the_workflow_installs_the_one_locked_commit() -> None:
    pyproject = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    source = pyproject["tool"]["uv"]["sources"]["odcs-covenant"]
    assert source["git"] == REPOSITORY and re.fullmatch(r"[0-9a-f]{40}", source["rev"])
    lock = tomllib.loads((PROJECT / "uv.lock").read_text(encoding="utf-8"))
    packages = {p["name"]: p["source"] for p in lock["package"]}
    assert packages["odcs-covenant"] == {"git": f"{REPOSITORY}?rev={source['rev']}#{source['rev']}"}
    assert "covenant" not in packages  # PyPI's project of that name is someone else's
    runs = [step.get("run", "") for step in _workflow("covenant-versions.yml")["jobs"]["compare"]["steps"]]
    assert any("uv sync --locked --project tools/covenant" in run for run in runs)
