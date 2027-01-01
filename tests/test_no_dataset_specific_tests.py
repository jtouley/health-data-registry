"""Guard against re-introducing per-dataset `tests/test_source(s)_*.py` files (#1358).

Dataset-specific checks belong in dbt (`transform/`) and Covenant (#1319), while offline pytest tests generic
`src/` behavior on minimal toy fixtures and cross-registry invariants (`test_every_source_read.py`,
`test_rules_seen_failing.py`, `test_real_contracts.py`).
"""

from __future__ import annotations

from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ALLOWED_SOURCE_PREFIXED = frozenset({"test_source_check.py", "test_source_notes.py"})


def test_no_per_dataset_source_test_files_exist() -> None:
    found = sorted(
        p.name
        for pattern in ("test_source_*.py", "test_sources_*.py")
        for p in TESTS_DIR.glob(pattern)
        if p.name not in ALLOWED_SOURCE_PREFIXED
    )
    assert found == [], (
        f"Per-dataset pytest files are disallowed (#1358); put dataset checks in dbt / Covenant: {found}"
    )
