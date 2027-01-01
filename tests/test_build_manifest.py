"""The build manifest (ADR 0017 section 2): one versioned, immutable file naming everything a build read, with the
quality gate's verdict, that repeats byte for byte when the same inputs are built again."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import build_manifest as bm
from health_data_registry import dbt_raw
from health_data_registry import release_gate as rg
from health_data_registry.publish import PublishCheckFailed, export_public
from health_data_registry.ratchet import _git
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import Manifest, build_snapshot, latest_snapshot, write_ndjson
from tests.conftest import (
    RECORDS,
    TEST_CODE,
    TEST_ENGINES,
    pass_toy_build,
    pin_toy_build,
    raw_fetch,
    write_registry,
)

FIELDS = ["label", "m1", "m2", "states", "year"]


def _snapshot(reg: Registry, lake: Path, tmp_path: Path, *, days: int = 0) -> Manifest:
    page = tmp_path / "page.ndjson"
    write_ndjson(page, RECORDS)
    fetch = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)
    fetch = replace(fetch, retrieved_at=fetch.retrieved_at + timedelta(days=days))
    return build_snapshot(lake, reg.get("toy_cases"), [fetch], [page])


@pytest.fixture
def toy(tmp_path: Path) -> tuple[Registry, Path]:
    reg = load_registry(write_registry(tmp_path / "reg"))
    lake = tmp_path / "lake"
    lake.mkdir()
    _snapshot(reg, lake, tmp_path)
    return reg, lake


def _build(pinned: dict[str, Any], **kw: Any) -> rg.Build:
    fields: dict[str, Any] = {
        "build_id": bm.build_id_of(pinned),
        "generated_at": "2026-11-25T12:00:00Z",
        "dbt_version": "1.12.7",
        "invocation_id": "inv-1",
        "models_built": 2,
        "tests_passed": 1,
        "passed": [{"test": "toy_cases_has_rows", "node": "test.toy.toy_cases_has_rows.1"}],
        "warnings": [
            {"test": "toy_cases_fill_rate_m1", "node": "test.toy.toy_cases_fill_rate_m1.2", "failures": 3}
        ],
        "threads": 4,
    }
    return rg.Build(**{**fields, **kw})


def test_the_pin_names_every_input_and_its_id_covers_each(toy: tuple[Registry, Path], tmp_path: Path) -> None:
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    assert list(pinned) == list(bm.PINNED_KEYS) and pinned["manifest_version"] == bm.MANIFEST_VERSION
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    snap = found[1]
    sid = snap.snapshot_id
    read = pinned["inputs"]["toy_cases"]
    records = lake / f"raw_records/toy_cases/{sid}.ndjson"
    assert read == {
        "snapshot_id": sid,
        "raw_sha256": snap.raw_sha256,
        "partial": False,
        "records": {"path": f"raw_records/toy_cases/{sid}.ndjson", "sha256": bm.sha256_file(records)},
    }
    contract = pinned["contracts"]["sources"]["toy_cases"]
    assert contract["version"] == "0.1.0" and contract["path"] == "contracts/toy_cases.odcs.yaml"
    assert pinned["semantic"]["toy_cases"]["path"] == "semantic/toy_cases.yaml"
    assert pinned["transform"] == {"transform/dbt_project.yml": bm.sha256_file(reg.root / bm.DBT_PROJECT)}
    assert pinned["vars"] == {"near_zero_ytd_max": 1}
    # No owner-decision export, go-live run export or go-live config beside this registry.
    assert pinned["control_plane"] == {
        "owner_decisions": None, "readiness_runs": None, "golive_config": None, "openalex_match": None,
    }  # fmt: skip
    first = bm.build_id_of(pinned)
    assert bm.BUILD_ID.fullmatch(first) and pin_toy_build(reg, lake) == pinned  # the same inputs, the same id

    def changed() -> str:
        return bm.build_id_of(pin_toy_build(reg, lake))

    # dbt's own output is never an input.
    (reg.root / "transform" / "target").mkdir()
    (reg.root / "transform" / "target" / "run_results.json").write_text("{}")
    assert changed() == first
    (reg.root / "transform" / "macros").mkdir()
    (reg.root / "transform" / "macros" / "m.sql").write_text("select 1")
    assert changed() != first
    project = reg.root / bm.DBT_PROJECT
    before = changed()
    project.write_text("name: toy\nvars:\n  near_zero_ytd_max: 2\n")
    assert changed() != before
    before = changed()
    path = reg.root / "contracts" / "toy_cases.odcs.yaml"
    path.write_text(path.read_text() + "# edited\n")
    assert changed() != before
    # The go-live config decides which sources a release holds (hard rule 17), so it is pinned too.
    before = changed()
    (reg.root / "control_plane").mkdir(exist_ok=True)
    (reg.root / "control_plane" / "golive.yaml").write_text("# edited\n")
    assert changed() != before
    before = changed()
    other = bm.pin(reg, lake, code={**TEST_CODE, "commit": "f" * 40}, engine_versions=TEST_ENGINES)
    assert bm.build_id_of(other) != before
    other = bm.pin(reg, lake, code=TEST_CODE, engine_versions={**TEST_ENGINES, "duckdb": "1.5.0"})
    assert bm.build_id_of(other) != before
    # The same bytes fetched a day later: a new snapshot id (retrieval time is provenance), so a new build id
    # (ADR 0017 section 2); the raw hashes stay equal.
    _snapshot(reg, lake, tmp_path, days=1)
    later = pin_toy_build(reg, lake)
    assert bm.build_id_of(later) != before
    assert later["inputs"]["toy_cases"]["raw_sha256"] == read["raw_sha256"]


def test_a_source_with_nothing_to_read_is_pinned_as_empty(tmp_path: Path) -> None:
    reg = load_registry(write_registry(tmp_path / "reg"))
    empty = pin_toy_build(reg, tmp_path / "no-lake")
    assert empty["inputs"]["toy_cases"] == {
        "snapshot_id": None,
        "raw_sha256": [],
        "partial": False,
        "records": None,
    }
    lake = tmp_path / "lake"
    page = tmp_path / "p.ndjson"
    write_ndjson(page, RECORDS)
    fetch = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)
    sample = build_snapshot(lake, reg.get("toy_cases"), [fetch], [page], partial=True)
    entry = pin_toy_build(reg, lake)["inputs"]["toy_cases"]
    assert entry["snapshot_id"] == sample.snapshot_id and entry["partial"] and entry["records"] is None
    (lake / "datasets" / "toy_cases" / "LATEST").write_text("not a snapshot\n")
    with pytest.raises(bm.BuildManifestError, match="LATEST pointer or its snapshot manifest can't be read"):
        pin_toy_build(reg, lake)


def test_a_rebuild_gives_a_byte_identical_manifest(toy: tuple[Registry, Path], tmp_path: Path) -> None:
    """No clock, host, thread count or dbt run id: two runs of the same build write the same bytes, once."""
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    one = bm.render(bm.manifest_of(pinned, _build(pinned)))
    other_run = _build(
        pin_toy_build(reg, lake),
        generated_at="2026-12-01T00:00:00Z",
        invocation_id="inv-2",
        threads=1,
    )
    assert bm.render(bm.manifest_of(pinned, other_run)) == one
    assert b"inv-1" not in one and b"2026-11-25T12:00:00Z" not in one and b"threads" not in one
    path = bm.write_manifest(lake, bm.manifest_of(pinned, _build(pinned)))
    assert path == lake / "builds" / bm.build_id_of(pinned) / "build.json" and path.read_bytes() == one
    assert not os.access(path, os.W_OK) or os.geteuid() == 0
    assert path.stat().st_mode & 0o777 == 0o444
    stamp = path.stat().st_mtime_ns
    assert bm.write_manifest(lake, bm.manifest_of(pinned, other_run)) == path  # a no-op
    assert path.stat().st_mtime_ns == stamp and not list(path.parent.glob(".*.tmp"))
    doc = bm.read_manifest(path)
    assert doc["verdict"]["status"] == "pass" and doc["verdict"]["tests"] == {
        "test.toy.toy_cases_fill_rate_m1.2": {
            "name": "toy_cases_fill_rate_m1",
            "failures": 3,
            "outcome": "warn",
        },
        "test.toy.toy_cases_has_rows.1": {"name": "toy_cases_has_rows", "failures": 0, "outcome": "pass"},
    }


def test_a_build_manifest_is_never_rewritten_and_tampering_is_seen(toy: tuple[Registry, Path]) -> None:
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    path = bm.write_manifest(lake, bm.manifest_of(pinned, _build(pinned)))
    held = _build(pinned, data_failures=[{"test": "toy_cases_codes", "failures": 2}])
    with pytest.raises(bm.BuildManifestConflict, match="the same inputs gave a different result") as caught:
        bm.write_manifest(lake, bm.manifest_of(pinned, held))
    assert "fetch the sources again (a new snapshot is a new build)" in str(caught.value)  # how to recover
    assert bm.read_manifest(path)["verdict"]["status"] == "pass"
    forged = bm.manifest_of(pinned, held)
    with pytest.raises(bm.BuildManifestError, match="is not the hash of its pinned inputs"):
        bm.write_manifest(lake, {**forged, "build_id": "build-" + "0" * 64})
    path.chmod(0o644)
    doc = json.loads(path.read_text())
    doc["pinned"]["inputs"]["toy_cases"]["raw_sha256"] = ["0" * 64]
    path.write_text(json.dumps(doc))
    with pytest.raises(bm.BuildManifestError, match="changed after it was written"):
        bm.read_manifest(path)
    with pytest.raises(bm.BuildManifestError, match="not a build id"):
        bm.build_dir(lake, "../escape")


def test_the_verdict_names_each_check_once_by_its_strongest_outcome(toy: tuple[Registry, Path]) -> None:
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    build = _build(
        pinned,
        passed=[{"test": "b_rule", "node": "test.p.b_rule.1"}],
        warnings=[{"test": "a_rule", "node": "test.p.a_rule.2", "failures": 1}],
        # an error rule downgraded to warn (the expected-set check has the name only)
        data_failures=[{"test": "a_rule", "node": "test.p.a_rule.2", "failures": None}],
        not_evaluated=[{"test": "c_rule", "reason": "no_result"}],
        rule_errors=[{"test": "d_rule", "node": "test.p.d_rule.4"}],
        model_errors=[{"model": "stg_x", "error": "/srv/runner/somewhere: boom"}],
        skipped=[{"node": "int_x"}],
        input_problems=["the pin differs"],
    )
    verdict = bm.verdict_of(build)
    assert verdict["status"] == "hold" and verdict["reason"].startswith("the pin differs")
    assert list(verdict["tests"]) == ["c_rule", "test.p.a_rule.2", "test.p.b_rule.1", "test.p.d_rule.4"]
    assert verdict["tests"]["test.p.a_rule.2"] == {"name": "a_rule", "outcome": "fail", "failures": None}
    assert verdict["tests"]["c_rule"]["outcome"] == "not evaluated"
    assert verdict["model_errors"] == ["stg_x"] and verdict["skipped"] == ["int_x"]
    assert "/srv/runner/somewhere" not in json.dumps(verdict)  # dbt's messages can name paths; never recorded
    # Two unit tests of the same name on different models (valid dbt) are two entries, never merged.
    twins = _build(
        pinned,
        passed=[
            {"test": "flags", "node": "unit_test.p.int_a.flags"},
            {"test": "flags", "node": "unit_test.p.int_b.flags"},
        ],
        warnings=[],
    )
    assert bm.verdict_of(twins)["tests"] == {
        "unit_test.p.int_a.flags": {"name": "flags", "outcome": "pass", "failures": 0},
        "unit_test.p.int_b.flags": {"name": "flags", "outcome": "pass", "failures": 0},
    }


def test_the_code_state_is_the_commit_lock_and_any_uncommitted_change(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        _git(repo, *args)

    git("init", "-q")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (repo / ".gitignore").write_text("lake/\n")
    (repo / "uv.lock").write_text("lock\n")
    git("add", ".")
    git("commit", "-qm", "c")
    clean = bm.code_state(repo, git=_git)
    assert clean["uncommitted_sha256"] is None and len(clean["commit"]) == 40
    assert clean["uv_lock_sha256"] == bm.sha256_file(repo / "uv.lock")
    assert bm.code_state(repo, git=_git, commit=clean["commit"]) == clean
    with pytest.raises(bm.BuildManifestError, match="not .*the commit this build names"):
        bm.code_state(repo, git=_git, commit="e" * 40)
    (repo / "lake").mkdir()
    (repo / "lake" / "x").write_text("ignored")
    assert bm.code_state(repo, git=_git) == clean  # ignored files are not code
    (repo / "new.py").write_text("x = 1\n")
    untracked = bm.code_state(repo, git=_git)["uncommitted_sha256"]
    (repo / "new.py").write_text("x = 2\n")
    assert untracked and bm.code_state(repo, git=_git)["uncommitted_sha256"] not in (None, untracked)
    (repo / "new.py").unlink()
    (repo / "uv.lock").write_text("lock 2\n")
    edited = bm.code_state(repo, git=_git)
    assert edited["uncommitted_sha256"] and edited["commit"] == clean["commit"]
    with pytest.raises(bm.BuildManifestError, match="not a git checkout"):
        bm.code_state(tmp_path / "nowhere", git=_git)


def test_differences_name_what_the_build_read_otherwise(toy: tuple[Registry, Path], tmp_path: Path) -> None:
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    assert bm.differences(pinned, pin_toy_build(reg, lake)) == []
    # Engines are compared too (the gate makes its own pin with its installed dbt and DuckDB).
    other = {**pinned, "engines": {**TEST_ENGINES, "dbt-core": "1.12.8"}}
    assert bm.differences(pinned, other) == ["engines.dbt-core"]
    _snapshot(reg, lake, tmp_path, days=1)
    assert bm.differences(pinned, pin_toy_build(reg, lake)) == ["inputs.toy_cases"]
    code = {**pinned, "code": {**TEST_CODE, "uncommitted_sha256": "a" * 64}}
    assert bm.differences(pinned, code) == ["code.uncommitted_sha256"]


def test_a_pin_is_read_back_or_refused(toy: tuple[Registry, Path], tmp_path: Path) -> None:
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    path = tmp_path / "target" / bm.PIN_FILE
    assert bm.write_pin(path, pinned) == bm.build_id_of(pinned) and bm.read_pin(path) == pinned
    for bad, match in (
        ("{", "can't be read"),
        ("{}", "not a build pin"),
        (json.dumps({**pinned, "manifest_version": 99}), "version 99"),
        (json.dumps({**pinned, "inputs": {"toy_cases": {"snapshot_id": "../../x"}}}), "not a snapshot id"),
        (json.dumps({**pinned, "code": None}), "its code is not a commit"),
        (json.dumps({**pinned, "code": {**TEST_CODE, "commit": "main"}}), "its code is not a commit"),
        (json.dumps({**pinned, "code": {**TEST_CODE, "extra": 1}}), "its code is not a commit"),
        (json.dumps({**pinned, "engines": None}), "its engines are not"),
        (json.dumps({**pinned, "engines": {**TEST_ENGINES, "rust": "1.0"}}), "its engines are not"),
        (json.dumps({**pinned, "engines": {**TEST_ENGINES, "duckdb": "x" * 500}}), "its engines are not"),
        (json.dumps({**pinned, "engines": {**TEST_ENGINES, "duckdb": {"nested": 1}}}), "its engines are not"),
        (json.dumps({**pinned, "transform": []}), "its transform is not a record"),
    ):
        path.write_text(bad)
        with pytest.raises(bm.BuildManifestError, match=match):
            bm.read_pin(path)


def test_dbt_reads_only_the_pinned_load_and_refuses_changed_bytes(
    toy: tuple[Registry, Path], tmp_path: Path
) -> None:
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    inputs = pinned["inputs"]
    sid = inputs["toy_cases"]["snapshot_id"]
    newer = _snapshot(reg, lake, tmp_path, days=1).snapshot_id  # LATEST moves after the pin
    copies = tmp_path / "copies"
    copies.mkdir()
    sql, warning = dbt_raw.pinned_sql(lake, "toy_cases", FIELDS, inputs, copies=copies, live_only=False)
    import duckdb

    records = lake / f"raw_records/toy_cases/{sid}.ndjson"
    # dbt reads a private copy, hashed as it was written, never the lake's file again: a change to the lake's file
    # after the check is not read.
    copy = copies / f"toy_cases.{sid}.ndjson"
    assert str(copy) in sql and str(records) not in sql
    assert bm.sha256_file(copy) == inputs["toy_cases"]["records"]["sha256"]
    original = records.read_text()
    records.write_text(original + '{"label": "late"}\n')
    rows = duckdb.connect().execute(sql).fetchall()
    assert warning is None and {r[-2] for r in rows} == {sid} != {newer} and len(rows) == len(RECORDS)
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="no longer holds the bytes the build pinned"):
        dbt_raw.pinned_sql(lake, "toy_cases", FIELDS, inputs, copies=copies, live_only=False)
    assert not copy.exists()  # a refused copy is not left behind
    records.write_text(original)
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="not in the build's pin"):
        dbt_raw.pinned_sql(lake, "other", FIELDS, inputs, copies=copies, live_only=False)
    empty = {"toy_cases": {**inputs["toy_cases"], "records": None}}
    sql, warning = dbt_raw.pinned_sql(lake, "toy_cases", FIELDS, empty, copies=copies, live_only=False)
    assert sql == dbt_raw.empty_sql(FIELDS) and warning and "has no full load kept for dbt" in warning
    records.unlink()
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="is missing or no longer holds"):
        dbt_raw.pinned_sql(lake, "toy_cases", FIELDS, inputs, copies=copies, live_only=False)


def test_the_plugin_runs_only_with_the_pins_build_id(
    toy: tuple[Registry, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The build id dbt writes into its run record (DBT_ENV_CUSTOM_ENV_HDR_BUILD_ID) is checked against the pin the
    plugin reads, so the run record's id is evidence of what dbt read."""
    reg, lake = toy
    pinned = pin_toy_build(reg, lake)
    build_id = bm.build_id_of(pinned)
    plugin = dbt_raw.Plugin.__new__(dbt_raw.Plugin)
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="run `health-data-registry pin-build` before dbt"):
        plugin.initialize({"lake": str(lake), "pin": str(tmp_path / "missing.json"), "build_id": build_id})
    path = tmp_path / bm.PIN_FILE
    bm.write_pin(path, pinned)
    plugin.initialize({"lake": str(lake), "pin": str(path), "build_id": build_id})
    assert plugin.inputs == pinned["inputs"] and plugin.control_plane == pinned["control_plane"]
    assert plugin.copies is not None and plugin.copies.is_dir() and plugin.copies.stat().st_mode & 0o077 == 0
    for wrong in ("", "build-" + "0" * 64):
        with pytest.raises(dbt_raw.PinnedLoadRefused, match=f"but the pin {path} is build {build_id}"):
            plugin.initialize({"lake": str(lake), "pin": str(path), "build_id": wrong})
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="but has no pin"):
        plugin.initialize({"lake": str(lake), "pin": "", "build_id": build_id})
    capsys.readouterr()
    plugin.initialize({"lake": str(lake), "pin": ""})
    assert plugin.inputs is None  # no pin: LATEST, as before, with a warning
    assert "the release gate holds a run like this" in capsys.readouterr().err


