"""The nightly live publisher checks (.github/workflows/live-checks.yml): run them, retry once, keep one issue.

Usage:
  python scripts/live_checks_nightly.py run [--summary FILE] [--github-output FILE] [--report FILE]
  python scripts/live_checks_nightly.py issue --repo OWNER/NAME --run-url URL --sha SHA --job-result RESULT

run: every `network` test under tests/ (what `make test-network` runs), in a child pytest that records each
failed check's test id and the one-line message pytest gives for it. A failed check is run once more, and only
once, after a wait of `retry_wait_s` seconds from control_plane/live_checks.yaml (hard rule 16: the run
refuses, and runs no check, when that value is missing or not a positive number), so a publisher's rate limit can
reset before the retry; one that passes then is listed as "passed on retry" (network flakiness) and does not fail the run. A module
that cannot be collected is a failed check too, and the others still run. A skipped check counts as passed, and
the report says how many skipped. A check of a host that refused one of our jobs isn't run while that host is left
alone (the workflow hands the fetchers the record): it is listed as not run, neither passed nor failed, and an open
tracking issue isn't closed by a run that has one. HDR_LAKE points at a new, empty temporary directory; the run fails if the checks
wrote anything there, or added, removed or rewrote any file in the checkout, ignored files included (every file's
size and modification time, before and after), since live checks fetch at test time and write nothing (hard rule
5). Writes elsewhere ($TMPDIR, ~/.cache) are not checked. The report (counts, failed ids and messages, the ids
that passed on retry) goes to the job summary and, as one line of JSON, to the step output `report`. Exit 1 when
any check failed.

issue: one tracking issue, found among the open issues github-actions opened by its label `live-checks-failing`
and the marker ISSUE_MARK that only this script writes in the body (a title or a label alone never identifies
it). When the live job failed, or ended without a report, the issue is opened, or its body is replaced with this
run's failures and a comment links the run; any second open tracking issue is closed as a duplicate. A cancelled
job counts as a failure, since GitHub may report a timeout as a cancel too. When the job passed, every such issue
is closed with a comment linking the green run; a passed job whose report was lost leaves the issue alone. Test ids
and pytest's one-line messages only, never a whole response body: each message is cut to one line of at most
MESSAGE_MAX characters and shown as code, so it cannot mention anyone or render as markup, though an assertion
message can quote that much of a value the publisher sent.

Restricted licences (hard rule 10): `run` keeps a failed check's message in the report only when the check's module
names catalogued datasets (as quoted ids) and every one of them has a licence that allows redistribution, read from
the catalog through registry.load_registry. Any other check, one naming a restricted dataset (WHO GHO), one naming
no catalogued dataset, or any check when the catalog cannot be read, is reported by its test id with a line saying
its details stay private; pytest's own output in the job log still has the full message. The run's own failures
(RUN_ID, WRITES_ID) are this script's words and are kept.

The token is the run's own GITHUB_TOKEN (scripts/_github_api.py: https only, never sent on a redirect).
Standard library only, apart from pytest in the child run, and PyYAML and the project's registry in `run` (the
live job, which installs the project); `issue` runs on a runner's own python3.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# A sibling script: Python puts this script's own directory (scripts/) first on sys.path.
import _github_api

ROOT = Path(__file__).resolve().parents[1]
TESTS = "tests"
MARKER = "network"
LABEL = "live-checks-failing"
# A workflow's GITHUB_TOKEN issue starts no issue-triage.yml run (#343), so the issue carries its triage labels itself.
TRIAGE_LABELS = ("type: data", "area: data", "priority: p2")
LABEL_COLOR = "b60205"
TITLE = "Live publisher checks failing"
# How the fetchers word a host they leave alone after a refusal (fetch.STOPPED).
LEFT_ALONE = "Left alone after a refusal"
# Written in every tracking issue's body by this script only; a label alone can be added to any issue.
ISSUE_MARK = "<!-- live-checks-nightly -->"
# Control-plane config (hard rule 16): the wait before the one retry is read from here, never written in code.
LIVE_CHECKS_CONFIG = Path("control_plane") / "live_checks.yaml"
RETRY_WAIT_KEY = "retry_wait_s"
BOT = "github-actions[bot]"
MESSAGE_MAX = 200
MAX_LISTED = 50
PER_PAGE = 100
SHA = re.compile(r"^[0-9a-f]{40}$")
REPO = re.compile(r"^(?!\.\.?/)[A-Za-z0-9_.-]+/(?!\.\.?$)[A-Za-z0-9_.-]+$")
RUN_URL = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+$")
JOB_RESULTS = ("success", "failure", "cancelled", "skipped")
# Ids for failures that are not one test: the run itself, and the write check.
RUN_ID = "(pytest run)"
WRITES_ID = "(writes check)"
EXIT_MEANING = {
    2: "pytest was interrupted",
    3: "pytest hit an internal error",
    4: "pytest was called wrongly",
    5: "no live check was collected",
}


def one_line(text: object, limit: int = MESSAGE_MAX) -> str:
    """One line, no control characters or backticks, at most `limit` characters."""
    flat = " ".join(re.sub(r"[\x00-\x1f\x7f`]", " ", str(text)).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


# the child pytest ------------------------------------------------------------------------------------------------


def crash_message(report: Any) -> str:
    """pytest's one-line reason for a failure: the crash line, else the last line of the report."""
    longrepr = getattr(report, "longrepr", None)
    crash = getattr(longrepr, "reprcrash", None)
    if crash is not None and getattr(crash, "message", ""):
        return one_line(str(crash.message).strip().splitlines()[0])
    lines = [ln.strip() for ln in str(longrepr or "").splitlines() if ln.strip()]
    return one_line(lines[-1].removeprefix("E").strip() if lines else "failed with no message")


