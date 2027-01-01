"""CI's test shards (tests/sharding.py, the Tests and CI result jobs in ci.yml): together they run every test once,
and CI result checks the coverage floor on all of them combined."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tests import conftest, sharding

ROOT = Path(__file__).resolve().parents[1]
pytest_plugins = ["pytester"]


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
    assert weights("tests/not_a_test_file.py") > 0  # a file not listed weighs the default
    assert weights("tests/test_fetch.py") > 0
    assert weights("tests/integration/test_live_new.py") == 0  # CI runs none of its tests
    path = tmp_path / "w.json"
    path.write_text('{"default_s": 0.5, "files": {"tests/test_a.py": 9}}', encoding="utf-8")
    weights = sharding.load_weights(path)
    assert (weights("tests/test_a.py"), weights("tests/test_b.py")) == (9.0, 0.5)
    for bad in ('{"default_s": 0, "files": {}}', '{"default_s": 1, "files": {"a": -1}}', '{"files": {}}'):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises((ValueError, KeyError)):
            sharding.load_weights(path)


def test_a_sharded_run_prints_each_files_seconds_and_the_weights_are_refreshed_from_them(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """The lines a CI shard ends with are what `python -m tests.sharding` reads the weights from."""
    _toy_suite(pytester, 2)
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider", "--shard=1/1")
    printed = [line for line in result.outlines if line.startswith("shard-time ")]
    assert [line.split()[1] for line in printed] == ["test_m0.py", "test_m1.py"]
    assert any("slowest tests" in line for line in result.outlines)

    path = tmp_path / "w.json"
    old = {
        "tests/test_a.py": 9,
        "tests/integration/test_live.py": 0,
        "tests/test_gone.py": 5,
        "tests/test_b.py": 2,
    }
    path.write_text(json.dumps({"about": "a", "default_s": 1, "files": old}), encoding="utf-8")
    for name in ("tests/test_a.py", "tests/test_b.py", "tests/test_new.py", "tests/integration/test_live.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
    # Three runs' logs, as CI prints them (a timestamp first): each file takes its median.
    logs = [f"2026-01-01T00:00:00Z shard-time tests/test_a.py {s}" for s in ("30.00", "10.00", "20.00")]
    more = ["shard-time tests/test_new.py 4.00", "shard-time tests/test_deleted.py 90.00", "other"]
    assert sharding.refresh([*logs, *more], path, tmp_path) == 2  # a file no longer there is left out
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["files"] == {
        "tests/integration/test_live.py": 0,
        "tests/test_a.py": 20.0,
        "tests/test_b.py": 2,
        "tests/test_new.py": 4.0,
    }
    assert (doc["default_s"], doc["about"]) == (12.0, "a")
    with pytest.raises(ValueError, match="no `shard-time` line"):
        sharding.refresh(["nothing here"], path, tmp_path)


def test_a_live_check_weighs_nothing() -> None:
    """CI deselects tests/integration/. A test file with no recorded weight is fine: it gets default_s."""
    doc = json.loads((ROOT / "tests" / "shard_weights.json").read_text(encoding="utf-8"))
    assert all(doc["files"][f] == 0 for f in doc["files"] if f.startswith("tests/integration/"))


@pytest.mark.parametrize("spec", ["", "0/2", "3/2", "1/0", "a/b", "1", "1/2/3", "-1/2", " 2 / 2"])
def test_a_bad_shard_is_refused(spec: str) -> None:
    with pytest.raises(ValueError, match="K/N"):
        sharding.parse(spec)


def test_a_good_shard_parses() -> None:
    assert sharding.parse("2/4") == (2, 4)
    assert sharding.parse(" 1/1 ") == (1, 1)


def _tree(tmp_path: Path) -> Path:
    """A toy tests/ folder: four test files, a helper, a conftest and a hidden folder pytest never collects."""
    t = tmp_path / "tests"
    (t / "sub").mkdir(parents=True)
    (t / ".hidden").mkdir()
    for name in ("test_a.py", "test_b.py", "sub/test_c.py", "test_d.py", "helper.py", "conftest.py"):
        (t / name).write_text("", encoding="utf-8")
    (t / ".hidden" / "test_x.py").write_text("", encoding="utf-8")
    return tmp_path


def test_the_shards_split_whole_test_files_and_skip_what_pytest_skips(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    files = sharding.find_test_files([root / "tests"], ["test_*.py"], root)
    assert files == ["tests/sub/test_c.py", "tests/test_a.py", "tests/test_b.py", "tests/test_d.py"]
    # A file argument, or the same folder twice, finds each file once.
    assert (
        sharding.find_test_files([root / "tests" / "test_a.py", root / "tests"], ["test_*.py"], root) == files
    )
    runs: list[str] = []
    for k in (1, 2, 3):
        keep, rest = sharding.split(
            files,
            k,
            3,
            lambda f: 5.0 if f.endswith("a.py") else 1.0,
        )
        assert sorted(keep + rest) == files
        runs += keep
    assert sorted(runs) == files


class _Stash(dict[Any, Any]):
    pass


class _Ini:
    def __init__(self, root: Path, shard: str | None, args: list[str]) -> None:
        self.rootpath = root
        self.args = args
        self.stash = _Stash()
        self.shard = shard
        self.invocation_params = type("P", (), {"dir": root})()
        self.pluginmanager = type("PM", (), {"register": lambda *a: None, "get_plugin": lambda *a: None})()

    def getoption(self, name: str) -> str | None:
        assert name == "--shard"
        return self.shard

    def getini(self, name: str) -> list[str]:
        return {"python_files": ["test_*.py"], "testpaths": ["tests"]}[name]


def _share(tmp_path: Path, shard: str | None, args: list[str] | None = None) -> _Ini:
    config = _Ini(_tree(tmp_path) if not (tmp_path / "tests").exists() else tmp_path, shard, args or [])
    conftest.pytest_configure(cast(pytest.Config, config))
    return config


def test_the_conftest_keeps_its_files_and_never_collects_the_others(tmp_path: Path) -> None:
    runs: list[str] = []
    for k in (1, 2, 3):
        config = _share(tmp_path, f"{k}/3", ["tests"])
        keep, every = config.stash[conftest.SHARD_FILES]
        assert len(every) == 4
        for f in ("tests/test_a.py", "tests/test_b.py", "tests/sub/test_c.py", "tests/test_d.py"):
            ignored = conftest.pytest_ignore_collect(tmp_path / f, cast(pytest.Config, config))
            assert ignored is (None if f in keep else True)
        # A helper, a conftest and a folder are never this hook's to ignore.
        for other in ("tests/helper.py", "tests/conftest.py", "tests/sub"):
            assert conftest.pytest_ignore_collect(tmp_path / other, cast(pytest.Config, config)) is None
        runs += keep
    assert sorted(runs) == sorted(
        ["tests/test_a.py", "tests/test_b.py", "tests/sub/test_c.py", "tests/test_d.py"]
    )


def test_without_a_shard_the_conftest_ignores_nothing(tmp_path: Path) -> None:
    config = _share(tmp_path, None, ["tests"])
    assert conftest.SHARD_FILES not in config.stash
    assert (
        conftest.pytest_ignore_collect(tmp_path / "tests" / "test_a.py", cast(pytest.Config, config)) is None
    )


def test_the_shard_splits_the_files_it_is_given_and_testpaths_without_any(tmp_path: Path) -> None:
    """A run given test files (and pytest node ids) splits those; a bare run falls back to testpaths."""
    config = _share(tmp_path, "1/1", ["tests/test_a.py::test_one", "tests/test_b.py"])
    both = frozenset({"tests/test_a.py", "tests/test_b.py"})
    assert config.stash[conftest.SHARD_FILES] == (both, both)
    config = _share(tmp_path, "1/1", [])
    assert len(config.stash[conftest.SHARD_FILES][1]) == 4


def test_a_bad_shard_option_stops_the_run(tmp_path: Path) -> None:
    with pytest.raises(pytest.UsageError, match="K/N"):
        _share(tmp_path, "4/3", ["tests"])


class _Session:
    def __init__(
        self, share: tuple[frozenset[str], frozenset[str]] | None, collected: int, status: pytest.ExitCode
    ) -> None:
        self.config = _Ini(Path("."), "2/2" if share is not None else None, [])
        if share is not None:
            self.config.stash[conftest.SHARD_FILES] = share
        self.testscollected, self.exitstatus = collected, status


ONE = frozenset({"tests/test_a.py"})
TWO = frozenset({"tests/test_a.py", "tests/test_b.py"})


@pytest.mark.parametrize(
    ("share", "collected", "status", "after"),
    [
        (
            (frozenset(), ONE),
            0,
            pytest.ExitCode.NO_TESTS_COLLECTED,
            pytest.ExitCode.OK,
        ),  # an empty share passes
        (
            (frozenset(), frozenset()),
            0,
            pytest.ExitCode.NO_TESTS_COLLECTED,
            pytest.ExitCode.NO_TESTS_COLLECTED,
        ),  # no file
        (
            (ONE, TWO),
            0,
            pytest.ExitCode.NO_TESTS_COLLECTED,
            pytest.ExitCode.NO_TESTS_COLLECTED,
        ),  # files, no test
        (None, 0, pytest.ExitCode.NO_TESTS_COLLECTED, pytest.ExitCode.NO_TESTS_COLLECTED),  # not sharded
        ((ONE, TWO), 2, pytest.ExitCode.TESTS_FAILED, pytest.ExitCode.TESTS_FAILED),  # a failure stays one
    ],
)
def test_only_a_shard_with_an_empty_share_turns_no_tests_into_a_pass(
    share: tuple[frozenset[str], frozenset[str]] | None,
    collected: int,
    status: pytest.ExitCode,
    after: pytest.ExitCode,
) -> None:
    session = _Session(share, collected, status)
    conftest.pytest_sessionfinish(cast(pytest.Session, session), int(status))
    assert session.exitstatus == after


def test_a_test_that_runs_pytest_itself_does_not_inherit_the_shard() -> None:
    """tests/test_live_checks_nightly.py runs a child pytest without this conftest: --shard would be unknown there.
    The session fixture in tests/conftest.py has taken PYTEST_ADDOPTS out of every test's environment."""
    assert "PYTEST_ADDOPTS" not in os.environ


