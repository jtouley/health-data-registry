"""The release gate passes a build only when every node built and every error-severity test passed, and records a
release as served only after its upload is confirmed with the exact tag export-public created."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import cli
from health_data_registry import release_gate as rg
from health_data_registry.build_manifest import build_id_of
from tests.release_gate_helpers import GOOD, TOY, edit_json, target

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
T1 = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)


def test_an_empty_run_with_an_empty_manifest_is_not_servable(tmp_path: Path) -> None:
    """Outside review #8: zero failures in a run that ran nothing must never be servable."""
    t = tmp_path / "empty"
    t.mkdir()
    (t / "run_results.json").write_text(json.dumps({"results": []}))
    (t / "manifest.json").write_text(json.dumps({}))
    build = rg.read_build(t)
    assert not build.servable
    assert "dbt's run record lists nothing built or tested" in build.reason()
    assert not rg.read_build(t, expected=TOY).servable


def test_every_test_the_contracts_expect_must_run(tmp_path: Path) -> None:
    assert rg.read_build(target(tmp_path, GOOD), expected=TOY).servable
    missing = rg.read_build(target(tmp_path, GOOD[:2] + GOOD[3:], invocation="no-fill"), expected=TOY)
    # A test with no result was never evaluated (#222): it holds the release, apart from a rule error.
    assert (
        not missing.servable
        and missing.rule_errors == []
        and missing.not_evaluated
        == [
            {
                "test": "fill_a",
                "type": "test",
                "error": "expected by the contracts, no result",
                "reason": "no_result",
            }
        ]
    )
    # The label comes from the structured reason, never the error text, so rewording the text moves nothing.
    reworded = replace(missing, not_evaluated=[{**missing.not_evaluated[0], "error": "x"}])
    assert reworded.reason() == missing.reason()
    assert missing.reason() == ("1 check(s) the contracts expect have no result (fill_a)")
    no_model = rg.read_build(target(tmp_path, GOOD[1:], invocation="no-model"), expected=TOY)
    assert no_model.model_errors == [
        {"model": "stg_a", "type": "model", "error": "expected by the contracts, not built"}
    ]
    # An error-severity rule that came back as a warning (its test's severity was changed) is a failure.
    downgraded = rg.read_build(
        target(tmp_path, [GOOD[0], ("test.p.codes_a.1", "warn", "warn"), *GOOD[2:]], invocation="down"),
        expected=TOY,
    )
    assert [f["test"] for f in downgraded.data_failures] == ["codes_a"] and downgraded.servable


def test_results_are_matched_by_name_never_by_position(tmp_path: Path) -> None:
    """dbt may list results in any order; the verdict and the build are the same whatever the order."""
    inputs = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    forward = rg.read_build(
        target(tmp_path, GOOD, invocation="fw", pinned=inputs), expected=TOY, inputs=inputs
    )
    backward = rg.read_build(
        target(tmp_path, GOOD[::-1], invocation="bw", pinned=inputs), expected=TOY, inputs=inputs
    )
    assert forward.servable and backward.servable and forward.build_id == backward.build_id
    held = [GOOD[0], ("test.p.codes_a.1", "fail", "error"), *GOOD[2:]]
    a = rg.read_build(target(tmp_path, held, invocation="h1"), expected=TOY)
    b = rg.read_build(target(tmp_path, held[::-1], invocation="h2"), expected=TOY)
    assert a.reason() == b.reason() == "1 error-severity check(s) failed (codes_a)"


def test_not_evaluated_and_metric_errors_block_under_their_own_labels(tmp_path: Path) -> None:
    """A value rule over an all-empty column is not evaluated: never a pass, never a data failure, and it blocks;
    a rule that could not run is a metric error, labelled apart."""
    t = target(tmp_path, [GOOD[0], ("test.p.codes_a.1", "error", "error"), *GOOD[2:]])
    run = json.loads((t / "run_results.json").read_text())
    run["results"][1]["message"] = (
        "Database Error in test codes_a\n  Invalid Input Error: Not evaluated: no row has a value in this column, "
        "so there was nothing to check."
    )
    (t / "run_results.json").write_text(json.dumps(run))
    unjudged = rg.read_build(t, expected=TOY)
    assert not unjudged.servable and not unjudged.data_failures and not unjudged.rule_errors
    assert [n["test"] for n in unjudged.not_evaluated] == ["codes_a"]
    assert unjudged.reason() == "1 check(s) could not be judged, having no values to check (codes_a)"
    broken = rg.read_build(
        target(tmp_path, [GOOD[0], ("test.p.codes_a.1", "error", "error"), *GOOD[2:]], invocation="broken"),
        expected=TOY,
    )
    assert not broken.servable and not broken.not_evaluated and not broken.data_failures
    assert broken.reason() == "1 check(s) could not run"


NOTHING_TO_JUDGE = (
    "Database Error in test {}\n  Invalid Input Error: Not evaluated: no row has a value in this column, so there "
    "was nothing to check."
)


def _not_evaluated(tmp_path: Path, results: list[tuple[str, str, Any]], index: int, invocation: str) -> Path:
    t = target(tmp_path, results, invocation=invocation)
    run = json.loads((t / "run_results.json").read_text())
    run["results"][index]["message"] = NOTHING_TO_JUDGE.format(results[index][0].split(".")[2])
    (t / "run_results.json").write_text(json.dumps(run))
    return t


def test_a_warn_rule_not_evaluated_warns_as_on_the_read_path(tmp_path: Path) -> None:
    """QualityReport.blocking holds a not-evaluated rule only when it is error-severity; the gate agrees, and
    takes the severity from the contracts, so a run that downgraded an error rule's config still holds."""
    warn = rg.read_build(
        _not_evaluated(tmp_path, [*GOOD[:2], ("test.p.fill_a.2", "error", "warn"), GOOD[3]], 2, "w"),
        expected=TOY,
    )
    assert warn.servable and not warn.not_evaluated and [w["test"] for w in warn.warnings] == ["fill_a"]
    downgraded = rg.read_build(
        _not_evaluated(tmp_path, [GOOD[0], ("test.p.codes_a.1", "error", "warn"), *GOOD[2:]], 1, "d"),
        expected=TOY,
    )
    assert not downgraded.servable and [n["test"] for n in downgraded.not_evaluated] == ["codes_a"]