class Recorder:
    """A pytest plugin: how many checks were collected, and each failure's id and one-line message."""

    def __init__(self) -> None:
        self.collected = 0
        self.failed: dict[str, str] = {}
        self.skipped: set[str] = set()

    def pytest_collection_finish(self, session: Any) -> None:
        self.collected = len(session.items)

    def pytest_collectreport(self, report: Any) -> None:
        if report.failed:
            self.failed.setdefault(report.nodeid or RUN_ID, crash_message(report))

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.failed:
            self.failed.setdefault(report.nodeid, crash_message(report))
        elif report.skipped:
            self.skipped.add(report.nodeid)


def child(results: Path, args: list[str]) -> int:
    """Run pytest in this process with the recorder, and write what it saw to `results`."""
    import pytest

    rec = Recorder()
    code = int(pytest.main(args, plugins=[rec]))
    data = {"exit": code, "collected": rec.collected, "failed": rec.failed, "skipped": len(rec.skipped)}
    results.write_text(json.dumps(data), "utf-8")
    return code


# run -------------------------------------------------------------------------------------------------------------


@dataclass
class Attempt:
    exit: int
    collected: int
    failed: dict[str, str]
    skipped: int = 0


@dataclass
class Report:
    collected: int = 0
    failed: dict[str, str] = field(default_factory=dict)
    passed_on_retry: list[str] = field(default_factory=list)
    skipped: int = 0
    left_alone: list[str] = field(default_factory=list)  # not run: their host is left alone after a refusal

    def as_json(self) -> dict[str, Any]:
        failed = sorted(self.failed.items())
        return {
            "collected": self.collected,
            "skipped": self.skipped,
            "failed": [{"id": one_line(i, 300), "message": one_line(m)} for i, m in failed[:MAX_LISTED]],
            "failed_total": len(failed),
            "passed_on_retry": [one_line(i, 300) for i in sorted(self.passed_on_retry)[:MAX_LISTED]],
            "left_alone": [one_line(i, 300) for i in sorted(self.left_alone)[:MAX_LISTED]],
        }


