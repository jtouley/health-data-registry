"""Shared by tests/test_contract_compatibility.py and the tests that import from it (moved out of that test module as-is)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from health_data_registry import cli, contract_changes
from health_data_registry.publish import data_path
from health_data_registry.registry import load_registry

REPO = Path(__file__).resolve().parents[1]


REAL = load_registry(REPO)


HOSTED = sorted(ds.id for ds in REAL if ds.entry.hosting == "public")


def _next(version: str, level: str) -> str:
    major, minor, patch = contract_changes.semver(version)
    return {
        "patch": f"{major}.{minor}.{patch + 1}",
        "minor": f"{major}.{minor + 1}.0",
        "major": f"{major + 1}.0.0",
    }[level]


def _release(at: Path, ds_id: str, version: str, sha256: str | None) -> Path:
    """A synthetic hub release holding a few bytes for one source, built with contract `version` (text `sha256`)."""
    data = b"synthetic parquet stand-in"
    (at / data_path(ds_id)).parent.mkdir(parents=True, exist_ok=True)
    (at / data_path(ds_id)).write_bytes(data)
    snapshot = {
        "dataset": ds_id, "snapshot_id": "s1", "contract_version": version, "semantic_version": "0.1.0",
        "catalog_status": "draft", "retrieved_at": "2026-11-24T12:00:00+00:00", "source_urls": [],
        "raw_sha256": [], "row_count": 1, "licence": "public-domain-us-federal", "redistribution": True,
        "partial": False, "contract_sha256": sha256,
    }  # fmt: skip
    manifest = {
        "tag": "release-2026-11-30",
        "release_id": "2026-11-30-synthetic",
        "run_date": "2026-11-30",
        "sources": {
            ds_id: {"hosted": True, "snapshot": snapshot, "contract": {"version": version, "sha256": sha256}}
        },
        "files": {data_path(ds_id): {"sha256": hashlib.sha256(data).hexdigest()}},
    }
    (at / "manifest.json").write_text(json.dumps(manifest))
    return at


def _registry_copy(root: Path, only: str) -> Path:
    """A registry of one real dataset (its catalog entry, contract and semantic model), with the change-class
    config, the control-plane contracts and the export: enough for decide, the registry and the check."""
    for d in ("control_plane", "contracts/control_plane"):
        shutil.copytree(REPO / d, root / d)
    for rel in (
        f"catalog/{only}.yaml",
        f"contracts/{only}.odcs.yaml",
        f"semantic/{only}.yaml",
        str(contract_changes.CONFIG),
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)
    return root


def _git(root: Path, *args: str) -> str:
    """git with fixed arguments, through the Trusted gate's reader (no GIT_* variables from a hook)."""
    from health_data_registry.ratchet import _git as git

    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
    return git(root, *who, *args).decode().strip()


def _repo(tmp_path: Path, only: str = HOSTED[0]) -> tuple[Path, str]:
    """A git repository holding a one-dataset copy of the registry, committed as the base."""
    root = _registry_copy(tmp_path / "repo", only)
    (root / ".gitignore").write_text("lake/\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root, _git(root, "rev-parse", "HEAD")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _contract(root: Path, ds_id: str) -> Path:
    return root / "contracts" / f"{ds_id}.odcs.yaml"


def _bump(root: Path, ds_id: str, edit: Callable[[str], str], level: str) -> tuple[str, str]:
    path = _contract(root, ds_id)
    text = path.read_text(encoding="utf-8")
    old = str(yaml.safe_load(text)["version"])
    new = _next(old, level)
    text = edit(text).replace(f"\nversion: {old}\n", f"\nversion: {new}\n", 1)
    path.write_text(text, encoding="utf-8")
    return old, new


def _reword(text: str) -> str:
    return re.sub(r"(\n  purpose: \"?)", r"\1Reworded. ", text, count=1)


def _decide(root: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(root / "lake"))
    monkeypatch.delenv("HDR_CONTROL_PLANE", raising=False)
    for name in cli.AGENT_VARIABLES:  # the maintainer's terminal, not an agent's session
        monkeypatch.delenv(name, raising=False)
    return cli.main(["decide", *args])
