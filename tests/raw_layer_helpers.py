"""The stored sources the raw-layer checks cover, and where their synthetic transform fixtures are; shared by
test_raw_layer.py and test_rules_seen_failing.py."""

from __future__ import annotations

from pathlib import Path

from health_data_registry import transform_gen as tg
from health_data_registry.registry import load_registry

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "raw_records"

# Stored sources with no whole-load fixture: cdc_nhsn_hrd's carries only the fields its dbt models read (fewer than its
# contract requires of a load), and tests/test_source_cdc_nhsn_hrd.py checks its raw layer on a full layout.
NOT_LOADABLE_FROM_FIXTURE = ("cdc_nhsn_hrd",)

# Every other stored source, from the catalog, each a test case of its own. A stored source with no fixture is in
# it too, so test_every_stored_source_has_a_fixture names it. Live-only sources (read live, never stored) have no
# raw layer.
STORED = tuple(sorted({ds.id for ds in tg.stored(load_registry(REPO))} - set(NOT_LOADABLE_FROM_FIXTURE)))