def test_the_owner_decision_export_must_be_the_pinned_one() -> None:
    root = Path(__file__).resolve().parents[1]
    sha = bm.control_plane_files(root)["owner_decisions"]
    assert dbt_raw.control_plane_sql(root, "owner_decisions", {"owner_decisions": sha})
    with pytest.raises(dbt_raw.PinnedLoadRefused, match="not the one the build pinned"):
        dbt_raw.control_plane_sql(root, "owner_decisions", {"owner_decisions": "f" * 64})


def _hub_registry(tmp_path: Path) -> tuple[Registry, Path]:
    from tests.publish_helpers import make_lake, write_hub_registry

    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    return reg, make_lake(tmp_path / "lake", reg, tmp_path)


def test_the_release_carries_the_build_that_read_its_snapshots(tmp_path: Path) -> None:
    """export-public writes build.json into the release, names it in every manifest, and provenance reads it."""
    from health_data_registry.hub import Hub
    from health_data_registry.query import Engine
    from health_data_registry.tools import get_provenance

    reg, lake = _hub_registry(tmp_path)
    found = bm.latest_build(lake)
    assert found is not None
    build_path, manifest = found
    out = tmp_path / "release"
    export_public(reg, lake, str(out), run_date="2026-11-25", build=manifest["build_id"])
    assert (out / "build.json").read_bytes() == build_path.read_bytes()
    release = json.loads((out / "manifest.json").read_text())
    ref = {"build_id": manifest["build_id"], "manifest": "build.json", "sha256": bm.sha256_file(build_path)}
    assert release["build"] == ref and release["files"]["build.json"]["sha256"] == ref["sha256"]
    assert all(sm["build"] == ref for sm in release["sources"].values())
    assert f"Built by `{manifest['build_id']}`" in (out / "README.md").read_text()
    # A local export not given a build carries none.
    plain = tmp_path / "plain"
    export_public(reg, lake, str(plain), run_date="2026-11-25")
    assert (
        not (plain / "build.json").exists()
        and json.loads((plain / "manifest.json").read_text())["build"] is None
    )

    engine = Engine(
        registry=reg, lake=tmp_path / "server-lake", hub=Hub(url=str(out), cache=tmp_path / "cache")
    )
    result = get_provenance(reg, engine, source_id="toy_cases", fmt="json")
    m = engine.manifest("toy_cases")
    assert (m.origin, m.build_id, m.build_manifest_sha256) == ("hub", ref["build_id"], ref["sha256"])
    assert engine.provenance("toy_cases")["build_id"] == ref["build_id"]
    assert f"Built by {ref['build_id']}, as the release states." in json.dumps(result)
    assert "checked that it has that fingerprint" in json.dumps(result)


