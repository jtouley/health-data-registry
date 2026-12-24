"""CI time, nightly: a regression run that files an issue, never a limit that fails a CI run.

The maintainer's decision (2 Dec 2026): "Why run this in CI at all then? Make it a nightly regression run only."
No job of ci.yml measures time; this script runs from .github/workflows/ci-time.yml (nightly and by hand).

Usage:
  python scripts/ci_time.py nightly --repo OWNER/NAME [--dry-run]

It reads ci.yml's green runs on main (push, nightly or by hand; each runs everything) from the Actions API. The
newest one is judged; the BASELINE_RUNS before it are its history, and history is the only yardstick (there are
no fixed budgets; the gate audit, 20 Dec 2026). A job is flagged as a regression when its work time (its steps
without the runner's own steps, the checkout, the setup and the locked install, so queue time and a slow download
don't count) is over both BASELINE_P90_FACTOR times the history's p90 and the history's median plus
BASELINE_MIN_EXTRA_S seconds, with at least BASELINE_MIN_RUNS runs of history. The run's own span (RUN_ROW: the
first job's start to the last job's end, every job passed) is judged the same way, so a slower chain of jobs shows
even when no job's work grew.
A flag opens the one open issue titled ISSUE_TITLE with the label LABEL, or comments on it, once per judged run.
A flag never fails this run: it exits 0. Only a real error (the API unreadable, no green run to judge) fails it, so a
broken check is red rather than silent. The step summary always has the whole table.

Standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import statistics
import sys
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import Any

# Sibling script: the shared GitHub client (https only, the token never redirected).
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
LABEL = "type: ci"
# A workflow's GITHUB_TOKEN issue starts no issue-triage.yml run (#343), so the issue carries its triage labels itself.
TRIAGE_LABELS = ("area: ci", "priority: p3")
ISSUE_TITLE = "CI time regression"
REPO = re.compile(r"^(?!\.\.?/)[A-Za-z0-9_.-]+/(?!\.\.?$)[A-Za-z0-9_.-]+$")
# A step the runner or the setup owns: not the change's time. Exact names, so a new step is counted unless it is
# added here (tests/test_ci_time.py pins this against ci.yml's steps).
OVERHEAD = re.compile(
    r"^(Set up job|Complete job|(Post )?Run (actions|astral-sh)/\S+|Install dependencies \(locked\))$"
)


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
    """Job name -> work time, for each passed job."""
    out = {}
    for job in jobs:
        name = str(job.get("name", ""))
        took = work_time(job)
        if name and took is not None:
            out[name] = took
    return out


# The run's critical path as one more row: from the first job's start to the last job's end, so a regression in how
# the jobs are chained (a new needs: that serialises two jobs) shows even when no job's own work got slower (#1054).
RUN_ROW = "Run (first job start to last job end)"


def run_span(jobs: list[dict[str, Any]]) -> float | None:
    """Seconds from the first job's start to the last job's end; None unless every job that ran passed and has both
    times. A skipped job (ci.yml's red-main report, on a green run) did no work and is left out."""
    jobs = [j for j in jobs if not (j.get("status") == "completed" and j.get("conclusion") == "skipped")]
    if not jobs or any(j.get("status") != "completed" or j.get("conclusion") != "success" for j in jobs):
        return None
    starts = [j.get("started_at") for j in jobs]
    ends = [j.get("completed_at") for j in jobs]
    if not all(isinstance(t, str) and t for t in starts + ends):
        return None
    return _seconds(min(starts), max(ends))


def timings(jobs: list[dict[str, Any]]) -> dict[str, float]:
    """Each passed job's work time, and the run's span under RUN_ROW when every job passed."""
    out = work_times(jobs)
    span = run_span(jobs)
    if span is not None:
        out[RUN_ROW] = span
    return out


def p90(values: list[float]) -> float:
    """The nearest-rank 90th percentile."""
    ordered = sorted(values)
    return ordered[max(0, -(-9 * len(ordered) // 10) - 1)]


def judge(now: float, samples: list[float]) -> dict[str, Any]:
    """The verdict for one job: its history and whether `now` is a clear regression against it."""
    if len(samples) < BASELINE_MIN_RUNS:
        return {"seconds": now, "runs": len(samples), "flagged": False}
    median, high = statistics.median(samples), p90(samples)
    flagged = now > high * BASELINE_P90_FACTOR and now > median + BASELINE_MIN_EXTRA_S
    return {"seconds": now, "runs": len(samples), "median": median, "p90": high, "flagged": flagged}


def clean(text: str, limit: int = 160) -> str:
    """Text from the API, safe in Markdown and an issue: no mention, no code fence, no table break, no HTML and no
    issue link (#12)."""
    text = "".join(c if c.isprintable() else " " for c in text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("#", "&#35;")
    text = text.replace("@", "(at)").replace("`", "'").replace("|", "/")
    return text if len(text) <= limit else text[: limit - 1] + "…"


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


def green_runs(repo: str, get: GetJson) -> list[dict[str, Any]]:
    """ci.yml's green runs on main that ran everything, newest first: the one to judge, then its history."""
    query = urllib.parse.urlencode({"branch": "main", "status": "success", "per_page": 50})
    runs = (get(f"/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?{query}") or {}).get(
        "workflow_runs"
    ) or []
    return [r for r in runs if r.get("head_branch") == "main" and r.get("event") in BASELINE_EVENTS][
        : BASELINE_RUNS + 1
    ]


def history(repo: str, runs: list[dict[str, Any]], get: GetJson) -> tuple[dict[str, list[float]], int]:
    """Job name -> its work times in `runs`, and how many runs could not be read (left out, so one bad call
    doesn't discard the rest)."""
    out: dict[str, list[float]] = {}
    unread = 0
    for run in runs:
        try:
            jobs = get_jobs(repo, int(run["id"]), get)
        except Exception:  # one unreadable run leaves the history, not the whole check
            unread += 1
            continue
        for name, took in timings(jobs).items():
            out.setdefault(name, []).append(took)
    return out, unread


def _s(value: Any) -> str:
    return f"{value:.0f} s" if isinstance(value, (int, float)) else "-"


def findings(
    jobs: list[dict[str, Any]], base: dict[str, list[float]]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each job's verdict against its history, and one plain line per flagged job."""
    verdicts = {name: judge(now, base.get(name, [])) for name, now in sorted(timings(jobs).items())}
    flags = [
        f"{clean(name)}: {_s(v['seconds'])} {'on the clock' if name == RUN_ROW else 'of work'} against a median of"
        f" {_s(v['median'])} and a p90 of"
        f" {_s(v['p90'])} in the {v['runs']} green runs on main before it."
        for name, v in verdicts.items()
        if v["flagged"]
    ]
    return verdicts, flags


def summary(run_url: str, verdicts: dict[str, dict[str, Any]], flags: list[str], unread: int) -> str:
    lines = [
        "## CI time",
        "",
        f"Main's newest green CI run ({run_url}) against the {BASELINE_RUNS} green runs before it."
        f" A job is a regression when its work time (its steps without setup and install) is over"
        f" {BASELINE_P90_FACTOR:g} x the p90 and over the median + {BASELINE_MIN_EXTRA_S:.0f} s.",
        "",
        "| Job | This run | Median | p90 | Runs | Verdict |",
        "|---|---|---|---|---|---|",
    ]
    for name, v in verdicts.items():
        if v["flagged"]:
            verdict = "**regression**"
        elif "median" not in v:
            verdict = f"no history yet (under {BASELINE_MIN_RUNS} runs)"
        else:
            verdict = "ok"
        lines.append(
            f"| {clean(name)} | {_s(v['seconds'])} | {_s(v.get('median'))} | {_s(v.get('p90'))} | {v['runs']} |"
            f" {verdict} |"
        )
    if unread:
        lines += ["", f"{unread} of the earlier runs could not be read and were left out of the history."]
    lines += ["", "Flags:" if flags else "Nothing flagged.", *(f"- {f}" for f in flags)]
    return "\n".join(lines) + "\n"


def issue_body(summary_text: str) -> str:
    return (
        "The nightly CI time run (scripts/ci_time.py, .github/workflows/ci-time.yml) flagged this:\n\n"
        f"{summary_text}\n"
        "Find what made these jobs slower and fix it; close this issue when the times are back. Time never fails"
        " a CI run: this issue is how a regression gets fixed. The history is the last"
        f" {BASELINE_RUNS} green runs, so a regression left alone becomes the baseline after that many and stops"
        " being flagged: that is not a fix.\n\n"
        "---\n_Opened by the nightly CI time run._"
    )


def sync_issue(get: GetJson, send: SendJson, repo: str, run_url: str, summary_text: str) -> str:
    """Comment on the open ISSUE_TITLE issue with this run's numbers, or open one; once per judged run."""
    body = issue_body(summary_text)
    query = urllib.parse.urlencode({"labels": LABEL, "state": "open", "per_page": 100})
    open_ = [
        i
        for i in (get(f"/repos/{repo}/issues?{query}") or [])
        if "pull_request" not in i and i.get("title") == ISSUE_TITLE
    ]
    if not open_:
        made = send(
            "POST",
            f"/repos/{repo}/issues",
            {"title": ISSUE_TITLE, "body": body, "labels": [LABEL, *TRIAGE_LABELS]},
        )
        return f"opened #{(made or {}).get('number', '?')}"
    issue = min(open_, key=lambda i: int(i["number"]))
    number = int(issue["number"])
    said = [str(issue.get("body") or "")]
    said += [
        str(c.get("body") or "") for c in (get(f"/repos/{repo}/issues/{number}/comments?per_page=100") or [])
    ]
    if any(run_url in text for text in said):
        return f"#{number} already has this run"
    send("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})
    return f"commented on #{number}"


def nightly(repo: str, get: GetJson, send: SendJson | None, env: dict[str, str]) -> int:
    """Judge main's newest green CI run. Exits 0 whatever it flags; an error propagates and fails the run."""
    runs = green_runs(repo, get)
    if not runs:
        raise RuntimeError(f"no green {WORKFLOW_FILE} run on main to judge: the check can't work")
    newest = runs[0]
    run_url = str(newest.get("html_url") or f"run {newest['id']}")
    jobs = get_jobs(repo, int(newest["id"]), get)
    base, unread = history(repo, runs[1:], get)
    verdicts, flags = findings(jobs, base)
    out = summary(run_url, verdicts, flags, unread)
    print(out)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(out)
    for line in flags:
        print(f"::warning title=CI time::{line.replace('%', '%25')}")
    if flags and send is not None:
        print(sync_issue(get, send, repo, run_url, out))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("nightly")
    n.add_argument("--repo", required=True)
    n.add_argument("--dry-run", action="store_true", help="report only; open or comment on no issue")
    a = ap.parse_args(argv)
    if not REPO.fullmatch(a.repo):
        ap.error(f"not a repository name: {a.repo!r}")
    token = os.environ.get("GITHUB_TOKEN", "")
    send = None if a.dry_run else _github_api.send_json(token)
    return nightly(a.repo, _github_api.get_json(token), send, dict(os.environ))


if __name__ == "__main__":
    sys.exit(main())
