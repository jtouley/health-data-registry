"""A test-session cache of the checkout's own registry and of its generated transform files (#1001).

Loading the real registry reads and cross-checks every catalog entry, contract and semantic model: about a second.
The suite did it about 2,600 times, two thirds of its run time, and generated the transform files from it about 100
times, six seconds each. This plugin loads each once per worker and hands every caller its own copy.

- **A fresh copy each time.** The cache keeps the loaded registry and hands every caller a deep copy of it, so a
  test that changes what it was given changes only its own copy. The generated files come back as a new dict each
  time. The kept registry's digest (its pickled bytes) is taken when it is loaded, and `pytest_sessionfinish` fails
  the run if it differs at the end: something reached the kept object through a reference the copy shares.
- **Only the checkout, only unchanged.** A call is cached only for the checkout's own root, read with the same
  HDR_REGISTRY and HDR_CONTROL_PLANE, and only while the running test has patched nothing beyond the suite's own
  autouse fixtures (environment variables aside, which are part of the key). Any other monkeypatch, a temporary
  registry, another root or another control-plane folder gets a real load, as before.
- **The go-live gate is part of the key.** Tests run with the gate passed (conftest's `_golive_gate_passed`) unless
  they ask for `golive_enforced`, so each mode has its own entry.
- **What a load logs is logged again.** The warnings a real load writes are replayed on every cached call, so a
  test that checks them sees the same records.
- **Off under mutmut.** With MUTANT_UNDER_TEST set, nothing is cached, so a mutant in registry.py or transform_gen.py
  is exercised by every test that loads, exactly as before.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import logging
import os
import pickle
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import golive, live, transform_gen
from health_data_registry import registry as registry_mod

REPO = Path(__file__).resolve().parents[1]
# The suite's own autouse patches (tests/conftest.py), which every test carries; anything else bypasses the cache.
AUTOUSE_PATCHES = frozenset(
    {
        (golive, "assess"),
        (golive, "load_state"),
        (golive, "sets_problems"),
        (golive, "at_release"),
        (live, "models_for"),
    }
)
ENV = ("HDR_REGISTRY", "HDR_CONTROL_PLANE")
ENABLED = "MUTANT_UNDER_TEST" not in os.environ

_current: list[pytest.Item | None] = [None]
_installed: list[bool] = []
_registries: dict[tuple[Any, ...], tuple[registry_mod.Registry, str, list[logging.LogRecord]]] = {}
_generated: dict[tuple[Any, ...], dict[Path, str]] = {}
stats = {"registry_hits": 0, "registry_loads": 0, "generate_hits": 0, "generate_runs": 0}


def _patches_allow_caching(item: pytest.Item | None) -> bool:
    """True outside a test (collection), or when the running test patched nothing but the autouse fixtures."""
    if item is None:
        return True
    mp = getattr(item, "funcargs", {}).get("monkeypatch")
    if mp is None:
        return False
    setattrs = getattr(mp, "_setattr", None)
    setitems = getattr(mp, "_setitem", None)
    if setattrs is None or setitems is None:
        return False  # a pytest whose MonkeyPatch we can't read: load for real
    seen: list[tuple[int, str]] = [(id(obj), name) for obj, name, _old in setattrs]
    allowed = {(id(mod), name) for mod, name in AUTOUSE_PATCHES}
    if any(key not in allowed for key in seen) or len(seen) != len(set(seen)):
        return False
    return all(d is os.environ for d, _name, _old in setitems)


def _mode(item: pytest.Item | None) -> str:
    if item is not None and "golive_enforced" in getattr(item, "fixturenames", ()):
        return "golive_enforced"
    return "golive_passed"


def _key(root: Path | None) -> tuple[Any, ...] | None:
    item = _current[0]
    if not ENABLED or not _patches_allow_caching(item):
        return None
    resolved = (root or registry_mod.default_root()).resolve()
    if resolved != REPO:
        return None
    return (resolved, tuple(os.environ.get(k) for k in ENV), _mode(item))


class _Recorder(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _digest(obj: object) -> str:
    return hashlib.sha256(pickle.dumps(obj)).hexdigest()


def _wrap_load(real: Callable[..., registry_mod.Registry]) -> Callable[..., registry_mod.Registry]:
    @functools.wraps(real)
    def load_registry(root: Path | None = None) -> registry_mod.Registry:
        key = _key(root)
        if key is None:
            return real(root)
        if key not in _registries:
            recorder = _Recorder()
            logger = logging.getLogger(registry_mod.__name__)
            logger.addHandler(recorder)
            try:
                reg = real(root)
            finally:
                logger.removeHandler(recorder)
            _registries[key] = (reg, _digest(reg), recorder.records)
            stats["registry_loads"] += 1
        else:
            for record in _registries[key][2]:
                logging.getLogger(record.name).handle(record)
            stats["registry_hits"] += 1
        fresh: registry_mod.Registry = copy.deepcopy(_registries[key][0])
        return fresh

    return load_registry


def _wrap_generate(
    real: Callable[[registry_mod.Registry], dict[Path, str]],
) -> Callable[..., dict[Path, str]]:
    @functools.wraps(real)
    def generate(registry: registry_mod.Registry) -> dict[Path, str]:
        item = _current[0]
        if not ENABLED or not _patches_allow_caching(item) or registry.root.resolve() != REPO:
            return real(registry)
        key = (_digest(registry), _mode(item))
        if key not in _generated:
            _generated[key] = real(registry)
            stats["generate_runs"] += 1
        else:
            stats["generate_hits"] += 1
        return dict(_generated[key])

    return generate


def install() -> None:
    """Replace the two functions before any test module imports them by name."""
    if not ENABLED or _installed:
        return
    registry_mod.load_registry = _wrap_load(registry_mod.load_registry)
    transform_gen.generate = _wrap_generate(transform_gen.generate)
    _installed.append(True)


install()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    _current[0] = item
    try:
        yield
    finally:
        _current[0] = None


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """The kept registry must be exactly what was loaded: no test may have reached it through its copy."""
    for key, (reg, digest, _records) in _registries.items():
        if _digest(reg) != digest:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            raise pytest.UsageError(
                f"a test changed the cached registry for {key}; it must change only its copy"
            )