def _release_with_build(tmp_path: Path) -> tuple[Registry, Path]:
    reg, lake = _hub_registry(tmp_path)
    found = bm.latest_build(lake)
    assert found is not None
    out = tmp_path / "release"
    export_public(reg, lake, str(out), run_date="2026-11-25", build=found[1]["build_id"])
    return reg, out


def _restate_build(out: Path, data: bytes) -> None:
    """Write build.json as `data` and restate its sha256 everywhere manifest.json names it, as a release would."""
    (out / "build.json").write_bytes(data)
    rel = json.loads((out / "manifest.json").read_text())
    sha = bm.sha256_file(out / "build.json")
    rel["build"]["sha256"] = sha
    rel["files"]["build.json"]["sha256"] = sha
    for sm in rel["sources"].values():
        if sm.get("build"):
            sm["build"]["sha256"] = sha
    (out / "manifest.json").write_text(json.dumps(rel))


def test_the_hub_checks_build_json_itself_once_per_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#365: build.json is downloaded and checked (its sha256, layout and build id) before provenance names it."""
    from health_data_registry.hub import Hub

    reg, out = _release_with_build(tmp_path)
    h = Hub(url=str(out), cache=tmp_path / "cache")
    fetched: list[str] = []
    real = h.fetch

    def counting(path: str) -> Path:
        fetched.append(path)
        return real(path)

    monkeypatch.setattr(h, "fetch", counting)
    _, m = h.snapshot(reg.get("toy_cases"))
    _, again = h.snapshot(reg.get("toy_cases"))
    assert m.build_id and m.build_id == again.build_id
    assert fetched.count("build.json") == 1  # cached on the Hub: once per release


