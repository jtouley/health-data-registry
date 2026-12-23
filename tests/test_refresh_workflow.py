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
    assert JOBS["raw"]["needs"] == ["plan", "fetch", "verify"] and JOBS["raw"]["if"].startswith(
        "${{ !cancelled() &&"
    )


def test_a_failed_fetch_still_stops_the_transform_and_the_publish() -> None:
    for name in ("transform", "publish"):
        assert "fetch" in JOBS[name]["needs"], name
        assert JOBS[name]["if"].startswith("${{ success() &&"), name


def test_verify_runs_for_single_source_refresh_so_raw_can_archive() -> None:
    assert "inputs.source" not in JOBS["verify"]["if"]
    assert "!inputs.source" in JOBS["publish"]["if"]
