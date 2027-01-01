"""The test-session cache of the real registry and its generated files (tests/registry_cache.py, #1001)."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from health_data_registry import registry as registry_mod
from health_data_registry import server
from health_data_registry import transform_gen as tg
from health_data_registry.registry import load_registry
from tests import registry_cache
from tests.conftest import write_registry

REPO = Path(__file__).resolve().parents[1]
# Every test here holds with the cache off too (MUTANT_UNDER_TEST): each load is then a real one.

# A first load imports some modules; the cache reads a module appearing during a test as a patch, so this file
# would fail run on its own (as the commit hook runs it). Loading once at collection imports them first.
load_registry()


def test_each_call_gets_its_own_copy_and_a_change_to_one_never_reaches_the_next() -> None:
    first = load_registry(REPO)
    second = load_registry()
    assert first is not second and first.datasets.keys() == second.datasets.keys()
    some = next(iter(first.datasets))
    assert first.datasets[some] is not second.datasets[some]
    assert first.datasets[some].contract.raw is not second.datasets[some].contract.raw
    assert first.datasets[some].contract.raw == second.datasets[some].contract.raw
    del first.datasets[some]
    assert some in load_registry(REPO).datasets


@pytest.fixture(scope="module")
def hits_in_a_wider_fixture() -> int:
    """How many of two loads in a fixture wider than one test the cache answered, after one that filled it."""
    load_registry(REPO)
    before = registry_cache.stats["registry_hits"]
    load_registry(REPO)
    load_registry()
    return registry_cache.stats["registry_hits"] - before


def test_a_module_fixtures_load_is_cached_too(hits_in_a_wider_fixture: int) -> None:
    assert hits_in_a_wider_fixture == (2 if registry_cache.ENABLED else 0)


def test_a_package_module_that_imported_the_load_by_name_is_cached_too() -> None:
    load_registry()
    before = registry_cache.stats["registry_hits"]
    server.load_registry()
    assert registry_cache.stats["registry_hits"] - before == (1 if registry_cache.ENABLED else 0)


class _Config:
    def __init__(self, workeroutput: dict[str, Any] | None = None) -> None:
        if workeroutput is not None:
            self.workeroutput = workeroutput
        self.pluginmanager = type("PM", (), {"get_plugin": staticmethod(lambda _name: None)})()


class _Session:
    def __init__(self, config: _Config) -> None:
        self.config = config
        self.exitstatus: Any = pytest.ExitCode.OK


def test_the_kept_registry_is_checked_at_the_end_of_the_run_on_one_process_and_under_xdist() -> None:
    key = ("a test entry",)
    kept = load_registry(REPO)
    registry_cache._registries[key] = (kept, registry_cache._Snapshot(kept), [])
    try:
        alone = _Session(_Config())
        registry_cache.pytest_sessionfinish(alone, 0)  # unchanged: passes
        assert alone.exitstatus == pytest.ExitCode.OK
        del kept.datasets[next(iter(kept.datasets))]
        registry_cache.pytest_sessionfinish(alone, 0)
        assert alone.exitstatus == pytest.ExitCode.TESTS_FAILED
        # An xdist worker hands what it found to the controller, which fails the run.
        workeroutput: dict[str, Any] = {}
        registry_cache.pytest_sessionfinish(
            _Session(_Config(workeroutput)), 0
        )  # a worker: never fails itself
        (found,) = workeroutput[registry_cache.PROBLEMS]
        assert "instead of only its own copy" in found
    finally:
        del registry_cache._registries[key]
    controller = _Session(_Config())
    registry_cache.pytest_testnodedown(type("Node", (), {"workeroutput": workeroutput})(), None)
    try:
        registry_cache.pytest_sessionfinish(controller, 0)
        assert controller.exitstatus == pytest.ExitCode.TESTS_FAILED
    finally:
        registry_cache._node_problems.clear()


def test_a_test_that_patches_the_load_gets_a_real_load(monkeypatch: pytest.MonkeyPatch) -> None:
    load_registry(REPO)  # cached

    def refuse(_values: Any) -> None:
        raise registry_mod.RegistryError("patched")

    monkeypatch.setattr(registry_mod, "_check_entities", refuse)
    with pytest.raises(registry_mod.RegistryError, match="patched"):
        load_registry(REPO)


def test_another_control_plane_folder_gets_a_real_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    load_registry(REPO)
    monkeypatch.setenv("HDR_CONTROL_PLANE", str(tmp_path / "missing"))
    reg = load_registry(REPO)
    assert reg.decision_problems  # read from the other folder, which isn't there


def test_a_registry_outside_the_checkout_is_always_read_from_disk(tmp_path: Path) -> None:
    root = write_registry(tmp_path / "reg")
    version = load_registry(root).get("toy_cases").contract.version
    contract = root / "contracts" / "toy_cases.odcs.yaml"
    text = contract.read_text(encoding="utf-8")
    assert f"\nversion: {version}\n" in text and version != "9.9.9"
    contract.write_text(text.replace(f"\nversion: {version}\n", "\nversion: 9.9.9\n", 1), encoding="utf-8")
    assert load_registry(root).get("toy_cases").contract.version == "9.9.9"


def test_the_go_live_gate_mode_is_part_of_the_key(golive_enforced: None) -> None:
    item = registry_cache._current[0]
    assert registry_cache._mode(item) == "golive_real"
    expected = (REPO, (None, None), "golive_real") if registry_cache.ENABLED else None
    assert registry_cache._key(REPO) == expected


def test_a_passed_gate_test_and_a_load_during_collection_never_share_an_entry() -> None:
    item = registry_cache._current[0]
    assert registry_cache._mode(item) == "golive_passed"
    registry_cache._current[0] = None  # as while test modules are collected: the real gate is in place
    try:
        import health_data_registry.golive as golive

        real = registry_cache._real_assess
        patched = golive.assess
        golive.assess = real
        try:
            assert registry_cache._mode(None) == "golive_real"
        finally:
            golive.assess = patched
    finally:
        registry_cache._current[0] = item


def test_a_patch_made_without_the_monkeypatch_fixture_still_gets_a_real_load() -> None:
    load_registry(REPO)

    def refuse(_values: Any) -> None:
        raise registry_mod.RegistryError("patched with mock")

    with (
        mock.patch.object(registry_mod, "_check_entities", refuse),
        pytest.raises(registry_mod.RegistryError),
    ):
        load_registry(REPO)
    real = registry_mod._check_label_groups
    registry_mod._check_label_groups = lambda *_a: (_ for _ in ()).throw(
        registry_mod.RegistryError("assigned")
    )
    try:
        with pytest.raises(registry_mod.RegistryError, match="assigned"):
            load_registry(REPO)
    finally:
        registry_mod._check_label_groups = real
    assert load_registry(REPO).datasets  # restored: cached again


def test_generated_files_come_back_as_a_new_dict_and_follow_the_registry() -> None:
    reg = load_registry(REPO)
    first, second = tg.generate(reg), tg.generate(reg)
    assert first == second and first is not second
    first.clear()
    assert tg.generate(reg) == second
    ds = next(iter(reg.datasets.values()))
    bumped = dataclasses.replace(ds, contract=dataclasses.replace(ds.contract, version="99.0.0"))
    changed = dataclasses.replace(reg, datasets={**reg.datasets, ds.id: bumped})
    assert tg.generate(changed) != second


def test_nothing_is_cached_under_mutmut() -> None:
    """With MUTANT_UNDER_TEST set, ENABLED is false at import: no key is made, so every call loads for real."""
    assert registry_cache.ENABLED is ("MUTANT_UNDER_TEST" not in os.environ)
    was = registry_cache.ENABLED
    registry_cache.ENABLED = False
    try:
        assert registry_cache._key(REPO) is None
        loads = dict(registry_cache.stats)
        load_registry(REPO)
        assert registry_cache.stats == loads
    finally:
        registry_cache.ENABLED = was


def test_model_contracts_come_back_as_a_new_copy_and_another_root_is_read_from_disk(tmp_path: Path) -> None:
    first, second = tg.model_contracts(REPO), tg.model_contracts(REPO)
    assert first == second and first is not second and first[0][1] is not second[0][1]
    first[0][1].raw["schema"].clear()
    assert first[0][1].raw != second[0][1].raw
    assert tg.model_contracts(REPO)[0][1].raw == second[0][1].raw
    first.clear()
    assert tg.model_contracts(REPO) == second
    (tmp_path / tg.MODEL_CONTRACTS).mkdir(parents=True)
    assert tg.model_contracts(tmp_path) == []  # not the checkout's: a real read, of an empty folder
