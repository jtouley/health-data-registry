"""Per-source release: each source's dbt build is scoped and judged on its own, the release publishes every source
that passed, and a source that failed keeps its last served copy, marked with why. Synthetic data only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import publish
from health_data_registry import release_gate as rg
from health_data_registry.hub import Hub, carried_notes
from health_data_registry.publish import PublishCheckFailed, export_public, sha256_file
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import RECORDS, raw_fetch
from tests.test_publish import write_hub_registry

RUN1, RUN2 = "2026-11-25", "2026-12-02"
P = "health_data_registry"

# ------------------------------------------------------------------------------------------- the scoped build


def manifest() -> dict[str, Any]:
    """Two raw sources, a shared reference model, a queue reading one source and one reading both."""
    src = {f"source.{P}.raw.{s}": {"source_name": "raw", "name": s} for s in ("a", "b")}
    src[f"source.{P}.control_plane.decisions"] = {"source_name": "control_plane", "name": "decisions"}
    nodes = {
        f"model.{P}.ref_calendar": {"name": "ref_calendar", "resource_type": "model"},
        f"model.{P}.ref_decisions": {"name": "ref_decisions", "resource_type": "model"},
        f"model.{P}.stg_a": {"name": "stg_a", "resource_type": "model"},
        f"model.{P}.int_a": {"name": "int_a", "resource_type": "model"},
        f"model.{P}.flag_a": {"name": "flag_a", "resource_type": "model"},
        f"model.{P}.stg_b": {"name": "stg_b", "resource_type": "model"},
        f"model.{P}.flag_both": {"name": "flag_both", "resource_type": "model"},
        f"test.{P}.a_rows_raw_to_staging.1": {"name": "a_rows_raw_to_staging", "resource_type": "test"},
        f"test.{P}.b_has_rows.2": {"name": "b_has_rows", "resource_type": "test"},
    }
    unit = {f"unit_test.{P}.int_a.u": {"name": "u", "resource_type": "unit_test"}}
    parents = {
        f"model.{P}.ref_calendar": [],
        f"model.{P}.ref_decisions": [f"source.{P}.control_plane.decisions"],
        f"model.{P}.stg_a": [f"source.{P}.raw.a"],
        f"model.{P}.int_a": [f"model.{P}.stg_a", f"model.{P}.ref_calendar"],
        f"model.{P}.flag_a": [f"model.{P}.int_a"],
        f"model.{P}.stg_b": [f"source.{P}.raw.b"],
        f"model.{P}.flag_both": [f"model.{P}.int_a", f"model.{P}.stg_b"],
        f"test.{P}.a_rows_raw_to_staging.1": [f"source.{P}.raw.a", f"model.{P}.stg_a"],
        f"test.{P}.b_has_rows.2": [f"model.{P}.stg_b"],
        f"unit_test.{P}.int_a.u": [f"model.{P}.int_a"],
    }
    return {"metadata": {"invocation_id": "inv"}, "sources": src, "nodes": nodes, "unit_tests": unit,
            "parent_map": parents}  # fmt: skip


def test_a_sources_scope_is_its_own_nodes_and_the_shared_references() -> None:
    m = manifest()
    a = rg.source_scope(m, "a")
    assert rg.scope_models(m, a) == ["flag_a", "int_a", "ref_calendar", "ref_decisions", "stg_a"]
    assert f"test.{P}.a_rows_raw_to_staging.1" in a and f"unit_test.{P}.int_a.u" in a
    assert (
        f"model.{P}.flag_both" not in a and f"test.{P}.b_has_rows.2" not in a
    )  # reads two sources / another
    assert rg.scope_models(m, rg.source_scope(m, "b")) == ["ref_calendar", "ref_decisions", "stg_b"]
    assert rg.source_scope(m, "missing") == frozenset()


def _target(root: Path, sid: str, results: list[tuple[str, str]], invocation: str) -> None:
    t = root / sid
    t.mkdir(parents=True)
    m = manifest()
    m["metadata"]["invocation_id"] = invocation
    (t / "manifest.json").write_text(json.dumps(m))
    run = {"metadata": {"invocation_id": invocation, "generated_at": "2026-12-02T07:00:00Z", "dbt_version": "1"},
           "results": [{"unique_id": u, "status": s, "failures": 0 if s in ("pass", "success") else 2}
                       for u, s in results]}  # fmt: skip
    (t / "run_results.json").write_text(json.dumps(run))


A_OK = [
    (f"model.{P}.ref_calendar", "success"), (f"model.{P}.ref_decisions", "success"), (f"model.{P}.stg_a", "success"),
    (f"model.{P}.int_a", "success"), (f"model.{P}.flag_a", "success"),
    (f"test.{P}.a_rows_raw_to_staging.1", "pass"), (f"unit_test.{P}.int_a.u", "pass"),
]  # fmt: skip
B_FAIL = [
    (f"model.{P}.ref_calendar", "success"), (f"model.{P}.ref_decisions", "success"), (f"model.{P}.stg_b", "success"),
    (f"test.{P}.b_has_rows.2", "fail"),
]  # fmt: skip


@pytest.fixture
def gated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    runs = tmp_path / "runs"
    _target(runs, "a", A_OK, "inv-a")
    _target(runs, "b", B_FAIL, "inv-b")
    monkeypatch.setattr(
        rg, "expected_for",
        lambda reg, sid, names: rg.Expected(frozenset({f"stg_{sid}"}),
                                            {"a_rows_raw_to_staging" if sid == "a" else "b_has_rows": "error"}),
    )  # fmt: skip
    monkeypatch.setattr(
        rg, "build_inputs", lambda reg, lake, commit, only=None: {"only": only, "commit": commit}
    )
    return runs


def test_one_sources_hold_never_holds_another(gated: Path, tmp_path: Path) -> None:
    ops, verdicts = tmp_path / "ops", tmp_path / "verdicts.json"
    ok, message = rg.run_sources(gated, ops, ["a", "b"], registry=None, lake=tmp_path, commit="c" * 40,
                                 run_date=RUN2, verdicts=verdicts)  # fmt: skip
    assert ok, message
    v = json.loads(verdicts.read_text())
    assert v["a"]["passed"] is True and v["b"]["passed"] is False and "b_has_rows" in v["b"]["reason"]
    assert v["a"]["build_id"] != v["b"]["build_id"]
    log = [json.loads(line) for line in (ops / rg.SERVING_LOG).read_text().splitlines()]
    assert [(r["source"], r["action"]) for r in log] == [("a", "pass"), ("b", "hold")]
    # flag_both reads two sources: not built in either source's job, and never held against one.
    assert "flag_both" not in message


def test_the_release_is_served_with_each_sources_build(gated: Path, tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    rg.run_sources(gated, ops, ["a", "b"], registry=None, lake=tmp_path, commit="c" * 40, run_date=RUN2)
    ok, message = rg.run_sources(gated, ops, ["a"], registry=None, lake=tmp_path, commit="c" * 40,
                                 confirm_ref=f"release-{RUN2}")  # fmt: skip
    assert ok, message
    serving = rg.serving(ops)
    assert serving and serving["release_ref"] == f"release-{RUN2}" and set(serving["builds"]) == {"a"}
    # b held: it can't be confirmed.
    bad, why = rg.run_sources(gated, ops, ["b"], registry=None, lake=tmp_path, commit="c" * 40,
                              confirm_ref=f"release-{RUN2}")  # fmt: skip
    assert not bad and "did not pass" in why


def test_a_missing_run_record_holds_only_its_source(gated: Path, tmp_path: Path) -> None:
    ok, message = rg.run_sources(gated, tmp_path / "ops", ["a", "c"], registry=None, lake=tmp_path,
                                 commit="c" * 40, run_date=RUN2, verdicts=tmp_path / "v.json")  # fmt: skip
    v = json.loads((tmp_path / "v.json").read_text())
    assert ok and v["a"]["passed"] and not v["c"]["passed"]


def test_the_cli_prints_a_sources_selection(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from health_data_registry import cli

    t = tmp_path / "target"
    t.mkdir()
    (t / "manifest.json").write_text(json.dumps(manifest()))
    assert cli.main(["gate", "--scope-of", "a", "--target", str(t)]) == 0
    assert capsys.readouterr().out.split() == ["flag_a", "int_a", "ref_calendar", "ref_decisions", "stg_a"]
    assert cli.main(["gate", "--scope-of", "zzz", "--target", str(t)]) == 1


# ------------------------------------------------------------------------------------------- carry forward


def two_sources(root: Path) -> Registry:
    write_hub_registry(root)
    for d, suffix in (("catalog", ".yaml"), ("contracts", ".odcs.yaml"), ("semantic", ".yaml")):
        text = (root / d / f"toy_cases{suffix}").read_text()
        (root / d / f"toy_two{suffix}").write_text(text.replace("toy_cases", "toy_two"))
    return load_registry(root)


def lake_with(lake: Path, reg: Registry, tmp: Path, ids: list[str]) -> Path:
    lake.mkdir(parents=True, exist_ok=True)
    f = tmp / "page.ndjson"
    write_ndjson(f, RECORDS)
    for sid in ids:
        build_snapshot(
            lake, reg.get(sid), [raw_fetch(f"https://data.cdc.gov/resource/{sid}.json", RECORDS)], [f]
        )
    return lake


@pytest.fixture
def served(tmp_path: Path) -> tuple[Registry, Path]:
    """Release 1, served: both sources fresh."""
    reg = two_sources(tmp_path / "reg")
    lake = lake_with(tmp_path / "lake1", reg, tmp_path, ["toy_cases", "toy_two"])
    out = tmp_path / "served"
    export_public(reg, lake, str(out), run_date=RUN1)
    return reg, out


def hubs(tmp_path: Path) -> Any:
    return lambda url: Hub(url=url, cache=tmp_path / "cache")


FAILED = {
    "toy_two": {"status": "failed", "kind": "data_rule", "reason": "the check x failed", "not_before": None}
}


def test_a_failed_source_keeps_its_last_served_copy_and_the_others_publish(
    tmp_path: Path, served: tuple[Registry, Path]
) -> None:
    reg, old = served
    lake = lake_with(tmp_path / "lake2", reg, tmp_path, ["toy_cases"])  # toy_two failed today: no snapshot
    out = tmp_path / "release2"
    rel = export_public(reg, lake, str(out), run_date=RUN2, carry=FAILED, carry_from=str(old),
                        hub_factory=hubs(tmp_path))  # fmt: skip
    assert sorted(rel.hosted) == ["toy_cases", "toy_two"] and "toy_two" in rel.carried
    m = json.loads((out / "manifest.json").read_text())
    before = json.loads((old / "manifest.json").read_text())
    two = m["sources"]["toy_two"]
    stamp = two[publish.CARRY_KEY]
    assert (
        stamp["note"].startswith("last good from ")
        and "today's refresh failed: the check x failed" in stamp["note"]
    )
    assert stamp["from_release"] == f"release-{RUN1}" and stamp["kind"] == "data_rule"
    # Byte for byte the served copy, with its own snapshot.
    for name, meta in two["files"].items():
        assert (
            sha256_file(out / "toy_two" / name)
            == meta["sha256"]
            == before["sources"]["toy_two"]["files"][name]["sha256"]
        )
    assert two["snapshot"] == before["sources"]["toy_two"]["snapshot"]
    # The other source is this run's.
    from health_data_registry.store import latest_snapshot

    snap_dir, _snap = latest_snapshot(lake, "toy_cases") or (tmp_path, None)
    assert sha256_file(out / "toy_cases" / "data" / "toy_cases.parquet") == sha256_file(
        snap_dir / "data.parquet"
    )
    assert publish.CARRY_KEY not in m["sources"]["toy_cases"]
    # Every answer from the carried source says so.
    assert carried_notes(two) == [stamp["note"]]
    assert any("toy_two" in line and "last good" in line for line in rel.summary())


def test_the_hub_read_path_carries_the_note_into_answers(
    tmp_path: Path, served: tuple[Registry, Path]
) -> None:
    reg, old = served
    lake = lake_with(tmp_path / "lake2", reg, tmp_path, ["toy_cases"])
    out = tmp_path / "release2"
    export_public(
        reg, lake, str(out), run_date=RUN2, carry=FAILED, carry_from=str(old), hub_factory=hubs(tmp_path)
    )
    _path, m = Hub(url=str(out), cache=tmp_path / "c2").snapshot(reg.get("toy_two"))
    assert any("today's refresh failed" in n for n in m.notes)


def test_a_source_kept_unchanged_keeps_its_served_manifest(
    tmp_path: Path, served: tuple[Registry, Path]
) -> None:
    reg, old = served
    lake = lake_with(tmp_path / "lake2", reg, tmp_path, ["toy_cases"])
    out = tmp_path / "release2"
    export_public(reg, lake, str(out), run_date=RUN2, carry={"toy_two": {"status": "unchanged"}},
                  carry_from=str(old), hub_factory=hubs(tmp_path))  # fmt: skip
    two = json.loads((out / "manifest.json").read_text())["sources"]["toy_two"]
    assert publish.CARRY_KEY not in two and two["hosted"] and two["run_date"] == RUN2


def test_with_no_served_copy_a_failed_source_is_listed_with_why(tmp_path: Path) -> None:
    reg = two_sources(tmp_path / "reg")
    lake = lake_with(tmp_path / "lake", reg, tmp_path, ["toy_cases"])
    out = tmp_path / "rel"
    rel = export_public(reg, lake, str(out), run_date=RUN2, carry=FAILED)
    two = json.loads((out / "manifest.json").read_text())["sources"]["toy_two"]
    assert not two["hosted"] and "today's refresh failed" in two[publish.CARRY_KEY]["note"]
    assert not list((out / "toy_two").rglob("*.parquet")) and "toy_two" in rel.listed
    assert "no earlier copy was published" in (out / "toy_two" / "README.md").read_text()


def test_a_served_release_that_cant_be_read_stops_the_export(tmp_path: Path) -> None:
    reg = two_sources(tmp_path / "reg")
    lake = lake_with(tmp_path / "lake", reg, tmp_path, ["toy_cases"])
    with pytest.raises(PublishCheckFailed, match="can't be read"):
        export_public(reg, lake, str(tmp_path / "rel"), run_date=RUN2, carry=FAILED,
                      carry_from=str(tmp_path / "nowhere"), hub_factory=hubs(tmp_path))  # fmt: skip


def test_a_tampered_served_file_is_never_carried(tmp_path: Path, served: tuple[Registry, Path]) -> None:
    reg, old = served
    data = old / "toy_two" / "data" / "toy_two.parquet"
    data.write_bytes(data.read_bytes() + b"x")
    lake = lake_with(tmp_path / "lake2", reg, tmp_path, ["toy_cases"])
    with pytest.raises(PublishCheckFailed, match="sha256"):
        export_public(reg, lake, str(tmp_path / "rel"), run_date=RUN2, carry=FAILED, carry_from=str(old),
                      hub_factory=hubs(tmp_path))  # fmt: skip


def test_the_carry_list_names_only_catalogued_sources(tmp_path: Path, served: tuple[Registry, Path]) -> None:
    reg, _old = served
    lake = lake_with(tmp_path / "lake2", reg, tmp_path, ["toy_cases", "toy_two"])
    with pytest.raises(PublishCheckFailed, match="doesn't"):
        export_public(reg, lake, str(tmp_path / "rel"), run_date=RUN2, carry={"zzz": {"status": "failed"}})
