"""refresh.yml: a blocked load's lake is kept for the private raw archive (#152), and still never published."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
JOBS: dict[str, Any] = yaml.safe_load((ROOT / ".github" / "workflows" / "refresh.yml").read_text("utf-8"))[
    "jobs"
]


def test_a_blocked_loads_lake_is_kept_for_the_raw_archive() -> None:
    steps = JOBS["fetch"]["steps"]
    names = [s.get("name", "") for s in steps]
    fetch = names.index("Fetch the source into a fresh lake")
    keep = names.index("Keep this source's lake for the publish job")
    assert fetch < keep
    # Not always(): a cancelled run uploads nothing. Not the default success(): a failed fetch's lake is the one a
    # maintainer most needs to inspect.
    assert steps[keep]["if"] == "${{ !cancelled() }}"
    assert steps[keep]["uses"].startswith("actions/upload-artifact@")
    assert JOBS["raw"]["needs"] == ["plan", "fetch", "last-good", "verify"]
    assert JOBS["raw"]["if"].startswith("${{ !cancelled() && needs.verify.result == 'success' &&")


def patterns(job: str) -> list[str]:
    return [p for s in JOBS[job]["steps"] if (p := s.get("with", {}).get("pattern"))]


def test_a_blocked_load_is_never_built_published_or_taken_for_a_good_pull() -> None:
    keep = next(s for s in JOBS["fetch"]["steps"] if s.get("name", "").startswith("Keep this source's lake"))
    # last_good.py and the build look for lake-<source>, so only a good load may have that name.
    assert (
        keep["with"]["name"] == "${{ job.status == 'success' && 'lake' || 'blocked' }}-${{ matrix.source }}"
    )
    assert patterns("transform") == patterns("publish") == ["lake-*"]
    assert patterns("raw") == ["{lake,blocked}-*"]


def test_the_transform_and_the_publish_need_a_pull_of_every_source_and_a_verified_commit() -> None:
    assert "needs.last-good.result == 'success'" in JOBS["transform"]["if"]
    for name in ("last-good", "transform", "verify"):
        assert f"needs.{name}.result == 'success'" in JOBS["publish"]["if"], name


def test_verify_runs_for_single_source_refresh_so_raw_can_archive() -> None:
    assert "inputs.source" not in JOBS["verify"]["if"]
