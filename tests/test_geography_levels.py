"""list_sources' description names every geography level the catalog uses, in plain words (#196)."""

from __future__ import annotations

from health_data_registry.distribution import tool_table
from health_data_registry.registry import GEOGRAPHY_LEVELS, load_registry


def test_every_level_the_catalog_uses_is_declared_in_plain_words() -> None:
    used = {level for ds in load_registry() for level in ds.entry.geography}
    assert used <= set(GEOGRAPHY_LEVELS), sorted(used - set(GEOGRAPHY_LEVELS))
    assert all("_" not in said for said in GEOGRAPHY_LEVELS.values())


def test_the_tool_description_lists_each_level_with_its_words() -> None:
    row = next(line for line in tool_table().splitlines() if line.startswith("| `list_sources`"))
    for level, said in GEOGRAPHY_LEVELS.items():
        assert f"{level} ({said})" in row