def test_the_run_record_and_manifest_must_be_from_one_run(tmp_path: Path) -> None:

    mixed = rg.read_build(target(tmp_path, GOOD, manifest_invocation="inv-other"))
    assert not mixed.servable
    assert "dbt's run record and its manifest come from different runs" in mixed.reason()


def test_confirm_promotes_only_the_judged_run_and_its_release(tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    inputs = {
        "code": {"commit": "c1"},
        "inputs": {"a": {"snapshot_id": "s1"}},
        "engines": {"dbt-core": "1.12.7"},
    }
    build = rg.read_build(target(tmp_path, GOOD, pinned=inputs), inputs=inputs)
    assert build.servable
    rg.decide(ops, build, now=T0, run_date="2026-11-25")
    with pytest.raises(ValueError, match="is not a release of run date 2026-11-25"):
        rg.confirm(ops, build, "release-2026-11-24")
    rerun = rg.read_build(target(tmp_path, GOOD, invocation="inv-9", pinned=inputs), inputs=inputs)
    assert rerun.build_id == build.build_id  # same inputs, same id; but a different dbt run
    with pytest.raises(ValueError, match="only the run that was judged can be served"):
        rg.confirm(ops, rerun, "release-2026-11-25")
    assert rg.confirm(ops, build, "release-2026-11-25.2", now=T1)["release_ref"] == "release-2026-11-25.2"


def test_a_run_that_is_not_the_pinned_build_is_held(tmp_path: Path) -> None:
    """The run record must come from the dbt the build pinned, with no dbt vars the pin doesn't record."""
    pinned = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    assert rg.read_build(target(tmp_path, GOOD, pinned=pinned), expected=TOY, inputs=pinned).servable
    older = {**pinned, "engines": {"dbt-core": "1.11.0"}}
    other = rg.read_build(target(tmp_path, GOOD, invocation="o", pinned=older), inputs=older)
    assert other.reason() == "dbt 1.12.7 made the run record, but the build pinned dbt-core 1.11.0"
    given = rg.read_build(
        target(
            tmp_path,
            GOOD,
            invocation="vars",
            pinned=pinned,
            args={"vars": {"near_zero_ytd_max": 5}, "threads": 8},
        ),
        inputs=pinned,
    )
    assert not given.servable and "dbt vars on its command line" in given.reason() and given.threads == 8
    told = rg.read_build(
        target(tmp_path, GOOD, invocation="told", pinned=pinned), inputs=pinned, problems=["the pin differs"]
    )
    assert told.reason() == "the pin differs" and not told.servable


def test_a_run_with_live_only_models_is_held_however_they_were_turned_on(tmp_path: Path) -> None:
    """A lake build never has a live-only source's models (ADR 0009). The var may be set where the gate can't see it
    (transform/dbt_project.yml, before the pin), so the gate also reads the run's own manifest for their tag."""
    from health_data_registry import transform_gen as tg

    assert (rg.LIVE_TAG, rg.LIVE_VAR) == (tg.LIVE_TAG, tg.LIVE_VAR)
    pinned = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    t = target(tmp_path, GOOD, pinned=pinned)
    doc = json.loads((t / "manifest.json").read_text())
    doc["nodes"]["model.p.fct_who"] = {
        "name": "fct_who",
        "resource_type": "model",
        "config": {"tags": ["live_only"]},
    }
    (t / "manifest.json").write_text(json.dumps(doc))
    held = rg.read_build(t, expected=TOY, inputs=pinned)
    assert not held.servable and "sources read live and never stored (fct_who)" in held.reason()
    on = {**pinned, "vars": {"live_only_models": True}}
    by_var = rg.read_build(target(tmp_path, GOOD, invocation="var", pinned=on), expected=TOY, inputs=on)
    assert not by_var.servable and "pins the dbt var live_only_models on" in by_var.reason()
    off = {**pinned, "vars": {"live_only_models": False}}
    assert rg.read_build(
        target(tmp_path, GOOD, invocation="off", pinned=off), expected=TOY, inputs=off
    ).servable


def test_a_run_that_did_not_read_the_pin_is_held(tmp_path: Path) -> None:
    """dbt writes the pin's build id into its run record (metadata.env); a run record with none, or another, may
    have read LATEST instead of the pin, and is held."""
    pinned = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    unpinned = rg.read_build(target(tmp_path, GOOD, invocation="none"), expected=TOY, inputs=pinned)
    assert not unpinned.servable
    assert unpinned.reason().startswith("dbt's run record names build (none), not the pinned build-")
    elsewhere = {**pinned, "code": {"commit": "c2"}}
    other = rg.read_build(target(tmp_path, GOOD, invocation="other", pinned=elsewhere), inputs=pinned)
    assert f"names build {build_id_of(elsewhere)}, not the pinned {build_id_of(pinned)}" in other.reason()


@pytest.mark.parametrize(
    ("args", "flag"),
    [
        ({"empty": True}, "--empty"),
        ({"sample": "3 days"}, "--sample"),
        ({"select": ["stg_a"]}, "--select"),
        ({"exclude": ["resource_type:unit_test"]}, "--exclude"),
        ({"selector": "nightly"}, "--selector"),
        ({"resource_types": ["model"]}, "--resource-types"),
        ({"exclude_resource_types": ["unit_test"]}, "--exclude-resource-types"),
        ({"defer": True, "state": "prod-target"}, "--defer, --state"),
        ({"favor_state": True}, "--favor-state"),
        ({"defer_state": "x"}, "--defer-state"),
    ],
)
def test_a_run_narrowed_on_its_command_line_is_held(tmp_path: Path, args: dict[str, Any], flag: str) -> None:
    """--empty, --sample, a selection or deferral would let a run pass without building and testing every
    pinned row, so the verdict in the build manifest would vouch for checks that never saw the data."""
    pinned = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    build = rg.read_build(target(tmp_path, GOOD, pinned=pinned, args=args), expected=TOY, inputs=pinned)
    assert not build.servable
    assert f"the run was narrowed on its command line ({flag})" in build.reason()


def test_a_run_that_is_not_dbt_build_is_held(tmp_path: Path) -> None:
    pinned = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    t = target(tmp_path, GOOD, pinned=pinned, args={"which": "test"})
    assert "the run was `dbt test`, not `dbt build`" in rg.read_build(t, inputs=pinned).reason()
    bare = target(tmp_path, GOOD, invocation="bare", pinned=pinned)
    run = json.loads((bare / "run_results.json").read_text())
    del run["args"]
    (bare / "run_results.json").write_text(json.dumps(run))
    assert "the run was `dbt (unknown)`, not `dbt build`" in rg.read_build(bare, inputs=pinned).reason()


def test_a_test_the_project_declares_must_have_a_result(tmp_path: Path) -> None:
    """Every test and unit test in dbt's manifest must be in the run record, not only the expected ones, so a run
    that left the unit tests out never records them as passed by omission."""
    t = target(tmp_path, GOOD, declared=("unit_test.p.other_queue.u", "test.p.extra.3"))
    build = rg.read_build(t, expected=TOY)
    assert not build.servable
    assert sorted(n["node"] for n in build.not_evaluated) == ["test.p.extra.3", "unit_test.p.other_queue.u"]
    assert build.reason() == "2 check(s) the dbt project declares have no result (other_queue, extra)"


def test_expected_nodes_are_matched_by_type_package_and_name(tmp_path: Path) -> None:
    """A model and a test that share a name, or a node of another package, never stand in for the expected one
    (outside review on #206)."""
    # The expected test fill_a has no result; a model named fill_a does, and a test of another package too.
    results = [GOOD[0], GOOD[1], ("model.p.fill_a", "success", None), ("test.pkg.fill_a.9", "warn", "warn")]
    build = rg.read_build(target(tmp_path, results), expected=TOY)
    assert [n["test"] for n in build.not_evaluated if n.get("reason") == "no_result"] == ["fill_a"]
    assert not build.servable
    # The expected model stg_a has no result; a test named stg_a does.
    shadow = [("test.p.stg_a.1", "pass", "ERROR"), *GOOD[1:]]
    build = rg.read_build(target(tmp_path, shadow, invocation="shadow"), expected=TOY)
    assert {
        "model": "stg_a",
        "type": "model",
        "error": "expected by the contracts, not built",
    } in build.model_errors


def test_the_expected_set_comes_from_the_real_contracts() -> None:
    from health_data_registry.registry import load_registry

    expected = rg.expected_from(load_registry(Path(__file__).resolve().parents[1]))
    assert {
        "stg_cdc_nndss_weekly",
        "int_cdc_nndss_weekly",
        "flag_all_dash_areas",
        "mmwr_calendar",
    } <= expected.models
    assert expected.tests["cdc_nndss_weekly_has_rows"] == "error"
    assert expected.tests["cdc_nndss_weekly_cauris_labels_present"] == "warn"


REPO = Path(__file__).resolve().parents[1]


def _lake_models() -> set[str]:
    """The dbt project's own models that no var turns off: what a plain `dbt build` of the lake builds."""
    return {
        p.stem
        for p in (REPO / "transform" / "models").rglob("*.sql")
        if "config(enabled=var(" not in p.read_text(encoding="utf-8")
    }


def test_the_expected_models_are_exactly_those_a_lake_build_has() -> None:
    """Every model the gate expects is a model of the dbt project that a plain `dbt build` leaves on, and no other:
    a singular test is not a model, and a model a var turns off is never waited for."""
    from health_data_registry.registry import load_registry

    assert rg.expected_from(load_registry(REPO)).models == _lake_models()


@pytest.fixture(scope="module")
def real_build() -> tuple[rg.Expected, list[tuple[str, str, Any]]]:
    """What the real contracts expect of a build, and a run record in which every model of the project a lake build
    has, and every expected check, succeeded."""
    from health_data_registry.registry import load_registry

    expected = rg.expected_from(load_registry(REPO))
    results: list[tuple[str, str, Any]] = [(f"model.p.{m}", "success", None) for m in sorted(_lake_models())]
    results += [(f"test.p.{t}.1", "pass", sev) for t, sev in sorted(expected.tests.items())]
    return expected, results


@pytest.mark.parametrize(
    ("missing", "held"),
    [
        (None, ""),
        ("model.p.stg_cdc_nndss_weekly", "1 model(s) failed to build"),
        ("test.p.cdc_nndss_weekly_has_rows.1", "1 check(s) the contracts expect have no result"),
    ],
)
def test_a_real_model_or_check_left_out_of_the_run_still_holds(
    tmp_path: Path,
    real_build: tuple[rg.Expected, list[tuple[str, str, Any]]],
    missing: str | None,
    held: str,
) -> None:
    """A whole lake build passes, and the same run without one real model or check of it is held."""
    expected, results = real_build
    kept = [r for r in results if r[0] != missing]
    assert len(kept) == len(results) - (missing is not None)
    build = rg.read_build(target(tmp_path, kept), expected=expected)
    assert build.servable is (missing is None)
    assert build.reason().startswith(held) and bool(held) == bool(build.reason())


@pytest.mark.parametrize(
    ("uid", "status", "held"),
    [
        ("model.p.stg_cdc_nndss_weekly", "error", "1 model(s) failed to build"),
        (
            "test.p.cdc_nndss_weekly_values_are_read.1",
            None,
            "1 check(s) the dbt project declares have no result",
        ),
    ],
)
def test_a_failed_model_or_an_unrun_review_test_still_holds(
    tmp_path: Path,
    real_build: tuple[rg.Expected, list[tuple[str, str, Any]]],
    uid: str,
    status: str | None,
    held: str,
) -> None:
    """A real model that failed holds. So does a singular test the project declares and the run never reached:
    it is not a model, and it is still a check that should have run."""
    expected, results = real_build
    if status is None:
        t = target(tmp_path, results, declared=(uid,))
    else:
        t = target(tmp_path, [(u, status if u == uid else s, sev) for u, s, sev in results])
    build = rg.read_build(t, expected=expected)
    assert not build.servable and build.reason().startswith(held)


def test_a_clean_build_passes_and_is_served_only_once_confirmed(tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    build = rg.read_build(target(tmp_path, GOOD))
    assert build.servable and build.reason() == ""
    assert (build.models_built, build.tests_passed) == (1, 2)
    assert build.warnings == [
        {
            "test": "fill_a",
            "node": "test.p.fill_a.2",
            "type": "test",
            "severity": "warn",
            "dimension": "conformity",
            "rule": None,
            "failures": 3,
        }
    ]
    assert build.build_id.startswith("build-") and len(build.build_id) == 18
    row = rg.decide(ops, build, now=T0, run_date="2026-11-25")
    assert row == {"at": "2026-11-25T12:00:00+00:00", "action": "pass", "build_id": build.build_id,
                   "serving": None, "warnings": 1, "invocation_id": "inv-1", "run_date": "2026-11-25"}  # fmt: skip
    assert rg.serving(ops) is None  # a pass is not served: nothing has been uploaded yet
    served = rg.confirm(ops, build, "release-2026-11-25.2", now=T1)
    assert served == {"at": "2026-11-25T13:00:00+00:00", "action": "serve", "release_ref": "release-2026-11-25.2",
                      "build_id": build.build_id, "previous": None, "warnings": 1}  # fmt: skip
    assert rg.serving(ops) == {"release_ref": "release-2026-11-25.2", "build_id": build.build_id,
                               "since": "2026-11-25T13:00:00+00:00"}  # fmt: skip
    (logged,) = rg.read_log(ops, rg.BUILDS)
    assert (
        logged["servable"] is True
        and logged["invocation_id"] == "inv-1"
        and logged["dbt_version"] == "1.12.7"
    )
    assert [r["action"] for r in rg.read_log(ops, rg.SERVING_LOG)] == ["pass", "serve"]
    assert not list(ops.glob(".*.tmp"))


@pytest.mark.parametrize("status", ["fail", "warn"])
def test_a_failed_data_check_is_recorded_and_never_holds(tmp_path: Path, status: str) -> None:
    """An error-severity check that failed, as `dbt test` or as the release build reports it (macros/qualify.sql)."""
    build = rg.read_build(target(tmp_path, [*GOOD, ("test.p.rows_b.2", status, "error")]))
    assert [f["test"] for f in build.data_failures] == ["rows_b"]
    assert build.servable and "rows_b" not in [w["test"] for w in build.warnings]


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (("unit_test.p.queue_b.u", "fail", None), "1 error-severity check(s) failed (queue_b)"),
        (("test.p.rule_c.4", "error", "error"), "1 check(s) could not run"),
        (("unit_test.p.queue_c.u", "runtime error", None), "1 check(s) could not run"),
        (("test.p.rule_d.5", "skipped", "error"), "1 model(s) or check(s) were skipped because something before them failed"),
        (("model.p.flag_d", "skipped", None), "1 model(s) or check(s) were skipped because something before them failed"),
        (("model.p.stg_e", "error", None), "1 model(s) failed to build"),
        (("seed.p.codes_e", "error", None), "1 model(s) failed to build"),
        (("snapshot.p.hist_e", "error", None), "1 model(s) failed to build"),
        (("operation.p.hook_e", "error", None), "1 model(s) failed to build"),
    ],
)  # fmt: skip
def test_a_blocking_build_is_held_and_the_previous_release_stays_served(
    tmp_path: Path, bad: tuple[str, str, Any], reason: str
) -> None:
    ops = tmp_path / "ops"
    first = rg.read_build(target(tmp_path, GOOD))
    rg.decide(ops, first, now=T0, run_date="2026-11-18")
    rg.confirm(ops, first, "release-2026-11-18", now=T0)
    held = rg.read_build(target(tmp_path, [*GOOD, bad], invocation="inv-2"))
    assert not held.servable and held.reason() == reason
    row = rg.decide(ops, held, now=T1)
    assert row["action"] == "hold" and row["kept"] == "release-2026-11-18" and row["reason"] == reason
    assert rg.serving(ops)["release_ref"] == "release-2026-11-18"  # type: ignore[index]
    assert [r["action"] for r in rg.read_log(ops, rg.SERVING_LOG)] == ["pass", "serve", "hold"]
    assert [b["servable"] for b in rg.read_log(ops, rg.BUILDS)] == [True, False]
    with pytest.raises(ValueError, match="did not pass the gate"):
        rg.confirm(ops, held, "release-2026-11-25")


