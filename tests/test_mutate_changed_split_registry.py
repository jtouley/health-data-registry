"""scripts/mutate_changed.py: the real split of health_data_registry.registry covers mutmut's own mutants once.

One real module per file, so CI's test shards run the slow cases on different runners (tests/shard_weights.json).
"""

from __future__ import annotations

import pytest

from tests.mutate_changed_helpers import check_real_split, load_mc, reads_real_sources


@reads_real_sources
def test_the_real_split_covers_mutmuts_own_mutants_once(monkeypatch: pytest.MonkeyPatch) -> None:
    check_real_split(load_mc(monkeypatch), "health_data_registry.registry")