@pytest.mark.parametrize(
    "damage",
    [
        "sha256",  # the bytes differ from the sha256 the release lists
        "not json",
        "layout",  # not shaped as a build manifest
        "build id",  # its build id is not the hash of its pinned part
        "other build",  # a valid build manifest, but not the build the release names
        "held",  # a build that did not pass the release gate
    ],
)
def test_a_damaged_build_json_is_refused_in_plain_words(tmp_path: Path, damage: str) -> None:
    from health_data_registry.hub import Hub, HubError

    reg, out = _release_with_build(tmp_path)
    doc = json.loads((out / "build.json").read_text())
    if damage == "sha256":
        (out / "build.json").write_bytes((out / "build.json").read_bytes() + b" ")
    elif damage == "not json":
        _restate_build(out, b"{not json")
    elif damage == "layout":
        _restate_build(out, bm.render({"build_id": doc["build_id"]}))
    elif damage == "build id":
        _restate_build(out, bm.render({**doc, "build_id": "build-" + "0" * 64}))
    elif damage == "other build":
        pinned = {**doc["pinned"], "vars": {"other": True}}
        _restate_build(out, bm.render({**doc, "pinned": pinned, "build_id": bm.build_id_of(pinned)}))
    else:
        _restate_build(out, bm.render({**doc, "verdict": {**doc["verdict"], "status": "hold"}}))
    cache = tmp_path / "cache"
    with pytest.raises(HubError) as e:
        Hub(url=str(out), cache=cache).snapshot(reg.get("toy_cases"))
    assert e.value.code == "hub_bad_build"
    text = str(e.value)
    assert text.startswith("The hub release's build record (build.json) is damaged") and "maintainer" in text
    assert "sha256" not in text and "Error" not in text and str(out) not in text  # hard rule 12
    assert not list(cache.rglob("build.json"))  # a refused copy is never kept


