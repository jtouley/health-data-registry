"""CI time as a regression check that flags, never a limit that fails a run (the maintainer's decision, 2 Dec 2026).

Usage:
  python scripts/ci_time.py check --repo OWNER/NAME --run-id ID --scope full|narrowed [--durations DIR]
                                  [--report-blind]
  CI_TIME_REPORT=JSON python scripts/ci_time.py issue --repo OWNER/NAME --run-url URL

check: compares each job of this run with the same job in the last BASELINE_RUNS green CI runs on main (push,
nightly or by hand; each runs everything), read from the Actions API with the run's own GITHUB_TOKEN (actions:
read). A job is judged on its work time: the sum of its steps' times without the runner's own steps, the checkout,
the setup and the locked install, so queue time and a slow download are not the change's. A job is flagged as a
regression when its work time is over both BASELINE_P90_FACTOR times the baseline's p90 and the baseline's median
plus BASELINE_MIN_EXTRA_S seconds, with at least BASELINE_MIN_RUNS baseline runs. A narrowed run (a subset of the
tests) has no like-for-like baseline, so it is reported, not judged. Each flag is a warning annotation naming the
job, the baseline, the new time and the slowest tests (pytest --durations, from the test jobs' artifacts); the
step summary holds the whole table. It sets the step outputs `flagged` and `report` (the findings as one line of
JSON). It always exits 0: time never fails a run, and an API error is a warning. A baseline run whose jobs can't be
read is left out, and the rest still judge. With --report-blind (a full run on main: a push or a nightly run), a
check that could not compare anything is a finding too, so a broken check is filed rather than silent.

issue: from the report in CI_TIME_REPORT, opens the one open issue labelled LABEL, or comments on it with this
run's numbers. Run only on main and nightly runs, in a job of its own with issues: write.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import Any

# The shared GitHub client (scripts/_github_api.py), a sibling script: https only, the token never redirected.
sys.path.insert(0, str(Path(__file__).resolve().parent))
_github_api = import_module("_github_api")

GetJson = Callable[[str], Any]
SendJson = Callable[[str, str, dict[str, Any]], Any]

WORKFLOW_FILE = "ci.yml"
BASELINE_RUNS = 20
BASELINE_MIN_RUNS = 5
BASELINE_P90_FACTOR = 1.25
BASELINE_MIN_EXTRA_S = 60.0
BASELINE_EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})
LABEL = "ci-time-regression"
ISSUE_TITLE = "CI time regression"
SLOWEST_SHOWN = 10
REPO = re.compile(r"^(?!\.\.?/)[A-Za-z0-9_.-]+/(?!\.\.?$)[A-Za-z0-9_.-]+$")
# The jobs that report time, not the jobs being timed.
OWN_JOBS = frozenset({"CI time", "CI time issue", "CI result"})
# A step the runner or the setup owns: not the change's time. Exact names, so a new step is counted unless it is
# added here (tests/test_ci_time.py pins this against ci.yml's steps).
OVERHEAD = re.compile(
    r"^(Set up job|Complete job|(Post )?Run (actions|astral-sh)/\S+|Install dependencies \(locked\))$"
)
# One line of pytest's "slowest N durations" section: `12.34s call     tests/test_x.py::test_y`.
DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)s\s+(setup|call|teardown)\s+(\S.*?)\s*$")
TESTS_JOB = "Tests (Python {})"


def _seconds(start: Any, end: Any) -> float | None:
    if not isinstance(start, str) or not isinstance(end, str) or not start or not end:
        return None

    def t(s: str) -> datetime:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))

    return max(0.0, (t(end) - t(start)).total_seconds())


def work_time(job: dict[str, Any]) -> float | None:
    """The job's own work: its steps' times without the overhead steps. None when the job did not pass."""
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        return None
    total, seen = 0.0, False
    for step in job.get("steps") or []:
        if OVERHEAD.fullmatch(str(step.get("name", ""))) or step.get("conclusion") == "skipped":
            continue
        took = _seconds(step.get("started_at"), step.get("completed_at"))
        if took is not None:
            total, seen = total + took, True
    return total if seen else None


def work_times(jobs: list[dict[str, Any]]) -> dict[str, float]:
    """Job name -> work time, for each passed job that is not one of the time jobs."""
    out = {}
    for job in jobs:
        name = str(job.get("name", ""))
        took = work_time(job)
        if name and name not in OWN_JOBS and took is not None:
            out[name] = took
    return out


def p90(values: list[float]) -> float:
    """The nearest-rank 90th percentile."""
    ordered = sorted(values)
    return ordered[max(0, -(-9 * len(ordered) // 10) - 1)]


def judge(now: float, samples: list[float]) -> dict[str, Any]:
    """The verdict for one job: its baseline and whether `now` is a clear regression against it."""
    if len(samples) < BASELINE_MIN_RUNS:
        return {"seconds": now, "runs": len(samples), "flagged": False}
    median, high = statistics.median(samples), p90(samples)
    flagged = now > high * BASELINE_P90_FACTOR and now > median + BASELINE_MIN_EXTRA_S
    return {"seconds": now, "runs": len(samples), "median": median, "p90": high, "flagged": flagged}


def parse_durations(text: str) -> list[tuple[float, str, str]]:
    """(seconds, phase, test) from pytest's slowest-durations section, slowest first."""
    out, inside = [], False
    for line in text.splitlines():
        if "slowest" in line and "durations" in line:
            inside = True
            continue
        if inside:
            m = DURATION.match(line)
            if m:
                out.append((float(m[1]), m[2], m[3]))
            elif line.strip() and out:
                break
    return sorted(out, key=lambda d: -d[0])


