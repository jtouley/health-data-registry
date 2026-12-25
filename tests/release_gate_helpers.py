"""Shared by tests/test_release_gate.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from health_data_registry import release_gate as rg
from health_data_registry.build_manifest import build_id_of


def target(
    tmp_path: Path,
    results: list[tuple[str, str, Any]],
    *,
    invocation: str = "inv-1",
    declared: tuple[str, ...] = (),
    manifest_invocation: str | None = None,
    pinned: dict[str, Any] | None = None,
    args: dict[str, Any] | None = None,
) -> Path:
    """A dbt target directory: (unique_id, status, severity or None) per result, as dbt writes them. `declared`
    adds manifest nodes the run has no result for; the manifest is from `manifest_invocation` (default: the same
    run). The run names the build id of `pinned` (metadata.env, as dbt writes DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID) and
    was a plain `dbt build` unless `args` says otherwise."""
    t = tmp_path / f"target-{invocation}-{manifest_invocation}"
    t.mkdir()
    run = {
        "metadata": {
            "dbt_version": "1.12.7",
            "generated_at": "2026-11-25T11:59:00Z",
            "invocation_id": invocation,
            "env": {"HDR_BUILD_ID": build_id_of(pinned)} if pinned is not None else {},
        },
        "args": {"which": "build", "select": [], "exclude": [], "empty": False, "vars": {}, **(args or {})},
        "results": [
            {
                "unique_id": uid,
                "status": status,
                "failures": 3 if status in ("fail", "warn") else 0,
                "message": "boom" if status == "error" else None,
            }
            for uid, status, _ in results
        ],  # fmt: skip
    }
    nodes: dict[str, Any] = {}
    unit: dict[str, Any] = {}
    for uid, _, sev in results:
        kind, name = uid.split(".")[0], uid.split(".")[2]
        node = {"name": name, "resource_type": kind}
        if kind == "test":
            node["config"] = {"severity": sev, "meta": {"dimension": "conformity"}}
        (unit if kind == "unit_test" else nodes)[uid] = node
    for uid in declared:
        nodes[uid] = {"name": uid.split(".")[2], "resource_type": uid.split(".")[0]}
    (t / "run_results.json").write_text(json.dumps(run))
    meta = {"invocation_id": manifest_invocation or invocation, "project_name": "p"}
    (t / "manifest.json").write_text(json.dumps({"metadata": meta, "nodes": nodes, "unit_tests": unit}))

    return t


def edit_json(path: Path, edit: Callable[[dict[str, Any]], object]) -> None:
    """Change one of dbt's records in place."""
    doc = json.loads(path.read_text())
    edit(doc)
    path.write_text(json.dumps(doc))


GOOD = [
    ("model.p.stg_a", "success", None),
    ("test.p.codes_a.1", "pass", "ERROR"),
    ("test.p.fill_a.2", "warn", "warn"),
    ("unit_test.p.queue_a.u", "pass", None),
]


# What the toy contracts expect of a build: GOOD's model and its two contract tests (one warn-severity).
TOY = rg.Expected(frozenset({"stg_a"}), {"codes_a": "error", "fill_a": "warn"})
