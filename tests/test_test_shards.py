"""CI's test shards (tests/sharding.py, the Tests and CI result jobs in ci.yml): together they run every test once,
and CI result checks the coverage floor on all of them combined."""

from __future__ import annotations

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


class _Config:
    """What the hook reads from pytest's config: the --shard option and the deselection hook."""

    def __init__(self, shard: str | None) -> None:
        self.shard, self.hook = shard, _Hook()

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


def test_the_hook_runs_after_the_other_selections() -> None:
    """trylast: -m and -k deselect first, so the shards split only what is left, evenly."""
    impl = conftest.pytest_collection_modifyitems
    assert getattr(impl, "pytest_impl", {}).get("trylast") is True


def _ci() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    return data["jobs"]


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in job["steps"] if s.get("name") == name)


def test_the_workflow_runs_every_shard_of_every_python_and_checks_their_coverage() -> None:
    jobs = _ci()
    test, result = jobs["test"], jobs["result"]
    matrix = test["strategy"]["matrix"]
    tests_step = _step(test, "Tests")
    coverage_step = _step(result, "Coverage of the whole suite on each Python")
    shards = int(tests_step["env"]["SHARDS"])
    assert matrix["shard"] == list(range(1, shards + 1))
    assert int(coverage_step["env"]["SHARDS"]) == shards
    assert f"of {shards})" in test["name"]
    # Both Pythons run every shard and both meet the floor: the same Pythons in the matrix and in CI result.
    assert matrix["python-version"] == ["3.12", "3.13"]
    assert "for py in 3.12 3.13; do" in coverage_step["run"]
    assert "--fail-under=85" in coverage_step["run"]
    assert "--shard=${SHARD}/${SHARDS}" in tests_step["run"]
    assert "--cov --cov-report=" in tests_step["run"]
    # CI result waits for every shard (a matrix job's result is a failure when any shard failed) and checks the
    # floor only after the step that checks every job passed.
    assert "test" in result["needs"] and result["if"] == "always()"
    names = [s.get("name") for s in result["steps"]]
    assert names.index("Every selected job passed, every other one was skipped") < names.index(
        coverage_step["name"]
    )