def read_durations(folder: Path | None) -> dict[str, list[tuple[float, str, str]]]:
    """Test job name -> its slowest tests, from the downloaded `test-durations-<python>` artifacts."""
    out: dict[str, list[tuple[float, str, str]]] = {}
    if folder is None or not folder.is_dir():
        return out
    for sub in sorted(folder.iterdir()):
        m = re.fullmatch(r"test-durations-(\d+\.\d+)", sub.name)
        log = sub / "pytest.log"
        if m and log.is_file():
            out[TESTS_JOB.format(m[1])] = parse_durations(log.read_text(encoding="utf-8", errors="replace"))
    return out


def clean(text: str, limit: int = 160) -> str:
    """Text from a log, safe in Markdown, an annotation and an issue: no mention, no code fence, no table break,
    no HTML (the issue puts the table in a <details> block) and no issue link (#12)."""
    text = "".join(c if c.isprintable() else " " for c in text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("#", "&#35;")
    text = text.replace("@", "(at)").replace("`", "'").replace("|", "/")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def get_jobs(repo: str, run_id: int, get: GetJson) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for page in range(1, 6):
        batch = (
            get(f"/repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}") or {}
        ).get("jobs") or []
        jobs += batch
        if len(batch) < 100:
            break
    return jobs


def baseline(repo: str, run_id: int, get: GetJson) -> tuple[dict[str, list[float]], int]:
    """Job name -> its work times in the last BASELINE_RUNS green runs on main, newest first, and how many of those
    runs could not be read (left out, so one bad call doesn't discard the rest)."""
    query = urllib.parse.urlencode({"branch": "main", "status": "success", "per_page": 50})
    runs = (get(f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?{query}") or {}).get(
        "workflow_runs"
    ) or []
    picked = [
        r
        for r in runs
        if r.get("head_branch") == "main" and r.get("event") in BASELINE_EVENTS and r.get("id") != run_id
    ][:BASELINE_RUNS]
    out: dict[str, list[float]] = {}
    unread = 0
    for run in picked:
        try:
            jobs = get_jobs(repo, int(run["id"]), get)
        except Exception:  # one unreadable run leaves the baseline, not the whole check
            unread += 1
            continue
        for name, took in work_times(jobs).items():
            out.setdefault(name, []).append(took)
    return out, unread


def compare(current: dict[str, float], base: dict[str, list[float]], scope: str) -> dict[str, dict[str, Any]]:
    """Job name -> its verdict. A narrowed run is not judged: its tests are a subset of the baseline's."""
    out = {}
    for name, now in sorted(current.items()):
        if scope != "full":
            out[name] = {"seconds": now, "runs": 0, "flagged": False}
        else:
            out[name] = judge(now, base.get(name, []))
    return out


def _s(value: Any) -> str:
    return f"{value:.0f} s" if isinstance(value, (int, float)) else "-"


def _slowest(tests: list[tuple[float, str, str]], n: int = SLOWEST_SHOWN) -> str:
    return ", ".join(f"{clean(t)} {phase} ({s:.1f} s)" for s, phase, t in tests[:n]) or "not recorded"


def summary(
    verdicts: dict[str, dict[str, Any]], slowest: dict[str, list[tuple[float, str, str]]], scope: str
) -> str:
    lines = [
        "## CI time",
        "",
        f"Each job's work time (its steps without setup and install) against the last {BASELINE_RUNS} green runs"
        f" on main. A clear regression is over {BASELINE_P90_FACTOR:g} x the p90 and over the median +"
        f" {BASELINE_MIN_EXTRA_S:.0f} s. It is flagged here and never fails the run.",
        "",
    ]
    if scope != "full":
        lines += ["This run ran a subset of the tests, so it is reported, not compared.", ""]
    lines += ["| Job | This run | Median | p90 | Runs | Verdict |", "|---|---|---|---|---|---|"]
    for name, v in verdicts.items():
        if v.get("flagged"):
            verdict = "**regression**"
        elif scope != "full":
            verdict = "not compared"
        elif "median" not in v:
            verdict = f"no baseline yet (under {BASELINE_MIN_RUNS} runs)"
        else:
            verdict = "ok"
        lines.append(
            f"| {clean(name)} | {_s(v['seconds'])} | {_s(v.get('median'))} | {_s(v.get('p90'))} | {v['runs']} |"
            f" {verdict} |"
        )
    for job, tests in sorted(slowest.items()):
        lines += ["", f"### Slowest tests: {clean(job)}", "", "| Seconds | Phase | Test |", "|---|---|---|"]
        lines += [f"| {s:.2f} | {phase} | {clean(t, 300)} |" for s, phase, t in tests]
    return "\n".join(lines) + "\n"


def flag_lines(
    verdicts: dict[str, dict[str, Any]], slowest: dict[str, list[tuple[float, str, str]]]
) -> list[str]:
    """One plain line per flagged job: the job, the baseline, the new time and the slowest tests."""
    out = []
    for name, v in verdicts.items():
        if v.get("flagged"):
            tests = slowest.get(name, [])
            out.append(
                f"{clean(name)}: {_s(v['seconds'])} of work against a baseline median of {_s(v['median'])} and p90"
                f" of {_s(v['p90'])} ({v['runs']} green runs on main)."
                + (f" Slowest tests: {_slowest(tests)}." if tests else "")
            )
    return out


def blind_finding(reason: str) -> str:
    return (
        f"CI time could not compare this run with main's recent green runs ({reason}). The check is not working:"
        " fix scripts/ci_time.py or the workflow (a renamed workflow file or job, an API change, or no green run"
        " on main to compare with)."
    )


def _write_outputs(env: dict[str, str], flags: list[str], text: str) -> None:
    if env.get("GITHUB_OUTPUT"):
        report = json.dumps({"flags": flags, "summary": text})  # one line: json escapes every newline
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"flagged={'true' if flags else 'false'}\nreport={report}\n")


def check(
    repo: str,
    run_id: int,
    scope: str,
    durations: Path | None,
    report_blind: bool = False,
    get: GetJson | None = None,
    env: dict[str, str] | None = None,
) -> int:
    env = dict(os.environ) if env is None else env
    slowest = read_durations(durations)
    try:
        if get is None:
            token = env.get("GITHUB_TOKEN", "")
            if not token:
                raise ValueError("GITHUB_TOKEN is not set")
            get = _github_api.get_json(token)
        current = work_times(get_jobs(repo, run_id, get))
        base, unread = baseline(repo, run_id, get) if scope == "full" else ({}, 0)
    except Exception as e:  # time never fails a run: an unreadable time is a warning
        print(
            f"::warning title=CI time::The job times could not be read ({type(e).__name__}), so nothing was compared."
        )
        flags = (
            [blind_finding(f"the job times could not be read: {type(e).__name__}")] if report_blind else []
        )
        _write_outputs(
            env, flags, "## CI time\n\nThe job times could not be read, so nothing was compared.\n"
        )
        return 0
    verdicts = compare(current, base, scope)
    text = summary(verdicts, slowest, scope)
    if unread:
        text += (
            f"\n{unread} of main's recent green runs could not be read and were left out of the baseline.\n"
        )
    print(text)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text)
    flags = flag_lines(verdicts, slowest)
    for line in flags:
        print(f"::warning title=CI time regression::{_annotation(line)}")
    if report_blind and scope == "full" and verdicts and not any("median" in v for v in verdicts.values()):
        flags.append(
            blind_finding(f"no job had {BASELINE_MIN_RUNS} or more green runs on main to compare with")
        )
    _write_outputs(env, flags, text)
    return 0


