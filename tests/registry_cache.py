"""A test-session cache of the checkout's own registry, its generated transform files and its model contracts (#1001).

Loading the real registry reads and cross-checks every catalog entry, contract and semantic model: about a second.
The suite did it about 2,600 times, two thirds of its run time, and generated the transform files from it about 100
times, six seconds each. transform_gen also parses contracts/models (about 0.7 s) for every live mart and model
schema it writes. This plugin reads each once per worker and hands every caller its own copy.

- **A fresh copy each time.** The cache keeps the loaded registry and hands every caller a deep copy of it, so a
  test that changes what it was given changes only its own copy. The generated files come back as a new dict each
  time, and the model contracts as a new deep copy. The worker snapshots the kept registry when it loads,
  and compares it with those same bytes at the end. The run fails if a
  test changed the kept registry through an object its copy shares with it. Under pytest-xdist each worker reports
  its result to the controller, which fails the run.
- **Only the checkout, only unpatched.** A call is cached only for the checkout's own root, read with the same
  HDR_REGISTRY and HDR_CONTROL_PLANE (the only environment variables a load reads; others don't matter), and only
  while nothing in the package has been replaced since the test started, beyond conftest's autouse patches. That
  covers every way of patching a module-level name or a class attribute (pytest's monkeypatch, another
  MonkeyPatch, unittest.mock, a plain assignment). Any monkeypatch.setitem outside os.environ also turns the cache
  off for that test. A temporary registry, another root or another control-plane folder always gets a real load.
- **The go-live gate is part of the key.** A registry loaded with conftest's `_golive_gate_passed` patches in place
  is kept apart from one loaded with the real gate: a test that asks for `golive_enforced`, a module-level load
  while test modules are collected, or a module or session fixture (set up before conftest's patches).
- **What a load logs is logged again.** The warnings a real load writes are replayed on every cached call, so a
  test that checks them sees the same records.
- **Off under mutmut.** With MUTANT_UNDER_TEST set, nothing is cached, so a mutant in registry.py or transform_gen.py
  is exercised by every test that loads, exactly as before.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import importlib
import inspect
import logging
import os
import pickle
import pkgutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import health_data_registry
from health_data_registry import golive, live, transform_gen
from health_data_registry import registry as registry_mod


class _Snapshot[T]:
    """Serialize once per worker. Restoring a private copy avoids walking the whole tree in Python on every hit."""

    def __init__(self, value: T) -> None:
        self._data = pickle.dumps(value)

    def fresh(self) -> T:
        # Only this worker's own dumps above. No files, external bytes or other workers' snapshots.
        return pickle.loads(self._data)  # noqa: S301

    def matches(self, value: T) -> bool:
        return pickle.dumps(value) == self._data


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
PROBLEMS = "registry_cache_problems"

_current: list[pytest.Item | None] = [None]
_baseline: list[dict[tuple[str, ...], int]] = [{}]
_installed: list[bool] = []
_real_assess = golive.assess
# The go-live functions conftest patches for each test, as they are before any patch: a module or session fixture is
# set up before that patch, so what it loads is the real gate's registry.
_REAL_GATE = {(mod, name): getattr(mod, name) for mod, name in AUTOUSE_PATCHES if mod is golive}
_registries: dict[
    tuple[Any, ...], tuple[registry_mod.Registry, _Snapshot[registry_mod.Registry], list[logging.LogRecord]]
] = {}
_generated: dict[tuple[Any, ...], dict[Path, str]] = {}
_model_contracts: dict[Path, _Snapshot[list[Any]]] = {}
_node_problems: list[str] = []
stats = {
    "registry_hits": 0,
    "registry_loads": 0,
    "generate_hits": 0,
    "generate_runs": 0,
    "model_contracts_hits": 0,
    "model_contracts_runs": 0,
}


def _snapshot() -> dict[tuple[str, ...], int]:
    """The identity of every module-level name and class attribute in the package, as it stands now."""
    out: dict[tuple[str, ...], int] = {}
    for name, mod in list(sys.modules.items()):
        if mod is None or not (name == "health_data_registry" or name.startswith("health_data_registry.")):
            continue
        for key, value in list(vars(mod).items()):
            out[(name, key)] = id(value)
            if inspect.isclass(value) and getattr(value, "__module__", None) == name:
                members = list(vars(value).items())
                # __slotnames__ is copy.deepcopy's own cache, set on a class the first time it copies one.
                out |= {(name, key, a): id(m) for a, m in members if a != "__slotnames__"}
    return out


_AUTOUSE_NAMES = frozenset((mod.__name__, name) for mod, name in AUTOUSE_PATCHES)


def _patches_allow_caching(item: pytest.Item | None) -> bool:
    """True when nothing in the package was replaced since the running test started (conftest's autouse patches
    aside) and its monkeypatch set no item outside os.environ; True while test modules are collected."""
    if item is None:
        return True
    now = _snapshot()
    before = _baseline[0]
    if any(before.get(k) != v and k[:2] not in _AUTOUSE_NAMES for k, v in now.items()) or any(
        k not in now for k in before
    ):
        return False
    mp = getattr(item, "funcargs", {}).get("monkeypatch")
    setitems = getattr(mp, "_setitem", None) if mp is not None else []
    if setitems is None:
        return False  # a pytest whose MonkeyPatch we can't read: load for real
    return all(d is os.environ for d, _name, _old in setitems)


def _mode(item: pytest.Item | None) -> str | None:
    """Which go-live gate the load runs: conftest's passed gate or the real one; None when that isn't clear."""
    patched = golive.assess is not _real_assess
    enforced = item is not None and "golive_enforced" in getattr(item, "fixturenames", ())
    if all(getattr(mod, name) is real for (mod, name), real in _REAL_GATE.items()):
        return "golive_real"  # collection, a golive_enforced test, or a fixture wider than one test
    if item is not None and patched == enforced:
        return None  # a test that patched the gate itself, or a passed-gate test without conftest's patch
    return "golive_passed" if patched else "golive_real"


def _key(root: Path | None) -> tuple[Any, ...] | None:
    item = _current[0]
    if not ENABLED or not _patches_allow_caching(item):
        return None
    mode = _mode(item)
    resolved = (root or registry_mod.default_root()).resolve()
    if mode is None or resolved != REPO:
        return None
    return (resolved, tuple(os.environ.get(k) for k in ENV), mode)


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
            # Kept as a copy too: what a real load returns can share objects with registry.py's own lru caches
            # (the condition-matching config, for one), which later real loads hand out and fill in lazily.
            kept = copy.deepcopy(reg)
            _registries[key] = (kept, _Snapshot(kept), recorder.records)
            stats["registry_loads"] += 1
        else:
            for record in _registries[key][2]:
                logging.getLogger(record.name).handle(record)
            stats["registry_hits"] += 1
        return _registries[key][1].fresh()

    return load_registry


def _wrap_generate(
    real: Callable[[registry_mod.Registry], dict[Path, str]],
) -> Callable[..., dict[Path, str]]:
    @functools.wraps(real)
    def generate(registry: registry_mod.Registry) -> dict[Path, str]:
        item = _current[0]
        mode = _mode(item)
        if not ENABLED or not _patches_allow_caching(item) or mode is None or registry.root.resolve() != REPO:
            return real(registry)
        key = (_digest(registry), mode)
        if key not in _generated:
            _generated[key] = real(registry)
            stats["generate_runs"] += 1
        else:
            stats["generate_hits"] += 1
        return dict(_generated[key])

    return generate


def _wrap_model_contracts(real: Callable[[Path], list[Any]]) -> Callable[[Path], list[Any]]:
    """The checkout's model contracts (contracts/models), parsed once: transform_gen reads them for every live
    mart and model schema it writes, about 0.7 s each time. Each call gets its own deep copy."""

    @functools.wraps(real)
    def model_contracts(root: Path) -> list[Any]:
        if not ENABLED or not _patches_allow_caching(_current[0]) or root.resolve() != REPO:
            return real(root)
        if REPO not in _model_contracts:
            _model_contracts[REPO] = _Snapshot(real(root))
            stats["model_contracts_runs"] += 1
        else:
            stats["model_contracts_hits"] += 1
        return _model_contracts[REPO].fresh()

    return model_contracts


def install() -> None:
    """Import the whole package (so every module has a baseline), then replace the three functions before any test
    module imports them by name."""
    if not ENABLED or _installed:
        return
    for info in pkgutil.walk_packages(health_data_registry.__path__, "health_data_registry."):
        importlib.import_module(info.name)
    # Every package module that imported the load by name (cli, server, ...) holds the function itself: hand each
    # the cached one, or every in-process command and server call would load for real.
    real = registry_mod.load_registry
    cached = _wrap_load(real)
    for name, mod in list(sys.modules.items()):
        if name.startswith("health_data_registry.") and getattr(mod, "load_registry", None) is real:
            vars(mod)["load_registry"] = cached
    transform_gen.generate = _wrap_generate(transform_gen.generate)
    transform_gen.model_contracts = _wrap_model_contracts(transform_gen.model_contracts)
    _installed.append(True)


install()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    _current[0] = item
    try:
        yield
    finally:
        _current[0] = None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    """The package as it stands before this test's fixtures run: what the test then replaces turns the cache off."""
    if ENABLED:
        _baseline[0] = _snapshot()
    yield


def problems() -> list[str]:
    """Each kept registry a test changed through its copy."""
    return [
        f"A test changed the kept registry for {key} instead of only its own copy. Look for a test that changes "
        "something its copy shares with the kept registry (an object deepcopy doesn't copy, or a module-level "
        "value the registry points to), and copy that object before changing it."
        for key, (reg, snapshot, _records) in _registries.items()
        if not snapshot.matches(reg)
    ]


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: object) -> None:
    """pytest-xdist, on the controller: each worker's own check of its kept registries."""
    _node_problems.extend(getattr(node, "workeroutput", {}).get(PROBLEMS, []))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run if a kept registry changed: a worker hands its finding to the controller, which fails."""
    found = problems()
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:  # an xdist worker: the controller decides
        workeroutput[PROBLEMS] = found
        return
    found += _node_problems
    if found:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        for line in found:
            if reporter is not None:
                reporter.write_line(line, red=True)