def test_a_release_before_build_manifests_downloads_no_build_json(tmp_path: Path) -> None:
    from health_data_registry.hub import Hub

    reg, lake = _hub_registry(tmp_path)
    out = tmp_path / "plain"
    export_public(reg, lake, str(out), run_date="2026-11-25")
    h = Hub(url=str(out), cache=tmp_path / "cache")
    _, m = h.snapshot(reg.get("toy_cases"))
    assert (m.build_id, m.build_manifest_sha256) == (None, None)
    assert not list((tmp_path / "cache").rglob("build.json")) and h._build is None


def test_only_a_source_named_as_left_out_may_be_missing_from_a_release_with_a_build(tmp_path: Path) -> None:
    reg, lake = _hub_registry(tmp_path)
    build = pass_toy_build(reg, lake)
    for bad, why in (
        ("toy_cases", "JSON list"),
        (["nobody"], "JSON list"),
        (["toy_cases"], "holds a snapshot"),
    ):
        with pytest.raises(PublishCheckFailed, match=why):
            export_public(reg, lake, str(tmp_path / "no"), run_date="2026-11-25", build=build, left_out=bad)  # type: ignore[arg-type]
    shutil.rmtree(lake / "datasets" / "toy_cases")
    build = pass_toy_build(reg, lake)
    with pytest.raises(PublishCheckFailed, match="toy_cases: there is no snapshot in the lake"):
        export_public(reg, lake, str(tmp_path / "o"), run_date="2026-11-25", build=build)
    export_public(reg, lake, str(tmp_path / "o2"), run_date="2026-11-25", build=build, left_out=["toy_cases"])
    listed = json.loads((tmp_path / "o2" / "manifest.json").read_text())["sources"]["toy_cases"]
    assert listed["hosted"] is False and listed["not_published"]


