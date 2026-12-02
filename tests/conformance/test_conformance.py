"""What the contracts and semantic models declare is reachable through the MCP tools (tests/conformance/cases.py).

Every case is generated from the declarations; none names a source. A case that fails on main today is listed in
known_failures.KNOWN with the fix builder that owns it, and runs as a strict expected failure: the moment a fix
makes it pass, the strict mark turns it into a hard failure, so the entry must then be removed from the list.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry.registry import load_registry
from tests.conformance import synth
from tests.conformance.cases import Case, World, all_cases, unique_ids
from tests.conformance.known_failures import KNOWN, STDIO, param
from tests.conformance.world import ROOT, make_world

CASES = all_cases(load_registry(ROOT))


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> World:
    return make_world(tmp_path_factory.mktemp("conformance"))


@pytest.mark.parametrize("case", [param(c) for c in CASES])
def test_declared_is_reachable(world: World, case: Case) -> None:
    case.run(world)


def test_case_ids_are_unique() -> None:
    unique_ids(CASES)


def test_every_known_failure_is_still_a_case() -> None:
    """An entry for a case the declarations no longer make is stale: remove it with the change that removed it."""
    ids = {c.id for c in CASES}
    assert sorted(k for k in KNOWN if k.removeprefix(STDIO) not in ids) == []


def test_every_level_has_a_question_place() -> None:
    """A geography level a catalog entry declares needs a place of that level to ask about (synth.QUESTION_PLACES)."""
    levels = {lvl for ds in load_registry(ROOT) for lvl in ds.entry.geography}
    assert sorted(levels - set(synth.QUESTION_PLACES)) == []


def test_every_series_has_fixture_rows(world: World) -> None:
    """The fixture builder reads every series' pins: a series with no synthetic row would make its cases vacuous."""
    missing = [
        f"{ds_id}: {s.label} / {s.metric}"
        for ds_id, fx in world.fixtures.items()
        for s in synth.Declared(fx.ds).all_series()
        if not fx.base_rows(s.metric)
    ]
    assert missing == []


def test_the_world_is_offline(world: World) -> None:
    assert world.engine.hub is None and not world.engine.fetch_at_run_time
    assert isinstance(world.engine.lake, Path)
