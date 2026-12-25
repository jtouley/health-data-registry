"""get_provenance names the code serving the answer, in fmt="json" only, for a study manifest (#972)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from health_data_registry.build_manifest import serving_code_state

COMMIT = "a" * 40


def _checkout(tmp_path: Path, *, packed: bool = False) -> Path:
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    if packed:
        (git / "packed-refs").write_text(f"# pack-refs\n{COMMIT} refs/heads/main\n", encoding="utf-8")
    else:
        (git / "refs" / "heads" / "main").write_text(COMMIT + "\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("packed", [False, True])
def test_reads_head_and_the_lock_file(tmp_path: Path, packed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HDR_APP_COMMIT", raising=False)
    root = _checkout(tmp_path, packed=packed)
    assert serving_code_state(root) == {
        "app_commit": COMMIT,
        "uv_lock_sha256": hashlib.sha256(b"version = 1\n").hexdigest(),
    }


def test_the_deploy_commit_wins_and_nothing_is_guessed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HDR_APP_COMMIT", "B" * 40)
    assert serving_code_state(tmp_path) == {"app_commit": "b" * 40, "uv_lock_sha256": None}
    monkeypatch.setenv("HDR_APP_COMMIT", "not-a-commit")
    assert serving_code_state(tmp_path) == {"app_commit": None, "uv_lock_sha256": None}