def test_the_pin_records_the_left_out_list_and_refuses_one_the_lake_has_a_load_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, lake = _hub_registry(tmp_path)
    plain = pin_toy_build(reg, lake)
    monkeypatch.setenv(bm.LEFT_OUT_ENV, '["toy_cases"]')
    with pytest.raises(bm.BuildManifestError, match="leaves out toy_cases, which the lake holds a load of"):
        pin_toy_build(reg, lake)
    shutil.rmtree(lake / "datasets" / "toy_cases")
    named = pin_toy_build(reg, lake)
    assert named["vars"][bm.LEFT_OUT_ENV] == ["toy_cases"] and bm.LEFT_OUT_ENV not in plain["vars"]
    # The gate compares its own pin with the build's: a list the publish job doesn't hold is a difference.
    monkeypatch.setenv(bm.LEFT_OUT_ENV, "[]")
    assert f"vars.{bm.LEFT_OUT_ENV}" in bm.differences(named, pin_toy_build(reg, lake))
    for bad in ("toy_cases", '"toy_cases"', '["nobody"]'):
        monkeypatch.setenv(bm.LEFT_OUT_ENV, bad)
        with pytest.raises(bm.BuildManifestError, match="JSON list"):
            pin_toy_build(reg, lake)


def test_a_release_never_names_a_build_that_did_not_read_it(tmp_path: Path) -> None:
    reg, lake = _hub_registry(tmp_path)
    passed = bm.latest_build(lake)
    assert passed is not None
    first = passed[1]["build_id"]
    # The lake's LATEST moves on after the build: publishing it under that build is refused.
    page = tmp_path / "p2.ndjson"
    write_ndjson(page, RECORDS)
    fetch = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)
    build_snapshot(
        lake, reg.get("toy_cases"), [replace(fetch, retrieved_at=fetch.retrieved_at + timedelta(1))], [page]
    )
    with pytest.raises(PublishCheckFailed, match=f"build {first} read snapshot .* but the lake's LATEST is"):
        export_public(reg, lake, str(tmp_path / "o"), run_date="2026-11-25", build=first)
    held = pass_toy_build(reg, lake, servable=False)
    with pytest.raises(PublishCheckFailed, match=f"build {held} did not pass the release gate"):
        export_public(reg, lake, str(tmp_path / "o2"), run_date="2026-11-25", build=held)
    with pytest.raises(PublishCheckFailed, match="the build manifest can't be used"):
        export_public(reg, lake, str(tmp_path / "o3"), run_date="2026-11-25", build="build-" + "a" * 64)
    # A hub upload with no build that passed in the lake is refused before anything is staged; a hold removes the
    # pointer, so an earlier pass can't be published after it.
    bm.clear_latest(lake)
    bm.clear_latest(lake)  # nothing to remove: no error
    with pytest.raises(PublishCheckFailed, match="no build has passed the release gate in this lake"):
        export_public(reg, lake, "hf://datasets/org/hub", run_date="2026-11-25", api=object())


def test_the_hub_states_a_build_only_when_the_release_names_it_consistently() -> None:
    from health_data_registry.hub import HubError, release_build

    ref = {"build_id": "build-" + "a" * 64, "manifest": "build.json", "sha256": "b" * 64}
    rel = {"build": ref, "files": {"build.json": {"sha256": "b" * 64}}}
    assert release_build(rel, {"build": ref}) == (ref["build_id"], ref["sha256"])
    assert release_build({"build": None}, {"build": None}) == (None, None)  # a release before build manifests
    assert release_build({}, {}) == (None, None)
    for rel_bad, sm_bad in (
        (rel, {"build": "build-x"}),  # not an object
        (rel, {"build": {**ref, "build_id": "../escape"}}),
        (rel, {"build": {**ref, "sha256": "nope"}}),
        (
            {**rel, "build": {**ref, "build_id": "build-" + "c" * 64}},
            {"build": ref},
        ),  # the release says otherwise
        (
            {**rel, "files": {"build.json": {"sha256": "d" * 64}}},
            {"build": ref},
        ),  # build.json listed otherwise
        ({"build": ref, "files": {}}, {"build": ref}),  # build.json not listed
    ):
        with pytest.raises(HubError, match="names its build inconsistently"):
            release_build(rel_bad, sm_bad)


FIXTURE_LAKE = Path(__file__).parent / "fixtures" / "transform"


def test_live_only_fixture_loads_are_pinned_only_when_asked() -> None:
    """CI's fixture build pins each live-only source's synthetic load (so its models are built and tested); a
    plain pin never names a live-only source."""
    from health_data_registry.transform_gen import live_only

    reg = load_registry()
    live = {ds.id for ds in live_only(reg)}
    assert "who_gho_hiv_incidence" in live
    assert not live & set(bm.resolve_inputs(reg, FIXTURE_LAKE))
    pinned = bm.resolve_inputs(reg, FIXTURE_LAKE, live_only_fixtures=True)
    assert live <= set(pinned)
    for ds_id in live:
        assert pinned[ds_id]["records"] is not None, ds_id


def test_a_live_only_load_that_is_not_synthetic_is_refused(tmp_path: Path) -> None:
    """A restricted source is never stored (ADR 0009), so a lake load of one that isn't a synthetic fixture is
    refused rather than pinned."""
    import shutil

    reg = load_registry()
    lake = tmp_path / "lake"
    for part in ("datasets", "raw_records"):
        shutil.copytree(FIXTURE_LAKE / part / "who_gho_hiv_incidence", lake / part / "who_gho_hiv_incidence")
    found = latest_snapshot(lake, "who_gho_hiv_incidence")
    assert found is not None
    path = next((lake / "datasets" / "who_gho_hiv_incidence").glob("run_date=*/*/manifest.json"))
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["licence"] = "WHO-dataset-terms"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(bm.BuildManifestError, match="never stored"):
        bm.resolve_inputs(reg, lake, live_only_fixtures=True)
    assert "who_gho_hiv_incidence" not in bm.resolve_inputs(reg, lake)