def test_an_empty_or_partial_run_is_held(tmp_path: Path) -> None:
    empty = rg.read_build(target(tmp_path, [], invocation="empty"))
    assert not empty.servable and empty.reason() == "dbt's run record lists nothing built or tested"
    untested = rg.read_build(target(tmp_path, [("model.p.stg_a", "success", None)], invocation="untested"))
    assert not untested.servable and untested.reason() == "no test ran"
    missing = rg.read_build(
        target(tmp_path, GOOD, invocation="missing", declared=("model.p.int_b", "seed.p.s"))
    )
    assert missing.reason() == "2 model(s) failed to build"
    assert missing.model_errors == [
        {"model": "int_b", "type": "model", "error": "not built"},
        {"model": "s", "type": "seed", "error": "not built"},
    ]


def test_reasons_join_and_a_hold_before_any_serve_keeps_nothing(tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    t = target(
        tmp_path,
        [("model.p.m", "error", None), ("test.p.x.1", "error", "error"), ("test.p.y.2", "fail", "error")],
    )
    build = rg.read_build(t)
    assert (
        build.reason()
        == "1 model(s) failed to build; 1 check(s) could not run; 1 error-severity check(s) failed (y)"
    )
    assert build.model_errors == [{"model": "m", "type": "model", "error": "boom"}]
    assert build.rule_errors == [{"test": "x", "node": "test.p.x.1", "type": "test", "error": "boom"}]
    assert rg.decide(ops, build, now=T0)["kept"] is None
    assert rg.serving(ops) is None and rg.read_log(tmp_path / "nowhere", rg.BUILDS) == []


def test_confirm_takes_only_a_release_tag_of_a_build_that_passed(tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    build = rg.read_build(target(tmp_path, GOOD))
    with pytest.raises(ValueError, match="has no recorded pass"):
        rg.confirm(ops, build, "release-2026-11-25")
    rg.decide(ops, build, now=T0)  # a pass with no run date matches no tag, so it is never served
    with pytest.raises(ValueError, match="passed without a run date"):
        rg.confirm(ops, build, "release-2026-01-01")
    rg.decide(ops, build, now=T0, run_date="2026-11-25")
    for bad in ("release-2026-11-25.1", "release-2026-11-25.x", "v1", "release-26-11-25"):
        with pytest.raises(ValueError, match="is not a release tag"):
            rg.confirm(ops, build, bad)
    assert rg.serving(ops) is None
    rg.confirm(ops, build, "release-2026-11-25.12", now=T1)
    assert rg.serving(ops)["release_ref"] == "release-2026-11-25.12"  # type: ignore[index]


def test_unreadable_ops_state_holds_in_plain_words(tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    ops.mkdir()
    good = target(tmp_path, GOOD)
    (ops / rg.SERVING).write_text("{not json")
    with pytest.raises(rg.GateStateUnreadable, match="the release served now is unknown"):
        rg.serving(ops)
    passed, message = rg.run(good, ops, run_date="2026-11-25")
    assert not passed and message.startswith("The release is held:") and "Restore the file" in message
    (ops / rg.SERVING).write_text('["x"]')
    with pytest.raises(rg.GateStateUnreadable, match="does not name a release"):
        rg.serving(ops)
    (ops / rg.SERVING).unlink()
    (ops / rg.SERVING_LOG).write_text('{"action": "pass"}\n{"act')
    with pytest.raises(rg.GateStateUnreadable, match="a line may be cut short"):
        rg.read_log(ops, rg.SERVING_LOG)
    assert rg.run(good, ops)[0] is False
    (ops / rg.SERVING_LOG).write_text("[1]\n")
    with pytest.raises(rg.GateStateUnreadable, match="not a record"):
        rg.read_log(ops, rg.SERVING_LOG)
    assert not (ops / rg.BUILDS).exists()  # nothing is appended to a log the gate couldn't read
    ok, msg = rg.run_confirm(good, ops, "release-2026-11-25")
    assert not ok and msg.startswith("release-2026-11-25 was not recorded as served:")
    # A missing run record still logs its hold when SERVING is unreadable.
    (ops / rg.SERVING_LOG).unlink()
    (ops / rg.SERVING).write_text("{")
    assert rg.run(tmp_path / "none", ops)[0] is False
    assert rg.read_log(ops, rg.SERVING_LOG)[0]["kept"] is None


def test_missing_run_record_holds_and_the_cli_checks_then_confirms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """pin-build, then the gate: it re-derives the pin from the lake, judges the run, writes the build manifest and
    on a pass points builds/LATEST at it; confirm serves only that build."""
    from health_data_registry import build_manifest as bm
    from health_data_registry.registry import load_registry
    from tests.conftest import TEST_CODE, TEST_ENGINES, pin_toy_build, write_registry

    reg = load_registry(write_registry(tmp_path / "reg"))
    lake = tmp_path / "lake"
    lake.mkdir()
    pin_toy_build(reg, lake)  # writes the toy dbt project
    monkeypatch.setenv("HDR_REGISTRY", str(reg.root))
    monkeypatch.setenv("HDR_LAKE", str(lake))
    monkeypatch.setattr(rg, "expected_from", lambda registry: TOY)
    monkeypatch.setattr(bm, "code_state", lambda root, **kw: dict(TEST_CODE))
    monkeypatch.setattr(bm, "engines", lambda: dict(TEST_ENGINES))
    ops = tmp_path / "ops"
    passed, message = rg.run(tmp_path / "no-target", ops)
    assert not passed and "dbt's run record could not be read" in message and "the release is held" in message
    (row,) = rg.read_log(ops, rg.SERVING_LOG)
    assert (row["action"], row["build_id"], row["kept"]) == ("hold", None, None)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "run_results.json").write_text("[]")
    with pytest.raises(rg.GateInputMissing, match="not a dbt run record"):
        rg.read_build(bad)
    good = target(tmp_path, GOOD)
    # No pin: held, in plain words, and logged.
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops), "--run-date", "2026-11-25"]) == 1
    assert "The release is held: the build's pin" in capsys.readouterr().err
    assert rg.read_log(ops, rg.SERVING_LOG)[-1]["action"] == "hold"
    assert cli.main(["pin-build", "--id-only", "--out", str(good / bm.PIN_FILE)]) == 0
    build_id = bm.build_id_of(bm.read_pin(good / bm.PIN_FILE))
    printed = capsys.readouterr()
    assert printed.out == f"{build_id}\n" and f"Pinned {build_id}" in printed.err
    manifest_path = lake / "builds" / build_id / "build.json"
    # dbt ran without the pin's build id: it may have read LATEST, so it is held, and no build manifest is written.
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops), "--run-date", "2026-11-25"]) == 1
    assert "names build (none), not the pinned" in capsys.readouterr().err
    assert not manifest_path.exists() and bm.latest_build(lake) is None

    def ran_with_pin(t: Path) -> None:
        run = json.loads((t / "run_results.json").read_text())
        run["metadata"]["env"] = {bm.BUILD_ID_ENV: build_id}
        (t / "run_results.json").write_text(json.dumps(run))

    ran_with_pin(good)
    # No digest of the tables the build wrote: what it built is unknown, so it is held (#538).
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops), "--run-date", "2026-11-25"]) == 1
    assert "the digest of the build's tables" in capsys.readouterr().err and not manifest_path.exists()
    import duckdb

    built = tmp_path / "built.duckdb"
    with duckdb.connect(str(built)) as con:
        con.execute("CREATE TABLE fct_toy AS SELECT 1 AS n")
    assert (
        cli.main(
            ["digest-build", "--db", str(built), "--target", str(good), "--out", str(good / bm.OUTPUTS_FILE)]
        )
        == 0
    )
    assert "Digested the build's tables" in capsys.readouterr().out
    # The same inputs, run again with the pin and its digest: the earlier holds wrote nothing, so this run passes.
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops), "--run-date", "2026-11-25"]) == 0
    out = capsys.readouterr().out
    assert f"Build {build_id} passed the gate, with 1 warning(s); it is served once" in out
    manifest = bm.read_manifest(manifest_path)
    assert manifest["verdict"]["status"] == "pass" and bm.latest_build(lake) is not None
    assert manifest["outputs"] == bm.recorded_outputs(bm.read_outputs(good / bm.OUTPUTS_FILE))
    # A digest of other tables than the ones the pass recorded can't be confirmed as that build.
    other = tmp_path / "other"
    other.mkdir()
    for name in ("run_results.json", "manifest.json", bm.PIN_FILE):
        (other / name).write_bytes((good / name).read_bytes())
    with duckdb.connect(str(built)) as con:
        con.execute("INSERT INTO fct_toy VALUES (2)")
    assert (
        cli.main(
            [
                "digest-build",
                "--db",
                str(built),
                "--target",
                str(other),
                "--out",
                str(other / bm.OUTPUTS_FILE),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli.main(["gate", "--target", str(other), "--ops", str(ops), "--confirm", "release-2026-11-25"]) == 1
    )
    assert "are not the ones build" in capsys.readouterr().err and rg.serving(ops) is None
    kept = manifest_path.read_bytes()
    assert rg.read_log(ops, rg.BUILDS)[-1]["build_manifest_sha256"] == bm.sha256_file(manifest_path)
    assert (
        cli.main(["gate", "--target", str(good), "--ops", str(ops), "--confirm", "release-2026-11-25"]) == 0
    )
    assert f"release-2026-11-25 is served (build {build_id}; before it: none)." in capsys.readouterr().out
    held = target(tmp_path, [*GOOD, ("test.p.z.1", "fail", "error")], invocation="inv-3")
    (held / bm.PIN_FILE).write_bytes((good / bm.PIN_FILE).read_bytes())
    (held / bm.OUTPUTS_FILE).write_bytes((good / bm.OUTPUTS_FILE).read_bytes())
    ran_with_pin(held)
    # The same inputs, a hold: no build manifest is written for it, the kept one is untouched, and builds/LATEST
    # is removed, so export-public can't publish the earlier pass.
    assert cli.main(["gate", "--target", str(held), "--ops", str(ops)]) == 1
    err = capsys.readouterr().err
    assert "error-severity check(s) failed (z)" in err and "differs from this run's" not in err
    assert "Still serving release-2026-11-25." in err
    assert manifest_path.read_bytes() == kept and bm.latest_build(lake) is None
    assert (
        cli.main(["gate", "--target", str(held), "--ops", str(ops), "--confirm", "release-2026-11-26"]) == 1
    )
    assert "release-2026-11-26 was not recorded as served: build" in capsys.readouterr().err
    assert rg.serving(ops)["release_ref"] == "release-2026-11-25"  # type: ignore[index]
    # A pass again (the failure was transient): the same bytes, a no-op write, and builds/LATEST is back.
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops), "--run-date", "2026-11-25"]) == 0
    capsys.readouterr()
    assert manifest_path.read_bytes() == kept and bm.latest_build(lake) is not None
    # The publish job's own dbt differs from the one the pin names: held.
    monkeypatch.setattr(bm, "engines", lambda: {**TEST_ENGINES, "dbt-core": "1.12.8"})
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops)]) == 1
    assert "(engines.dbt-core)" in capsys.readouterr().err and bm.latest_build(lake) is None
    monkeypatch.setattr(bm, "engines", lambda: dict(TEST_ENGINES))
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops), "--run-date", "2026-11-25"]) == 0
    capsys.readouterr()
    # A lake whose LATEST moved after the pin: the build read other inputs, so it is held.
    (lake / "datasets" / "toy_cases").mkdir(parents=True)
    (lake / "datasets" / "toy_cases" / "LATEST").write_text("20261124T120000Z-000000000000\n")
    assert cli.main(["gate", "--target", str(good), "--ops", str(ops)]) == 1
    assert "The release is held: toy_cases: the lake's LATEST pointer" in capsys.readouterr().err
    assert bm.latest_build(lake) is None


