"""Every non-gate workflow and space/Dockerfile runs the one uv that .uv-version pins (#521).

pyproject.toml keeps a lower-bound `required-version` (>=X.Y.Z) rather than an exact pin so Dependabot (which runs
its own newer bundled uv) and cross-commit workflows (routing.yml, sealed-test.yml) are not refused. The exact CI
and Space image version lives in .uv-version, and this test holds every workflow's setup-uv step and space/Dockerfile
to it. trusted-gate.yml reads .uv-version at run time instead of repeating it (tests/test_ratchet.py).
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
UV_VERSION_FILE = ROOT / ".uv-version"
DOCKERFILE = ROOT / "space" / "Dockerfile"
DOCKER_UV_IMAGE = re.compile(r"ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}")


def _pinned_uv() -> str:
    return UV_VERSION_FILE.read_text(encoding="utf-8").strip()


def _setup_uv_steps() -> list[tuple[str, str, dict[str, Any]]]:
    found = []
    for path in WORKFLOWS:
        if path.name == "trusted-gate.yml":
            continue
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (workflow.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                    found.append((path.name, job_name, step.get("with") or {}))
    return found


def test_uv_version_file_pins_one_exact_version() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", _pinned_uv())


def test_pyproject_uses_a_lower_bound_not_an_exact_pin() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    req = pyproject["tool"]["uv"]["required-version"]
    assert req == f">={_pinned_uv()}", (
        f"required-version must be >= {_pinned_uv()} (not an exact == pin): {req!r}"
    )


def test_space_dockerfile_matches_uv_version_file() -> None:
    matches = DOCKER_UV_IMAGE.findall(DOCKERFILE.read_text(encoding="utf-8"))
    assert matches == [_pinned_uv()], (
        f"space/Dockerfile uv image tag {matches!r} != .uv-version {_pinned_uv()!r}"
    )


@pytest.mark.parametrize(
    ("workflow", "job", "inputs"),
    _setup_uv_steps(),
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_setup_uv_matches_uv_version_file(workflow: str, job: str, inputs: dict[str, Any]) -> None:
    assert inputs.get("version") == _pinned_uv(), (
        f"{workflow} {job}: setup-uv version {inputs.get('version')!r} != .uv-version {_pinned_uv()!r}"
    )


def test_no_install_downloads_dbts_opt_in_v2_parser() -> None:
    """dbt-core-experimental-parser's install downloads a binary from a GitHub release, so one refused download
    failed a whole refresh. Only dbt's opt-in v2 parser runs it, so the lock leaves it out of every install."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    names = {p["name"] for p in lock["package"]}
    assert "dbt-core" in names  # still locked: only its optional parser is left out
    assert "dbt-core-experimental-parser" not in names
