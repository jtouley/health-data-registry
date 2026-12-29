"""scripts/ci_time.py: the nightly CI time run flags a regression against main's own history in an issue, and no
job of a CI run measures time.

Synthetic job timings only; no network.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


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


def _job(name: str, work: float, setup: float = 40.0, conclusion: str = "success") -> dict[str, Any]:
    """A job whose setup and install take `setup` seconds and whose own step takes `work`."""
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "created_at": _at(0),
        "started_at": _at(0),
        "completed_at": _at(setup + work + 1),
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
    assert ct.work_times([_job("Checks", 90), _job("Bad", 5, conclusion="failure")]) == {"Checks": 90}


HISTORY = [200.0, 210, 190, 220, 205, 215, 195, 230, 200, 210]  # median 207.5, p90 220


@pytest.mark.parametrize(
    ("now", "flagged"),
    [
        (240.0, False),  # over the p90, not by 25%
        (280.0, True),  # over 1.25 x p90 (275) and the median + 60 s (267.5)
        (260.0, False),  # runner noise
    ],
)
def test_a_clear_regression_is_flagged_and_noise_is_not(ct: ModuleType, now: float, flagged: bool) -> None:
    v = ct.judge(now, HISTORY)
    assert (v["median"], v["p90"], v["runs"], v["flagged"]) == (207.5, 220, 10, flagged)


def test_a_short_job_needs_a_whole_minute_more_to_be_flagged(ct: ModuleType) -> None:
    short = [20.0] * 10
    assert ct.judge(70, short)["flagged"] is False  # 3.5 x, but under the median + 60 s
    assert ct.judge(81, short)["flagged"] is True


def test_too_little_history_judges_nothing(ct: ModuleType) -> None:
    v = ct.judge(9999, [100.0] * (ct.BASELINE_MIN_RUNS - 1))
    assert v["flagged"] is False and "median" not in v


def test_text_from_the_api_cannot_break_the_issue(ct: ModuleType) -> None:
    assert ct.clean("x[</details>] #12 & @me `c` |") == "x[&lt;/details&gt;] &#35;12 &amp; (at)me 'c' /"


class Api:
    """main's green CI runs, newest first, then a feature-branch run and a pull request run (never history)."""

    def __init__(self, newest: list[dict[str, Any]], older: list[list[dict[str, Any]]]) -> None:
        self.jobs = {100: newest, **{101 + i: jobs for i, jobs in enumerate(older)}}
        self.runs = [
            {"id": i, "head_branch": "main", "event": "push", "html_url": f"https://run/{i}"}
            for i in self.jobs
        ]
        self.runs += [
            {"id": 998, "head_branch": "feature", "event": "push"},
            {"id": 999, "head_branch": "main", "event": "pull_request"},
        ]
        self.issues: list[dict[str, Any]] = []
        self.comments: list[dict[str, Any]] = []
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.broken: set[int] = set()

    def get(self, path: str) -> Any:
        if "/actions/workflows/ci.yml/runs?" in path:
            assert "branch=main" in path and "status=success" in path
            return {"workflow_runs": self.runs}
        if "/actions/runs/" in path:
            run_id = int(path.split("/actions/runs/")[1].split("/")[0])
            assert run_id not in (998, 999), "only main's own full runs are history"
            if run_id in self.broken:
                raise OSError("502")
            return {"jobs": self.jobs[run_id]}
        if path.endswith("/comments?per_page=100"):
            return self.comments
        assert "labels=type%3A+ci" in path and "state=open" in path
        return self.issues

    def send(self, method: str, path: str, body: dict[str, Any]) -> Any:
        self.sent.append((method, path, body))
        return {"number": 5}


def _api(now: float) -> Api:
    older = [[_job("Tests (Python 3.12)", w), _job("Checks", 80)] for w in HISTORY]
    return Api([_job("Tests (Python 3.12)", now), _job("Checks", 85)], older)


def _run(ct: ModuleType, api: Api, tmp_path: Path, dry: bool = False) -> tuple[int, str]:
    summary = tmp_path / "summary.md"
    summary.unlink(missing_ok=True)
    code = ct.nightly("o/r", api.get, None if dry else api.send, {"GITHUB_STEP_SUMMARY": str(summary)})
    return code, summary.read_text(encoding="utf-8")


def test_a_regression_opens_one_issue_and_passes(ct: ModuleType, tmp_path: Path) -> None:
    api = _api(400)
    code, summary = _run(ct, api, tmp_path)
    assert code == 0  # a regression never fails the run
    assert "| Tests (Python 3.12) | 400 s | 208 s | 220 s | 10 | **regression** |" in summary
    assert "| Checks | 85 s | 80 s | 80 s | 10 | ok |" in summary
    assert "https://run/100" in summary
    [(method, path, body)] = api.sent
    assert (method, path) == ("POST", "/repos/o/r/issues")
    assert body["title"] == ct.ISSUE_TITLE and body["labels"] == ["type: ci", "area: ci", "priority: p3"]
    assert "Tests (Python 3.12): 400 s of work against a median of 208 s" in body["body"]