def _with_unreached_test(t: Path, test: dict[str, Any], disabled: dict[str, Any]) -> Path:
    """GOOD's run, with one more test node in the manifest that the run has no result for."""
    doc = json.loads((t / "manifest.json").read_text())
    doc["nodes"]["test.p.off_test.9"] = {"name": "off_test", "resource_type": "test", **test}
    doc["disabled"] = disabled
    (t / "manifest.json").write_text(json.dumps(doc))
    return t


OFF = {"config": {"enabled": False}, "attached_node": "model.p.live_m"}


@pytest.mark.parametrize("tag", ["live_only", "private"])
@pytest.mark.parametrize("where", ["config", "node"])
def test_a_disabled_test_of_a_disabled_live_only_or_private_model_is_not_a_missing_result(
    tmp_path: Path, tag: str, where: str
) -> None:
    """dbt keeps a test of a disabled model in `nodes`, disabled. A lake build leaves the live-only and private-tier
    models out, so their tests have no result and are not a check left out of the run (refresh run 51075042552)."""
    tags: dict[str, Any] = {"config": {"tags": [tag]}} if where == "config" else {"tags": [tag]}
    disabled = {"model.p.live_m": [{"name": "live_m", "resource_type": "model", **tags}]}
    build = rg.read_build(_with_unreached_test(target(tmp_path, GOOD), OFF, disabled), expected=TOY)
    assert build.servable, build.reason()


