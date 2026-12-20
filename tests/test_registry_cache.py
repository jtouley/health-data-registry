"""The test-session cache of the real registry and its generated files (tests/registry_cache.py, #1001)."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import registry as registry_mod
from health_data_registry import transform_gen as tg
from health_data_registry.registry import load_registry
from tests import registry_cache
from tests.conftest import write_registry

REPO = Path(__file__).resolve().parents[1]
# Every test here holds with the cache off too (MUTANT_UNDER_TEST): each load is then a real one.


def test_each_call_gets_its_own_copy_and_a_change_to_one_never_reaches_the_next() -> None:
    first = load_registry(REPO)
    second = load_registry()
    assert first is not second and first.datasets.keys() == second.datasets.keys()
    some = next(iter(first.datasets))
    assert first.datasets[some] is not second.datasets[some]
    del first.datasets[some]
    assert some in load_registry(REPO).datasets


def test_the_kept_registry_is_checked_at_the_end_of_the_run() -> None:
    key = ("a test entry",)
    kept = load_registry(REPO)
    registry_cache._registries[key] = (kept, registry_cache._digest(kept), [])
    try:
        registry_cache.pytest_sessionfinish(Any, 0)  # unchanged: passes
        del kept.datasets[next(iter(kept.datasets))]
        session = type("S", (), {"exitstatus": 0})()
        with pytest.raises(pytest.UsageError, match="changed the cached registry"):
            registry_cache.pytest_sessionfinish(session, 0)
    finally:
        del registry_cache._registries[key]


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
    assert registry_cache._mode(item) == "golive_enforced"
    expected = (REPO, (None, None), "golive_enforced") if registry_cache.ENABLED else None
    assert registry_cache._key(REPO) == expected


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
