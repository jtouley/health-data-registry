"""Shared by tests/test_mutate_changed.py and its test_mutate_changed_split_*.py files (moved out as-is).

The script loader is a plain function here, not a fixture in tests/conftest.py: it loads scripts/mutate_changed.py
by path, and ci_impact.py's import graph follows that, so a conftest holding it would put every test under it in
reach of every module the script names (tests/test_ci_impact.py's leaf-module case).
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Under mutmut (which sets MUTANT_UNDER_TEST before its stats run) the tests run in mutants/, whose package
# sources carry mutmut's trampolines, so splitting them gives a different split from the real one. This script is
# not mutated (scripts/ is outside [tool.mutmut] source_paths), so the tests that split real modules skip there
# and no mutant goes unnoticed.
reads_real_sources = pytest.mark.skipif(
    "MUTANT_UNDER_TEST" in os.environ,
    reason="mutants/ holds mutmut's trampolined copy of the package sources",
)


def load_mc(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script, loaded fresh; its sys.modules entry (dataclasses look the module up by name) is undone."""
    spec = importlib.util.spec_from_file_location("mutate_changed", ROOT / "scripts" / "mutate_changed.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "mutate_changed", mod)
    spec.loader.exec_module(mod)
    # The tests never touch the real pyproject.toml (test_mutmut_scope_is_set_for_the_run_and_taken_out covers it),
    # nor parse the real tests for the import graph (test_tests_reaching_follows_imports_indirectly covers it).
    monkeypatch.setattr(mod, "mutmut_scope", lambda paths, tests: contextlib.nullcontext())
    monkeypatch.setattr(mod, "tests_reaching", lambda modules, root: [])
    return mod


def check_real_split(mc: ModuleType, module: str) -> None:
    """mutmut's own generator, no test run: every mutant it makes of the module is in exactly one shard. Each real
    module's case is its own test file (test_mutate_changed_split_*.py), so CI's shards run the slow cases apart."""
    from mutmut.mutation.file_mutation import mutate_file_contents

    path = mc.module_path(module)
    made = mutate_file_contents(str(path), path.read_text(encoding="utf-8")).mutant_names
    names = [f"{module}.{n}" for n in made]
    bins = mc.module_shards(module)
    assert len(bins) > 1
    assert names
    assert mc.unassigned_mutants(names, module, bins) == []