def test_an_open_issue_gets_one_comment_per_judged_run(ct: ModuleType, tmp_path: Path) -> None:
    api = _api(400)
    api.issues = [
        {"number": 9, "title": ct.ISSUE_TITLE, "body": "older"},
        {"number": 4, "title": "Another CI issue", "body": ""},  # same label, not ours
        {"number": 6, "title": ct.ISSUE_TITLE, "pull_request": {}},
    ]
    _run(ct, api, tmp_path)
    assert [(m, p) for m, p, _ in api.sent] == [("POST", "/repos/o/r/issues/9/comments")]
    api.comments = [{"body": api.sent[0][2]["body"]}]
    api.sent.clear()
    _run(ct, api, tmp_path)  # the same newest run the next night: nothing new to say
    assert api.sent == []


def test_only_history_judges_a_job_not_its_time_on_the_clock(ct: ModuleType, tmp_path: Path) -> None:
    # There is no fixed budget: a slow setup (516 s on the clock) with ordinary work time leaves the job's own row
    # alone. The run row does flag it, since the run itself took longer (#1054).
    api = _api(215)
    api.jobs[100] = [_job("Tests (Python 3.12)", 215, setup=300), _job("Checks", 85)]
    _, summary = _run(ct, api, tmp_path, dry=True)
    assert "| Tests (Python 3.12) | 215 s |" in summary and "**regression**" in summary
    assert "Tests (Python 3.12): " not in summary and "budget" not in summary
    assert f"{ct.RUN_ROW}: 516 s on the clock" in summary
    assert api.sent == []  # --dry-run files nothing


def test_an_ordinary_night_flags_nothing(ct: ModuleType, tmp_path: Path) -> None:
    api = _api(215)
    code, summary = _run(ct, api, tmp_path)
    assert code == 0 and "Nothing flagged." in summary and api.sent == []


def test_one_unreadable_old_run_is_left_out_not_the_whole_check(ct: ModuleType, tmp_path: Path) -> None:
    api = _api(400)
    api.broken = {101}
    _, summary = _run(ct, api, tmp_path, dry=True)
    assert "| Tests (Python 3.12) | 400 s | 210 s | 230 s | 9 | **regression** |" in summary
    assert "1 of the earlier runs could not be read" in summary


def test_a_broken_check_fails_the_nightly_rather_than_staying_silent(ct: ModuleType, tmp_path: Path) -> None:
    api = _api(400)
    api.broken = {100}
    with pytest.raises(OSError):
        _run(ct, api, tmp_path)
    api.runs = []
    with pytest.raises(RuntimeError, match="no green ci.yml run on main"):
        _run(ct, api, tmp_path)


