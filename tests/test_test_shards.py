"""CI's test shards (tests/sharding.py, the Tests and CI result jobs in ci.yml): together they run every test once,
and CI result checks the coverage floor on all of them combined."""

from __future__ import annotations

import os
import runpy
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests import conftest, sharding

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("of", [1, 2, 3, 4, 7])
@pytest.mark.parametrize("n", [0, 1, 5, 13, 100])
def test_the_shards_run_each_item_exactly_once(n: int, of: int) -> None:
    items = [f"t{i}" for i in range(n)]
    runs: list[str] = []
    for shard in range(1, of + 1):
        keep, rest = sharding.split(items, shard, of)
        assert sorted(keep + rest) == sorted(items)
        assert not set(keep) & set(rest)
        assert len(keep) in (n // of, -(-n // of))  # balanced: no shard has two more than another
        runs += keep
    assert sorted(runs) == sorted(items)


def test_round_robin_spreads_a_run_of_slow_tests() -> None:
    keep, _ = sharding.split(list(range(10)), 2, 3)
    assert keep == [1, 4, 7]


@pytest.mark.parametrize("of", [1, 2, 3, 10])
@pytest.mark.parametrize("n", [0, 1, 5, 13, 100])
def test_the_weighted_shards_run_each_item_exactly_once(n: int, of: int) -> None:
    items = [f"t{i}" for i in range(n)]
    weight = {f"t{i}": float(i % 7) for i in range(n)}.__getitem__
    runs: list[str] = []
    for shard in range(1, of + 1):
        keep, rest = sharding.split(items, shard, of, weight)
        assert sorted(keep + rest) == sorted(items) and not set(keep) & set(rest)
        assert keep == [i for i in items if i in set(keep)]  # each shard keeps the collection order
        runs += keep
    assert sorted(runs) == sorted(items)


def test_the_weighted_shards_spread_the_slow_tests_and_balance_the_time() -> None:
    # Three slow tests next to each other in the collection: round robin by count could put two on one shard of
    # three; by time each gets its own, and the quick ones fill around them.
    items = ["slow_a", "slow_b", "slow_c", *(f"q{i}" for i in range(30))]
    weight = {"slow_a": 50.0, "slow_b": 40.0, "slow_c": 30.0}
    shards = [sharding.split(items, k, 3, lambda i: weight.get(i, 1.0))[0] for k in (1, 2, 3)]
    assert [sum(i.startswith("slow") for i in keep) for keep in shards] == [1, 1, 1]
    loads = [sum(weight.get(i, 1.0) for i in keep) for keep in shards]
    assert max(loads) - min(loads) <= 1.0


def test_the_weighted_split_is_the_same_on_every_call() -> None:
    items = [f"t{i}" for i in range(50)]
    weight = {f"t{i}": 1.0 for i in range(50)}.__getitem__  # all ties: placed in collection order
    assert sharding.split(items, 2, 4, weight) == sharding.split(items, 2, 4, weight)
    assert sharding.split(items, 1, 4, weight)[0][:3] == ["t0", "t4", "t8"]


def test_the_recorded_weights_load_and_default_the_rest(tmp_path: Path) -> None:
    weights = sharding.load_weights(ROOT / "tests" / "shard_weights.json")
    assert weights("tests/not_a_test.py::nothing") > 0  # a test not listed weighs the default
    path = tmp_path / "w.json"
    path.write_text('{"default_s": 0.5, "tests": {"a::b": 9}}', encoding="utf-8")
    weights = sharding.load_weights(path)
    assert (weights("a::b"), weights("c::d")) == (9.0, 0.5)
    for bad in ('{"default_s": 0, "tests": {}}', '{"default_s": 1, "tests": {"a": -1}}', '{"tests": {}}'):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises((ValueError, KeyError)):
            sharding.load_weights(path)


@pytest.mark.parametrize("spec", ["", "0/2", "3/2", "1/0", "a/b", "1", "1/2/3", "-1/2", " 2 / 2"])
def test_a_bad_shard_is_refused(spec: str) -> None:
    with pytest.raises(ValueError, match="K/N"):
        sharding.parse(spec)


def test_a_good_shard_parses() -> None:
    assert sharding.parse("2/4") == (2, 4)
    assert sharding.parse(" 1/1 ") == (1, 1)


class _Hook:
    def __init__(self) -> None:
        self.deselected: list[str] = []

    def pytest_deselected(self, items: list[str]) -> None:
        self.deselected += items


class _NoPlugins:
    def get_plugin(self, name: str) -> None:
        return None


class _Config:
    """What the hook reads from pytest's config: the --shard option and the deselection hook."""

    def __init__(self, shard: str | None) -> None:
        self.shard, self.hook = shard, _Hook()
        self.stash: dict[Any, Any] = {}
        self.pluginmanager = _NoPlugins()

    def getoption(self, name: str) -> str | None:
        assert name == "--shard"
        return self.shard


def _run_hook(shard: str | None, items: list[str]) -> tuple[list[str], list[str]]:
    config = _Config(shard)
    left = list(items)
    conftest.pytest_collection_modifyitems(cast(pytest.Config, config), cast(list[pytest.Item], left))
    return left, config.hook.deselected


def test_the_conftest_hook_keeps_its_share_and_reports_the_rest_deselected() -> None:
    items = [f"t{i}" for i in range(9)]
    assert _run_hook(None, items) == (items, [])  # no --shard: every test runs, nothing deselected
    runs: list[str] = []
    for k in (1, 2, 3):
        keep, rest = _run_hook(f"{k}/3", items)
        assert len(keep) == 3 and sorted(keep + rest) == sorted(items)
        runs += keep
    assert sorted(runs) == sorted(items)
    assert _run_hook("1/1", items) == (items, [])


def test_a_bad_shard_option_stops_the_run() -> None:
    with pytest.raises(pytest.UsageError, match="K/N"):
        _run_hook("4/3", ["t"])


class _Session:
    def __init__(self, shard: str | None, total: int | None, collected: int, status: pytest.ExitCode) -> None:
        self.config = _Config(shard)
        if total is not None:
            self.config.stash[conftest.SHARD_TOTAL] = total
        self.testscollected, self.exitstatus = collected, status


@pytest.mark.parametrize(
    ("shard", "total", "collected", "status", "after"),
    [
        ("2/2", 1, 0, pytest.ExitCode.NO_TESTS_COLLECTED, pytest.ExitCode.OK),  # an empty share passes
        (
            "2/2",
            0,
            0,
            pytest.ExitCode.NO_TESTS_COLLECTED,
            pytest.ExitCode.NO_TESTS_COLLECTED,
        ),  # nothing selected
        ("2/2", None, 0, pytest.ExitCode.NO_TESTS_COLLECTED, pytest.ExitCode.NO_TESTS_COLLECTED),  # no count
        (None, 5, 0, pytest.ExitCode.NO_TESTS_COLLECTED, pytest.ExitCode.NO_TESTS_COLLECTED),  # not sharded
        ("1/2", 3, 2, pytest.ExitCode.TESTS_FAILED, pytest.ExitCode.TESTS_FAILED),  # a failure stays one
    ],
)
def test_only_a_shard_with_an_empty_share_turns_no_tests_into_a_pass(
    shard: str | None, total: int | None, collected: int, status: pytest.ExitCode, after: pytest.ExitCode
) -> None:
    session = _Session(shard, total, collected, status)
    conftest.pytest_sessionfinish(cast(pytest.Session, session), int(status))
    assert session.exitstatus == after


def test_a_worker_count_reaches_the_controller() -> None:
    config = _Config("2/2")
    node = type("Node", (), {"workeroutput": {"shard_total": 7}, "config": config})()
    conftest.pytest_testnodedown(node, None)
    assert config.stash[conftest.SHARD_TOTAL] == 7


def test_a_test_that_runs_pytest_itself_does_not_inherit_the_shard() -> None:
    """tests/test_live_checks_nightly.py runs a child pytest without this conftest: --shard would be unknown there.
    The session fixture in tests/conftest.py has taken PYTEST_ADDOPTS out of every test's environment."""
    assert "PYTEST_ADDOPTS" not in os.environ


def test_the_hook_runs_after_the_other_selections() -> None:
    """trylast: -m and -k deselect first, so the shards split only what is left, evenly."""
    impl = conftest.pytest_collection_modifyitems
    assert getattr(impl, "pytest_impl", {}).get("trylast") is True


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in job["steps"] if s.get("name") == name)


