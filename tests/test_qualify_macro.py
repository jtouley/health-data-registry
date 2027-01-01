"""transform/macros/qualify.sql, run by dbt over a two-model project (ADR 0029, #243): with HDR_CHECKS_QUALIFY a
failed error check skips nothing and the release gate records it; without it, what follows is skipped and the gate
holds."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import duckdb
import pytest
import yaml
from dbt.cli.main import dbtRunner

from health_data_registry import build_manifest as bm
from health_data_registry import release_gate as rg
from health_data_registry import transform_gen as tg
from health_data_registry.dbt_raw import PROVENANCE
from health_data_registry.registry import load_registry
from tests.conftest import write_registry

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


def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualify: str) -> rg.Build:
    """`dbt build` of the project at tmp_path/project over tmp_path/probe.duckdb, as the release gate reads it."""
    at = tmp_path / "project"
    monkeypatch.setenv("PROBE_DB", str(tmp_path / "probe.duckdb"))
    monkeypatch.setenv("HDR_CHECKS_QUALIFY", qualify)
    monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    dbtRunner().invoke(["build", "--project-dir", str(at), "--profiles-dir", str(at)])
    return rg.read_build(at / "target")


def project(tmp_path: Path) -> Path:
    """An empty project at tmp_path/project with the repository's macros."""
    at = tmp_path / "project"
    shutil.copytree(ROOT / "transform" / "macros", at / "macros")
    (at / "models").mkdir()
    (at / "dbt_project.yml").write_text(PROJECT)
    (at / "profiles.yml").write_text(PROFILES)
    return at


def build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualify: str, check: str = "no_negative"
) -> rg.Build:
    at = tmp_path / "project"
    (at / "macros").mkdir(parents=True)
    (at / "models").mkdir()
    (at / "tests").mkdir()
    shutil.copy(ROOT / "transform" / "macros" / "qualify.sql", at / "macros")
    (at / "dbt_project.yml").write_text(PROJECT)
    (at / "profiles.yml").write_text(PROFILES)
    (at / "models" / "parent.sql").write_text("select -1 as cases")
    (at / "models" / "child.sql").write_text("select * from {{ ref('parent') }}")
    (at / "tests" / f"{check}.sql").write_text("select * from {{ ref('parent') }} where cases < 0")
    return run(tmp_path, monkeypatch, qualify)


def test_a_failed_check_qualifies_and_skips_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    got = build(tmp_path, monkeypatch, "1")
    assert [f["test"] for f in got.data_failures] == ["no_negative"]
    assert got.skipped == [] and got.warnings == [] and got.servable


def test_without_the_setting_the_same_failure_skips_and_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = build(tmp_path, monkeypatch, "")
    assert [s["node"] for s in got.skipped] == ["child"] and not got.servable


@pytest.mark.parametrize(
    "check", ["stg_x_rows_raw_to_staging", "fct_x_candidate_key_holds", "fct_x_keeps_every_row_of_each_fact"]
)
def test_a_check_of_our_own_sql_is_never_downgraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    got = build(tmp_path, monkeypatch, "1", check)
    assert [f["test"] for f in got.data_failures] == [check] and got.warnings == []
    assert [s["node"] for s in got.skipped] == ["child"] and not got.servable
    got.skipped.clear()
    assert not got.servable  # held by the check itself, not only by what it skipped


def nothing_to_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    severity: str,
    qualify: str,
    *,
    value_rule: bool = True,
    parent: str = "select cast(null as integer) as cases",
    left_out: str = "",
) -> rg.Build:
    """A build whose checked column has no values, with a model behind the checked one, run by dbt with
    odcs_check.sql: a value rule's test (nothing_to_judge), or with `value_rule` off a metric's."""
    at = project(tmp_path)
    (at / "models" / "parent.sql").write_text(parent)
    (at / "models" / "child.sql").write_text("select * from {{ ref('parent') }}")
    arguments = {"measure_sql": "SELECT max(cases) FROM {object}", "condition": "measured <= 5"}
    test = {
        "name": "codes_known",
        "arguments": {**arguments, **({"nothing_to_judge": True} if value_rule else {})},
        "config": {"severity": severity, "meta": {"contract": "contracts/toy_cases.odcs.yaml"}},
    }
    doc = {"version": 2, "models": [{"name": "parent", "data_tests": [{"odcs_check": test}]}]}
    (at / "models" / "parent.yml").write_text(yaml.safe_dump(doc))
    monkeypatch.setenv(bm.LEFT_OUT_ENV, left_out)
    pinned = {"vars": {bm.LEFT_OUT_ENV: json.loads(left_out)}} if left_out else None
    built = run(tmp_path, monkeypatch, qualify)
    # The gate reads the left-out list from the pin; only that part of it is used here.
    return built if pinned is None else rg.read_build(at / "target", inputs=pinned)