@pytest.mark.parametrize(
    ("test", "disabled", "case"),
    [
        (
            {"config": {"enabled": True}, "attached_node": "model.p.live_m"},
            {"model.p.live_m": [{"tags": ["live_only"]}]},
            "enabled",
        ),
        (OFF, {"model.p.live_m": [{"name": "live_m", "tags": []}]}, "stored model"),
        ({"config": {"enabled": False}}, {"model.p.live_m": [{"tags": ["live_only"]}]}, "no attached node"),
        (
            {"config": {"enabled": False}, "attached_node": "model.p.stg_a"},
            {"model.p.stg_a": [{"tags": ["live_only"]}]},
            "enabled model",
        ),
        (OFF, {}, "model not disabled"),
        (OFF, {"model.p.live_m": []}, "no disabled version"),
    ],
)
def test_any_other_test_without_a_result_still_holds_the_build(
    tmp_path: Path, test: dict[str, Any], disabled: dict[str, Any], case: str
) -> None:
    """Fail closed: only a disabled test of a disabled live-only or private model is exempt."""
    build = rg.read_build(_with_unreached_test(target(tmp_path, GOOD), test, disabled), expected=TOY)
    assert not build.servable, case
    assert "1 check(s) the dbt project declares have no result (off_test)" in build.reason(), case