def _workflow() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    return data


def test_the_workflow_runs_every_shard_of_every_python_and_checks_their_coverage() -> None:
    workflow = _workflow()
    jobs = workflow["jobs"]
    test, result = jobs["test"], jobs["result"]
    matrix = test["strategy"]["matrix"]
    select = _step(test, "Install dependencies (locked)")
    tests_step = _step(test, "Tests")
    coverage_step = _step(result, "Coverage of the whole suite on each Python")
    # One shard count, read by both jobs; the literal matrix and the check names list the same shards.
    shards = int(workflow["env"]["TEST_SHARDS"])
    assert matrix["shard"] == list(range(1, shards + 1))
    assert tests_step["env"]["SHARDS"] == coverage_step["env"]["SHARDS"] == "${{ env.TEST_SHARDS }}"
    assert f"of {shards})" in test["name"]
    # One job per Python, each with every shard: 3.12 always, 3.13 in a job of its own that a run testing on 3.12
    # alone (every pull request) never starts (#997). Both run the same steps (one YAML anchor), and each fails when
    # its matrix and TEST_SHARDS disagree.
    test_313 = jobs["test_313"]
    assert matrix["python-version"] == ["3.12"]
    assert test_313["strategy"]["matrix"] == {"python-version": ["3.13"], "shard": matrix["shard"]}
    assert test_313["steps"] == test["steps"] and test_313["name"] == test["name"]
    assert test_313["needs"] == test["needs"] == "changes"
    assert test["if"] == "needs.changes.outputs.tests != 'none'"
    assert test_313["if"] == (
        "needs.changes.outputs.tests != 'none' && contains(fromJSON(needs.changes.outputs.pythons), '3.13')"
    )
    assert tests_step["env"]["JOBS"] == "${{ strategy.job-total }}"
    assert '[ "${JOBS}" -ne "${SHARDS}" ]' in tests_step["run"]
    # Whether a shard runs comes from a checked list (failing closed) through a step output, never $GITHUB_ENV.
    assert select["id"] == "select" and tests_step["env"]["RUN"] == "${{ steps.select.outputs.run }}"
    assert "GITHUB_ENV" not in select["run"] and "GITHUB_ENV" not in tests_step["run"]
    assert '"3.12" not in pythons' in select["run"] and "::notice::" in select["run"]
    assert "*) echo" in tests_step["run"]  # neither yes nor no: fail
    # CI result checks the Pythons the run tested, from the same list, against the Makefile's floor, with coverage
    # alone (never the project) at the locked version.
    assert coverage_step["env"]["PYTHONS"] == "${{ needs.changes.outputs.pythons }}"
    assert "for py in ${pythons}; do" in coverage_step["run"]
    assert '--fail-under="${floor}"' in coverage_step["run"] and "make -s cov-floor" in coverage_step["run"]
    assert "--no-project" in coverage_step["run"] and "--locked" not in coverage_step["run"]
    assert 'export PYTEST_ADDOPTS="--shard=${SHARD}/${SHARDS}"' in tests_step["run"]
    assert 'PYTEST_ADDOPTS="${PYTEST_ADDOPTS} --cov --cov-report="' in tests_step["run"]
    # The gated pytest line is the one main has (the Trusted gate refuses any change to it).
    assert 'uv run pytest -m "not network" -n auto --dist worksteal -- "${files[@]}"' in tests_step["run"]
    # A shard that runs nothing (3.13 on a pull request) saves no uv cache, which must not fail its job.
    setup_uv = next(s for s in test["steps"] if "setup-uv" in str(s.get("uses")))
    assert setup_uv["with"]["ignore-nothing-to-cache"] is True
    upload = next(s for s in test["steps"] if "upload-artifact" in str(s.get("uses")))
    assert upload["with"]["overwrite"] is True and upload["with"]["retention-days"] >= 30
    # CI result waits for every shard (a matrix job's result is a failure when any shard failed) and checks the
    # floor only after the step that checks every job passed.
    assert {"test", "test_313"} <= set(result["needs"]) and result["if"] == "always()"
    # CI result checks the 3.13 job both ways: it passed when the list names 3.13, and was skipped when it doesn't.
    every = _step(result, "Every selected job passed, every other one was skipped")
    assert every["env"]["TEST_313"] == "${{ needs.test_313.result }}"
    assert every["env"]["PYTHONS"] == "${{ needs.changes.outputs.pythons }}"
    assert "*'\"3.13\"'*)" in every["run"] and '[ "${TEST_313}" = "skipped" ]' in every["run"]
    # Only a pull request may leave 3.13 out.
    assert every["env"]["EVENT"] == "${{ github.event_name }}"
    assert '[ "${EVENT}" = "pull_request" ] || fail' in every["run"]
    names = [s.get("name") for s in result["steps"]]
    assert names.index("Every selected job passed, every other one was skipped") < names.index(
        coverage_step["name"]
    )