def _live_only_lake(tmp_path: Path) -> tuple[Path, str, list[str]]:
    """A lake holding CI's synthetic fixture load of one live-only source; its id and its raw fields."""
    import shutil

    from health_data_registry.live import compiled_models

    ds_id = "who_gho_hiv_incidence"
    lake = tmp_path / "lake"
    for part in ("datasets", "raw_records"):
        shutil.copytree(FIXTURE_LAKE / part / ds_id, lake / part / ds_id)
    return lake, ds_id, list(compiled_models()[ds_id]["raw_fields"])


def _make_real(lake: Path, ds_id: str) -> Path:
    """Rewrite the load's manifest as a real WHO read's would read (its licence), so it is no longer synthetic."""
    path = next((lake / "datasets" / ds_id).glob("run_date=*/*/manifest.json"))
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["licence"] = "WHO-dataset-terms"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_dbt_reads_a_live_only_source_only_from_a_synthetic_fixture_without_a_pin(tmp_path: Path) -> None:
    """The plugin checks the load it reads, not only `pin-build`: a quick unpinned run over a lake that holds a
    real load of a restricted source fails rather than reading it (ADR 0009, hard rule 10)."""
    import duckdb
    from dbt.adapters.duckdb.utils import SourceConfig

    lake, ds_id, fields = _live_only_lake(tmp_path)
    sql, warning = dbt_raw.load_sql(lake, ds_id, fields, live_only=True)
    assert warning is None and duckdb.connect().execute(sql).fetchall()  # the synthetic fixture is read
    _make_real(lake, ds_id)
    with pytest.raises(dbt_raw.LiveOnlyLoadRefused, match="not a synthetic fixture"):
        dbt_raw.load_sql(lake, ds_id, fields, live_only=True)
    plugin = dbt_raw.Plugin(name="hdr_raw", plugin_config={"lake": str(lake)})
    plugin.configure_connection(duckdb.connect())
    meta: dict[str, Any] = {"source_fields": fields, "live_only": True}
    config = SourceConfig(name="raw", identifier=ds_id, schema="raw", database=None, meta=meta, tags=[])
    with pytest.raises(dbt_raw.LiveOnlyLoadRefused, match="not a synthetic fixture"):
        plugin.load(config)  # the plugin reads meta.live_only from the generated raw source
    # A stored source's load is not held to the fixture markers.
    assert dbt_raw.load_sql(lake, ds_id, fields, live_only=False)[1] is None
    # A raw source whose mark is lost, misspelled or not a boolean fails closed rather than reading as stored.
    for bad in ({"source_fields": fields}, {"source_fields": fields, "liveonly": True},
                {"source_fields": fields, "live_only": "false"}, {"source_fields": fields, "live_only": None}):  # fmt: skip
        config = SourceConfig(name="raw", identifier=ds_id, schema="raw", database=None, meta=bad, tags=[])
        with pytest.raises(dbt_raw.LiveOnlyLoadRefused, match="read live only"):
            plugin.load(config)


def test_dbt_refuses_a_pinned_live_only_load_that_is_no_longer_synthetic(tmp_path: Path) -> None:
    """The pin was checked when it was made; the read checks the load again, so a manifest changed (or lost)
    between `pin-build` and dbt still stops the build."""
    import duckdb

    lake, ds_id, fields = _live_only_lake(tmp_path)
    inputs = bm.resolve_inputs(load_registry(), lake, live_only_fixtures=True)
    copies = tmp_path / "copies"
    copies.mkdir()
    sql, warning = dbt_raw.pinned_sql(lake, ds_id, fields, inputs, copies=copies, live_only=True)
    assert warning is None and duckdb.connect().execute(sql).fetchall()
    path = _make_real(lake, ds_id)
    with pytest.raises(dbt_raw.LiveOnlyLoadRefused, match="not a synthetic fixture"):
        dbt_raw.pinned_sql(lake, ds_id, fields, inputs, copies=copies, live_only=True)
    path.unlink()
    with pytest.raises(dbt_raw.LiveOnlyLoadRefused, match="can't be read"):
        dbt_raw.pinned_sql(lake, ds_id, fields, inputs, copies=copies, live_only=True)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("licence", "WHO-dataset-terms"),
        ("contract_version", "1.0.0"),
        ("semantic_version", "1.0.0"),
        ("source_urls", ["https://ghoapi.azureedge.net/api/MDG_0000000020"]),
        ("source_urls", ["https://example.invalid/a", "https://ghoapi.azureedge.net/api/x"]),
        ("source_urls", []),
    ],
)
def test_one_synthetic_marker_alone_is_not_a_synthetic_fixture(field: str, value: Any) -> None:
    """A licence id of 'synthetic' is free text a real load's manifest could carry, so every marker must agree."""
    found = latest_snapshot(FIXTURE_LAKE, "who_gho_hiv_incidence")
    assert found is not None
    m = found[1]
    assert isinstance(m, Manifest) and bm.is_synthetic_fixture(m)
    assert not bm.is_synthetic_fixture(replace(m, **{field: value}))