def test_a_test_the_contracts_expect_holds_even_when_disabled_with_a_live_only_model(tmp_path: Path) -> None:
    disabled = {"model.p.live_m": [{"name": "live_m", "config": {"tags": ["live_only"]}}]}
    expected = rg.Expected(TOY.models, {**TOY.tests, "off_test": "error"})
    build = rg.read_build(_with_unreached_test(target(tmp_path, GOOD), OFF, disabled), expected=expected)
    assert not build.servable and "the contracts expect have no result (off_test)" in build.reason()


def _digest(build_id: str, invocation: str, tables: dict[str, Any]) -> dict[str, Any]:
    entry = {"rows": 1, "sha256": "a" * 64, "columns_sha256": "b" * 64}
    return {"build_id": build_id, "invocation_id": invocation, "tables": {k: entry for k in tables}}


def test_the_digest_must_describe_this_build_its_run_and_every_table_dbt_built(tmp_path: Path) -> None:
    """A digest left from another build or dbt run, or one lacking a table the run record says dbt built, holds
    the build (#1091's review: a stale or wrong digest would be written into build.json for good)."""
    t = target(tmp_path, GOOD)
    doc = json.loads((t / "manifest.json").read_text())
    doc["nodes"]["model.p.stg_a"] |= {"schema": "main", "alias": "stg_a", "config": {"materialized": "table"}}
    (t / "manifest.json").write_text(json.dumps(doc))
    build = "build-" + "c" * 64
    assert rg.digest_problems(t, _digest(build, "inv-1", {"main.stg_a": 1}), build) == []
    (other_build,) = rg.digest_problems(t, _digest("build-" + "d" * 64, "inv-1", {"main.stg_a": 1}), build)
    assert f"not build {build}" in other_build
    (other_run,) = rg.digest_problems(t, _digest(build, "inv-0", {"main.stg_a": 1}), build)
    assert "not of run inv-1" in other_run
    (missing,) = rg.digest_problems(t, _digest(build, "inv-1", {"main.other": 1}), build)
    assert "lacks 1 table(s) dbt built (main.stg_a)" in missing


