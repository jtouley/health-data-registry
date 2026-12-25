"""dbt loads each source once per run (dbt_raw.load_once): dbt-duckdb asks for a source again for every model and
test whose SQL names it, so this runs a real multi-threaded dbt build over the generated raw sources and the fixture
lake, and counts."""

from __future__ import annotations

import inspect
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml
from dbt.adapters.duckdb.connections import DuckDBConnectionManager
from dbt.adapters.duckdb.environments.local import LocalEnvironment
from dbt.adapters.duckdb.utils import SourceConfig
from dbt.cli.main import dbtRunner

from health_data_registry.dbt_raw import Plugin, load_once

ROOT = Path(__file__).resolve().parents[1]
THREADS = 4
READERS = 3  # tests naming each source, so most loads would be repeats
SOURCES = 16  # enough to keep every thread loading; every source would only make the test slower


def test_dbt_duckdb_still_has_the_method_load_once_replaces() -> None:
    wrapped = LocalEnvironment.load_source
    assert wrapped.__module__ == "health_data_registry.dbt_raw", "dbt_raw no longer replaces load_source"
    original = inspect.getclosurevars(wrapped).nonlocals["load"]
    assert original.__module__ == "dbt.adapters.duckdb.environments.local"
    assert list(inspect.signature(original).parameters) == ["self", "plugin_name", "source_config"], (
        "dbt-duckdb's LocalEnvironment.load_source changed; revisit dbt_raw.load_once"
    )


def _project(at: Path) -> list[str]:
    """A dbt project of the generated raw sources and READERS tests on SOURCES of them; returns those names."""
    (at / "models").mkdir(parents=True)
    (at / "tests").mkdir()
    shutil.copy(ROOT / "transform" / "models" / "staging" / "_raw_sources.yml", at / "models")
    doc = yaml.safe_load((at / "models" / "_raw_sources.yml").read_text())
    names = [t["name"] for s in doc["sources"] if s["name"] == "raw" for t in s["tables"]][:SOURCES]
    for name in names:
        for n in range(READERS):
            sql = f"select 1 from {{{{ source('raw', '{name}') }}}} where false"
            (at / "tests" / f"{name}_{n}.sql").write_text(sql)
    (at / "dbt_project.yml").write_text('name: probe\nprofile: probe\nversion: "1.0.0"\n')
    plugin = {
        "module": "health_data_registry.dbt_raw",
        "alias": "hdr_raw",
        "config": {"lake": str(ROOT / "tests" / "fixtures" / "transform")},
    }
    out = {"type": "duckdb", "path": str(at / "probe.duckdb"), "threads": THREADS, "plugins": [plugin]}
    (at / "profiles.yml").write_text(yaml.safe_dump({"probe": {"target": "dev", "outputs": {"dev": out}}}))
    return names


def test_a_dbt_run_loads_each_source_once_and_the_next_run_loads_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = _project(tmp_path)
    monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    loads: Counter[str] = Counter()
    load = Plugin.load

    def counted(self: Plugin, source_config: SourceConfig) -> Any:
        loads[source_config.identifier] += 1
        return load(self, source_config)

    monkeypatch.setattr(Plugin, "load", counted)
    # dbt-duckdb keeps one connection per process: one another test opened knows nothing of this project's plugin.
    monkeypatch.setattr(DuckDBConnectionManager, "_ENV", None)
    args = ["test", "--project-dir", str(tmp_path), "--profiles-dir", str(tmp_path)]
    for run in (1, 2):
        result = dbtRunner().invoke(args)
        assert result.success, result.exception
        assert len(result.result) == READERS * len(names)
        assert loads == Counter(dict.fromkeys(names, run))


class _Source:
    def table_name(self) -> str:
        return "raw.toy"


def test_a_load_that_raised_is_not_recorded_as_done() -> None:
    calls: list[str] = []

    def load(env: Any, plugin_name: str, source_config: Any) -> None:
        calls.append(plugin_name)
        if len(calls) == 1:
            raise RuntimeError("refused")

    plugin = Plugin.__new__(Plugin)
    plugin.loaded, plugin.load_locks = set(), {}
    env: Any = type("Env", (), {"_plugins": {"hdr_raw": plugin}})()
    source: Any = _Source()
    once = load_once(load)
    with pytest.raises(RuntimeError, match="refused"):
        once(env, "hdr_raw", source)
    once(env, "hdr_raw", source)
    once(env, "hdr_raw", source)
    assert len(calls) == 2
