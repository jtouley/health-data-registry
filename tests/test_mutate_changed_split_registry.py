"""scripts/mutate_changed.py: the real split of health_data_registry.registry covers mutmut's own mutants once.

One real module per file, so CI's test shards run the slow cases on different runners (tests/shard_weights.json).
"""

from __future__ import annotations

from types import ModuleType

from tests.test_mutate_changed import check_real_split, mc, reads_real_sources  # noqa: F401 - mc is a fixture


@reads_real_sources
def test_the_real_split_covers_mutmuts_own_mutants_once(mc: ModuleType) -> None:  # noqa: F811 - the fixture
    check_real_split(mc, "health_data_registry.registry")