def test_the_shards_together_collect_every_test_once(pytester: pytest.Pytester) -> None:
    """End to end through pytest itself: three shards of a toy suite collect disjoint files that add up to the
    whole, and -m still deselects within a shard's own files."""
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from tests import conftest as shards\n"
        "pytest_addoption = shards.pytest_addoption\n"
        "pytest_configure = shards.pytest_configure\n"
        "pytest_ignore_collect = shards.pytest_ignore_collect\n"
        "pytest_sessionfinish = shards.pytest_sessionfinish\n"
    )
    pytester.makeini("[pytest]\nmarkers =\n    network: live\n")
    for i in range(5):
        pytester.makepyfile(
            **{
                f"test_m{i}": "import pytest\n\ndef test_x():\n    pass\n\n@pytest.mark.network\ndef test_net():\n    pass\n"
            }
        )
    seen: list[str] = []
    for k in (1, 2, 3):
        result = pytester.runpytest(
            "-m", "not network", "--collect-only", "-q", f"--shard={k}/3", "-p", "no:cacheprovider"
        )
        ids = [line for line in result.outlines if "::" in line]
        assert all(i.endswith("::test_x") for i in ids)
        seen += ids
    assert sorted(seen) == sorted(f"test_m{i}.py::test_x" for i in range(5))


