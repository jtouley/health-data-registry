"""scripts/hardcode_guard.py, the go-live gate's no-hard-coding guard (hard rule 16, golive.REQUIRED_CHECKS)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hardcode_guard", ROOT / "scripts" / "hardcode_guard.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_main_names_no_catalogued_dataset_in_code(capsys: pytest.CaptureFixture[str]) -> None:
    assert guard().main(["check"]) == 0
    assert "no catalogued dataset id" in capsys.readouterr().out


def test_a_dataset_id_written_in_code_fails_but_a_docstring_or_comment_does_not(tmp_path: Path) -> None:
    code = tmp_path / "src" / "pkg"
    code.mkdir(parents=True)
    (code / "ok.py").write_text('"""Reads toy_cases from the catalog."""\n# toy_cases\nX = "toy"\n')
    (code / "bad.py").write_text('def f() -> str:\n    """toy_cases"""\n    return "toy_cases"\n')
    found = guard().hard_coded(frozenset({"toy_cases"}), code)
    assert found == [("src/pkg/bad.py", 3, "toy_cases")]


def test_anything_but_check_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert guard().main([]) == 2 and "usage" in capsys.readouterr().err
