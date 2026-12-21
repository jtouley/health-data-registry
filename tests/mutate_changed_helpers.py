"""Shared by tests/test_mutate_changed.py and its test_mutate_changed_split_*.py files (moved out as-is).

The fixture they share, mc, is in tests/conftest.py.
"""

from __future__ import annotations

import os
from types import ModuleType

import pytest

# Under mutmut (which sets MUTANT_UNDER_TEST before its stats run) the tests run in mutants/, whose package
# sources carry mutmut's trampolines, so splitting them gives a different split from the real one. This script is
# not mutated (scripts/ is outside [tool.mutmut] source_paths), so the tests that split real modules skip there
# and no mutant goes unnoticed.
reads_real_sources = pytest.mark.skipif(
    "MUTANT_UNDER_TEST" in os.environ,
    reason="mutants/ holds mutmut's trampolined copy of the package sources",
)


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
