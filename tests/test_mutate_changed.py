"""scripts/mutate_changed.py: the --list output for the CI matrix and the aggregate that applies the floor."""

from __future__ import annotations

import contextlib
import fnmatch
import importlib.util
import json
import os
import signal
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
A, B = "health_data_registry.a", "health_data_registry.b"

# Under mutmut (which sets MUTANT_UNDER_TEST before its stats run) the tests run in mutants/, whose package
# sources carry mutmut's trampolines, so splitting them gives a different split from the real one. This script is
# not mutated (scripts/ is outside [tool.mutmut] source_paths), so the tests that split real modules skip there
# and no mutant goes unnoticed.
reads_real_sources = pytest.mark.skipif(
    "MUTANT_UNDER_TEST" in os.environ,
    reason="mutants/ holds mutmut's trampolined copy of the package sources",
)


@pytest.fixture
def mc(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script, loaded fresh; its sys.modules entry (dataclasses look the module up by name) is undone."""
    spec = importlib.util.spec_from_file_location("mutate_changed", ROOT / "scripts" / "mutate_changed.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "mutate_changed", mod)
    spec.loader.exec_module(mod)
    # The tests never touch the real pyproject.toml (test_mutmut_scope_is_set_for_the_run_and_taken_out covers it),
    # nor parse the real tests for the import graph (test_tests_reaching_follows_imports_indirectly covers it).
    monkeypatch.setattr(mod, "mutmut_scope", lambda paths, tests: contextlib.nullcontext())
    monkeypatch.setattr(mod, "tests_reaching", lambda modules, root: [])
    return mod


def Shard(*args: Any, **kwargs: Any) -> Any:  # noqa: N802 - reads like the class it builds
    return sys.modules["mutate_changed"].ShardResult(*args, **kwargs)


# --list ----------------------------------------------------------------------------------------------------


@reads_real_sources
def test_list_json_is_one_sorted_line_without_init_files(mc: ModuleType) -> None:
    out = mc.list_json(
        [
            "health_data_registry.tools",
            "health_data_registry.__init__",
            "health_data_registry.adapters.socrata",
            "health_data_registry.adapters.__init__",
            "health_data_registry.tools",
        ]
    )
    assert "\n" not in out
    ids = json.loads(out)
    # socrata fits one shard, named after the module; tools.py is big enough to split into shards k of n.
    assert ids[0] == "health_data_registry.adapters.socrata"
    tools = ids[1:]
    assert len(tools) >= 2
    size = tools[0].rpartition("~")[2]
    h = mc.split_hash("health_data_registry.tools", mc.module_shards("health_data_registry.tools", int(size)))
    assert tools == [
        f"health_data_registry.tools#{k}of{len(tools)}@{h}~{size}" for k in range(1, len(tools) + 1)
    ]


def test_list_json_of_nothing_is_an_empty_array(mc: ModuleType) -> None:
    assert mc.list_json([]) == "[]"
    assert mc.list_json(["health_data_registry.__init__"]) == "[]"


@pytest.mark.parametrize(
    "name",
    [
        "health_data_registry.tools;rm -rf",
        "health_data_registry.$(id)",
        "health_data_registry.Tools",
        "other_pkg.tools",
        "health_data_registry",
        "health_data_registry..tools",
        "health_data_registry.tools ",
        "scripts.mutate_changed",
        "scripts.branch_hygiene.x",
    ],
)
def test_a_name_that_is_not_a_plain_module_is_refused(mc: ModuleType, name: str) -> None:
    with pytest.raises(ValueError, match="not a plain module name"):
        mc.list_json([name])


def test_the_branch_hygiene_script_is_mutated(mc: ModuleType) -> None:
    assert mc._module("scripts/branch_hygiene.py") == "scripts.branch_hygiene"
    # Not list_json on the real file: inside mutmut's sandbox the file is the mutated copy, which shards differently.
    assert mc.MODULE_NAME.fullmatch("scripts.branch_hygiene")
    assert mc.module_path("scripts.branch_hygiene") == mc.ROOT / "scripts" / "branch_hygiene.py"
    assert "scripts/branch_hygiene.py" in mc.PACKAGE_DIRS


@reads_real_sources
def test_list_all_prints_every_module_it_plans_as_json(
    mc: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Whatever the repo's size: each module is planned whole, or named as left out.
    out = tmp_path / "outputs"
    assert mc.main(["--list", "--all", "--github-output", str(out)]) == 0
    ids = json.loads(capsys.readouterr().out)
    values = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
    assert json.loads(values["modules"]) == ids
    modules = [mc.parse_shard_id(m)[0] for m in ids]
    left_out = json.loads(values["left_out"])
    assert sorted({*modules, *left_out}) == mc.all_modules()
    assert not set(modules) & set(left_out)
    assert modules == sorted(modules)
    assert not [m for m in modules if m.endswith("__init__")]
    assert mc.split_gaps(ids) == []
    assert len(ids) <= mc.load_config().jobs_per_run


# The planner: the shard size comes from the work and control_plane/mutation.toml -----------------------------


def _config(mc: ModuleType, monkeypatch: pytest.MonkeyPatch, **values: Any) -> None:
    """A config whose ordinary module shards run from 100 to 200 estimated mutants, on one run of 256 jobs."""
    config = {
        "github_matrix_job_limit": 256,
        "jobs_per_run": 256,
        "shard_minutes": 3,
        "setup_minutes": 1,
        "estimate_error": 1.0,
        "min_shard_minutes": 1,
        "mutants_per_minute": 100,
        "slow_modules": {},
        **values,
    }
    monkeypatch.setattr(mc, "load_config", lambda: mc.Config(**config))


def _synthetic_tree(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, count: int, **config: Any
) -> list[str]:
    """`count` synthetic modules of 120 estimated mutants each (two functions of 60), read from tmp_path: two
    shards each at 100 (_config), one from 120."""
    src = _source(1, 30)
    assert sum(est for _, est in mc.mutated_functions(src)) == 120
    mods = [f"health_data_registry.m{i:03d}" for i in range(count)]
    for m in mods:
        (tmp_path / f"{m}.py").write_text(src, encoding="utf-8")
    monkeypatch.setattr(mc, "module_path", lambda module: tmp_path / f"{module}.py")
    _config(mc, monkeypatch, **config)
    return mods


def test_the_shard_size_is_the_smallest_that_fits_the_jobs(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 200)
    # At the smallest size the run would need 400 shards, past one run's 256.
    assert sum(len(mc.module_shards(m)) for m in mods) == 400
    plan = mc.plan_shards(mods)
    assert plan.size == 120 and not plan.left_out  # computed, not a step of a list
    assert plan.shards == mods  # each module is now one whole shard
    assert mc.list_shards(mods) == plan.shards
    assert json.loads(mc.list_json(mods)) == plan.shards


def test_a_run_with_little_work_keeps_the_smallest_size(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 3)
    plan = mc.plan_shards(mods)
    assert plan.size == 100 and len(plan.shards) == 6  # not one shard of a few mutants per job


def test_a_shard_finds_its_split_again_from_the_size_in_its_id(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 150)
    big = "health_data_registry.big"
    (tmp_path / f"{big}.py").write_text(_source(6, 30), encoding="utf-8")
    plan = mc.plan_shards([*mods, big])
    listed = [s for s in plan.shards if mc.parse_shard_id(s)[0] == big]
    assert len(listed) > 1 and all(s.endswith(f"~{plan.size}") for s in listed)
    bins = mc.module_shards(big, plan.size)
    assert [mc.shard_globs(s) for s in listed] == [[u.glob(big) for u in b] for b in bins]
    with pytest.raises(ValueError, match="needs its size"):
        mc.shard_globs(listed[0].rpartition("~")[0])


def test_a_slow_module_gets_smaller_shards(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    slow = "health_data_registry.m000"
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 2, min_shard_minutes=1.5, slow_modules={slow: 50})
    ids = mc.plan_shards(mods).shards
    assert [mc.parse_shard_id(s)[0] for s in ids] == [slow, slow, mods[1]]


def test_a_plan_that_fits_no_size_is_partial_and_names_what_it_left_out(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 258)  # 258 whole modules even at the largest size
    plan = mc.plan_shards(mods)
    assert plan.size == 200 and plan.shards == mods[:256]
    assert plan.left_out == {mods[256]: 1, mods[257]: 1}
    assert mc.partial_report(plan) == (
        "PARTIAL RUN: the work does not fit 256 jobs of 3 minutes, even at the largest shard size. Planned 256"
        " shards of 256 modules. Not mutated by this run: 2 modules, which the next run takes first."
        f"\n  left out: {mods[256]} (1 shard)\n  left out: {mods[257]} (1 shard)"
    )


def test_a_partial_plan_takes_only_whole_modules_and_says_which_never_fit(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 4)
    big = "health_data_registry.big"
    (tmp_path / f"{big}.py").write_text(_source(12, 30), encoding="utf-8")
    size = len(mc.module_shards(big, 200))
    # One job less than big needs: it is left out whole, never in part, while the others fill the room.
    plan = mc.plan_shards([*mods, big], limit=size - 1)
    assert plan.left_out == {big: size} and plan.shards == mods
    assert f"left out: {big} ({size} shards, too big for any run)" in mc.partial_report(plan)
    assert mc.split_gaps(plan.shards) == []
    # The queue is taken first, then the changed modules, then the rest by name.
    plan = mc.plan_shards(mods, changed=[mods[3]], queue=[mods[2], "health_data_registry.gone"], limit=2)
    assert plan.shards == [mods[2], mods[3]] and list(plan.left_out) == [mods[0], mods[1]]


def _list_as_ci(mc: ModuleType, tmp_path: Path, queue: list[str] | None) -> tuple[list[str], list[str]]:
    """The plan job's command (--list --base, never --all): (modules planned, modules left out)."""
    record, out = tmp_path / "queue.json", tmp_path / "outputs"
    record.unlink(missing_ok=True)
    out.unlink(missing_ok=True)
    if queue is not None:
        record.write_text(json.dumps(queue), encoding="utf-8")
    assert mc.main(["--list", "--base", "b", "--queue", str(record), "--github-output", str(out)]) == 0
    values = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
    assert values["shard_minutes"] == "3"
    return json.loads(values["modules"]), json.loads(values["left_out"])


def test_successive_partial_runs_on_the_ci_path_reach_every_module(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 5, jobs_per_run=2)
    # The base doesn't move after a partial run, so every run finds the same changed modules.
    monkeypatch.setattr(mc, "changed_modules", lambda base: mods)
    monkeypatch.setattr(mc, "set_scope", lambda modules, base: None)
    planned, left = _list_as_ci(mc, tmp_path, None)
    assert planned == mods[:2] and left == mods[2:]
    err = capsys.readouterr().err
    assert "::warning::Partial mutation run: 3 modules are left out" in err and f"left out: {mods[4]}" in err
    planned, left = _list_as_ci(mc, tmp_path, left)
    assert planned == mods[2:4] and left == [mods[4], mods[0], mods[1]]  # the oldest first
    planned, left = _list_as_ci(mc, tmp_path, left)
    assert planned == [mods[0], mods[4]] and left == [mods[1], mods[2], mods[3]]


def test_a_complete_list_leaves_nothing_out_and_warns_of_nothing(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 3)
    monkeypatch.setattr(mc, "changed_modules", lambda base: mods)
    monkeypatch.setattr(mc, "set_scope", lambda modules, base: None)
    planned, left = _list_as_ci(mc, tmp_path, None)
    assert list(dict.fromkeys(mc.parse_shard_id(i)[0] for i in planned)) == mods and left == []
    assert capsys.readouterr().err == ""


def test_list_all_takes_changed_modules_first_when_partial(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 258)
    monkeypatch.setattr(mc, "all_modules", lambda: mods)
    monkeypatch.setattr(mc, "changed_modules", lambda base: [mods[257]])
    assert mc.main(["--list", "--all"]) == 0
    assert json.loads(capsys.readouterr().out) == [*mods[:255], mods[257]]

    def unknown(base: str) -> list[str]:
        raise ValueError("No merge base")

    monkeypatch.setattr(mc, "changed_modules", unknown)
    assert mc.main(["--list", "--all"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == mods[:256] and "planned by name" in out.err


@pytest.mark.parametrize("queue", ['{"a": 1}', "[1]", "not json"])
def test_a_queue_that_is_not_a_list_of_names_fails_the_plan(
    mc: ModuleType, tmp_path: Path, queue: str
) -> None:
    (tmp_path / "queue.json").write_text(queue, encoding="utf-8")
    with pytest.raises(ValueError):
        mc.read_queue(tmp_path / "queue.json")


def test_a_local_run_has_no_job_limit(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mods = _synthetic_tree(mc, monkeypatch, tmp_path, 300)
    monkeypatch.setattr(mc, "all_modules", lambda: mods)
    ran: list[str] = []

    def run(shards: list[str], *_: object) -> Any:
        ran.extend(shards)
        return Shard(modules=shards)

    monkeypatch.setattr(mc, "run_mutmut", run)
    assert mc.main(["--all"]) == 0
    assert {mc.parse_shard_id(s)[0] for s in ran} == set(mods)


# control_plane/mutation.toml ---------------------------------------------------------------------------------


def test_the_config_is_read_and_its_sizes_stay_inside_the_job_time(mc: ModuleType) -> None:
    config = mc.load_config()
    assert config.jobs_per_run <= config.github_matrix_job_limit
    for module in [*config.slow_modules, "health_data_registry.tools"]:
        worst = config.size(module, config.largest) * config.estimate_error / config.rate(module)
        assert config.setup_minutes + worst <= config.shard_minutes


GOOD_CONFIG = """jobs_per_run = 10
shard_minutes = 90
setup_minutes = 7
estimate_error = 1.3
min_shard_minutes = 8
mutants_per_minute = 54
"""


def test_the_matrix_limit_is_githubs_unless_the_config_says(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "mutation.toml"
    path.write_text(GOOD_CONFIG, encoding="utf-8")
    monkeypatch.setattr(mc, "CONFIG", path)
    assert mc.load_config().github_matrix_job_limit == mc.GITHUB_MATRIX_JOB_LIMIT == 256


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("jobs_per_run = 10", "jobs_per_run = 300", "over github_matrix_job_limit"),
        ("jobs_per_run = 10", "jobs_per_run = 0", "jobs_per_run must be a whole number above 0"),
        ("jobs_per_run = 10\n", "", "jobs_per_run must be"),
        ("shard_minutes = 90", "shard_minutes = 9.5", "shard_minutes must be a whole number"),
        ("shard_minutes = 90", "shard_minutes = 12", "leaves no room"),
        ("estimate_error = 1.3", "estimate_error = true", "estimate_error must be a number"),
        ("estimate_error = 1.3", "estimate_error = nan", "estimate_error must be a number"),
        ("jobs_per_run = 10", "jobs_per_run = 10\nslow_modules = 3", "must be a table"),
        ("jobs_per_run = 10", "jobs_per_run =", "could not be read"),
    ],
)
def test_a_config_that_cannot_be_right_fails_the_plan_in_plain_words(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, old: str, new: str, message: str
) -> None:
    path = tmp_path / "mutation.toml"
    path.write_text(GOOD_CONFIG.replace(old, new), encoding="utf-8")
    monkeypatch.setattr(mc, "CONFIG", path)
    with pytest.raises(ValueError, match=message):
        mc.load_config()


@reads_real_sources
def test_all_modules_is_what_list_all_mutates(mc: ModuleType) -> None:
    mods = mc.all_modules()
    assert "health_data_registry.tools" in mods and "scripts.branch_hygiene" in mods
    assert mods == sorted(set(mods))


def test_module_mode_needs_a_report_path(mc: ModuleType) -> None:
    with pytest.raises(SystemExit):
        mc.main(["--module", "health_data_registry.tools"])


def test_module_mode_refuses_an_init_file(mc: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        mc.main(["--module", "health_data_registry.__init__", "--report", str(tmp_path / "r.json")])


# mutmut results parsing ------------------------------------------------------------------------------------


def test_parse_results_counts_only_the_named_modules(mc: ModuleType) -> None:
    text = "\n".join(
        [
            "health_data_registry.tools.x__mutmut_1: killed",
            "health_data_registry.tools.x__mutmut_2: survived",
            "health_data_registry.tools.x__mutmut_3: timeout",
            "health_data_registry.tools.x__mutmut_4: suspicious",
            "health_data_registry.tools.x__mutmut_5: no tests",
            "health_data_registry.toolsx.y__mutmut_1: killed",
            "health_data_registry.query.z__mutmut_1: killed",
        ]
    )
    r = mc.parse_results(text, ["health_data_registry.tools"])
    assert (r.killed, r.survived, r.incomplete) == (1, 4, 0)
    assert r.survivors[0] == "health_data_registry.tools.x__mutmut_2: survived"


def test_mutants_no_test_reaches_lower_the_score(mc: ModuleType) -> None:
    # 10 killed and 90 that no test runs: 10%, never 100%.
    text = "\n".join(
        [f"health_data_registry.a.f__mutmut_{i}: killed" for i in range(10)]
        + [f"health_data_registry.a.f__mutmut_{i}: no tests" for i in range(10, 100)]
    )
    r = mc.parse_results(text, [A])
    assert (r.killed, r.checked) == (10, 100)
    ok, lines = mc.aggregate([r], 70.0, [A])
    assert not ok
    assert "10.0% (10 killed of 100)" in lines[-1]


@pytest.mark.parametrize("status", ["skipped", "timeout", "suspicious", "a status mutmut adds later"])
def test_every_status_but_a_kill_counts_against_the_score(mc: ModuleType, status: str) -> None:
    r = mc.parse_results(f"health_data_registry.a.f__mutmut_1: {status}", [A])
    assert (r.killed, r.survived, r.incomplete) == (0, 1, 0)


def test_a_mutant_the_type_checker_caught_counts_as_killed(mc: ModuleType) -> None:
    r = mc.parse_results("health_data_registry.a.f__mutmut_1: caught by type check", [A])
    assert (r.killed, r.survived) == (1, 0)


@pytest.mark.parametrize("status", ["not checked", "check was interrupted by user", "segfault"])
def test_a_run_that_did_not_finish_fails_its_shard(mc: ModuleType, status: str) -> None:
    text = "\n".join(
        [f"health_data_registry.a.f__mutmut_{i}: killed" for i in range(99)]
        + [f"health_data_registry.a.f__mutmut_99: {status}"]
    )
    r = mc.parse_results(text, [A])
    assert r.incomplete == 1
    assert mc.shard_failure(r)
    ok, lines = mc.aggregate([r], 70.0, [A])
    assert not ok
    assert any(line.startswith("FAILED") and "did not finish" in line for line in lines)


# aggregation -----------------------------------------------------------------------------------------------


def test_the_floor_applies_to_the_total_not_each_shard(mc: ModuleType) -> None:
    # a: 10 of 20 (50%), b: 60 of 80 (75%); total 70 of 100 = 70%, which meets a 70% floor.
    shards = [Shard([A], killed=10, survived=10), Shard([B], killed=60, survived=20)]
    ok, lines = mc.aggregate(shards, 70.0, [A, B])
    assert ok
    assert "70.0% (70 killed of 100)" in lines[-1]


def test_just_under_the_floor_fails(mc: ModuleType) -> None:
    shards = [Shard([A], killed=69, survived=31)]
    ok, lines = mc.aggregate(shards, 70.0, [A])
    assert not ok
    assert "69.0% (69 killed of 100)" in lines[-1]


def test_the_score_is_not_an_average_of_shard_scores(mc: ModuleType) -> None:
    # Average of shard scores would be (100% + 50%) / 2 = 75%; the weighted total is 11 of 20 = 55%.
    shards = [Shard([A], killed=1, survived=0), Shard([B], killed=10, survived=9)]
    ok, lines = mc.aggregate(shards, 70.0, [A, B])
    assert not ok
    assert "55.0% (11 killed of 20)" in lines[-1]


def test_a_failed_baseline_fails_even_above_the_floor(mc: ModuleType) -> None:
    shards = [Shard([A], killed=100, survived=0), Shard([B], baseline_ok=False)]
    ok, lines = mc.aggregate(shards, 70.0, [A, B])
    assert not ok
    assert any(B in line and "baseline" in line for line in lines)


def test_a_clean_shard_with_nothing_to_mutate_passes(mc: ModuleType) -> None:
    # B is constants only: its baseline ran clean and it has no mutant. The score is A's alone.
    shards = [Shard([A], killed=80, survived=20), Shard([B])]
    ok, lines = mc.aggregate(shards, 70.0, [A, B])
    assert ok
    assert not any(line.startswith("FAILED") for line in lines)
    assert "80.0% (80 killed of 100)" in lines[-1]


def test_only_modules_with_nothing_to_mutate_pass(mc: ModuleType) -> None:
    ok, lines = mc.aggregate([Shard([A]), Shard([B])], 70.0, [A, B])
    assert ok
    assert "Nothing to mutate" in lines[-1]


def test_aggregate_prints_one_line_per_mutant_not_killed(mc: ModuleType) -> None:
    survivors = ["a.f__mutmut_2: survived", "a.f__mutmut_3: no tests"]
    _, lines = mc.aggregate([Shard([A], killed=1, survived=2, survivors=survivors)], 70.0, [A])
    assert "not killed: a.f__mutmut_2: survived" in lines
    assert "not killed: a.f__mutmut_3: no tests" in lines


def test_a_missing_shard_report_fails(mc: ModuleType) -> None:
    ok, lines = mc.aggregate([Shard([A], killed=100, survived=0)], 70.0, [A, B])
    assert not ok
    assert any(B in line and "no shard report" in line for line in lines)


def test_no_mutant_checked_anywhere_fails(mc: ModuleType) -> None:
    ok, lines = mc.aggregate([Shard([A], baseline_ok=False)], 70.0, [A])
    assert not ok
    assert "a shard failed" in lines[-1]


def test_no_changed_module_passes(mc: ModuleType) -> None:
    ok, lines = mc.aggregate([], 70.0, [])
    assert ok
    assert lines == ["No changed functions to mutate."]


def test_expected_modules_with_no_reports_fail(mc: ModuleType) -> None:
    ok, _ = mc.aggregate([], 70.0, [A])
    assert not ok


# reports on disk -------------------------------------------------------------------------------------------


def _write(d: Path, shard: Any) -> None:
    (d / f"{shard.modules[0]}.json").write_text(json.dumps(asdict(shard)), encoding="utf-8")


def test_aggregate_mode_reads_the_reports(
    mc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, Shard([A], killed=8, survived=2, survivors=["x"]))
    _write(tmp_path, Shard([B], killed=6, survived=4))
    expect = json.dumps([A, B])
    assert mc.main(["--aggregate", str(tmp_path), "--expect", expect, "--floor", "70"]) == 0
    assert "70.0% (14 killed of 20)" in capsys.readouterr().out
    assert mc.main(["--aggregate", str(tmp_path), "--expect", expect, "--floor", "71"]) == 1


def test_aggregate_mode_fails_on_a_missing_report(mc: ModuleType, tmp_path: Path) -> None:
    _write(tmp_path, Shard([A], killed=10, survived=0))
    assert mc.main(["--aggregate", str(tmp_path), "--expect", json.dumps([A, B])]) == 1


def test_aggregate_mode_with_nothing_expected_passes(mc: ModuleType, tmp_path: Path) -> None:
    assert mc.main(["--aggregate", str(tmp_path), "--expect", "[]"]) == 0


def test_aggregate_mode_needs_expect(mc: ModuleType, tmp_path: Path) -> None:
    _write(tmp_path, Shard([A], killed=10, survived=0))
    with pytest.raises(SystemExit) as exc:
        mc.main(["--aggregate", str(tmp_path)])
    assert exc.value.code == 2


def test_module_mode_with_nothing_to_mutate_passes(
    mc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mc, "run_mutmut", lambda mods, *_: mc.ShardResult(modules=mods))
    report = tmp_path / "r.json"
    assert mc.main(["--module", "health_data_registry.tools", "--report", str(report)]) == 0
    assert "nothing to mutate" in capsys.readouterr().out
    assert json.loads(report.read_text(encoding="utf-8"))["killed"] == 0


def test_module_mode_fails_a_failed_baseline(
    mc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mc, "run_mutmut", lambda mods, *_: mc.ShardResult(modules=mods, baseline_ok=False))
    assert mc.main(["--module", "health_data_registry.tools", "--report", str(tmp_path / "r.json")]) == 1


@reads_real_sources  # splits a real module, which mutants/ holds trampolined
def test_local_mode_applies_the_same_rule(mc: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # A changed module with nothing to mutate passes locally, as its shard does in CI.
    monkeypatch.setattr(mc, "changed_modules", lambda base: ["health_data_registry.tools"])
    monkeypatch.setattr(mc, "set_scope", lambda mods, base: None)  # unscoped: the module's one whole shard
    # One shard whatever tools.py holds: inside mutmut's mutants/ tree this test reads the mutated tools.py, whose
    # trampolines would otherwise split into more shards than one CI matrix runs.
    _config(mc, monkeypatch, shard_minutes=10**7, min_shard_minutes=10**5)
    monkeypatch.setattr(mc, "run_mutmut", lambda mods, *_: mc.ShardResult(modules=mods))
    assert mc.main([]) == 0
    monkeypatch.setattr(mc, "run_mutmut", lambda mods, *_: mc.ShardResult(modules=mods, baseline_ok=False))
    assert mc.main([]) == 1


def test_a_report_must_say_its_baseline_passed(mc: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text(
        json.dumps(
            {
                "modules": [A],
                "killed": 10,
                "survived": 0,
                "baseline_ok": "yes",
                "incomplete": 0,
                "unassigned": [],
            }
        ),
        encoding="utf-8",
    )
    [shard] = mc.load_reports(tmp_path)
    assert shard.baseline_ok is False


def test_an_unreadable_report_is_an_error_not_a_zero(mc: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text('{"modules": ["x"]}', encoding="utf-8")
    with pytest.raises(KeyError):
        mc.load_reports(tmp_path)


# The eval scorer is mutated too ----------------------------------------------------------------------------


@reads_real_sources
def test_an_eval_module_is_listed_and_accepted(mc: ModuleType) -> None:
    ids = json.loads(mc.list_json(["eval.stats", "eval.__init__", "health_data_registry.geo"]))
    assert list(dict.fromkeys(mc.parse_shard_id(i)[0] for i in ids)) == [
        "eval.stats",
        "health_data_registry.geo",
    ]
    assert mc._module("eval/numbers.py") == "eval.numbers"
    assert mc._module("src/health_data_registry/tools.py") == "health_data_registry.tools"
    assert {"eval.scorer", "eval.numbers", "eval.report", "eval.stats"} <= set(mc.all_modules())
    r = mc.parse_results(
        "eval.scorer.x_f__mutmut_1: killed\neval.scorerx.y__mutmut_1: killed", ["eval.scorer"]
    )
    assert (r.killed, r.survived) == (1, 0)


@pytest.mark.parametrize("name", ["eval", "eval.Scorer", "eval.scorer;id", "evaluation.scorer"])
def test_an_eval_name_that_is_not_a_plain_module_is_refused(mc: ModuleType, name: str) -> None:
    with pytest.raises(ValueError, match="not a plain module name"):
        mc.list_json([name])


# Splitting a big module into shards ------------------------------------------------------------------------

SEP = "\u01c1"


def _source(n_funcs: int, size: int) -> str:
    """A synthetic module: n_funcs top-level functions and one class, each with about `size` mutants, and one
    decorated function mutmut leaves alone."""
    body = "\n".join(f"    x = {i}" for i in range(size))
    funcs = [f"def f{i}():\n{body}\n    return x\n" for i in range(n_funcs)]
    method_body = "\n".join(f"        x = {i}" for i in range(size))
    cls = f"class C:\n    def m(self):\n{method_body}\n        return x\n"
    deco = "@decorator\ndef skipped():\n    return 1\n"
    return "\n\n".join([*funcs, cls, deco])


def _names(module: str, source: str, mc: ModuleType, per_function: int) -> list[str]:
    """Mutant names as mutmut makes them: <module>.<key>__mutmut_<n>, n from 1."""
    return [
        f"{module}.{key}__mutmut_{n}"
        for key, _ in mc.mutated_functions(source)
        for n in range(1, per_function + 1)
    ]


def _shard_of(name: str, module: str, bins: list[Any]) -> list[int]:
    return [i for i, b in enumerate(bins) if any(fnmatch.fnmatchcase(name, u.glob(module)) for u in b)]


def test_the_split_covers_every_mutant_exactly_once(mc: ModuleType) -> None:
    src = _source(12, 40)
    bins = mc.split_module(src, 100)
    assert len(bins) > 1
    names = _names(A, src, mc, 137)  # 137: numbers ending in every digit, and past 100
    assert all(len(_shard_of(n, A, bins)) == 1 for n in names)
    assert mc.unassigned_mutants(names, A, bins) == []


def test_the_split_is_deterministic_and_ignores_function_order(mc: ModuleType) -> None:
    src = _source(9, 30)
    first = mc.split_module(src, 80)
    assert mc.split_module(src, 80) == first
    reordered = "\n\n".join(reversed(src.split("\n\n")))
    assert mc.split_module(reordered, 80) == first


def test_each_shard_stays_within_the_target(mc: ModuleType) -> None:
    bins = mc.split_module(_source(20, 25), 120)
    loads = [sum(u.weight for u in b) for b in bins]
    assert max(loads) <= 120
    # the fewest shards that fit: packed into one fewer, some shard would be over the target
    weighted = [u for b in bins for u in b if u.weight > 0]
    assert max(sum(u.weight for u in b) for b in mc._pack(weighted, len(bins) - 1)) > 120


def test_a_module_that_fits_is_one_shard_named_after_it(mc: ModuleType) -> None:
    src = _source(3, 10)
    assert len(mc.split_module(src, 500)) == 1
    assert mc.shard_ids(A, mc.split_module(src, 500), 500) == [A]
    bins = mc.split_module(_source(3, 40), 50)
    h = mc.split_hash(A, bins)
    assert len(h) == 12
    assert mc.shard_ids(A, bins, 100) == [f"{A}#{k}of{len(bins)}@{h}~100" for k in range(1, len(bins) + 1)]


def test_a_function_bigger_than_a_shard_is_split_by_last_digit(mc: ModuleType) -> None:
    src = _source(1, 150)  # about 300 mutants: three parts of a 100-mutant shard
    bins = mc.split_module(src, 100)
    parts = [u for b in bins for u in b if u.key == "x_f0"]
    assert sorted(u.digits for u in parts) == ["0123", "456", "789"]
    assert len({i for i, b in enumerate(bins) for u in b if u.key == "x_f0"}) == 3
    assert mc.unassigned_mutants(_names(A, src, mc, 250), A, bins) == []


@pytest.mark.parametrize("parts", range(1, 11))
def test_digit_groups_partition_the_ten_digits(mc: ModuleType, parts: int) -> None:
    groups = mc.digit_groups(parts)
    assert len(groups) == parts
    assert "".join(groups) == "0123456789"
    assert max(map(len, groups)) - min(map(len, groups)) <= 1


def test_methods_use_mutmut_keys_and_decorated_functions_carry_no_weight(mc: ModuleType) -> None:
    funcs = dict(mc.mutated_functions(_source(1, 5)))
    assert f"x{SEP}C{SEP}m" in funcs
    assert funcs["x_skipped"] == 0
    assert funcs["x_f0"] >= 5


def test_a_mutant_outside_the_split_is_reported(mc: ModuleType) -> None:
    bins = mc.split_module(_source(6, 40), 100)
    stray = [f"{A}.x_new_function__mutmut_1", f"{B}.x_f__mutmut_1"]
    assert mc.unassigned_mutants(stray, A, bins) == [f"{A}.x_new_function__mutmut_1: matches 0 shards"]


def check_real_split(mc: ModuleType, module: str) -> None:
    """mutmut's own generator, no test run: every mutant it makes of the module is in exactly one shard. Each real
    module's case is its own test file (test_mutate_changed_split_*.py), so CI's shards run the slow cases apart."""
    from mutmut.mutation.file_mutation import mutate_file_contents

    path = mc.module_path(module)
    made = mutate_file_contents(str(path), path.read_text(encoding="utf-8")).mutant_names
    names = [f"{module}.{n}" for n in made]
    bins = mc.module_shards(module)
    assert len(bins) > 1
    assert names
    assert mc.unassigned_mutants(names, module, bins) == []


# Shard ids -------------------------------------------------------------------------------------------------


def test_shard_ids_parse(mc: ModuleType) -> None:
    assert mc.parse_shard_id("health_data_registry.registry#3of4") == ("health_data_registry.registry", 3, 4)
    assert mc.parse_shard_id("eval.scorer") == ("eval.scorer", 1, 1)


@pytest.mark.parametrize(
    "shard",
    [
        "health_data_registry.tools#0of2",
        "health_data_registry.tools#3of2",
        "health_data_registry.tools#1of1",
        "health_data_registry.tools#01of2",
        "health_data_registry.tools#1of2;id",
        "health_data_registry.tools#1of2 ",
        "health_data_registry.tools#1",
        "health_data_registry.$(id)#1of2",
        "other_pkg.tools#1of2",
    ],
)
def test_a_malformed_shard_id_is_refused(mc: ModuleType, shard: str) -> None:
    with pytest.raises(ValueError):
        mc.parse_shard_id(shard)


@reads_real_sources
def test_a_shard_id_from_another_version_of_the_source_is_refused(mc: ModuleType) -> None:
    bins = mc.module_shards("health_data_registry.tools", 440)
    n, h = len(bins), mc.split_hash("health_data_registry.tools", bins)
    assert mc.shard_globs(f"health_data_registry.tools#1of{n}@{h}~440")
    with pytest.raises(ValueError, match="now splits into"):
        mc.shard_globs(f"health_data_registry.tools#1of{n + 1}@{h}~440")
    with pytest.raises(ValueError, match="needs its split hash"):
        mc.shard_globs(f"health_data_registry.tools#1of{n}")


@reads_real_sources
def test_module_mode_fails_closed_on_a_stale_shard_id(mc: ModuleType, tmp_path: Path) -> None:
    report = tmp_path / "r.json"
    assert mc.main(["--module", "health_data_registry.tools#1of99", "--report", str(report)]) == 1
    assert json.loads(report.read_text(encoding="utf-8"))["baseline_ok"] is False


def test_module_mode_refuses_a_malformed_shard_id(mc: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        mc.main(["--module", "health_data_registry.tools#2of1", "--report", str(tmp_path / "r.json")])


# One shard of a split module, end to end (mutmut replaced) -------------------------------------------------


def _split_a(mc: ModuleType, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Any]:
    """Module A's source and its split at 100 estimated mutants, which module_shards then returns."""
    src = _source(6, 40)
    monkeypatch.setattr(mc, "module_shards", lambda module, size=None: mc.split_module(src, 100))
    return src, mc.split_module(src, 100)


def test_a_shard_runs_and_counts_only_its_own_mutants(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, bins = _split_a(mc, monkeypatch)
    first = mc.shard_ids(A, bins, 100)[0]
    names = _names(A, src, mc, 23)
    mine = [x for x in names if _shard_of(x, A, bins) == [0]]
    # Other shards' mutants are `not checked` in this run: they are not this shard's, so they never count.
    lines = [f"    {x}: {'killed' if x in mine else 'not checked'}" for x in names]
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        calls.append(cmd)
        return SimpleNamespace(
            returncode=0, stdout="\n".join(lines) if cmd[1] == "results" else "", stderr=""
        )

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    r = mc.run_mutmut([first])
    assert calls[0][:2] == ["mutmut", "run"]
    assert calls[0][2:] == [u.glob(A) for u in bins[0]]
    assert (r.killed, r.survived, r.incomplete, r.unassigned) == (len(mine), 0, 0, [])
    assert mc.shard_failure(r) is None

    # A mutant of the module that no shard covers fails the shard, whatever its score.
    lines.append(f"    {A}.x_unknown__mutmut_1: not checked")
    r = mc.run_mutmut([first])
    assert r.unassigned == [f"{A}.x_unknown__mutmut_1: matches 0 shards"]
    assert "in no shard" in mc.shard_failure(r)


# Aggregating split modules ---------------------------------------------------------------------------------


def test_every_shard_of_a_split_module_must_report(mc: ModuleType) -> None:
    ids = [f"{A}#1of3", f"{A}#2of3", f"{A}#3of3", B]
    shards = [Shard([s], killed=10) for s in ids]
    assert mc.aggregate(shards, 70.0, ids)[0]
    ok, lines = mc.aggregate([s for s in shards if s.modules != [f"{A}#2of3"]], 70.0, ids)
    assert not ok
    assert f"FAILED {A}#2of3: no shard report (the shard was cancelled, timed out or never ran)" in lines


@pytest.mark.parametrize(
    "expected",
    [
        [f"{A}#1of3", f"{A}#3of3"],
        [f"{A}#1of2", f"{A}#2of3", f"{A}#3of3"],
        [A, f"{A}#1of2", f"{A}#2of2"],
    ],
)
def test_an_expect_list_with_part_of_a_split_fails(mc: ModuleType, expected: list[str]) -> None:
    shards = [Shard([s], killed=10) for s in expected]
    ok, lines = mc.aggregate(shards, 70.0, expected)
    assert not ok
    assert any("not one complete split" in line for line in lines)


def test_a_shard_with_an_unassigned_mutant_fails_the_aggregate(mc: ModuleType) -> None:
    ids = [f"{A}#1of2", f"{A}#2of2"]
    shards = [Shard([ids[0]], killed=10), Shard([ids[1]], killed=10, unassigned=["x: matches 0 shards"])]
    ok, lines = mc.aggregate(shards, 70.0, ids)
    assert not ok
    assert any("in no shard, or in several" in line for line in lines)


def test_aggregate_mode_reads_shard_reports_with_hash_names(mc: ModuleType, tmp_path: Path) -> None:
    ids = [f"{A}#1of2", f"{A}#2of2"]
    for s in ids:
        _write(tmp_path, Shard([s], killed=9, survived=1))
    assert (tmp_path / f"{A}#1of2.json").exists()
    assert mc.main(["--aggregate", str(tmp_path), "--expect", json.dumps(ids)]) == 0
    assert mc.main(["--aggregate", str(tmp_path), "--expect", json.dumps([*ids, f"{A}#3of3"])]) == 1


@pytest.mark.parametrize("expect", [json.dumps([f"{A}#1of2;id"]), "[1]", "not json"])
def test_aggregate_mode_refuses_a_malformed_expect(
    mc: ModuleType, tmp_path: Path, expect: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # A one-line usage error, as --module gives, never a traceback.
    with pytest.raises(SystemExit) as exc:
        mc.main(["--aggregate", str(tmp_path), "--expect", expect])
    assert exc.value.code == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert err[-1].startswith("pytest: error: --expect: ") or "error: --expect: " in err[-1]
    assert "Traceback" not in "\n".join(err)


def test_a_report_without_the_unassigned_field_is_an_error(mc: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text(
        json.dumps({"modules": [A], "killed": 1, "survived": 0, "baseline_ok": True, "incomplete": 0}),
        encoding="utf-8",
    )
    with pytest.raises(KeyError):
        mc.load_reports(tmp_path)


# Findings of the review round on PR #83 ---------------------------------------------------------------------


def _one_function(size: int, name: str = "big") -> str:
    body = "\n".join(f"    x = {i}" for i in range(size))
    return f"def {name}():\n{body}\n    return x\n"


def test_one_very_big_function_never_makes_an_empty_shard(mc: ModuleType) -> None:
    # About 1,200 estimated mutants with a target of 100: twelve shards' worth, but only ten digit parts.
    src = _one_function(600)
    bins = mc.split_module(src, 100)
    assert 1 < len(bins) <= 10
    assert all(b for b in bins)
    assert all([u.glob(A) for u in b] for b in bins)
    assert mc.unassigned_mutants([f"{A}.x_big__mutmut_{n}" for n in range(1, 1300)], A, bins) == []


def test_mutmut_is_never_run_with_no_names(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(mc, "shard_globs", lambda shard: [])
    monkeypatch.setattr(mc.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    with pytest.raises(ValueError, match="no mutant names"):
        mc.run_mutmut([f"{A}#1of2@{'0' * 12}"])
    report = tmp_path / "r.json"
    assert mc.main(["--module", f"{A}#1of2@{'0' * 12}", "--report", str(report)]) == 1
    assert json.loads(report.read_text(encoding="utf-8"))["baseline_ok"] is False
    assert calls == []


@pytest.mark.parametrize(
    "src",
    [
        "def f():  # pragma: no mutate block\n    x = 1\n    return x + 2\n",
        "def f():\n    # pragma: no mutate block\n    x = 1\n    return x + 2\n",
        "def f():\n    # pragma: no mutate start\n    x = 1\n    return x + 2\n    # pragma: no mutate end\n",
        "def f():\n    x = 1  # pragma: no mutate\n    return x + 2  # pragma: no mutate\n",
        "def f():  # pragma: no cover\n    x = 1\n    return x + 2\n",
        "class C:\n    def __new__(cls):\n        return 1 + 2\n",
        "class C(Enum):\n    def __init__(self):\n        self.x = 1 + 2\n",
        "class C(enum.Enum):\n    def _generate_next_value_(name):\n        return 1 + 2\n",
        "def f(xs):\n    return len(xs[1:2])\n",
        "def f(xs):\n    return isinstance(xs, (1, 2))\n",
    ],
)
def test_a_function_mutmut_never_mutates_weighs_nothing(mc: ModuleType, src: str) -> None:
    assert [w for _, w in mc.mutated_functions(src)] == [0]


def test_a_pragma_on_one_line_leaves_the_rest_of_the_function_weighed(mc: ModuleType) -> None:
    funcs = dict(mc.mutated_functions("def f():\n    x = 1  # pragma: no mutate\n    return x + 2\n"))
    assert funcs["x_f"] == 2  # x + 2: the operator and the constant, not the assignment


def test_functions_never_mutated_do_not_make_a_shard_of_their_own(mc: ModuleType) -> None:
    skipped = "\n\n".join(
        f"def s{i}():  # pragma: no mutate block\n{_one_function(60)[10:]}" for i in range(6)
    )
    src = "\n\n".join([_one_function(40, "a"), _one_function(40, "b"), skipped])
    bins = mc.split_module(src, 100)
    assert len(bins) == 2
    assert all(any(u.weight > 0 for u in b) for b in bins)


def test_a_shard_whose_names_match_no_mutant_has_nothing_to_mutate(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src, bins = _split_a(mc, monkeypatch)
    ids = mc.shard_ids(A, bins, 100)
    others = [x for x in _names(A, src, mc, 23) if _shard_of(x, A, bins) != [0]]
    results = "\n".join(f"    {x}: not checked" for x in others)

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[1] == "results":
            return SimpleNamespace(returncode=0, stdout=results, stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr=f"AssertionError: {mc.NOTHING_MATCHES}\n")

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    report = tmp_path / "r.json"
    assert mc.main(["--module", ids[0], "--report", str(report)]) == 0
    out = capsys.readouterr().out
    assert "nothing to mutate" in out
    assert "baseline" not in out
    assert json.loads(report.read_text(encoding="utf-8"))["baseline_ok"] is True

    # Any other failure of the run is still a failed baseline.
    monkeypatch.setattr(
        mc.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="tests failed"),
    )
    assert mc.main(["--module", ids[0], "--report", str(report)]) == 1
    assert json.loads(report.read_text(encoding="utf-8"))["baseline_ok"] is False


def test_overload_stubs_and_their_function_are_one_unit(mc: ModuleType) -> None:
    stubs = "@overload\ndef big(x: int) -> int: ...\n\n\n@overload\ndef big(x: str) -> str: ...\n"
    src = "\n\n".join(
        [stubs, _one_function(150), _one_function(40, "small"), "@overload\ndef small(): ...\n"]
    )
    keys = [k for k, _ in mc.mutated_functions(src)]
    assert keys == ["x_big", "x_small"]
    bins = mc.split_module(src, 100)
    assert len(bins) > 1
    names = [f"{A}.x_{f}__mutmut_{n}" for f in ("big", "small") for n in range(1, 400)]
    assert all(len(_shard_of(n, A, bins)) == 1 for n in names)
    assert mc.unassigned_mutants(names, A, bins) == []


def test_a_split_that_moved_functions_is_refused_even_with_the_same_count(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = "\n\n".join(_one_function(n, f"f{n}") for n in (30, 25, 20, 15))
    after = "\n\n".join(_one_function(n, f"f{n}") for n in (30, 25, 20, 16, 2))
    old, new = mc.split_module(before, 60), mc.split_module(after, 60)
    assert len(old) == len(new)
    assert mc.split_hash(A, old) != mc.split_hash(A, new)
    listed = mc.shard_ids(A, old, 60)
    monkeypatch.setattr(mc, "module_shards", lambda module, size=None: new)
    with pytest.raises(ValueError, match="splits differently"):
        mc.shard_globs(listed[0])
    monkeypatch.setattr(mc, "module_shards", lambda module, size=None: old)
    assert mc.shard_globs(listed[0]) == [u.glob(A) for u in old[0]]


def test_an_expect_list_mixing_two_splits_of_a_module_fails(mc: ModuleType) -> None:
    ids = [f"{A}#1of2@{'a' * 12}", f"{A}#2of2@{'b' * 12}"]
    assert mc.split_gaps(ids) == [f"{A}: the expected shards [1, 2] are not one complete split of it"]
    assert mc.split_gaps([f"{A}#1of2@{'a' * 12}", f"{A}#2of2@{'a' * 12}"]) == []


def _jobs() -> tuple[str, str]:
    wf = (ROOT / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8")
    list_job = wf.split("\n  plan:", 1)[1].split("\n  stats:", 1)[0]
    shard_job = wf.split("\n  shard:", 1)[1].split("\n  result:", 1)[0]
    return list_job, shard_job


@reads_real_sources  # .github/ is not copied into mutants/
def test_the_list_job_splits_with_the_shards_python() -> None:
    list_job, shard_job = _jobs()
    pin = 'python-version: "3.13"'
    assert pin in list_job and pin in shard_job
    assert "python3 scripts/mutate_changed.py" not in list_job
    assert "uv run --no-project python scripts/mutate_changed.py --list" in list_job


@reads_real_sources  # .github/ is not copied into mutants/
def test_shards_scope_to_the_lists_merge_base_and_stay_small() -> None:
    list_job, shard_job = _jobs()
    assert '--list --base "${BASE}"' in list_job
    assert "left_out: ${{ steps.shards.outputs.left_out }}" in list_job
    assert '--queue mutation-queue/left-out.json --github-output "$GITHUB_OUTPUT"' in list_job
    assert "name: left-out-modules" in list_job and "run-id: ${{ steps.base.outputs.queue_run }}" in list_job
    assert "base: ${{ steps.base.outputs.base }}" in list_job
    assert "BASE: ${{ needs.plan.outputs.base }}" in shard_job
    assert '--base "${BASE}"' in shard_job and "fetch-depth: 0" in shard_job
    assert "max-parallel: 6\n" in shard_job
    # The hard limit is the figure the planner sized the shards by, from the same config.
    assert "timeout-minutes: ${{ fromJSON(needs.plan.outputs.shard_minutes) }}\n" in shard_job
    assert "shard_minutes: ${{ steps.shards.outputs.shard_minutes }}" in list_job
    # Stats from this run's own commit (the stats job), never a cache from another commit.
    assert "needs: [plan, stats]" in shard_job and "name: mutmut-stats" in shard_job
    assert "actions/cache" not in shard_job
    assert "--stats .mutmut-cache/stats.json" in shard_job
    assert "--budget" not in shard_job and "--require-stats" not in shard_job  # nothing defers


# Diff scope: only the functions a change touches -----------------------------------------------------------

SCOPED_SRC = """import os

LIMIT = 3


def untouched():
    return 1 + 2


@decorator
def decorated():
    return 3 + 4


def edited(x):
    y = x + 1
    return y * 2


class C:
    attr = 5

    def m(self):
        z = 1
        return self.attr - z

    def n(self):
        return 7
"""


def test_only_functions_holding_a_changed_line_are_in_scope(mc: ModuleType) -> None:
    spans = mc.function_spans(SCOPED_SRC)
    m, n = f"x{mc.SEP}C{mc.SEP}m", f"x{mc.SEP}C{mc.SEP}n"
    assert set(spans) == {"x_untouched", "x_decorated", "x_edited", m, n}
    assert mc.changed_functions(SCOPED_SRC, {16}) == {"x_edited"}
    assert mc.changed_functions(SCOPED_SRC, {10}) == {"x_decorated"}  # the decorator line is the function's
    assert mc.changed_functions(SCOPED_SRC, {24}) == {m}
    # An import or a constant no function reads makes no mutant and scopes nothing; a class attribute scopes the
    # class's methods, which can read it through self.
    assert mc.changed_functions(SCOPED_SRC, {1, 3}) == frozenset()
    assert mc.changed_functions(SCOPED_SRC, {21}) == {m, n}
    assert mc.changed_functions(SCOPED_SRC, set()) == frozenset()
    assert mc.changed_functions(SCOPED_SRC, None) == frozenset(spans)  # a new file: every function


MODULE_LEVEL_SRC = '''"""A module docstring."""

import re

_FUNCTIONS = frozenset({
    "lower",
    "upper",
})
_STRUCTURE = frozenset({"select"})
_ALLOWED = _STRUCTURE | _FUNCTIONS  # built from _FUNCTIONS
PATTERN = re.compile("x")


def allowed(name):
    return name in _ALLOWED


def functions_only(name):
    return name in _FUNCTIONS


def structure_only(name):
    return name in _STRUCTURE


def unrelated():
    return 1


class Guard:
    words = _ALLOWED

    def check(self, w):
        return w in self.words


def uses_pattern(s):
    return PATTERN.match(s)


register(allowed)
'''


def test_a_change_to_a_module_level_value_scopes_the_functions_that_read_it(mc: ModuleType) -> None:
    """sql_guard's allowlists and fetch's limits are module-level values: a change there must be mutation-tested
    through the functions that read them, never pass with no mutant."""
    lines = MODULE_LEVEL_SRC.splitlines()
    at = {text.strip(): i + 1 for i, text in enumerate(lines)}
    check = f"x{mc.SEP}Guard{mc.SEP}check"
    # An entry inside the allowlist: its readers, through _ALLOWED and the class built from it too.
    assert mc.changed_functions(MODULE_LEVEL_SRC, {at['"upper",']}) == {
        "x_allowed", "x_functions_only", check
    }  # fmt: skip
    assert mc.changed_functions(MODULE_LEVEL_SRC, {at['_STRUCTURE = frozenset({"select"})']}) == {
        "x_allowed", "x_structure_only", check
    }  # fmt: skip
    # An import reaches the functions through the names built from it.
    assert mc.changed_functions(MODULE_LEVEL_SRC, {at["import re"]}) == {"x_uses_pattern"}
    # A docstring, a comment-only or blank line: nothing to mutate.
    assert mc.changed_functions(MODULE_LEVEL_SRC, {1, 2}) == frozenset()
    # A top-level statement that defines nothing (a registration call) may change anything: every function.
    every = mc.changed_functions(MODULE_LEVEL_SRC, None)
    assert mc.changed_functions(MODULE_LEVEL_SRC, {at["register(allowed)"]}) == every
    # A changed line inside a function still scopes only that function.
    assert mc.changed_functions(MODULE_LEVEL_SRC, {at["return 1"]}) == {"x_unrelated"}


def test_a_changed_module_with_no_function_to_mutate_is_named(
    mc: ModuleType, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "m.py").write_text(SCOPED_SRC.replace("LIMIT = 3", "LIMIT = 4"), encoding="utf-8")
    monkeypatch.setattr(mc, "module_path", lambda module: repo / "m.py")
    mc.set_scope([A], base)
    assert mc.SCOPE[A] == frozenset()
    err = capsys.readouterr().err
    assert f"{A} changed, but no function holds or reads the change" in err


def test_no_merge_base_is_an_error_not_the_tip_of_the_base(
    mc: ModuleType, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert mc.merge_base(head) == head
    _git(repo, "checkout", "-q", "--orphan", "other")
    _git(repo, "commit", "-q", "-m", "unrelated")
    with pytest.raises(ValueError, match="No merge base of main and HEAD"):
        mc.merge_base("main")
    assert mc.main(["--list", "--base", "main"]) == 1
    assert "No merge base of main and HEAD" in capsys.readouterr().err


def test_a_scoped_split_holds_only_the_changed_functions(mc: ModuleType) -> None:
    src = _source(6, 40)
    bins = mc.split_module(src, 100, frozenset({"x_f1", "x_f4"}))
    assert sorted(u.key for b in bins for u in b) == ["x_f1", "x_f4"]
    assert mc.split_module(src, 100, frozenset()) == []
    assert mc.split_module(src, 100, frozenset({"x_gone"})) == []


def _scoped_shards(mc: ModuleType, monkeypatch: pytest.MonkeyPatch, src: str) -> None:
    monkeypatch.setattr(
        mc, "module_shards", lambda module, size=None: mc.split_module(src, 100, mc.SCOPE.get(module))
    )


def test_a_scoped_module_always_carries_its_split_hash(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scoped_shards(mc, monkeypatch, _source(4, 10))
    assert mc.list_shards([A]) == [A]  # a whole module (--all) that fits one shard: no hash
    mc.SCOPE[A] = frozenset({"x_f2"})
    ids = mc.list_shards([A])
    assert len(ids) == 1 and ids[0].startswith(f"{A}#1of1@")
    assert mc.parse_shard_id(ids[0]) == (A, 1, 1)
    assert mc.shard_globs(ids[0]) == [f"{A}.x_f2__mutmut_*"]
    with pytest.raises(ValueError, match="diff-scoped"):
        mc.shard_globs(A)  # a bare id would mutate the whole module
    # Another scope (the branch changed again, or main moved) is another hash: the shard is refused.
    mc.SCOPE[A] = frozenset({"x_f3"})
    with pytest.raises(ValueError, match="splits differently"):
        mc.shard_globs(ids[0])
    mc.SCOPE[A] = frozenset()
    assert mc.list_shards([A]) == []  # nothing changed inside a function: nothing to mutate


def test_one_of_one_needs_a_split_hash(mc: ModuleType) -> None:
    with pytest.raises(ValueError, match="not a shard id"):
        mc.parse_shard_id(f"{A}#1of1")


def test_a_scoped_shard_counts_only_the_changed_functions_mutants(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(4, 40)
    _scoped_shards(mc, monkeypatch, src)
    mc.SCOPE[A] = frozenset({"x_f1"})
    (shard,) = mc.list_shards([A])
    # mutmut generates every function's mutants; the ones outside the scope are `not checked` and never counted.
    out = "\n".join(
        f"    {x}: {'killed' if '.x_f1__' in x else 'not checked'}" for x in _names(A, src, mc, 12)
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=0, stdout=out if cmd[1] == "results" else "", stderr="")

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    r = mc.run_mutmut([shard])
    assert (r.killed, r.survived, r.incomplete, r.unassigned) == (12, 0, 0, [])
    assert mc.mutant_key(f"{A}.x_f1__mutmut_3", A) == "x_f1"
    assert mc.mutant_key(f"{B}.x_f1__mutmut_3", A) == ""


def _git(cwd: Path, *args: str) -> str:
    # Fixed git arguments in a test repository under tmp_path.
    return subprocess.run(  # noqa: S603
        ["git", "-c", "commit.gpgsign=false", *args],  # noqa: S607
        cwd=cwd, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mc: ModuleType) -> Path:
    """A git repository the script treats as its root, isolated from the caller's git config."""
    for k in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for k, v in {"NAME": "t", "EMAIL": "t@example.invalid"}.items():
        monkeypatch.setenv(f"GIT_AUTHOR_{k}", v)
        monkeypatch.setenv(f"GIT_COMMITTER_{k}", v)
    monkeypatch.setattr(mc, "ROOT", tmp_path)
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "m.py").write_text(SCOPED_SRC, encoding="utf-8")
    _git(tmp_path, "add", "m.py")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_changed_lines_come_from_the_diff_with_the_merge_base(mc: ModuleType, repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    assert mc.changed_lines("m.py", base) == set()  # unchanged
    lines = SCOPED_SRC.splitlines()
    lines[15] = "    y = x + 10"  # line 16, in edited()
    del lines[23]  # line 24, `z = 1`: a pure deletion inside C.m
    (repo / "m.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    changed = mc.changed_lines("m.py", base)
    assert changed is not None and 16 in changed and {23, 24} <= changed
    src = (repo / "m.py").read_text(encoding="utf-8")
    assert mc.changed_functions(src, changed) == {"x_edited", f"x{mc.SEP}C{mc.SEP}m"}
    (repo / "new.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    assert mc.changed_lines("new.py", base) is None  # untracked: all of it is new
    _git(repo, "add", "new.py")
    _git(repo, "commit", "-q", "-m", "add")
    assert mc.changed_lines("new.py", base) is None  # added since the base: all of it is new


def _fresh(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("mutate_changed", ROOT / "scripts" / "mutate_changed.py")
    assert spec and spec.loader
    mc = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "mutate_changed", mc)
    spec.loader.exec_module(mc)
    return mc


def test_mutmut_scope_is_set_for_the_run_and_taken_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mc = _fresh(monkeypatch)
    monkeypatch.setattr(mc, "ROOT", tmp_path)
    text = (
        '[project]\nname = "x"\n\n[tool.mutmut]\nsource_paths = ["src/"]\n'
        'pytest_add_cli_args_test_selection = ["tests/"]\n'
    )
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(text, encoding="utf-8")
    with pytest.raises(RuntimeError), mc.mutmut_scope(["src/a.py"], ["tests/test_a.py"]):
        inside = pyproject.read_text(encoding="utf-8")
        raise RuntimeError
    assert '[tool.mutmut]\nonly_mutate = ["src/a.py"]\nsource_paths' in inside
    assert 'pytest_add_cli_args_test_selection = ["tests/test_a.py"]\n' in inside
    assert pyproject.read_text(encoding="utf-8") == text  # restored, even on an error
    with mc.mutmut_scope(["src/a.py"], []):  # no test reaches it: the configured selection stays
        assert 'pytest_add_cli_args_test_selection = ["tests/"]' in pyproject.read_text(encoding="utf-8")
    pyproject.write_text(text + 'only_mutate = ["b"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="already sets only_mutate"), mc.mutmut_scope(["src/a.py"], []):
        pass


def test_mutmut_scope_restores_the_file_when_the_run_is_terminated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mc = _fresh(monkeypatch)
    monkeypatch.setattr(mc, "ROOT", tmp_path)
    text = '[tool.mutmut]\npytest_add_cli_args_test_selection = ["tests/"]\n'
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(text, encoding="utf-8")
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as stop, mc.mutmut_scope(["src/a.py"], ["tests/test_a.py"]):
        assert "only_mutate" in pyproject.read_text(encoding="utf-8")
        # The handler a SIGTERM would run, called directly: a real signal could end a test worker instead.
        handler = signal.getsignal(signal.SIGTERM)
        assert handler is mc._exit_on_signal
        handler(signal.SIGTERM, None)
    assert stop.value.code == 128 + signal.SIGTERM
    assert pyproject.read_text(encoding="utf-8") == text
    assert signal.getsignal(signal.SIGTERM) == before
    pyproject.write_text(text.replace("\n", '\nonly_mutate = ["b"]\n', 1), encoding="utf-8")
    with pytest.raises(ValueError, match="interrupted run") as refused, mc.mutmut_scope(["src/a.py"], []):
        pass
    assert "git checkout -- pyproject.toml" in str(refused.value)


# Under mutmut, mutmut_scope has written only_mutate and the narrowed selection into the pyproject.toml copied to
# mutants/, so this reads the real file only outside mutmut.
@reads_real_sources
def test_the_real_pyproject_has_what_mutmut_scope_edits() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert text.count("[tool.mutmut]\n") == 1 and "\nonly_mutate" not in text
    assert text.count("\npytest_add_cli_args_test_selection = ") == 1


@reads_real_sources  # see test_the_real_pyproject_has_what_mutmut_scope_edits
def test_the_skipped_tests_match_the_ignores_mutmut_scope_replaces(mc: ModuleType) -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    line = mc.TEST_SELECTION_LINE.search(text)
    assert line is not None
    selection = json.loads(line.group(0).partition(" = ")[2])
    ignores = [a.removeprefix("--ignore=") for a in selection if a.startswith("--ignore=")]
    assert sorted(i + "/" if (ROOT / i).is_dir() else i for i in ignores) == sorted(mc.MUTMUT_SKIPPED_TESTS)


@reads_real_sources
def test_the_scope_and_the_split_name_every_function_alike(mc: ModuleType) -> None:
    """The diff scope (function_spans) and the split (mutated_functions) must agree on every key, or a changed
    function would drop out of the split unnoticed."""
    for pkg in mc.PACKAGES:
        for path in sorted(pkg.rglob("*.py")):
            if "sealed" in path.parts:
                continue
            src = path.read_text(encoding="utf-8")
            assert set(mc.function_spans(src)) == {k for k, _ in mc.mutated_functions(src)}, path


def test_tests_reaching_follows_imports_indirectly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mc = _fresh(monkeypatch)
    files = {
        "src/health_data_registry/__init__.py": "",
        "src/health_data_registry/leaf.py": "X = 1\n",
        "src/health_data_registry/mid.py": "from health_data_registry import leaf\n",
        "src/health_data_registry/lazy.py": "def f():\n    from .leaf import X\n    return X\n",
        "src/health_data_registry/other.py": "Y = 2\n",
        "eval/__init__.py": "",
        "tools/__init__.py": "",
        "tests/__init__.py": "",
        "tests/conftest.py": "",
        "tests/test_mid.py": "import health_data_registry.mid\n",
        "tests/test_lazy.py": "from health_data_registry.lazy import f\n",
        "tests/test_string.py": 'TARGET = "health_data_registry.leaf.X"\n',
        "tests/test_other.py": "from health_data_registry import other\n",
        "tests/sub/__init__.py": "",
        "tests/sub/conftest.py": "from health_data_registry.mid import leaf\n",
        "tests/sub/test_any.py": "def test_x():\n    pass\n",
        "tests/test_metamorphic.py": "import health_data_registry.leaf\n",
    }
    for rel, src in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(src, encoding="utf-8")
    got = mc.tests_reaching(["health_data_registry.leaf"], tmp_path)
    # test_other reaches nothing of leaf; test_metamorphic is one mutmut never runs.
    assert got == ["tests/sub/test_any.py", "tests/test_lazy.py", "tests/test_mid.py", "tests/test_string.py"]
    assert mc.tests_reaching(["health_data_registry.other"], tmp_path) == ["tests/test_other.py"]


def test_tests_reaching_follows_files_loaded_by_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mc = _fresh(monkeypatch)
    files = {
        "src/health_data_registry/__init__.py": "",
        "src/health_data_registry/naming.py": "X = 1\n",
        "src/health_data_registry/other.py": "Y = 2\n",
        "scripts/crawl.py": "from health_data_registry import naming\n",
        "tools/gen/gen.py": "import health_data_registry.naming\n",
        "tests/__init__.py": "",
        "tests/test_script.py": 'import importlib.util\nSCRIPT = ROOT / "scripts" / "crawl.py"\n',
        "tests/test_gen.py": 'P = "tools/gen/gen.py"\n',
        "tests/test_init.py": 'P = "src/health_data_registry/__init__.py"\n',
    }
    for rel, src in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(src, encoding="utf-8")
    got = mc.tests_reaching(["health_data_registry.naming"], tmp_path)
    assert got == ["tests/test_gen.py", "tests/test_script.py"]
    assert mc.tests_reaching(["health_data_registry.other"], tmp_path) == []


# Warm stats ------------------------------------------------------------------------------------------------


def test_warm_stats_recollects_only_the_tests_of_changed_functions_and_files(mc: ModuleType) -> None:
    tests = ["tests/test_a.py::t1", "tests/test_b.py::t2", "tests/test_b.py::t3", "tests/test_c.py::t4"]
    stats = {
        "tests_by_mangled_function_name": {
            f"{A}.x_f": ["tests/test_a.py::t1", "tests/test_b.py::t2"],
            f"{A}.x_g": ["tests/test_b.py::t3"],
            f"{B}.x_h": ["tests/test_c.py::t4", "tests/test_a.py::t1"],
        },
        "duration_by_test": {t: 0.1 for t in [*tests, "tests/test_d.py::t5"]},
    }
    refresh = mc.warm_stats(stats, {f"{A}.x_f", f"{A}.x_new"}, {"tests/test_d.py"})
    # x_f's tests, and every test of a changed test file; x_new has none yet (its caller x_f's tests reach it).
    assert refresh == {"tests/test_a.py::t1", "tests/test_b.py::t2", "tests/test_d.py::t5"}
    assert set(stats["duration_by_test"]) == {"tests/test_b.py::t3", "tests/test_c.py::t4"}
    assert stats["tests_by_mangled_function_name"] == {
        f"{A}.x_f": [],
        f"{A}.x_g": ["tests/test_b.py::t3"],
        f"{B}.x_h": ["tests/test_c.py::t4"],
    }


def test_a_shard_with_main_stats_starts_warm(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _scoped_shards(mc, monkeypatch, _source(2, 10))
    monkeypatch.setattr(mc, "ROOT", tmp_path)
    monkeypatch.setattr(mc, "module_path", lambda module: tmp_path / "a.py")
    monkeypatch.setattr(mc, "changed_modules", lambda base: [A])
    monkeypatch.setattr(mc, "set_scope", lambda mods, base: mc.SCOPE.update({A: frozenset({"x_f1"})}))
    monkeypatch.setattr(mc, "changed_test_files", lambda base: set())
    mc.SCOPE[A] = frozenset({"x_f1"})
    (shard,) = mc.list_shards([A])
    stats = tmp_path / "main-stats.json"
    main_stats = {
        "tests_by_mangled_function_name": {f"{A}.x_f1": ["tests/t.py::a"]},
        "duration_by_test": {"tests/t.py::a": 1.0, "tests/t.py::b": 1.0},
    }
    stats.write_text(json.dumps(main_stats), encoding="utf-8")
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[1] == "run":
            seen.update(json.loads((tmp_path / "mutants" / mc.STATS_FILE).read_text(encoding="utf-8")))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    mc.run_mutmut([shard], stats, "origin/main")
    assert seen["duration_by_test"] == {
        "tests/t.py::b": 1.0
    }  # the changed function's test is collected again


def test_collect_stats_keeps_only_a_finished_stats_pass(
    mc: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mc, "ROOT", tmp_path)
    good = {"tests_by_mangled_function_name": {"m.x_f": ["t"]}, "duration_by_test": {"t": 1.0}}

    def fake_run(stderr: str, data: dict[str, Any] | None) -> Any:
        def run(cmd: list[str], **kwargs: Any) -> Any:
            assert cmd == ["mutmut", "run", mc.NO_MUTANT]
            if data is not None:
                (tmp_path / "mutants").mkdir(exist_ok=True)
                (tmp_path / "mutants" / mc.STATS_FILE).write_text(json.dumps(data), encoding="utf-8")
            return SimpleNamespace(returncode=1, stdout="", stderr=stderr)

        return run

    out = tmp_path / "out" / "stats.json"
    monkeypatch.setattr(mc.subprocess, "run", fake_run(mc.NOTHING_MATCHES, good))
    assert mc.main(["--collect-stats", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8")) == good
    out.unlink()
    monkeypatch.setattr(mc.subprocess, "run", fake_run("failed to collect stats", good))  # the pass failed
    assert mc.collect_stats(out) == 1 and not out.exists()
    empty = {"tests_by_mangled_function_name": {}, "duration_by_test": {}}
    monkeypatch.setattr(mc.subprocess, "run", fake_run(mc.NOTHING_MATCHES, empty))
    assert mc.collect_stats(out) == 1 and not out.exists()


def _result_step(name: str) -> dict[str, Any]:
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8"))
    (step,) = [s for s in wf["jobs"]["result"]["steps"] if s.get("name") == name]
    return step


@reads_real_sources  # .github/ is not copied into mutants/
@pytest.mark.parametrize(("left_out", "code"), [("[]", 0), ("", 1), ('["health_data_registry.tools"]', 1)])
def test_a_partial_run_ends_red(left_out: str, code: int, tmp_path: Path) -> None:
    step = _result_step("A partial run does not move the base")
    assert step["if"] == "always()" and step["env"]["LEFT_OUT"] == "${{ needs.plan.outputs.left_out }}"
    (tmp_path / "step.sh").write_text(step["run"], encoding="utf-8")
    done = subprocess.run(
        ["/bin/bash", "-eo", "pipefail", "step.sh"], cwd=tmp_path, env={"LEFT_OUT": left_out}, check=False
    )
    assert done.returncode == code


@reads_real_sources  # .github/ is not copied into mutants/
def test_what_a_run_left_out_is_recorded_for_the_next_only_when_shards_ran(
    mc: ModuleType, tmp_path: Path
) -> None:
    step = _result_step("What this run left out")
    assert "needs.shard.result == 'success' || needs.shard.result == 'failure'" in step["if"]
    left = '["health_data_registry.tools","health_data_registry.store"]'
    (tmp_path / "step.sh").write_text(step["run"], encoding="utf-8")
    subprocess.run(
        ["/bin/bash", "-eo", "pipefail", "step.sh"],
        cwd=tmp_path,
        env={"LEFT_OUT": left, "PATH": "/usr/bin:/bin"},
        check=True,
    )
    assert mc.read_queue(tmp_path / "mutation-queue" / "left-out.json") == json.loads(left)