@pytest.mark.parametrize("qualify", ["1", ""])
def test_a_warn_rule_with_nothing_to_judge_is_a_warning_that_skips_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualify: str
) -> None:
    got = nothing_to_judge(tmp_path, monkeypatch, "warn", qualify)
    assert [w["test"] for w in got.warnings] == ["codes_known"]
    assert got.skipped == [] and got.data_failures == [] and got.not_evaluated == [] and got.servable


@pytest.mark.parametrize("severity", ["warn", "error"])
def test_a_metric_that_returns_no_number_still_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, severity: str
) -> None:
    got = nothing_to_judge(tmp_path, monkeypatch, severity, "1", value_rule=False)
    assert [s["node"] for s in got.skipped] == ["child"] and not got.servable


EMPTIED = "select * from (select 1 as cases) as staging where false"  # our own SQL, over a row


@pytest.mark.parametrize("severity", ["warn", "error"])
def test_a_left_out_sources_empty_model_warns_and_skips_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, severity: str
) -> None:
    got = nothing_to_judge(tmp_path, monkeypatch, severity, "1", parent=EMPTIED, left_out='["toy_cases"]')
    assert [w["test"] for w in got.warnings] == ["codes_known"]
    assert got.skipped == [] and got.data_failures == [] and got.not_evaluated == []


NO_VALUES = "select cast(null as integer) as cases"


@pytest.mark.parametrize(
    ("parent", "qualify", "left_out"),
    [(NO_VALUES, "1", ""), (NO_VALUES, "", ""), (EMPTIED, "1", ""), (EMPTIED, "1", '["another_source"]')],
)
def test_an_error_rule_with_nothing_to_judge_still_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: str, qualify: str, left_out: str
) -> None:
    """A valueless column, or a model our own SQL emptied, of a source that wasn't left out."""
    got = nothing_to_judge(tmp_path, monkeypatch, "error", qualify, parent=parent, left_out=left_out)
    assert [t["test"] for t in got.not_evaluated] == ["codes_known"]
    assert [s["node"] for s in got.skipped] == ["child"] and not got.servable


def test_a_left_out_sources_failed_check_is_not_listed_as_a_data_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = nothing_to_judge(
        tmp_path, monkeypatch, "error", "1", value_rule=False, parent="select 9 as cases",
        left_out='["toy_cases"]',
    )  # fmt: skip
    assert [w["test"] for w in got.warnings] == ["codes_known"] and got.data_failures == []


def test_the_gate_and_the_macro_name_the_same_checks() -> None:
    macro = (ROOT / "transform" / "macros" / "qualify.sql").read_text(encoding="utf-8")
    assert f"'{rg.STRUCTURAL.pattern}'" in macro
    assert rg.structural("toy_one_row_per_county", "one_row_per_key") and not rg.structural("toy_filled")


@pytest.mark.parametrize("value", ["0", "false", "no"])
def test_only_1_or_true_turns_it_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HDR_CHECKS_QUALIFY", value)
    with pytest.raises(bm.BuildManifestError, match="set it to 1 or true"):
        bm.checks_qualify()
    got = build(tmp_path, monkeypatch, value)
    assert got.data_failures == [] and not got.servable  # the test couldn't run at all


@pytest.mark.parametrize("qualify", ["1", ""])
def test_the_generated_staging_model_builds_over_a_required_value_it_cant_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualify: str
) -> None:
    """The generated model and its enforced contract, run by dbt: one unreadable required value leaves the row in
    with the cell empty and fails a test, never the model (dbt's unit tests don't enforce constraints, so only a
    build shows it)."""
    ds = load_registry(write_registry(tmp_path / "reg")).get("toy_cases")
    at = project(tmp_path)
    (at / "models" / "stg_toy_cases.sql").write_text(tg.staging_sql(ds))
    (at / "models" / "stg_toy_cases.yml").write_text(tg.staging_yml(ds))
    (at / "models" / "raw.yml").write_text(
        "version: 2\nsources:\n  - name: raw\n    schema: raw\n    tables:\n      - name: toy_cases\n"
    )
    columns = ["states", "year", "label", "m1", "m2", *PROVENANCE]
    row = ["Ohio", "soon", "Legionellosis", "1", "1", *("x" for _ in PROVENANCE)]
    with duckdb.connect(str(tmp_path / "probe.duckdb")) as con:
        con.execute("CREATE SCHEMA raw")
        declared = ", ".join(f'"{c}" VARCHAR' for c in columns)
        con.execute(f"CREATE TABLE raw.toy_cases ({declared})")
        con.execute(f"INSERT INTO raw.toy_cases VALUES ({', '.join('?' for _ in row)})", row)
    got = run(tmp_path, monkeypatch, qualify)
    assert got.model_errors == [] and got.models_built == 1
    assert [f["test"] for f in got.data_failures] == ["stg_toy_cases_year_not_null"]
