"""scripts/write_template.py --check, run by the generated-current hook: what `make docs` would change."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def wt(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("write_template", ROOT / "scripts" / "write_template.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "write_template", mod)
    spec.loader.exec_module(mod)
    return mod


def test_drift_names_each_file(
    wt: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "helpers.md").write_text("old\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("same\n", encoding="utf-8")
    (tmp_path / "skills" / "gone").mkdir(parents=True)
    monkeypatch.setattr(wt, "root", tmp_path)
    monkeypatch.setattr(wt, "generated_files", lambda: {"docs/helpers.md": "new\n", "plugin/x.md": "x\n"})
    monkeypatch.setattr(wt.distribution, "plugin_files", lambda root: {})
    monkeypatch.setattr(wt.webpages, "pages", lambda root: {})
    monkeypatch.setattr(wt.distribution, "citation_file", lambda root: "")
    (tmp_path / "CITATION.cff").write_text("", encoding="utf-8")
    monkeypatch.setattr(wt, "tool_lists", lambda: {"README.md": "same\n"})
    monkeypatch.setattr(wt, "stale_skill_dirs", lambda: [tmp_path / "skills" / "gone"])
    assert wt.docs_drift() == [
        "skills/gone/ matches no workflow, so make docs removes it",
        "docs/helpers.md differs",
        "plugin/x.md is missing",
    ]
    assert wt.check_docs() == 1
    assert "Run `make docs`" in capsys.readouterr().err
    assert (tmp_path / "docs" / "helpers.md").read_text(encoding="utf-8") == "old\n"  # nothing written
    monkeypatch.setattr(wt, "docs_drift", lambda: [])
    assert wt.check_docs() == 0
