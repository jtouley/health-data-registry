"""The release gate: a hub release is served only when its transform build ran every check.

After `dbt build`, the gate reads dbt's own record of the run (target/run_results.json, and target/manifest.json
for each node's resource type, severity and dimension) and sorts every result into one of these outcomes:

    model error     a model, seed or snapshot failed to build, or one the project declares has no result
    skipped         a node was skipped because something it depends on failed (reported apart, so a failed
                    check upstream is not counted as a model that failed)
    rule error      a test could not run (its SQL no longer fits the table, or it measured nothing): a metric
                    error, never counted as a data failure
    not evaluated   a value rule whose column has no values, so there was nothing to judge (its test's error
                    starts "Not evaluated"; transform/macros/odcs_check.sql): never a pass
    data failure    an error-severity test ran and failed: recorded, qualifies the release, never holds it
                    (ADR 0018, #243; in the release build it is reported as a warning, so nothing after it is
                    skipped). A failed unit test tests code, not data, and holds
    warning         a warn-severity test failed: served, and the warning travels with the answers
    incomplete      the run record has no results, or no test or unit test ran: nothing was judged

The gate fails closed. Any result type it does not know, with any status but success, holds the build. So does a
run record and manifest from different dbt runs (their invocation_id must match), and so does a missing model or
test: the expected set comes from the contracts (expected_from: every staging, intermediate and model-contract
model, one named test per contract quality rule, and each generated dbt-expectations check), and each expected
test must pass, or warn when its rule is warn-severity. A missing or unreadable artifact holds it too. Every pass
is kept too (Build.passed), by test and rule, so the build record says which rules qualified the data. A source
the pin names as left out (HDR_LEFT_OUT) has no rows: what its own checks find is a warning, not a data failure.

The build id is the hash of the build's pinned inputs (build_manifest.py, ADR 0017 section 2): every snapshot id
and raw sha256 dbt read, the contracts, semantic models and dbt project files, the code commit and uv.lock, the
engine versions and the dbt vars. Never dbt's run id, its thread count or the clock, so the same inputs always give
the same id. The CLI's check also re-derives the pin made before dbt ran from its own checkout, lake and installed
engines and holds the release unless they match. With a pin, it also holds:

    a build of uncommitted code;
    a run record that does not name the pin's build id (metadata.env.HDR_BUILD_ID, which the dbt_raw plugin
    checks against the pin it reads), so a run that read LATEST instead of the pin is never passed;
    a run record from another dbt than the pinned one;
    a run that was not a plain `dbt build` of the whole project: dbt vars, a selection or exclusion, --empty,
    --sample, or deferral to another state on its command line;
    a test the project declares with no result.

On a pass it writes the build manifest, builds/<build_id>/build.json (the pinned part and this verdict,
byte-identical on a rerun), and points builds/LATEST at it; export-public publishes that manifest with the release.
A hold writes no build manifest and removes builds/LATEST.

Two steps, so "served" is only ever recorded for a release that was uploaded:

    check     `gate --target T --ops O`: records the build in ops/builds.jsonl (the run log: dbt's run id, its
              time and thread count, and the build manifest's sha256) and its verdict, pass or hold, in
              ops/serving_log.jsonl. A hold exits 1, so the refresh uploads nothing and the release served
              before stays served. ops/SERVING is not touched.
    confirm   `gate --confirm <tag>`: after export-public has uploaded and tagged the release, records
              `serve` with the exact tag export-public created (release-<run date>, or release-<run date>.N for
              a correction) and swaps ops/SERVING to it. Only a build that passed the check can be confirmed.

The go-live checks (golive.py, hard rule 17) are recorded with every verdict: which `hosting: public` datasets
passed them and what each other one still needs (golive_summary). Since ADR 0024 the release publishes every one of
them; the gate's log keeps what each still needs, beside the build.

The three files live under the lake ($HDR_LAKE/ops by default) and never in git (hard rule 5). The weekly refresh
keeps them between runs in the private ops dataset <owner>/health-data-registry-ops-release-gate
(docs/dev/automation.md). A file that can't be read holds the release, in plain words.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from health_data_registry import build_manifest as bm
from health_data_registry.build_manifest import build_id_of

BUILDS = "builds.jsonl"
SERVING_LOG = "serving_log.jsonl"
SERVING = "SERVING"
BUILT_TYPES = ("model", "seed", "snapshot")  # resource types that build a relation
TEST_TYPES = ("test", "unit_test")
NOT_EVALUATED = "not evaluated:"  # odcs_check's error for a value rule with nothing to judge (dbt wraps it)
RELEASE_TAG = re.compile(r"release-\d{4}-\d{2}-\d{2}(\.[2-9]|\.[1-9]\d+)?")


# An expected test missing from the run: not evaluated. Its item carries "reason": "no_result", which reason()
# reads, so rewording this text never moves a test under another label.
NO_RESULT = "expected by the contracts, no result"


class GateInputMissing(FileNotFoundError):
    """dbt's run record is missing or unreadable, so there is nothing to judge (the gate holds)."""


