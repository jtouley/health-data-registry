"""scripts/ci_time.py: CI time flags a clear regression against recent green runs on main and never fails a run.

Synthetic job timings only; no network.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import urllib.error
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def ct() -> ModuleType:
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("ci_time", ROOT / "scripts" / "ci_time.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ci_time"] = mod
    spec.loader.exec_module(mod)
    return mod


def _at(seconds: float) -> str:
    whole = int(seconds)
    return f"2026-12-01T10:{whole // 60:02d}:{whole % 60:02d}Z"


def _http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "error", Message(), None)


def _job(name: str, work: float, setup: float = 40.0, conclusion: str = "success") -> dict[str, Any]:
    """A job whose setup and install take `setup` seconds and whose own step takes `work`."""
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "steps": [
            {"name": "Set up job", "started_at": _at(0), "completed_at": _at(setup / 4)},
            {
                "name": "Run actions/checkout@abc",
                "started_at": _at(setup / 4),
                "completed_at": _at(setup / 2),
            },
            {
                "name": "Install dependencies (locked)",
                "started_at": _at(setup / 2),
                "completed_at": _at(setup),
            },
            {"name": "Tests", "started_at": _at(setup), "completed_at": _at(setup + work)},
            {
                "name": "Post Run actions/checkout@abc",
                "started_at": _at(setup + work),
                "completed_at": _at(setup + work + 1),
            },
        ],
    }


def test_work_time_leaves_out_setup_install_and_failed_jobs(ct: ModuleType) -> None:
    assert ct.work_time(_job("Tests (Python 3.12)", 200, setup=500)) == 200
    assert ct.work_time(_job("Tests (Python 3.12)", 200, conclusion="failure")) is None
    jobs = [_job("Checks", 90), _job("CI result", 5), _job("CI time", 30)]
    assert ct.work_times(jobs) == {"Checks": 90}


BASE = [200.0, 210, 190, 220, 205, 215, 195, 230, 200, 210]  # median 207.5, p90 220


@pytest.mark.parametrize(
    ("now", "flagged"),
    [
        (240.0, False),  # over the p90, not by 25%
        (280.0, True),  # over 1.25 x p90 (275) and the median + 60 s (267.5)
        (260.0, False),  # runner noise
    ],
)
def test_a_clear_regression_is_flagged_and_noise_is_not(ct: ModuleType, now: float, flagged: bool) -> None:
    v = ct.judge(now, BASE)
    assert (v["median"], v["p90"], v["runs"], v["flagged"]) == (207.5, 220, 10, flagged)


def test_a_short_job_needs_a_whole_minute_more_to_be_flagged(ct: ModuleType) -> None:
    short = [20.0] * 10
    assert ct.judge(70, short)["flagged"] is False  # 3.5 x, but under the median + 60 s
    assert ct.judge(81, short)["flagged"] is True


def test_too_few_baseline_runs_judge_nothing(ct: ModuleType) -> None:
    v = ct.judge(9999, [100.0] * (ct.BASELINE_MIN_RUNS - 1))
    assert v["flagged"] is False and "median" not in v


def test_a_narrowed_run_is_reported_not_compared(ct: ModuleType) -> None:
    out = ct.compare({"Tests (Python 3.12)": 9999}, {"Tests (Python 3.12)": BASE}, "narrowed")
    assert out["Tests (Python 3.12)"]["flagged"] is False


PYTEST_LOG = """\
============================= slowest 25 durations =============================
12.50s call     tests/test_slow.py::test_big[case-1]
0.40s setup    tests/test_x.py::test_y
3.00s call     tests/test_z.py::test_@mention`code`
============ 10 passed in 20.00s ============
"""


def test_durations_are_read_from_each_test_jobs_artifact(ct: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "test-durations-3.12").mkdir()
    (tmp_path / "test-durations-3.12" / "pytest.log").write_text(PYTEST_LOG, encoding="utf-8")
    (tmp_path / "unrelated").mkdir()
    got = ct.read_durations(tmp_path)
    assert list(got) == ["Tests (Python 3.12)"]
    assert [t for _, _, t in got["Tests (Python 3.12)"]] == [
        "tests/test_slow.py::test_big[case-1]",
        "tests/test_z.py::test_@mention`code`",
        "tests/test_x.py::test_y",
    ]
    assert ct.read_durations(tmp_path / "missing") == {}


def _api(current: list[dict[str, Any]], main_runs: list[list[dict[str, Any]]]) -> Any:
    runs = [{"id": 100 + i, "head_branch": "main", "event": "push"} for i in range(len(main_runs))]
    runs.append({"id": 999, "head_branch": "feature", "event": "push"})  # never a baseline

    def get(path: str) -> Any:
        if "/actions/workflows/ci.yml/runs?" in path:
            assert "branch=main" in path and "status=success" in path
            return {"workflow_runs": runs}
        run_id = int(path.split("/actions/runs/")[1].split("/")[0])
        assert run_id != 999
        return {"jobs": current if run_id == 7 else main_runs[run_id - 100]}

    return get


def _check(
    ct: ModuleType, tmp_path: Path, now: float, scope: str = "full", get: Any = None, blind: bool = False
) -> tuple[int, str, dict[str, Any], str]:
    durations = tmp_path / "d"
    (durations / "test-durations-3.12").mkdir(parents=True, exist_ok=True)
    (durations / "test-durations-3.12" / "pytest.log").write_text(PYTEST_LOG, encoding="utf-8")
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    summary.unlink(missing_ok=True)
    output.unlink(missing_ok=True)
    env = {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}
    if get is None:
        main = [[_job("Tests (Python 3.12)", w), _job("Checks", 80)] for w in BASE]
        get = _api([_job("Tests (Python 3.12)", now), _job("Checks", 85)], main)
    code = ct.check("o/r", 7, scope, durations, blind, get=get, env=env)
    lines = output.read_text(encoding="utf-8").splitlines() if output.exists() else []
    assert all("\n" not in line for line in lines)
    outputs = dict(line.split("=", 1) for line in lines)
    data = json.loads(outputs["report"]) if "report" in outputs else {}
    text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return code, text, data, outputs.get("flagged", "")


def test_a_regression_warns_with_the_numbers_and_the_slowest_tests_and_passes(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, summary, report, output = _check(ct, tmp_path, 400)
    out = capsys.readouterr().out
    assert code == 0  # time never fails a run
    assert output == "true"
    warning = next(
        line for line in out.splitlines() if line.startswith("::warning title=CI time regression::")
    )
    assert "Tests (Python 3.12): 400 s of work against a baseline median of 208 s and p90 of 220 s" in warning
    assert "(10 green runs on main)" in warning
    assert "tests/test_slow.py::test_big[case-1] call (12.5 s)" in warning
    assert "(at)mention'code'" in warning and "@" not in warning.split("::", 2)[2]
    assert "| Tests (Python 3.12) | 400 s | 208 s | 220 s | 10 | **regression** |" in summary
    assert "| Checks | 85 s | 80 s | 80 s | 10 | ok |" in summary
    assert report["flags"] == [warning.split("::", 2)[2]]


def test_an_ordinary_run_flags_nothing(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, summary, report, output = _check(ct, tmp_path, 215)
    assert code == 0 and output == "false" and report["flags"] == []
    assert "::warning" not in capsys.readouterr().out
    assert "### Slowest tests: Tests (Python 3.12)" in summary


def test_a_narrowed_run_reads_no_baseline(ct: ModuleType, tmp_path: Path) -> None:
    def get(path: str) -> Any:
        assert "/workflows/" not in path, "a narrowed run has no like-for-like baseline"
        return {"jobs": [_job("Tests (Python 3.12)", 999)]}

    code, summary, report, output = _check(ct, tmp_path, 0, scope="narrowed", get=get)
    assert code == 0 and report["flags"] == [] and "reported, not compared" in summary


def test_unreadable_job_times_warn_and_never_fail(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def get(path: str) -> Any:
        raise OSError("api down")

    code, *_ = _check(ct, tmp_path, 0, get=get)
    assert code == 0
    assert capsys.readouterr().out.startswith(
        "::warning title=CI time::The job times could not be read (OSError)"
    )
    assert ct.check("o/r", 7, "full", None, env={}) == 0  # no token: a warning too


def test_on_main_a_check_that_compared_nothing_is_a_finding(ct: ModuleType, tmp_path: Path) -> None:
    def down(path: str) -> Any:
        raise OSError("api down")

    _, _, report, flagged = _check(ct, tmp_path, 0, get=down)
    assert flagged == "false" and report["flags"] == []  # a PR or pre-pr run only warns
    _, _, report, flagged = _check(ct, tmp_path, 0, get=down, blind=True)
    assert flagged == "true" and "could not compare" in report["flags"][0] and "OSError" in report["flags"][0]
    no_base = _api([_job("Tests (Python 3.12)", 200)], [])
    _, _, report, flagged = _check(ct, tmp_path, 0, get=no_base, blind=True)
    assert flagged == "true" and "no job had 5 or more green runs" in report["flags"][0]
    _, _, report, flagged = _check(ct, tmp_path, 215, blind=True)
    assert flagged == "false" and report["flags"] == []  # compared and fine: nothing to file


def test_one_unreadable_baseline_run_is_left_out_not_the_whole_check(ct: ModuleType, tmp_path: Path) -> None:
    main = [[_job("Tests (Python 3.12)", w)] for w in BASE]
    ok = _api([_job("Tests (Python 3.12)", 400)], main)

    def get(path: str) -> Any:
        if "/actions/runs/100/" in path:
            raise OSError("502")
        return ok(path)

    _, summary, report, flagged = _check(ct, tmp_path, 400, get=get)
    assert flagged == "true" and "(9 green runs on main)" in report["flags"][0]
    assert "1 of main's recent green runs could not be read" in summary


def test_log_text_cannot_break_the_issue_html_or_link_an_issue(ct: ModuleType) -> None:
    assert (
        ct.clean("test_x[</details><b>x] #12 & @me")
        == "test_x[&lt;/details&gt;&lt;b&gt;x] &#35;12 &amp; (at)me"
    )


def test_the_issue_is_opened_once_then_commented_on(ct: ModuleType) -> None:
    sent: list[tuple[str, str, dict[str, Any]]] = []
    issues: list[dict[str, Any]] = []

    def get(path: str) -> Any:
        if path.endswith(f"/labels/{ct.LABEL}"):
            raise _http_error(path, 404)
        assert f"labels={ct.LABEL}" in path and "state=open" in path
        return issues

    def send(method: str, path: str, body: dict[str, Any]) -> Any:
        sent.append((method, path, body))
        return {"number": 5}

    assert ct.sync_issue(get, send, "o/r", ["Tests: slow"], "table", "https://run") == "opened #5"
    assert [(m, p) for m, p, _ in sent] == [("POST", "/repos/o/r/labels"), ("POST", "/repos/o/r/issues")]
    assert sent[1][2]["labels"] == [ct.LABEL] and "- Tests: slow" in sent[1][2]["body"]
    sent.clear()
    issues.extend([{"number": 9}, {"number": 5}, {"number": 6, "pull_request": {}}])
    assert ct.sync_issue(get, send, "o/r", ["Tests: slow"], "table", "https://run") == "commented on #5"
    assert [(m, p) for m, p, _ in sent][-1] == ("POST", "/repos/o/r/issues/5/comments")


@pytest.mark.parametrize("code", [500, 403])
def test_only_a_missing_label_is_created(ct: ModuleType, code: int) -> None:
    def get(path: str) -> Any:
        raise _http_error(path, code)

    def send(method: str, path: str, body: dict[str, Any]) -> Any:
        raise AssertionError("no label is created when the lookup failed for another reason")

    with pytest.raises(urllib.error.HTTPError):
        ct.sync_issue(get, send, "o/r", ["x"], "t", "u")


def test_a_label_another_run_just_made_is_fine(ct: ModuleType) -> None:
    sent: list[str] = []

    def get(path: str) -> Any:
        if path.endswith(f"/labels/{ct.LABEL}"):
            raise _http_error(path, 404)
        return []

    def send(method: str, path: str, body: dict[str, Any]) -> Any:
        sent.append(path)
        if path.endswith("/labels"):
            raise _http_error(path, 422)
        return {"number": 3}

    assert ct.sync_issue(get, send, "o/r", ["x"], "t", "u") == "opened #3"
    assert sent == ["/repos/o/r/labels", "/repos/o/r/issues"]


def test_the_issue_step_does_nothing_without_flags(
    ct: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CI_TIME_REPORT", json.dumps({"flags": [], "summary": ""}))
    assert ct.main(["issue", "--repo", "o/r", "--run-url", "u"]) == 0
    assert "no issue to open" in capsys.readouterr().out


def _ci_jobs() -> dict[str, Any]:
    jobs: dict[str, Any] = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )["jobs"]
    return jobs


def test_time_never_decides_the_verdict_and_issues_write_stays_on_main() -> None:
    jobs = _ci_jobs()
    assert "time" not in jobs["result"]["needs"] and "time-issue" not in jobs["result"]["needs"]
    assert "permissions" not in jobs["result"]  # reads no API
    # A failed time job must not turn the run's own conclusion red either: the pre-push hook, the deploy and the
    # baseline read that conclusion, not "CI result".
    assert jobs["time"]["continue-on-error"] is True and jobs["time-issue"]["continue-on-error"] is True
    assert jobs["time"]["permissions"] == {"contents": "read", "actions": "read"}
    issue = jobs["time-issue"]
    assert issue["permissions"] == {"contents": "read", "issues": "write"}
    assert issue["concurrency"] == {"group": "ci-time-issue", "cancel-in-progress": False}
    assert "github.ref == 'refs/heads/main'" in issue["if"] and "pull_request" not in issue["if"]
    assert "!cancelled()" in issue["if"]
    upload = next(s for s in jobs["test"]["steps"] if "upload-artifact" in str(s.get("uses")))
    assert upload["with"]["if-no-files-found"] == "warn"  # a missing log never fails a required job
    tests = next(s for s in jobs["test"]["steps"] if s.get("name") == "Tests")
    assert tests["env"]["PYTEST_ADDOPTS"] == "--durations=25" and "set -o pipefail" in tests["run"]
    assert not (ROOT / "ci" / "budgets.yml").exists()


def test_overhead_matches_only_the_setup_steps_ci_yml_has(ct: ModuleType) -> None:
    """A named step counts as work unless it is the locked install; an unnamed one is overhead only if it is an
    action from actions/ or astral-sh/ (checkout, setup, artifacts)."""
    for job_id, job in _ci_jobs().items():
        for step in job.get("steps", []):
            if "name" in step:
                assert bool(ct.OVERHEAD.fullmatch(step["name"])) == (
                    step["name"] == "Install dependencies (locked)"
                ), (
                    job_id,
                    step["name"],
                )
            else:
                shown = f"Run {step['uses']}".split(" #")[0]
                assert ct.OVERHEAD.fullmatch(shown) and ct.OVERHEAD.fullmatch(f"Post {shown}"), (
                    job_id,
                    shown,
                )
    assert not ct.OVERHEAD.fullmatch("Install dependencies and run dbt")
    assert not ct.OVERHEAD.fullmatch("Post results")