@pytest.mark.parametrize("damage", ["edited", "linked", "missing"])
def test_a_raw_file_that_no_longer_matches_its_snapshot_fails_the_pin(
    toy: tuple[Registry, Path], tmp_path: Path, damage: str
) -> None:
    """pin-build re-hashes every raw file a snapshot cites (#538): an edited, linked or missing one fails the pin in
    plain words naming the source and the next step, and the gate, which pins again, holds the build."""
    reg, lake = toy
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    (sha,) = found[1].raw_sha256
    raw = lake / "raw" / sha
    if damage == "edited":
        raw.chmod(0o644)
        raw.write_bytes(raw.read_bytes() + b"x")
    elif damage == "linked":
        copy = tmp_path / "copy"
        copy.write_bytes(raw.read_bytes())
        raw.unlink()
        raw.symlink_to(copy)
    else:
        raw.unlink()
    words = {"edited": "no longer holds the bytes", "linked": "is a link", "missing": "is missing"}[damage]
    with pytest.raises(
        bm.BuildManifestError, match=f"toy_cases: snapshot .* can't be built, because .*{words}"
    ):
        pin_toy_build(reg, lake)


def test_the_synthetic_fixture_lake_pins_without_raw_files() -> None:
    """CI's fixture lake holds no raw/ (nothing was fetched), and every load in it is a synthetic fixture."""
    assert not (FIXTURE_LAKE / "raw").exists()
    pinned = bm.resolve_inputs(load_registry(), FIXTURE_LAKE, live_only_fixtures=True)
    assert any(entry["raw_sha256"] for entry in pinned.values())


def test_the_output_digest_is_equal_for_equal_data_whatever_the_row_order(tmp_path: Path) -> None:
    """The digest covers every table's rows, not their order; NULL and the text 'NULL' differ; views are left out
    (#538, #271)."""
    import duckdb

    def built(name: str, rows: str) -> Path:
        db = tmp_path / f"{name}.duckdb"
        with duckdb.connect(str(db)) as con:
            con.execute("CREATE SCHEMA marts")
            con.execute(f"CREATE TABLE marts.fct AS SELECT * FROM (VALUES {rows}) v(n, s)")
            con.execute("CREATE VIEW v AS SELECT 1 AS one")
        return db

    run = {"build_id": "build-" + "e" * 64, "invocation_id": "inv-1"}
    a = bm.output_digest(built("a", "(1, 'x'), (2, NULL)"), **run)
    b = bm.output_digest(built("b", "(2, NULL), (1, 'x')"), **run)
    c = bm.output_digest(built("c", "(1, 'x'), (2, 'NULL')"), **run)
    assert a == b and a["sha256"] != c["sha256"]
    assert list(a["tables"]) == ["marts.fct"] and a["tables"]["marts.fct"]["rows"] == 2
    path = tmp_path / bm.OUTPUTS_FILE
    assert bm.write_outputs(path, a) == a["sha256"] and bm.read_outputs(path) == a
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["tables"]["marts.fct"]["rows"] = (
        3  # edited after it was written: its overall sha256 no longer matches
    )
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(bm.BuildManifestError, match="not a digest of the build's tables"):
        bm.read_outputs(path)
    with pytest.raises(bm.BuildManifestError, match="is missing"):
        bm.output_digest(tmp_path / "none.duckdb", **run)


def test_the_digest_reads_whole_rows_and_column_types_and_refuses_an_empty_database(tmp_path: Path) -> None:
    """A column named t (the old row alias) no longer hides the rest of the row; INTEGER and BIGINT differ; a
    database with no tables is not a build's (#1091's review)."""
    import duckdb

    run = {"build_id": "build-" + "e" * 64, "invocation_id": "inv-1"}

    def built(name: str, sql: str) -> Path:
        db = tmp_path / f"{name}.duckdb"
        with duckdb.connect(str(db)) as con:
            if sql:
                con.execute(sql)
        return db

    one = bm.output_digest(built("one", "CREATE TABLE a AS SELECT 1 AS t, 5 AS n"), **run)
    two = bm.output_digest(built("two", "CREATE TABLE a AS SELECT 1 AS t, 999 AS n"), **run)
    assert one["sha256"] != two["sha256"]
    narrow = bm.output_digest(built("int", "CREATE TABLE a AS SELECT 1::INTEGER AS n"), **run)
    wide = bm.output_digest(built("big", "CREATE TABLE a AS SELECT 1::BIGINT AS n"), **run)
    assert narrow["tables"]["main.a"]["sha256"] == wide["tables"]["main.a"]["sha256"]
    assert narrow["sha256"] != wide["sha256"]
    with pytest.raises(bm.BuildManifestError, match="holds no tables"):
        bm.output_digest(built("empty", ""), **run)
    with pytest.raises(bm.BuildManifestError, match="has a column named"):
        bm.output_digest(built("alias", 'CREATE TABLE a AS SELECT 1 AS "__hdr_digest_row__"'), **run)


def test_downgraded_checks_are_pinned_and_so_part_of_the_build_id(
    toy: tuple[Registry, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, lake = toy
    monkeypatch.delenv(bm.QUALIFY_ENV, raising=False)
    plain = pin_toy_build(reg, lake)
    monkeypatch.setenv(bm.QUALIFY_ENV, "1")
    qualified = pin_toy_build(reg, lake)
    assert qualified["vars"][bm.QUALIFY_ENV] is True and bm.QUALIFY_ENV not in plain["vars"]
    assert bm.build_id_of(qualified) != bm.build_id_of(plain)


@pytest.mark.parametrize("value", ["0", "false", "yes"])
def test_the_qualify_setting_takes_only_1_or_true(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(bm.QUALIFY_ENV, value)
    with pytest.raises(bm.BuildManifestError, match="set it to 1 or true, or leave it unset"):
        bm.checks_qualify()