def _run_check(
    run: str,
    args: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str | None:
    """Run the Python program a step's shell passes to python3 -c (the list check) with these arguments: what it
    prints, or None when it exits with an error."""
    start = run.index("='import json, sys") + 2
    script = tmp_path / "check.py"
    script.write_text(run[start : run.index("'\n", start)], encoding="utf-8")
    monkeypatch.setattr("sys.argv", [str(script), *args])
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as e:
        if e.code not in (None, 0):
            return None
    except ValueError:  # json.JSONDecodeError: python3 -c ends with an error, as for sys.exit(message)
        return None
    return capsys.readouterr().out.strip()


@pytest.mark.parametrize(
    ("pythons", "py", "out"),
    [
        ('["3.12","3.13"]', "3.13", "yes"),
        ('["3.12"]', "3.13", "no"),
        ('["3.12"]', "3.12", "yes"),
        ("[]", "3.13", None),
        ('["3.13"]', "3.13", None),
        ('["3.12 "]', "3.12", None),
        ("not json", "3.12", None),
        ('"3.12"', "3.12", None),
    ],
)
def test_the_shard_selection_fails_closed(
    pythons: str,
    py: str,
    out: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A 3.12 shard always tests; only a valid list that leaves a Python out idles that Python's shards."""
    run = _step(_workflow()["jobs"]["test"], "Install dependencies (locked)")["run"]
    assert _run_check(run, [pythons, py], tmp_path, monkeypatch, capsys) == out


@pytest.mark.parametrize(("pythons", "out"), [('["3.12"]', ["3.12"]), ('["3.12","3.13"]', ["3.12", "3.13"])])
def test_ci_result_checks_coverage_on_the_pythons_the_run_tested(
    pythons: str,
    out: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A narrowed run that selects every test (a CI change) tests 3.12 only, so only 3.12's shards are required."""
    run = _step(_workflow()["jobs"]["result"], "Coverage of the whole suite on each Python")["run"]
    printed = _run_check(run, [pythons], tmp_path, monkeypatch, capsys)
    assert printed is not None and printed.split() == out