def test_a_downgraded_failure_needs_the_setting_in_the_pin(tmp_path: Path) -> None:
    """A release built with failed checks reported as warnings records that in its pin, so a rebuild reads the
    same way; a run that downgraded them under a pin without it is held."""
    ran = [*GOOD, ("test.p.rows_b.2", "warn", "error")]
    pinned = {"code": {"commit": "c1"}, "engines": {"dbt-core": "1.12.7"}}
    unrecorded = rg.read_build(target(tmp_path, ran, pinned=pinned), inputs=pinned)
    assert not unrecorded.servable and "the pin doesn't record HDR_CHECKS_QUALIFY" in unrecorded.reason()
    recorded = {**pinned, "vars": {"HDR_CHECKS_QUALIFY": True}}
    build = rg.read_build(target(tmp_path, ran, invocation="r", pinned=recorded), inputs=recorded)
    assert "record HDR_CHECKS_QUALIFY" not in build.reason()
    assert [f["test"] for f in build.data_failures] == ["rows_b"]


def test_the_serving_log_names_the_data_failures_a_release_carries(tmp_path: Path) -> None:
    build = rg.read_build(target(tmp_path, [*GOOD, ("test.p.rows_b.2", "fail", "error")]))
    row = rg.decide(tmp_path / "ops", build, now=T0, run_date="2026-11-25")
    assert row["action"] == "pass" and row["data_failures"] == ["rows_b"]


# What holds a build, each on its own -------------------------------------------------------------------------

HOLDING = ("model_errors", "skipped", "rule_errors", "not_evaluated", "data_failures", "incomplete")


@pytest.mark.parametrize(
    ("result", "lands_in"),
    [
        (("model.p.m2", "error", None), "model_errors"),
        (("operation.p.o", "error", None), "model_errors"),
        (("model.p.m2", "skipped", None), "skipped"),
        (("test.p.t.9", "skipped", "error"), "skipped"),
        (("test.p.t.9", "error", "error"), "rule_errors"),
        (("test.p.t.9", "runtime error", "warn"), "rule_errors"),
        (("unit_test.p.q.u2", "fail", None), "data_failures"),
        (("unit_test.p.q.u2", "warn", None), "data_failures"),
        (("test.p.stg_rows_match.9", "fail", "error"), "data_failures"),
    ],
)
def test_each_holding_result_holds_the_build_by_itself(
    tmp_path: Path, result: tuple[str, str, Any], lands_in: str
) -> None:
    build = rg.read_build(target(tmp_path, [*GOOD, result]), expected=TOY)
    assert not build.servable
    assert [name for name in HOLDING if getattr(build, name)] == [lands_in]


def test_a_failed_generic_test_of_our_own_sql_holds_whatever_it_is_named(tmp_path: Path) -> None:
    t = target(tmp_path, [*GOOD, ("test.p.custom.9", "fail", "error")])
    assert rg.read_build(t, expected=TOY).servable  # a failed data check qualifies, it does not hold
    edit_json(
        t / "manifest.json",
        lambda d: d["nodes"]["test.p.custom.9"].update(test_metadata={"name": "rows_match"}),
    )
    assert not rg.read_build(t, expected=TOY).servable


@pytest.mark.parametrize(
    ("result", "tested"),
    [
        (("test.p.t.9", "warn", "warn"), True),
        (("test.p.t.9", "fail", "error"), True),
        (("test.p.t.9", "error", "error"), True),
        (("test.p.t.9", "skipped", "error"), True),
        (("model.p.m2", "skipped", None), False),
        (("model.p.m2", "success", None), False),
    ],
)
def test_a_run_counts_as_tested_only_if_a_test_was_reached(
    tmp_path: Path, result: tuple[str, str, Any], tested: bool
) -> None:
    build = rg.read_build(target(tmp_path, [GOOD[0], result]))
    assert (build.incomplete == []) is tested


def test_a_check_with_nothing_to_judge_holds_without_expected_contracts_too(tmp_path: Path) -> None:
    ran = [GOOD[0], ("test.p.codes_a.1", "error", "error")]
    build = rg.read_build(_not_evaluated(tmp_path, ran, 1, "n"))
    assert not build.servable
    assert [(n["test"], n["node"], n["type"]) for n in build.not_evaluated] == [
        ("codes_a", "test.p.codes_a.1", "test")
    ]