def attempt(root: Path, lake: Path, tmp: Path, name: str, selection: list[str]) -> Attempt:
    """One child pytest over `selection` (paths or test ids), with the `network` marker only."""
    results = tmp / f"{name}.json"
    # Hypothesis keeps its example database and constants cache in .hypothesis/ in the working directory, even when
    # only the network checks run (it is imported with the test modules), so the child keeps it in tmp (#693).
    env = {
        **os.environ,
        "HDR_LAKE": str(lake),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HYPOTHESIS_STORAGE_DIRECTORY": str(tmp / "hypothesis"),
    }
    args = [
        "-m",
        MARKER,
        "-q",
        "-p",
        "no:cacheprovider",
        "--continue-on-collection-errors",
        *selection,
    ]
    cmd = [sys.executable, str(Path(__file__).resolve()), "child", "--results", str(results), "--", *args]
    # Capture child pytest output so restricted-licence assertion text never reaches the public Actions job log.
    done = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, check=False)
    try:
        data = json.loads(results.read_text("utf-8"))
        return Attempt(
            int(data["exit"]),
            int(data["collected"]),
            {str(k): str(v) for k, v in data["failed"].items()},
            int(data.get("skipped", 0)),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return Attempt(
            done.returncode, 0, {RUN_ID: f"pytest ended with exit code {done.returncode} and no results"}
        )


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    """Every file under `root` but .git, ignored ones included: its size and modification time."""
    state: dict[str, tuple[int, int]] = {}
    for top, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not (Path(top) == root and d == ".git")]
        for name in files:
            path = Path(top) / name
            try:
                st = path.lstat()
            except OSError:
                continue
            state[path.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    return state


def _tree_changes(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    """Files added, removed or rewritten between two `_tree` snapshots."""
    added = [f"added {p}" for p in after.keys() - before.keys()]
    removed = [f"removed {p}" for p in before.keys() - after.keys()]
    rewritten = [f"rewrote {p}" for p in before.keys() & after.keys() if before[p] != after[p]]
    return sorted(added + removed + rewritten, key=lambda c: c.split(" ", 1)[1])


def _run_failure(a: Attempt) -> str | None:
    """Why a whole attempt failed beyond its named checks, or None."""
    if a.exit in EXIT_MEANING:
        return f"{EXIT_MEANING[a.exit]} (pytest exit code {a.exit})"
    if a.exit == 1 and not a.failed:
        return "pytest reported a failure but named no check"
    if a.exit not in (0, 1):
        return f"pytest ended with exit code {a.exit}"
    return None


class ConfigError(ValueError):
    """The control-plane config this script reads is missing a value or holds a wrong one."""


MAX_RETRY_WAIT_S = 600.0


def retry_wait(root: Path = ROOT) -> float:
    """Seconds to wait before the one retry: retry_wait_s in control_plane/live_checks.yaml, a positive number.

    Fails closed: a missing file, section or key, or a value outside (0, MAX_RETRY_WAIT_S], raises ConfigError."""
    import math

    import yaml  # the live job installs the project; the issue job never calls this

    where = f"{RETRY_WAIT_KEY} in {LIVE_CHECKS_CONFIG.as_posix()}"
    fix = (
        f"Set {where} to the seconds to wait before retrying a failed check (a positive number up to "
        f"{int(MAX_RETRY_WAIT_S)}), in a pull request that changes nothing else (hard rule 16)."
    )
    try:
        data: Any = yaml.safe_load((root / LIVE_CHECKS_CONFIG).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(
            f"The live checks could not read {LIVE_CHECKS_CONFIG.as_posix()} ({type(e).__name__}). {fix}"
        ) from None
    if not isinstance(data, dict) or RETRY_WAIT_KEY not in data:
        raise ConfigError(f"The live checks' retry wait is not set: {where} is missing. {fix}")
    data = data[RETRY_WAIT_KEY]
    if (
        isinstance(data, bool)
        or not isinstance(data, (int, float))
        or not math.isfinite(data)
        or not 0 < data <= MAX_RETRY_WAIT_S
    ):
        raise ConfigError(
            f"The live checks' retry wait is not a positive number of seconds: {where} is {data!r}. {fix}"
        )
    return float(data)


# A quoted name in a check's module; those that are catalogued dataset ids are the datasets the check reads.
QUOTED_ID = re.compile(r"""["']([A-Za-z0-9_]+)["']""")


def catalog_licences(root: Path = ROOT) -> dict[str, bool] | None:
    """Each catalogued dataset id and whether its licence allows redistribution; None when the catalog can't be read."""
    try:
        from health_data_registry.registry import load_registry

        reg = load_registry(root)
        return {k: bool(ds.entry.licence.redistribution) for k, ds in reg.datasets.items()}
    except Exception:  # unreadable catalog: every message is withheld (private_reason)
        return None


def private_reason(root: Path, test_id: str, licences: Mapping[str, bool] | None) -> str | None:
    """Why a failed check's message stays out of the report (hard rule 10), or None when it may be shown."""
    if test_id in (RUN_ID, WRITES_ID):
        return None
    tail = "so its details are not quoted in the report or public job log"
    if licences is None:
        return f"the catalog could not be read to find this check's licence, {tail}"
    module = (root / test_id.split("::", 1)[0]).resolve()
    try:
        text = module.read_text("utf-8") if module.is_relative_to(root.resolve()) else ""
    except (OSError, UnicodeDecodeError):
        text = ""
    named = sorted(set(QUOTED_ID.findall(text)) & licences.keys())
    if not named:
        return f"this check names no catalogued dataset, so its licence is unknown, {tail}"
    restricted = [n for n in named if not licences[n]]
    if restricted:
        return f"the licence of {', '.join(restricted)} does not allow its data to be published (hard rule 10), {tail}"
    return None


def _resolve_wait(root: Path, wait_s: float | None) -> float | Report:
    if wait_s is not None:
        return wait_s
    try:
        return retry_wait(root)
    except ConfigError as e:
        return Report(failed={RUN_ID: str(e)})


def _retry_failed(
    root: Path,
    lake: Path,
    tmp: Path,
    failed: dict[str, str],
    wait_s: float,
    sleep: Callable[[float], None],
    report: Report,
) -> None:
    # The one retry, of the failed checks only, after the configured wait (a rate limit may reset by then).
    sleep(wait_s)
    second = attempt(root, lake, tmp, "retry", sorted(failed))
    again = second.failed.get(RUN_ID) or _run_failure(second)
    for test_id, message in failed.items():
        if again or test_id in second.failed:
            report.failed[test_id] = second.failed.get(test_id, message)
        else:
            report.passed_on_retry.append(test_id)
    # A module that failed to collect the first time runs its checks now: their failures count too.
    for test_id, message in second.failed.items():
        if test_id not in failed and test_id != RUN_ID:
            report.failed[test_id] = message
    if again:
        report.failed.setdefault(RUN_ID, f"the retry: {again}")


def _redact_private_failures(
    root: Path, report: Report, catalog: Callable[[Path], Mapping[str, bool] | None] | None
) -> None:
    if not (set(report.failed) - {RUN_ID, WRITES_ID}):
        return
    licences = (catalog or catalog_licences)(root)
    for test_id in list(report.failed):
        why = private_reason(root, test_id, licences)
        if why:
            report.failed[test_id] = why


def run_checks(
    root: Path = ROOT,
    tests: str = TESTS,
    *,
    wait_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    catalog: Callable[[Path], Mapping[str, bool] | None] | None = None,
) -> Report:
    """Run the live checks, retry each failed one once after `wait_s` seconds, and check nothing was written.

    `wait_s` unset reads retry_wait(root); when that config is missing or wrong, no check runs and the run fails.
    `catalog` (default catalog_licences) gives each dataset's licence, read only when a check failed: a check's
    message stays out of the report unless private_reason allows it."""
    resolved = _resolve_wait(root, wait_s)
    if isinstance(resolved, Report):
        return resolved
    wait_s = resolved
    before = _tree(root)
    with tempfile.TemporaryDirectory(prefix="live-checks-") as tmp_name:
        tmp = Path(tmp_name)
        lake = tmp / "lake"
        lake.mkdir()
        first = attempt(root, lake, tmp, "first", [tests])
        report = Report(collected=first.collected, skipped=first.skipped)
        why = first.failed.get(RUN_ID) or _run_failure(first)
        if why:
            report.failed[RUN_ID] = why
        report.left_alone = [i for i, m in first.failed.items() if i != RUN_ID and LEFT_ALONE in m]
        failed = {i: m for i, m in first.failed.items() if i != RUN_ID and i not in report.left_alone}
        if failed:
            _retry_failed(root, lake, tmp, failed, wait_s, sleep, report)
        written = sorted(str(p.relative_to(lake)) for p in lake.rglob("*"))
    changed = _tree_changes(before, _tree(root))
    if written or changed:
        listed = [f"lake: {p}" for p in written[:5]] + [f"checkout: {c}" for c in changed[:5]]
        report.failed[WRITES_ID] = "the live checks wrote files, which they must never do: " + "; ".join(
            listed
        )
    _redact_private_failures(root, report, catalog)
    return report


def summary(report: Report) -> str:
    data = report.as_json()
    lines = [
        "## Live publisher checks",
        "",
        f"{data['collected']} live checks collected; {data['skipped']} skipped (counted as passed);"
        f" {data['failed_total']} failures. Each failed check is retried once, at most, after a wait, so a passing retry"
        " (network flakiness) does not fail the run.",
        "",
    ]
    if data["failed"]:
        lines += ["**Failed** (after one retry):", ""]
        lines += [f"- `{f['id']}`: `{f['message']}`" for f in data["failed"]]
        lines.append("")
    if data["passed_on_retry"]:
        lines += ["**Passed on retry** (failed once, then passed):", ""]
        lines += [f"- `{i}`" for i in data["passed_on_retry"]]
        lines.append("")
    if data["left_alone"]:
        lines += ["**Not run** (a publisher is left alone after a refusal; neither passed nor failed):", ""]
        lines += [f"- `{i}`" for i in data["left_alone"]]
        lines.append("")
    if not data["failed"] and not data["passed_on_retry"] and not data["left_alone"]:
        lines += ["Every live check passed on the first try.", ""]
    return "\n".join(lines)


# issue -----------------------------------------------------------------------------------------------------------


def parse_report(raw: str) -> dict[str, Any] | None:
    """The live job's report, cleaned again here (it reached this job as a step output), or None."""
    try:
        data = json.loads(raw)
        failed = [
            {"id": one_line(f["id"], 300), "message": one_line(f["message"])}
            for f in data["failed"][:MAX_LISTED]
        ]
        return {
            "collected": int(data["collected"]),
            "skipped": int(data.get("skipped", 0)),
            "failed": failed,
            "failed_total": max(int(data["failed_total"]), len(failed)),
            "passed_on_retry": [one_line(i, 300) for i in data["passed_on_retry"][:MAX_LISTED]],
            "left_alone": [one_line(i, 300) for i in data.get("left_alone", [])[:MAX_LISTED]],
        }
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def issue_body(report: dict[str, Any] | None, job_result: str, run_url: str, sha: str) -> str:
    if report is None or (not report["failed"] and job_result != "success"):
        listed = (
            f"The live job ended '{job_result}' before it reported which checks failed (a timeout, a cancelled run"
            " or a broken install). Read the run log."
        )
    else:
        rows = "\n".join(f"- `{f['id']}`: `{f['message']}`" for f in report["failed"])
        more = report["failed_total"] - len(report["failed"])
        listed = (
            f"{report['failed_total']} failures after one retry, among {report['collected']} checks collected"
            f" ({report['skipped']} skipped, counted as passed). A module that could not be collected, the run"
            f" itself and the writes check each count as one failure too:\n\n{rows}"
        )
        if more > 0:
            listed += f"\n- and {more} more: see the run"
        if report["passed_on_retry"]:
            flaky = ", ".join(f"`{i}`" for i in report["passed_on_retry"])
            listed += f"\n\nPassed on retry (not counted as failed): {flaky}"
    return (
        f"The nightly live publisher checks failed on {sha[:12]}: {run_url}\n\n"
        f"{listed}\n\n"
        "A publisher may have renamed a field, added a code or moved a file. Reproduce with `make test-network`,"
        " then update the adapter, catalog entry or contract in a pull request. This issue closes itself on the"
        " next green run.\n\n"
        f"---\n_Opened by the nightly live checks (.github/workflows/live-checks.yml), label `{LABEL}`._\n"
        f"{ISSUE_MARK}"
    )


def tracking_issues(get: _github_api.GetJson, repo: str) -> list[dict[str, Any]]:
    """Open issues github-actions opened with this workflow's label and marker; oldest first."""
    query = urllib.parse.urlencode(
        {
            "labels": LABEL,
            "state": "open",
            "creator": BOT,
            "per_page": PER_PAGE,
            "sort": "created",
            "direction": "asc",
        }
    )
    found = get(f"/repos/{repo}/issues?{query}") or []
    return [
        i
        for i in found
        if "pull_request" not in i
        and (i.get("user") or {}).get("login") == BOT
        and LABEL in {str((label or {}).get("name")) for label in i.get("labels") or []}
        and ISSUE_MARK in str(i.get("body") or "")
    ]


def ensure_label(send: _github_api.SendJson, repo: str) -> None:
    body = {
        "name": LABEL,
        "color": LABEL_COLOR,
        "description": "The nightly live publisher checks are failing",
    }
    try:
        send("POST", f"/repos/{repo}/labels", body)
    except urllib.error.HTTPError as e:
        if e.code != 422:  # 422: the label exists already
            raise


def sync_issue(
    get: _github_api.GetJson,
    send: _github_api.SendJson,
    repo: str,
    job_result: str,
    report: dict[str, Any] | None,
    run_url: str,
    sha: str,
) -> list[str]:
    """Open, update or close the tracking issue; one line per action."""
    if job_result == "skipped":
        return ["The live job was skipped: no issue changed."]
    if job_result == "success" and report is None:
        # The job passes only when no check failed, so this is a lost report, not a failure.
        return ["::warning::The live job passed but its report was lost: no issue changed."]
    issues = tracking_issues(get, repo)
    green = job_result == "success" and report is not None and not report["failed"]
    if green and report is not None and report.get("left_alone"):
        return [f"{len(report['left_alone'])} live checks were not run, so no issue changed."]
    if green:
        done = []
        for i in issues:
            number = int(i["number"])
            send(
                "POST",
                f"/repos/{repo}/issues/{number}/comments",
                {"body": f"Green again: {run_url}. Closing."},
            )
            send("PATCH", f"/repos/{repo}/issues/{number}", {"state": "closed", "state_reason": "completed"})
            done.append(f"closed #{number}")
        return done or ["Every live check passed; no tracking issue was open."]
    body = issue_body(report, job_result, run_url, sha)
    if issues:
        number = int(issues[0]["number"])
        send("PATCH", f"/repos/{repo}/issues/{number}", {"body": body})
        send("POST", f"/repos/{repo}/issues/{number}/comments", {"body": f"Failed again: {run_url}"})
        done = [f"updated #{number}"]
        for extra in issues[1:]:
            dup = int(extra["number"])
            send(
                "POST", f"/repos/{repo}/issues/{dup}/comments", {"body": f"Duplicate of #{number}. Closing."}
            )
            send("PATCH", f"/repos/{repo}/issues/{dup}", {"state": "closed", "state_reason": "not_planned"})
            done.append(f"closed #{dup} as a duplicate of #{number}")
        return done
    ensure_label(send, repo)
    made = send(
        "POST", f"/repos/{repo}/issues", {"title": TITLE, "body": body, "labels": [LABEL, *TRIAGE_LABELS]}
    )
    return [f"opened #{(made or {}).get('number', '?')}"]


# main ------------------------------------------------------------------------------------------------------------


def main(
    argv: list[str] | None = None,
    get: _github_api.GetJson | None = None,
    send: _github_api.SendJson | None = None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["child"]:
        if len(argv) < 4 or argv[1] != "--results" or argv[3] != "--":
            print("usage: live_checks_nightly.py child --results FILE -- PYTEST_ARGS", file=sys.stderr)
            return 4
        return child(Path(argv[2]), argv[4:])
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--summary", type=Path, help="append the Markdown summary here ($GITHUB_STEP_SUMMARY)")
    r.add_argument("--github-output", type=Path, help="append report=<json> here ($GITHUB_OUTPUT)")
    r.add_argument("--report", type=Path, help="also write the report JSON here")
    i = sub.add_parser("issue")
    i.add_argument("--repo", required=True)
    i.add_argument("--run-url", required=True)
    i.add_argument("--sha", required=True)
    i.add_argument("--job-result", required=True, choices=JOB_RESULTS)
    i.add_argument("--report-env", default="LIVE_REPORT", help="the environment variable holding the report")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        report = run_checks()
        line = json.dumps(report.as_json(), separators=(",", ":"))
        text = summary(report)
        print(text)
        if a.summary:
            with a.summary.open("a", encoding="utf-8") as f:
                f.write(text + "\n")
        if a.github_output:
            with a.github_output.open("a", encoding="utf-8") as f:
                f.write(f"report={line}\n")
        if a.report:
            a.report.write_text(line + "\n", encoding="utf-8")
        return 1 if report.failed else 0
    if not REPO.fullmatch(a.repo) or not RUN_URL.fullmatch(a.run_url) or not SHA.fullmatch(a.sha):
        ap.error("--repo must be OWNER/NAME, --run-url an Actions run URL and --sha a full commit SHA")
    try:
        if get is None or send is None:
            token = os.environ.get("GITHUB_TOKEN", "")
            if not token:
                raise ValueError("GITHUB_TOKEN is not set")
            get, send = _github_api.get_json(token), _github_api.send_json(token)
        report_data = parse_report(os.environ.get(a.report_env, ""))
        print("\n".join(sync_issue(get, send, a.repo, a.job_result, report_data, a.run_url, a.sha)))
        return 0
    except Exception as e:  # fail in plain words, never a traceback
        print(f"::error::The tracking issue could not be updated ({type(e).__name__}: {one_line(e)}).")
        return 1


if __name__ == "__main__":
    sys.exit(main())