def _workflow(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return data


def test_no_ci_run_measures_time() -> None:
    """Time never decides a CI run: no job or step of ci.yml measures or uploads it, and CI result reads no API."""
    jobs = _workflow("ci.yml")["jobs"]
    assert set(jobs) == {"docs", "changes", "checks", "dbt", "test", "result", "report-red-main"}
    text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assert "ci_time.py" not in text and "--durations" not in text
    assert "permissions" not in jobs["result"]
    # The test shards upload their coverage data for CI result to combine, and nothing else.
    uploads = [s for s in jobs["test"]["steps"] if "upload-artifact" in str(s.get("uses"))]
    assert [u["with"]["path"] for u in uploads] == [
        "coverage-${{ matrix.python-version }}-${{ matrix.shard }}.db"
    ]
    assert not any("upload-artifact" in str(s.get("uses")) for s in jobs["result"]["steps"])


@pytest.mark.parametrize(
    ("code", "dbt", "tests", "passes"),
    [
        ("false", "skipped", "skipped", True),  # only docs changed
        ("true", "success", "success", True),
        ("", "success", "success", True),  # no answer, so they ran
        ("true", "skipped", "skipped", False),
        ("", "skipped", "skipped", False),
        ("false", "failure", "skipped", False),
        ("false", "skipped", "cancelled", False),
        ("true", "success", "failure", False),
    ],
)
def test_ci_result_accepts_skipped_tests_only_when_only_docs_changed(
    code: str, dbt: str, tests: str, passes: bool
) -> None:
    [step] = [s for s in _workflow("ci.yml")["jobs"]["result"]["steps"] if "CODE" in s.get("env", {})]
    env = {"CHANGES": "success", "CHECKS": "success", "DBT": dbt, "TEST": tests, "CODE": code}
    assert "if" not in step  # a skipped step would pass whatever the jobs did
    assert set(step["env"]) == set(env)
    for checks, expected in (("success", passes), ("failure", False)):  # a failed Checks job never passes
        run = subprocess.run(  # noqa: S603 - the workflow's own script
            ["/bin/bash", "-ec", step["run"]], env={**env, "CHECKS": checks}, check=False
        )
        assert (run.returncode == 0) is expected


def test_the_nightly_holds_only_contents_read_and_issues_write() -> None:
    wf = _workflow("ci-time.yml")
    on: dict[str, Any] = next(v for k, v in wf.items() if k in ("on", True))  # YAML 1.1: `on` is True
    assert set(on) == {"schedule", "workflow_dispatch"}  # never a pull request or a push
    assert wf["permissions"] == {"contents": "read"}
    [job] = wf["jobs"].values()
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert wf["concurrency"] == {"group": "ci-time", "cancel-in-progress": False}
    assert "continue-on-error" not in job  # a real error is red


def test_overhead_matches_only_the_setup_steps_ci_yml_has(ct: ModuleType) -> None:
    """A named step counts as work unless it is the locked install; an unnamed one is overhead only if it is an
    action from actions/ or astral-sh/ (checkout, setup, artifacts)."""
    for job_id, job in _workflow("ci.yml")["jobs"].items():
        for step in job.get("steps", []):
            if "name" in step:
                expected = step["name"] == "Install dependencies (locked)"
                assert bool(ct.OVERHEAD.fullmatch(step["name"])) == expected, (job_id, step["name"])
            else:
                shown = f"Run {step['uses']}".split(" #")[0]
                assert ct.OVERHEAD.fullmatch(shown) and ct.OVERHEAD.fullmatch(f"Post {shown}"), (
                    job_id,
                    shown,
                )
    assert not ct.OVERHEAD.fullmatch("Install dependencies and run dbt")
    assert not ct.OVERHEAD.fullmatch("Post results")


def test_the_run_span_is_judged_like_a_job(ct: ModuleType) -> None:
    """A regression in how jobs are chained (#1054): each job's work is unchanged, but the run took longer."""
    a, b = _job("Checks", 60), _job("Tests", 60)
    assert ct.run_span([a, b]) == 101  # both start at 0; each ends after 40 s of setup, 60 of work and 1 more
    b_late = {
        **b,
        "started_at": _at(101),
        "completed_at": _at(202),
    }  # waits for a, as a new needs: would make it
    assert ct.run_span([a, b_late]) == 202
    assert ct.run_span([a, _job("Tests", 60, conclusion="failure")]) is None
    # ci.yml's red-main report is skipped on every green run: it did no work, so it neither voids nor stretches the span.
    skipped = {**_job("Report a red main", 0, conclusion="skipped"), "completed_at": _at(900)}
    assert ct.run_span([a, b, skipped]) == 101
    assert ct.run_span([skipped]) is None
    assert ct.run_span([]) is None
    assert ct.timings([a, b_late])[ct.RUN_ROW] == 202
    base = {ct.RUN_ROW: [101.0] * 10, "Checks": [60.0] * 10, "Tests": [60.0] * 10}
    verdicts, flags = ct.findings([a, b_late], base)
    assert verdicts[ct.RUN_ROW]["flagged"] and not verdicts["Tests"]["flagged"]
    assert len(flags) == 1 and flags[0].startswith(ct.RUN_ROW)


def test_a_red_main_opens_one_issue_and_gates_nothing() -> None:
    """#998: a failed push or nightly run on main opens, or comments on, the one "main is red" issue. The report is
    not a check: CI result doesn't wait for it, no other job changes, and only it may write issues."""
    jobs = _workflow("ci.yml")["jobs"]
    report = jobs["report-red-main"]
    assert report["needs"] == "result"
    assert report["if"] == (
        "${{ failure() && github.ref == 'refs/heads/main' && "
        "(github.event_name == 'push' || github.event_name == 'schedule') }}"
    )
    assert report["permissions"] == {"contents": "read", "issues": "write"}
    assert _workflow("ci.yml")["permissions"] == {"contents": "read"}
    assert {j for j, job in jobs.items() if "issues" in job.get("permissions", {})} == {"report-red-main"}
    assert jobs["result"]["needs"] == ["docs", "changes", "checks", "dbt", "test"]
    assert all("report-red-main" not in str(job.get("needs", "")) for job in jobs.values())
    # Besides CI result's always(), only the dbt build and the tests have an if:, for a docs-only pull request.
    docs_only = "${{ !cancelled() && needs.docs.outputs.code != 'false' }}"
    assert {j for j, job in jobs.items() if job.get("if") == docs_only} == {"dbt", "test"}
    assert {j for j, job in jobs.items() if "if" in job} == {"dbt", "test", "result", "report-red-main"}
    assert jobs["docs"]["outputs"]["code"].startswith("${{ github.event_name != 'pull_request' ||")
    checkout, step = report["steps"]
    assert checkout["with"]["sparse-checkout"] == "scripts/alert_issue.sh"
    assert step["env"]["TITLE"] == "main is red" and "${{" not in step["run"]
    assert "scripts/alert_issue.sh " in step["run"]  # tests/test_alert_issue.py: what it opens or comments on