def issue_body(flags: list[str], summary_text: str, run_url: str) -> str:
    listed = "\n".join(f"- {f}" for f in flags)
    return (
        f"The CI time check (scripts/ci_time.py) flagged CI run {run_url}:\n\n{listed}\n\n"
        "For a job that got slower, find what made it slower (the slowest tests are listed) and fix it. For a check"
        " that could not compare, fix the check. Close this issue when the times are back. Time never fails a run:"
        " this issue is how a regression gets fixed.\n\n"
        f"<details><summary>The run's full table</summary>\n\n{summary_text}\n</details>\n\n"
        "---\n_Opened by the CI time check (.github/workflows/ci.yml, job CI time issue)._"
    )


def sync_issue(
    get: GetJson, send: SendJson, repo: str, flags: list[str], summary_text: str, run_url: str
) -> str:
    """Comment on the open LABEL issue with this run's numbers, or open one. Returns what was done."""
    body = issue_body(flags, summary_text, run_url)
    try:
        get(f"/repos/{repo}/labels/{LABEL}")
    except urllib.error.HTTPError as e:  # only a missing label is created; any other error propagates
        if e.code != 404:
            raise
        try:
            send(
                "POST",
                f"/repos/{repo}/labels",
                {"name": LABEL, "color": "d93f0b", "description": "CI got slower"},
            )
        except urllib.error.HTTPError as taken:  # 422: another run created it first
            if taken.code != 422:
                raise
    query = urllib.parse.urlencode({"labels": LABEL, "state": "open", "per_page": 100})
    open_ = [i for i in (get(f"/repos/{repo}/issues?{query}") or []) if "pull_request" not in i]
    if open_:
        number = int(min(open_, key=lambda i: int(i["number"]))["number"])
        send("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})
        return f"commented on #{number}"
    made = send("POST", f"/repos/{repo}/issues", {"title": ISSUE_TITLE, "body": body, "labels": [LABEL]})
    return f"opened #{(made or {}).get('number', '?')}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--repo", required=True)
    c.add_argument("--run-id", type=int, required=True)
    c.add_argument("--scope", choices=["full", "narrowed"], required=True)
    c.add_argument("--durations", type=Path, help="the downloaded test-durations-* artifacts")
    c.add_argument(
        "--report-blind", action="store_true", help="a check that compared nothing is a finding (main only)"
    )
    i = sub.add_parser("issue")
    i.add_argument("--repo", required=True)
    i.add_argument("--run-url", required=True)
    a = ap.parse_args(argv)
    if not REPO.fullmatch(a.repo):
        ap.error(f"not a repository name: {a.repo!r}")
    if a.cmd == "check":
        return check(a.repo, a.run_id, a.scope, a.durations, a.report_blind)
    data = json.loads(os.environ.get("CI_TIME_REPORT") or "{}")
    if not data.get("flags"):
        print("No regression flagged: no issue to open.")
        return 0
    token = os.environ.get("GITHUB_TOKEN", "")
    print(
        sync_issue(
            _github_api.get_json(token),
            _github_api.send_json(token),
            a.repo,
            data["flags"],
            data["summary"],
            a.run_url,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