def test_a_result_the_manifest_has_no_node_for_is_read_from_its_id(tmp_path: Path) -> None:
    t = target(tmp_path, [*GOOD, ("model.p.lost", "error", None)])
    edit_json(t / "manifest.json", lambda d: d["nodes"].pop("model.p.lost"))
    build = rg.read_build(t, expected=TOY)
    assert [(e["model"], e["type"]) for e in build.model_errors] == [("lost", "model")]
    # An expected model's result still counts for it when the manifest lost its node.
    t = target(tmp_path, GOOD, invocation="no-node")
    edit_json(t / "manifest.json", lambda d: d["nodes"].pop("model.p.stg_a"))
    assert rg.read_build(t, expected=TOY).model_errors == []


def test_a_node_of_another_package_does_not_stand_in_for_an_expected_one(tmp_path: Path) -> None:
    t = target(tmp_path, GOOD)
    edit_json(t / "manifest.json", lambda d: d["nodes"]["model.p.stg_a"].update(package_name="other"))
    assert [e["model"] for e in rg.read_build(t, expected=TOY).model_errors] == ["stg_a"]


def test_a_model_or_test_declared_without_a_result_is_recorded_as_what_it_is(tmp_path: Path) -> None:
    """Only a disabled *test* is ever exempt, never a model the run did not build."""
    disabled = {"model.p.live_m": [{"config": {"tags": ["live_only"]}}]}
    t = _with_unreached_test(target(tmp_path, GOOD), OFF, disabled)
    edit_json(
        t / "manifest.json",
        lambda d: d["nodes"].update(
            {"model.p.left": {"name": "left", "resource_type": "model", **OFF}, "test.p.bare.1": {}}
        ),
    )
    build = rg.read_build(t)
    assert [(e["model"], e["type"]) for e in build.model_errors] == [("left", "model")]
    assert [(n["node"], n["type"]) for n in build.not_evaluated] == [("test.p.bare.1", "test")]


@pytest.mark.parametrize("tag", ["live_only", "private"])
@pytest.mark.parametrize("where", ["config", "node"])
def test_a_manifest_declaring_a_model_that_is_never_released_is_held(
    tmp_path: Path, tag: str, where: str
) -> None:
    t = target(tmp_path, GOOD)
    tags: dict[str, Any] = {"config": {"tags": [tag]}} if where == "config" else {"tags": [tag]}
    edit_json(t / "manifest.json", lambda d: d["nodes"]["model.p.stg_a"].update(tags))
    build = rg.read_build(t, expected=TOY)
    assert not build.servable and len(build.input_problems) == 1


@pytest.mark.parametrize(
    ("var", "value", "held"),
    [
        (rg.LIVE_VAR, False, False),
        (rg.LIVE_VAR, "false", False),
        (rg.PRIVATE_VAR, "False", False),
        (rg.PRIVATE_VAR, 0, False),
        (rg.PRIVATE_VAR, True, True),
    ],
)
def test_a_pin_that_turns_on_unreleasable_models_is_held(
    tmp_path: Path, var: str, value: object, held: bool
) -> None:
    pinned = {"engines": {"dbt-core": "1.12.7"}, "vars": {var: value}}
    build = rg.read_build(target(tmp_path, GOOD, pinned=pinned), expected=TOY, inputs=pinned)
    assert build.servable is not held


def test_a_run_record_with_no_environment_is_held_not_an_error(tmp_path: Path) -> None:
    pinned = {"engines": {"dbt-core": "1.12.7"}}
    t = target(tmp_path, GOOD, pinned=pinned)
    edit_json(t / "run_results.json", lambda d: d["metadata"].pop("env"))
    assert not rg.read_build(t, expected=TOY, inputs=pinned).servable


def test_the_build_records_what_passed_and_what_ran(tmp_path: Path) -> None:
    """Passed checks keep their rule, from the test's config or its node, so an answer can cite them."""
    ran = [*GOOD, ("model.p.m2", "success", None), ("operation.p.o", "success", None)]
    t = target(tmp_path, ran, args={"threads": 8})

    def rules(doc: dict[str, Any]) -> None:
        doc["nodes"]["test.p.codes_a.1"]["config"]["meta"]["rule"] = "from_config"
        doc["nodes"]["test.p.codes_a.1"]["config"]["severity"] = "ERROR"
        del doc["nodes"]["test.p.fill_a.2"]["config"]["meta"]
        doc["nodes"]["test.p.fill_a.2"]["meta"] = {"rule": "from_node"}
        doc["nodes"]["test.p.fill_a.2"]["config"]["severity"] = "error"

    edit_json(t / "manifest.json", rules)
    edit_json(t / "run_results.json", lambda d: d["results"][2].update(status="pass"))
    build = rg.read_build(t, expected=TOY)
    assert build.servable and build.models_built == 2 and build.tests_passed == 3
    assert {p["test"]: (p.get("rule"), p["severity"]) for p in build.passed} == {
        "codes_a": ("from_config", "error"),
        "fill_a": ("from_node", "error"),
        "queue_a": (None, "error"),
    }
    assert build.generated_at == "2026-11-25T11:59:00Z" and build.threads == 8
    # With no pin, the id tells apart two records of one invocation.
    edit_json(t / "run_results.json", lambda d: d["metadata"].update(generated_at="2026-11-26T00:00:00Z"))
    assert rg.read_build(t).build_id != build.build_id
    for threads in (True, "8"):
        edit_json(t / "run_results.json", lambda d, n=threads: d["args"].update(threads=n))
        assert rg.read_build(t).threads is None


def test_a_skip_and_a_downgraded_rule_say_which_node_and_severity(tmp_path: Path) -> None:
    ran = [GOOD[0], ("test.p.codes_a.1", "warn", "warn"), ("model.p.m2", "skipped", None)]
    build = rg.read_build(target(tmp_path, ran), expected=rg.Expected(TOY.models, {"codes_a": "error"}))
    assert build.skipped == [{"node": "m2", "type": "model"}]
    assert [(f["test"], f["type"], f["severity"]) for f in build.data_failures] == [
        ("codes_a", "test", "error")
    ]