def _toy_suite(pytester: pytest.Pytester, n: int) -> None:
    pytester.makeconftest(
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from tests import conftest as shards\n"
        "pytest_addoption = shards.pytest_addoption\n"
        "pytest_configure = shards.pytest_configure\n"
        "pytest_ignore_collect = shards.pytest_ignore_collect\n"
        "pytest_collection_modifyitems = shards.pytest_collection_modifyitems\n"
        "pytest_sessionfinish = shards.pytest_sessionfinish\n"
    )
    for i in range(n):
        pytester.makepyfile(**{f"test_m{i}": "def test_x():\n    pass\n"})


def _collected(pytester: pytest.Pytester, *args: str) -> list[str]:
    result = pytester.runpytest("--collect-only", "-q", "-p", "no:cacheprovider", *args)
    return [line for line in result.outlines if "::" in line]


def test_named_test_files_are_split_too(pytester: pytest.Pytester) -> None:
    """A run that names test files on the command line: pytest never asks pytest_ignore_collect about
    those: the shards still split them, each test once."""
    _toy_suite(pytester, 4)
    named = [f"test_m{i}.py" for i in range(4)]
    seen = [i for k in (1, 2) for i in _collected(pytester, f"--shard={k}/2", *named)]
    assert sorted(seen) == sorted(f"{f}::test_x" for f in named)


