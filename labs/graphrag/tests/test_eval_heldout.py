"""The held-out set is scored only while it matches its seal, and never under its own text."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from eval_heldout import load_sealed, qid

SET = 'questions:\n  - q: "Synthetic question?"\n    gold: [demo_ds]\n    basis: "fixture"\n'


def _write(tmp_path: Path, text: str, sealed_text: str) -> tuple[Path, Path]:
    q, seal = tmp_path / "questions.yaml", tmp_path / "SEAL"
    q.write_text(text)
    seal.write_text(json.dumps({"sha256": hashlib.sha256(sealed_text.encode()).hexdigest()}))
    return q, seal


def test_matching_seal_loads(tmp_path):
    assert load_sealed(*_write(tmp_path, SET, SET))[0]["gold"] == ["demo_ds"]


def test_any_change_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="does not match its seal"):
        load_sealed(*_write(tmp_path, SET.replace("demo_ds", "other_ds"), SET))


def test_ids_are_opaque():
    i = qid("Synthetic question?")
    assert len(i) == 12 and "question" not in i