class GateStateUnreadable(ValueError):
    """An ops file (SERVING or a log) can't be read; the gate holds rather than guess what is served."""


@dataclass(frozen=True)
class Expected:
    """What a complete build has: model names, and test name -> the severity its contract rule declares."""

    models: frozenset[str]
    tests: Mapping[str, str]


def expected_from(registry: Any) -> Expected:
    """The models and named tests the contracts say a build must have (transform_gen names them)."""
    from health_data_registry.quality import rules_for
    from health_data_registry.transform_gen import (
        MODELS_DIR,
        dq_test_severities,
        generate,
        live_model_names,
        model_contracts,
        private_model_names,
        stored,
    )

    # A live-only source's models are disabled on the lake (they run in memory on each live read instead), so a
    # lake build never has them; the fixture build in CI does. Private-tier models are built only when a build
    # turns the private tier on, with --vars, which the gate always holds: a released build never has them.
    # Only SQL under models/ builds a relation: generate() also writes singular tests (transform/tests/*.sql).
    models = {p.stem for p in generate(registry) if p.suffix == ".sql" and p.is_relative_to(MODELS_DIR)}
    models |= {c.id for _path, c in model_contracts(registry.root)}
    models -= live_model_names(registry) | private_model_names(registry)
    tests = {f"{ds.id}_{r.id}": r.severity for ds in stored(registry) for r in rules_for(ds.contract)}
    # The generated dbt-expectations checks: reconciliation, freshness and value ranges.
    for ds in stored(registry):
        tests |= dq_test_severities(ds)
    return Expected(frozenset(models), tests)


@dataclass(frozen=True)
class Build:
    build_id: str
    generated_at: str
    dbt_version: str
    invocation_id: str
    models_built: int
    model_errors: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    rule_errors: list[dict[str, str]] = field(default_factory=list)
    not_evaluated: list[dict[str, str]] = field(default_factory=list)
    data_failures: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    tests_passed: int = 0
    # What the build read does not match what it pinned, or can't be published (build_manifest.py).
    input_problems: list[str] = field(default_factory=list)
    threads: int | None = None  # run metadata, never in the build id or the build manifest
    # Every check that passed, by test name with its rule, dimension and severity (dbt's run_results.json), so an
    # answer can cite the rule that qualified it, not only the ones that failed.
    passed: list[dict[str, Any]] = field(default_factory=list)

    @property
    def servable(self) -> bool:
        return not (
            self.input_problems
            or self.model_errors
            or self.skipped
            or self.rule_errors
            or self.not_evaluated
            # Code, not a publisher's data: a unit test, or a check of what our own SQL built.
            or any(
                f.get("type") == "unit_test" or structural(f["test"], f.get("generic"))
                for f in self.data_failures
            )
            or self.incomplete
        )

    def reason(self) -> str:
        """Why the build is held, in plain words; empty when it can be served."""
        parts = [*self.input_problems, *self.incomplete]
        if self.model_errors:
            parts.append(f"{len(self.model_errors)} model(s) failed to build")
        if self.skipped:
            parts.append(
                f"{len(self.skipped)} model(s) or check(s) were skipped because something before them failed"
            )
        if self.rule_errors:
            parts.append(f"{len(self.rule_errors)} check(s) could not run")
        empty = [f["test"] for f in self.not_evaluated if f.get("reason") not in ("no_result", "not_run")]
        if empty:
            parts.append(
                f"{len(empty)} check(s) could not be judged, having no values to check ({', '.join(empty)})"
            )
        absent = [f["test"] for f in self.not_evaluated if f.get("reason") == "no_result"]
        if absent:
            parts.append(f"{len(absent)} check(s) the contracts expect have no result ({', '.join(absent)})")
        left_out = [f["test"] for f in self.not_evaluated if f.get("reason") == "not_run"]
        if left_out:
            parts.append(
                f"{len(left_out)} check(s) the dbt project declares have no result ({', '.join(left_out)})"
            )
        if self.data_failures:
            names = ", ".join(f["test"] for f in self.data_failures)
            parts.append(f"{len(self.data_failures)} error-severity check(s) failed ({names})")
        return "; ".join(parts)