def test_a_test_file_the_split_never_saw_runs_on_every_shard(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If pytest collects a file tests/sharding.py doesn't find, no shard owns it, so every shard runs it: the gap
    shows as a test run twice, never as one run nowhere."""
    _toy_suite(pytester, 3)
    real = sharding.find_test_files
    monkeypatch.setattr(
        sharding, "find_test_files", lambda *a: [f for f in real(*a) if not f.endswith("m2.py")]
    )
    for k in (1, 2):
        result = pytester.runpytest_inprocess(
            "--collect-only", "-q", "-p", "no:cacheprovider", f"--shard={k}/2"
        )
        assert "test_m2.py::test_x" in result.outlines


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in job["steps"] if s.get("name") == name)


def _workflow() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    return data


def test_the_workflow_runs_every_shard_and_checks_their_coverage() -> None:
    workflow = _workflow()
    jobs = workflow["jobs"]
    test, result = jobs["test"], jobs["result"]
    matrix = test["strategy"]["matrix"]
    tests_step = _step(test, "Tests")
    coverage_step = _step(result, "Coverage of the whole suite")
    # One shard count, read by both jobs; the literal matrix and the check names list the same shards.
    shards = int(workflow["env"]["TEST_SHARDS"])
    assert matrix["shard"] == list(range(1, shards + 1))
    assert tests_step["env"]["SHARDS"] == coverage_step["env"]["SHARDS"] == "${{ env.TEST_SHARDS }}"
    assert f"of {shards})" in test["name"]
    # One Python, 3.13 (the maintainer's decision of 20 Dec 2026); the Tests job fails when the matrix and
    # TEST_SHARDS disagree.
    assert matrix["python-version"] == ["3.13"]
    assert tests_step["env"]["JOBS"] == "${{ strategy.job-total }}"
    assert '[ "${JOBS}" -ne "${SHARDS}" ]' in tests_step["run"]
    # Every run runs every test with coverage, but for a pull request that changes only docs.
    assert test["if"] == "${{ !cancelled() && needs.docs.outputs.code != 'false' }}"
    assert not any("if" in s for s in test["steps"])
    assert "GITHUB_ENV" not in tests_step["run"]
    # CI result checks 3.13's shards against the Makefile's floor, with coverage alone (never the project) at the
    # locked version.
    assert "coverage-data/coverage-3.13-*.db" in coverage_step["run"]
    assert '--fail-under="${floor}"' in coverage_step["run"] and "make -s cov-floor" in coverage_step["run"]
    assert "--no-project" in coverage_step["run"] and "--locked" not in coverage_step["run"]
    assert 'export PYTEST_ADDOPTS="--shard=${SHARD}/${SHARDS}"' in tests_step["run"]
    assert 'PYTEST_ADDOPTS="${PYTEST_ADDOPTS} --cov --cov-report="' in tests_step["run"]
    # The gated pytest line is the one main has (the Trusted gate refuses any change to it).
    assert 'uv run pytest -m "not network" -n auto --dist worksteal -- "${files[@]}"' in tests_step["run"]
    # Every shard installs the matrix's Python, the one the lock is resolved for.
    setup_uv = next(s for s in test["steps"] if "setup-uv" in str(s.get("uses")))
    assert setup_uv["with"]["python-version"] == "${{ matrix.python-version }}"
    upload = next(s for s in test["steps"] if "upload-artifact" in str(s.get("uses")))
    assert upload["with"]["overwrite"] is True and upload["with"]["retention-days"] >= 30
    assert upload["with"]["if-no-files-found"] == "error"
    # CI result waits for every shard (a matrix job's result is a failure when any shard failed) and checks the
    # floor only after the step that checks every job passed.
    assert "test" in result["needs"] and result["if"] == "always()"
    names = [s.get("name") for s in result["steps"]]
    assert names.index("Every job passed") < names.index(coverage_step["name"])
