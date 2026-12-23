"""transform/macros/qualify.sql, run by dbt over a two-model project (ADR 0029, #243): with HDR_CHECKS_QUALIFY a
failed error check skips nothing and the release gate records it; without it, what follows is skipped and the gate
holds."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from dbt.cli.main import dbtRunner

from health_data_registry import release_gate as rg

ROOT = Path(__file__).resolve().parents[1]
PROJECT = """name: probe
profile: probe
version: "1.0.0"
"""
PROFILES = """probe:
  target: dev
  outputs:
    dev: {type: duckdb, path: "{{ env_var('PROBE_DB') }}"}
"""


def build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualify: str) -> rg.Build:
    at = tmp_path / "project"
    (at / "macros").mkdir(parents=True)
    (at / "models").mkdir()
    (at / "tests").mkdir()
    shutil.copy(ROOT / "transform" / "macros" / "qualify.sql", at / "macros")
    (at / "dbt_project.yml").write_text(PROJECT)
    (at / "profiles.yml").write_text(PROFILES)
    (at / "models" / "parent.sql").write_text("select -1 as cases")
    (at / "models" / "child.sql").write_text("select * from {{ ref('parent') }}")
    (at / "tests" / "no_negative.sql").write_text("select * from {{ ref('parent') }} where cases < 0")
    monkeypatch.setenv("PROBE_DB", str(tmp_path / "probe.duckdb"))
    monkeypatch.setenv("HDR_CHECKS_QUALIFY", qualify)
    monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    dbtRunner().invoke(["build", "--project-dir", str(at), "--profiles-dir", str(at)])
    return rg.read_build(at / "target")


def test_a_failed_check_qualifies_and_skips_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    got = build(tmp_path, monkeypatch, "1")
    assert [f["test"] for f in got.data_failures] == ["no_negative"]
    assert got.skipped == [] and got.warnings == [] and got.servable


def test_without_the_setting_the_same_failure_skips_and_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = build(tmp_path, monkeypatch, "")
    assert [s["node"] for s in got.skipped] == ["child"] and not got.servable