def _read(path: Path) -> Mapping[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise GateInputMissing(
            f"{path}: dbt's run record could not be read ({e}); the release is held"
        ) from e
    if not isinstance(doc, Mapping):
        raise GateInputMissing(f"{path}: not a dbt run record; the release is held")
    return doc


def _kind(uid: str, node: Mapping[str, Any]) -> str:
    return str(node.get("resource_type") or uid.split(".", 1)[0])


def _unreached(
    nodes: Mapping[str, Any],
    seen: set[str],
    manifest: Mapping[str, Any],
    model_errors: list[dict[str, str]],
    unjudged: list[dict[str, str]],
) -> None:
    """Each node the project declares but the run never reached: a model not built, or a test with no result (one
    left out of the run with --exclude is never a pass), except a disabled test of a left-out live-only or private
    model (_off_with_its_model)."""
    for uid, node in nodes.items():
        if uid in seen or _off_with_its_model(node, nodes, manifest):
            continue
        kind, name = _kind(uid, node), str(node.get("name") or uid)
        if kind in BUILT_TYPES:
            model_errors.append({"model": name, "type": kind, "error": "not built"})
        elif kind in TEST_TYPES:
            unjudged.append(
                {
                    "test": name,
                    "node": uid,
                    "type": kind,
                    "error": "declared by the project, no result",
                    "reason": "not_run",
                }
            )


# Claims about our own SQL (rows kept, one row per key), not about a publisher's values: a failure holds the release.
# transform/macros/qualify.sql carries the same pattern, so dbt doesn't downgrade them either (a test compares them).
STRUCTURAL: Final = re.compile(
    r"_rows_raw_to_staging|rows_match|one_row_per_key|one_level_per_place|_candidate_key_holds|_keeps_every_row"
)


def structural(name: str, generic: str | None = None) -> bool:
    """Whether a check, by its name or its generic test's, is a claim about our own SQL."""
    return bool(STRUCTURAL.search(f"{name} {generic or ''}"))


@dataclass
class _Sorted:
    """One run's results, sorted into the gate's outcomes as they are read."""

    model_errors: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    rule_errors: list[dict[str, str]] = field(default_factory=list)
    unjudged: list[dict[str, str]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    passes: list[dict[str, Any]] = field(default_factory=list)
    built: int = 0
    downgraded: bool = False  # an error-severity failure dbt reported as a warning


def _sort_unevaluated(got: _Sorted, item: dict[str, Any], message: str, expected: Expected | None) -> None:
    """As the read path (QualityReport.blocking): not evaluated holds the build for an error-severity rule and is a
    warning for a warn-severity one. The contracts' severity decides when the test is expected, so a run whose
    config downgraded the rule can't turn a hold into a warning."""
    severity = (expected.tests.get(item["test"]) if expected else None) or item["severity"]
    if severity == "warn":
        got.warnings.append({**item, "error": message})
    else:
        got.unjudged.append(
            {"test": item["test"], "node": item["node"], "type": item["type"], "error": message}
        )


def _sort_result(
    got: _Sorted, r: Mapping[str, Any], uid: str, node: Mapping[str, Any], expected: Expected | None
) -> None:
    kind = _kind(uid, node)
    name = str(node.get("name") or uid.split(".")[-1])
    status, message = str(r.get("status", "")), str(r.get("message") or "")
    if status == "skipped":
        got.skipped.append({"node": name, "type": kind})
    elif kind in BUILT_TYPES and status == "success":
        got.built += 1
    elif kind in TEST_TYPES:
        config = node.get("config") or {}
        test_meta = config.get("meta") or node.get("meta") or {}
        item = {
            "test": name,
            "node": uid,  # dbt's unique id: two tests may share a name (the build manifest keys by it)
            "type": kind,
            "severity": "error" if kind == "unit_test" else str(config.get("severity") or "error").lower(),
            "dimension": test_meta.get("dimension"),
            # Every result names its contract rule, so a pass, a warning and a failure join to it alike.
            "rule": test_meta.get("rule"),
            "failures": r.get("failures"),
        }
        _sort_test(got, node, item, status, message, expected)
    elif kind in BUILT_TYPES or status != "success":  # any other resource type fails closed
        got.model_errors.append({"model": name, "type": kind, "error": message or status})


def _sort_test(
    got: _Sorted,
    node: Mapping[str, Any],
    item: dict[str, Any],
    status: str,
    message: str,
    expected: Expected | None,
) -> None:
    # A failed check also names its generic test, which says whether it is one of ours (structural).
    generic = (node.get("test_metadata") or {}).get("name")
    failed = {**item, **({"generic": generic} if generic else {})}
    broken = {"test": item["test"], "node": item["node"], "type": item["type"], "error": message or status}
    if status == "pass":
        got.passes.append({k: v for k, v in item.items() if k != "failures"})
    elif status == "warn" and item["severity"] == "error":
        # An error-severity check that failed, reported as a warning so nothing after it was skipped
        # (transform/macros/qualify.sql): a data failure, which qualifies the release.
        got.failures.append(failed)
        got.downgraded = True
    elif status == "warn":
        got.warnings.append(item)
    elif status == "fail":
        got.failures.append(failed)
    elif status == "error" and NOT_EVALUATED in message.lower():
        _sort_unevaluated(got, item, message, expected)
    else:  # error, or a status this gate does not know: the check did not run
        got.rule_errors.append(broken)


def read_build(
    target: Path,
    *,
    expected: Expected | None = None,
    inputs: Mapping[str, Any] | None = None,
    problems: Sequence[str] = (),
) -> Build:
    """Sort one dbt build (target/run_results.json and target/manifest.json) into the gate's outcomes.

    With `expected`, every expected model must have built and every expected test must have passed (or warned,
    for a warn-severity rule). With `inputs` (the build's pinned part), the build id is their hash (build_id_of),
    and the run must come from the pinned dbt and pass no dbt vars on its command line; without, the id is a hash
    of the run record (tests only). `problems` are the caller's own reasons to hold (the pin doesn't match).
    """
    results = _read(target / "run_results.json")
    manifest = _read(target / "manifest.json")
    nodes: dict[str, Any] = {**(manifest.get("nodes") or {}), **(manifest.get("unit_tests") or {})}
    meta = results.get("metadata") or {}
    got = _Sorted()
    seen: set[str] = set()
    rows = results.get("results") or []
    for r in rows:
        uid = str(r.get("unique_id", ""))
        seen.add(uid)
        _sort_result(got, r, uid, nodes.get(uid) or {}, expected)
    model_errors, skipped, rule_errors, unjudged = (
        got.model_errors,
        got.skipped,
        got.rule_errors,
        got.unjudged,
    )
    failures, warnings, passes = got.failures, got.warnings, got.passes
    built, passed, downgraded = got.built, len(passes), got.downgraded
    _unreached(nodes, seen, manifest, model_errors, unjudged)
    incomplete = []
    if not rows:
        incomplete.append("dbt's run record lists nothing built or tested")
    elif not (
        passed
        or warnings
        or failures
        or rule_errors
        or unjudged
        or any(s["type"] in TEST_TYPES for s in skipped)
    ):
        incomplete.append("no test ran")
    invocation = str(meta.get("invocation_id") or "")
    built_by = str((manifest.get("metadata") or {}).get("invocation_id") or "")
    if not invocation or invocation != built_by:
        incomplete.append(
            "dbt's run record and its manifest come from different runs (or name none), so they don't describe "
            "one build"
        )
    if expected is not None:
        project = str((manifest.get("metadata") or {}).get("project_name") or "")
        _check_expected(expected, rows, nodes, project, model_errors, unjudged, failures)
    _left_out_apart(failures, warnings, nodes, inputs)
    generated = str(meta.get("generated_at") or "")
    raw_args = results.get("args")
    args: Mapping[str, Any] = raw_args if isinstance(raw_args, Mapping) else {}
    input_problems = list(problems) + _live_only_problems(nodes)
    if inputs is not None:
        build_id = build_id_of(inputs)
        input_problems += _run_problems(meta, args, inputs)
        if downgraded and not (inputs.get("vars") or {}).get(bm.QUALIFY_ENV):
            input_problems.append(
                f"failed checks were reported as warnings, but the pin doesn't record {bm.QUALIFY_ENV}; "
                "set it for the pin and the dbt run alike"
            )
    else:
        build_id = "build-" + hashlib.sha256(f"{invocation}|{generated}".encode()).hexdigest()[:12]
    return Build(
        build_id=build_id,
        generated_at=generated,
        dbt_version=str(meta.get("dbt_version") or ""),
        invocation_id=invocation,
        models_built=built,
        model_errors=model_errors,
        skipped=skipped,
        rule_errors=rule_errors,
        not_evaluated=unjudged,
        data_failures=failures,
        warnings=warnings,
        incomplete=incomplete,
        tests_passed=passed,
        input_problems=input_problems,
        threads=_int(args.get("threads")),
        passed=passes,
    )


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# dbt flags that would let a run pass without building and testing every pinned row: a selection or exclusion,
# --empty and --sample (sources and refs read no or some rows), and deferral to another state's relations.
_NARROWING = (
    "select",
    "exclude",
    "selector",
    "resource_types",
    "exclude_resource_types",
    "empty",
    "sample",
    "defer",
    "defer_state",
    "state",
    "favor_state",
)


def _run_problems(meta: Mapping[str, Any], args: Mapping[str, Any], pinned: Mapping[str, Any]) -> list[str]:
    """A run that isn't the build its pin describes: one that did not read the pin, another dbt, vars the pin
    doesn't record, or a run narrowed by its command line."""
    out = []
    env = meta.get("env")
    recorded = env.get(bm.BUILD_ID_ENV) if isinstance(env, Mapping) else None
    if recorded != build_id_of(pinned):
        out.append(
            f"dbt's run record names build {recorded or '(none)'}, not the pinned {build_id_of(pinned)}, so the "
            "run may have read LATEST instead of the pin; run dbt with HDR_BUILD_PIN and "
            f"DBT_ENV_CUSTOM_ENV_{bm.BUILD_ID_ENV} set from `health-data-registry pin-build`"
        )
    pinned_dbt = (pinned.get("engines") or {}).get("dbt-core")
    ran = str(meta.get("dbt_version") or "")
    if ran != pinned_dbt:
        out.append(
            f"dbt {ran or '(unknown)'} made the run record, but the build pinned dbt-core {pinned_dbt}"
        )
    cli_vars = args.get("vars")
    if cli_vars not in (None, {}, "", "{}"):
        out.append(
            "the run was given dbt vars on its command line, which the build manifest does not pin; set them in "
            f"transform/dbt_project.yml (never {LIVE_VAR} or {PRIVATE_VAR}: a lake build leaves the live-only and "
            "private-tier sources' models off)"
        )
    pinned_vars = pinned.get("vars")
    for var, what in (
        (LIVE_VAR, "sources whose terms forbid storing them (ADR 0009)"),
        (PRIVATE_VAR, "the private-tier sources, whose rows never go in a release (hard rule 10)"),
    ):
        if isinstance(pinned_vars, Mapping) and pinned_vars.get(var) not in (
            None,
            False,
            "false",
            "False",
            0,
        ):
            out.append(
                f"the build pins the dbt var {var} on, which builds the models of {what}; remove it from "
                "transform/dbt_project.yml"
            )
    if args.get("which") != "build":
        out.append(f"the run was `dbt {args.get('which') or '(unknown)'}`, not `dbt build`")
    narrowed = sorted(k for k in _NARROWING if args.get(k) not in (None, False, "", [], {}))
    if narrowed:
        out.append(
            "the run was narrowed on its command line ("
            + ", ".join(f"--{k.replace('_', '-')}" for k in narrowed)
            + "), so it did not build and test every pinned row"
        )
    return out


# The tag and dbt var transform_gen gives a live-only source's models (its LIVE_TAG and LIVE_VAR), kept here so the
# gate judges a run without importing the generator; a test checks the two agree.
LIVE_TAG = "live_only"
LIVE_VAR = "live_only_models"
# The same for a private-tier source's models (transform_gen.PRIVATE_TAG and PRIVATE_VAR).
PRIVATE_TAG = "private"
PRIVATE_VAR = "private_tier"


def _tags(node: Any) -> set[str]:
    if not isinstance(node, Mapping):
        return set()
    config = node.get("config") or {}
    return {str(t) for t in [*(node.get("tags") or []), *(config.get("tags") or [])]}


def _off_with_its_model(node: Any, nodes: Mapping[str, Any], manifest: Mapping[str, Any]) -> bool:
    """A test dbt lists but never runs because it is disabled with the model it tests: a live-only or private-tier
    model, which a lake build leaves out (dbt keeps a test of a disabled model in `nodes`, disabled, and the model
    under `disabled`). Only that case is exempt: an enabled test, a test with no attached model, a test of a model
    that is enabled or not tagged live-only or private, and a test the contracts expect (_check_expected) still have
    no result, and hold the build."""
    if not isinstance(node, Mapping) or _kind("", node) not in TEST_TYPES:
        return False
    if (node.get("config") or {}).get("enabled") is not False:
        return False
    attached = node.get("attached_node")
    if not isinstance(attached, str) or attached in nodes:
        return False
    versions = (manifest.get("disabled") or {}).get(attached)
    if not isinstance(versions, list) or not versions:
        return False
    return all((_tags(m) & {LIVE_TAG, PRIVATE_TAG}) for m in versions)


def _live_only_problems(nodes: Mapping[str, Any]) -> list[str]:
    """A lake build never has a live-only source's models (ADR 0009: their publisher's data is never stored), nor a
    private-tier source's (hard rule 10: its rows never go in a release), so a run whose manifest declares any,
    whatever turned them on, is held."""
    found = sorted(
        str(node.get("name") or uid)
        for uid, node in nodes.items()
        if isinstance(node, Mapping)
        and LIVE_TAG in [*(node.get("tags") or []), *((node.get("config") or {}).get("tags") or [])]
    )
    out = []
    if found:
        shown = ", ".join(found[:5]) + (", ..." if len(found) > 5 else "")
        out.append(
            f"the run declares {len(found)} model(s) or test(s) of sources read live and never stored ({shown}), "
            "which a lake build never has (ADR 0009)"
        )
    private = sorted(
        str(node.get("name") or uid)
        for uid, node in nodes.items()
        if isinstance(node, Mapping)
        and PRIVATE_TAG in [*(node.get("tags") or []), *((node.get("config") or {}).get("tags") or [])]
    )
    if private:
        shown = ", ".join(private[:5]) + (", ..." if len(private) > 5 else "")
        out.append(
            f"the run declares {len(private)} model(s) or test(s) of the private tier ({shown}), whose rows never go "
            "in a release (hard rule 10)"
        )
    return out


def _contract_source(node: Mapping[str, Any]) -> str:
    """The source whose contract a test's meta names; "" for a test that names none."""
    meta = (node.get("config") or {}).get("meta") or node.get("meta") or {}
    return Path(str(meta.get("contract", ""))).name.removesuffix(".odcs.yaml")


def _left_out_apart(
    failures: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    nodes: Mapping[str, Any],
    inputs: Mapping[str, Any] | None,
) -> None:
    """Move the failed checks of a left-out source (the contract in the test's meta) to the warnings: the source is
    not in the release. A check of our own SQL stays a failure."""
    left = set(((inputs or {}).get("vars") or {}).get(bm.LEFT_OUT_ENV) or [])
    theirs = {
        str(node.get("name"))
        for node in nodes.values()
        if isinstance(node, Mapping) and _contract_source(node) in left
    }
    for f in [*failures]:
        if f["test"] in theirs and not structural(f["test"], f.get("generic")):
            failures.remove(f)
            warnings.append(f)


def _check_expected(
    expected: Expected,
    rows: list[Any],
    nodes: Mapping[str, Any],
    project: str,
    model_errors: list[dict[str, str]],
    unjudged: list[dict[str, str]],
    failures: list[dict[str, Any]],
) -> None:
    """Every model and test the contracts expect must be in the run record with an acceptable status. An expected
    test with no result was never evaluated (issue #222): it holds the release under that label, apart from a
    rule that ran and errored and from a data failure.

    Results are matched by resource type, package and name, so a model and a test that share a name, or a node of
    an installed package, never stand in for one another; an expected model must be a model and an expected test
    a data test of this project (`project`, the manifest's project_name)."""
    status: dict[tuple[str, str, str], list[str]] = {}
    for r in rows:
        uid = str(r.get("unique_id", ""))
        node = nodes.get(uid) or {}
        parts = uid.split(".")
        package = str(node.get("package_name") or (parts[1] if len(parts) > 2 else ""))
        key = (_kind(uid, node), package, str(node.get("name") or parts[-1]))
        status.setdefault(key, []).append(str(r.get("status", "")))
    for name in sorted(expected.models):
        if ("model", project, name) not in status:
            model_errors.append(
                {"model": name, "type": "model", "error": "expected by the contracts, not built"}
            )
    for name, severity in sorted(expected.tests.items()):
        got = status.get(("test", project, name))
        if got is None:
            unjudged.append({"test": name, "type": "test", "error": NO_RESULT, "reason": "no_result"})
        elif "warn" in got and severity != "warn":  # the run downgraded an error-severity rule
            failures.append(
                {"test": name, "type": "test", "severity": severity, "dimension": None, "failures": None}
            )


TABLE_MATERIALIZATIONS = ("table", "incremental")


def _built_tables(results: Mapping[str, Any], manifest: Mapping[str, Any]) -> list[str]:
    """schema.table of each model the run record says dbt built as a table, as DuckDB names it."""
    nodes = manifest.get("nodes") or {}
    out = []
    for r in results.get("results") or []:
        node = nodes.get(str(r.get("unique_id")))
        if str(r.get("status")) != "success" or not isinstance(node, Mapping):
            continue
        config = node.get("config") or {}
        if node.get("resource_type") == "model" and config.get("materialized") in TABLE_MATERIALIZATIONS:
            out.append(f"{node.get('schema')}.{node.get('alias') or node.get('name')}")
    return out


def digest_problems(target: Path, outputs: Mapping[str, Any], build_id: str) -> list[str]:
    """Why the digest of the build's tables (digest-build) may not describe this run: it names another build or
    another dbt run, or it lacks a table the run record says dbt built. Unreadable run records are left to
    read_build, which holds the build for them."""
    try:
        results, manifest = _read(target / "run_results.json"), _read(target / "manifest.json")
    except GateInputMissing:
        return []
    out = []
    if outputs.get("build_id") != build_id:
        out.append(
            f"the digest of the build's tables describes {outputs.get('build_id')}, not build {build_id}"
        )
    invocation = str((results.get("metadata") or {}).get("invocation_id") or "")
    if outputs.get("invocation_id") != invocation:
        out.append(
            f"the digest of the build's tables is of dbt run {outputs.get('invocation_id')}, not of run "
            f"{invocation or '(none)'}, the one judged"
        )
    missing = sorted(set(_built_tables(results, manifest)) - set(outputs.get("tables") or {}))
    if missing:
        shown = ", ".join(missing[:5]) + (", ..." if len(missing) > 5 else "")
        out.append(f"the digest of the build's tables lacks {len(missing)} table(s) dbt built ({shown})")
    return out


def _append(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def serving(ops: Path) -> dict[str, Any] | None:
    """The release in service now ({release_ref, build_id, since}), or None before the first served release."""
    p = ops / SERVING
    if not p.is_file():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise GateStateUnreadable(
            f"{p} can't be read ({type(e).__name__}), so the release served now is unknown"
        ) from e
    if not isinstance(doc, dict) or not isinstance(doc.get("release_ref"), str):
        raise GateStateUnreadable(f"{p} does not name a release, so the release served now is unknown")
    return doc


def read_log(ops: Path, name: str) -> list[dict[str, Any]]:
    p = ops / name
    if not p.is_file():
        return []
    try:
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as e:
        raise GateStateUnreadable(f"{p} can't be read ({type(e).__name__}); a line may be cut short") from e
    if not all(isinstance(r, dict) for r in rows):
        raise GateStateUnreadable(f"{p} has a line that is not a record")
    return rows


def _now(now: datetime | None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).isoformat()


def golive_summary(registry: Any) -> dict[str, Any]:
    """The go-live checks as this release judges them (golive.at_release), for every `hosting: public` dataset.
    Every one is published (ADR 0024); `pending` names what each one that hasn't passed still needs."""
    from health_data_registry import golive

    rows = {ds.id: golive.at_release(ds, registry.root) for ds in registry if ds.entry.hosted}
    return {
        "passed": sorted(k for k, v in rows.items() if v.status == "live"),
        "pending": {k: list(v.missing) for k, v in sorted(rows.items()) if v.status == "pending"},
    }


def _failed_names(build: Build) -> dict[str, list[str]]:
    """The data checks a release carries as failed, for its serving-log rows: absent when none did."""
    return {"data_failures": [f["test"] for f in build.data_failures]} if build.data_failures else {}


def decide(
    ops: Path,
    build: Build,
    *,
    now: datetime | None = None,
    run_date: str | None = None,
    manifest_sha256: str | None = None,
    golive: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record the build and its verdict (pass or hold); returns the serving-log row written. SERVING is untouched:
    a passed build is served only once its upload is confirmed (confirm). A pass records the dbt run it judged
    and the run date its release must carry, so confirm promotes exactly that build and release."""
    at = _now(now)
    previous = serving(ops)
    read_log(ops, BUILDS)  # an unreadable log holds the release before anything is appended to it
    read_log(ops, SERVING_LOG)
    _append(
        ops / BUILDS,
        {
            **asdict(build),
            "recorded_at": at,
            "servable": build.servable,
            "build_manifest_sha256": manifest_sha256,
        },
    )
    kept = previous["release_ref"] if previous else None
    if build.servable:
        row = {"at": at, "action": "pass", "build_id": build.build_id, "serving": kept,
               "warnings": len(build.warnings), "invocation_id": build.invocation_id,
               "run_date": run_date, **_failed_names(build)}  # fmt: skip
    else:
        row = {"at": at, "action": "hold", "build_id": build.build_id, "kept": kept, "reason": build.reason()}
    if golive is not None:
        row["golive"] = dict(golive)
    _append(ops / SERVING_LOG, row)
    return row


def confirm(ops: Path, build: Build, release_ref: str, *, now: datetime | None = None) -> dict[str, Any]:
    """After the upload: record `serve` for the tag export-public created and swap SERVING to it."""
    if not RELEASE_TAG.fullmatch(release_ref):
        raise ValueError(
            f"{release_ref!r} is not a release tag (release-<run date>, or release-<run date>.N)"
        )
    if not build.servable:
        raise ValueError(
            f"build {build.build_id} did not pass the gate, so it can't be served ({build.reason()})"
        )
    passed = [
        r
        for r in read_log(ops, SERVING_LOG)
        if r.get("action") == "pass" and r.get("build_id") == build.build_id
    ]
    if not passed:
        raise ValueError(f"build {build.build_id} has no recorded pass; run the gate check first")
    last = passed[-1]
    if last.get("invocation_id") != build.invocation_id:
        raise ValueError(
            f"build {build.build_id} passed in dbt run {last.get('invocation_id')}, but this run record is from "
            f"{build.invocation_id}; only the run that was judged can be served"
        )
    run_date = last.get("run_date")
    if not run_date:  # a pass with no run date could be served under any date's tag
        raise ValueError(
            f"build {build.build_id} passed without a run date, so no release tag can be matched to it; run the "
            "gate check again with --run-date"
        )
    if not release_ref.startswith(f"release-{run_date}"):
        raise ValueError(
            f"{release_ref} is not a release of run date {run_date}, the run build {build.build_id} passed for"
        )
    at = _now(now)
    previous = serving(ops)
    row = {"at": at, "action": "serve", "release_ref": release_ref, "build_id": build.build_id,
           "previous": previous["release_ref"] if previous else None, "warnings": len(build.warnings),
           **_failed_names(build)}  # fmt: skip
    ops.mkdir(parents=True, exist_ok=True)
    tmp = ops / f".{SERVING}.{os.getpid()}.tmp"
    tmp.write_text(
        json.dumps({"release_ref": release_ref, "build_id": build.build_id, "since": at}) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, ops / SERVING)
    _append(ops / SERVING_LOG, row)
    return row


def hold(ops: Path, reason: str) -> None:
    """Log a hold that has no build to record (no run record); never raises over unreadable ops state."""
    try:
        previous = serving(ops)
        kept = previous["release_ref"] if previous else None
    except GateStateUnreadable:
        kept = None
    _append(
        ops / SERVING_LOG,
        {"at": _now(None), "action": "hold", "build_id": None, "kept": kept, "reason": reason},
    )


def run(
    target: Path,
    ops: Path,
    *,
    expected: Expected | None = None,
    inputs: Mapping[str, Any] | None = None,
    run_date: str | None = None,
    problems: Sequence[str] = (),
    lake: Path | None = None,
    golive: Mapping[str, Any] | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """The CLI's check: (passed, plain-words message). Anything unreadable holds the release. `outputs` is the
    digest of the tables the build wrote (build_manifest.output_digest), recorded in its build manifest.

    With `inputs` (the pin) and `lake`, a build that passed is written to builds/<build_id>/build.json and
    builds/LATEST points at it. A hold writes no build manifest (the run log records it), so a hold for a passing
    reason never stops a later run of the same inputs, and it removes builds/LATEST, so nothing is published from
    an earlier pass. A manifest already there with other bytes holds the build."""
    try:
        build = read_build(target, expected=expected, inputs=inputs, problems=problems)
    except GateInputMissing as e:
        if lake is not None:
            bm.clear_latest(lake)
        hold(ops, str(e))
        return False, str(e)
    written: Path | None = None
    sha = None
    if inputs is not None and lake is not None and build.servable:
        try:
            written = bm.write_manifest(lake, bm.manifest_of(inputs, build, outputs))
            sha = bm.sha256_file(written)
        except bm.BuildManifestError as e:
            build = replace(build, input_problems=[*build.input_problems, str(e)])
    if lake is not None and not build.servable:
        bm.clear_latest(lake)
    try:
        row = decide(ops, build, run_date=run_date, manifest_sha256=sha, golive=golive)
    except GateStateUnreadable as e:
        if lake is not None:
            bm.clear_latest(lake)
        return False, f"The release is held: {e}. Restore the file from the ops dataset, then run again."
    where = f" Its build manifest is {written}." if written else ""
    if row["action"] == "pass":
        if written is not None and lake is not None:
            bm.point_latest(lake, build.build_id)
        warn = f", with {len(build.warnings)} warning(s)" if build.warnings else ""
        return (
            True,
            f"Build {build.build_id} passed the gate{warn}; it is served once its release is uploaded.{where}"
            + _golive_lines(golive),
        )
    kept = row["kept"] or "no release (none was served before)"
    return False, f"Build {build.build_id} is held: {row['reason'].rstrip('.')}. Still serving {kept}.{where}"


def _golive_lines(golive: Mapping[str, Any] | None) -> str:
    if not golive:
        return ""
    out = [
        f"Passed the go-live checks: {', '.join(golive['passed']) or 'none'}.",
    ]
    out += [f"Served, checks not passed yet: {k}: {'; '.join(v)}" for k, v in golive["pending"].items()]
    return "\n" + "\n".join(out)


def run_confirm(
    target: Path,
    ops: Path,
    release_ref: str,
    *,
    expected: Expected | None = None,
    inputs: Mapping[str, Any] | None = None,
    problems: Sequence[str] = (),
    lake: Path | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """The CLI's confirm, after the upload: (recorded, plain-words message). With `lake`, the build's manifest must
    be on disk with a passing verdict and, with `outputs`, the same digest of the tables the build wrote."""
    try:
        build = read_build(target, expected=expected, inputs=inputs, problems=problems)
        if lake is not None and build.servable:
            recorded = bm.read_manifest(bm.build_dir(lake, build.build_id) / bm.MANIFEST_FILE)
            if recorded["verdict"]["status"] != "pass":
                raise ValueError(f"build {build.build_id}'s build manifest records a hold, not a pass")
            if outputs is not None and recorded.get("outputs") != bm.recorded_outputs(outputs):
                raise ValueError(
                    f"the tables this run's digest describes are not the ones build {build.build_id}'s manifest "
                    "records, so the build that passed is not the one being confirmed; run the transform and the "
                    "gate again"
                )
        row = confirm(ops, build, release_ref)
    except (GateInputMissing, GateStateUnreadable, ValueError) as e:
        return False, f"{release_ref} was not recorded as served: {e}."
    previous = row["previous"] or "none"
    return True, f"{release_ref} is served (build {build.build_id}; before it: {previous})."
