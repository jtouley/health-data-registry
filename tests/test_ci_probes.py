"""CI probes: each fixed synthetic change selects exactly the jobs it expects."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif("MUTANT_UNDER_TEST" in os.environ, reason="reads the real repository layout")


def _load(name: str) -> ModuleType:
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def probe() -> ModuleType:
    return _load("ci_probe")


PROBE_NAMES = [
    "docs-only",
    "contract-yaml",
    "sql-guard-function",
    "registry-function",
    "sql-guard-constant",
    "new-file",
]


def test_the_probe_set_is_the_agreed_one(probe: ModuleType) -> None:
    assert [p["name"] for p in probe.load()] == PROBE_NAMES


@pytest.mark.parametrize("name", PROBE_NAMES)
def test_each_probe_selects_exactly_what_it_expects(probe: ModuleType, name: str) -> None:
    p = probe.find(name)
    got = probe.predict(p)
    assert got["full"] is False, f"{name} runs everything; a probe is a small change"
    assert {k: got[k] for k in ("tests", "dbt", "mutation")} == p["expect"]
    assert 0 < p["budget"] <= 180  # the pre-PR budget: 3 minutes, push to every check done


def test_apply_makes_the_change_in_a_copy(probe: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "src" / "health_data_registry").mkdir(parents=True)
    src = ROOT / "src" / "health_data_registry" / "sql_guard.py"
    (tmp_path / "src" / "health_data_registry" / "sql_guard.py").write_text(src.read_text(encoding="utf-8"))
    path = probe.apply(probe.find("sql-guard-function"), tmp_path)
    text = (tmp_path / path).read_text(encoding="utf-8")
    assert "# ci probe" in text and text != src.read_text(encoding="utf-8")
    compile(text, path, "exec")  # still valid Python
    with pytest.raises(ValueError, match="update the probe"):
        probe.edited({"edit": "function", "path": path, "function": "no_such_function"}, tmp_path)
