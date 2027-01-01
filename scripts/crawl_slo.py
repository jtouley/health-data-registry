"""The scheduled crawls' second pass, and the weekly report on them (.github/workflows/crawl-report.yml).

    uv run python scripts/crawl_slo.py retry --repo OWNER/NAME
    uv run python scripts/crawl_slo.py report --repo OWNER/NAME [--out report.md]

retry: reruns only the failed jobs of a crawl's recent failed run, scheduled or manual, unless a later run has since
passed them; a run of chosen years is left out, and so is a run a publisher refused (REFUSED_TITLE). The sources already pulled are kept from that run. Run hourly, it goes by when each run ended, because
GitHub starts scheduled runs hours late. It leaves a crawl alone while a run of it is under way or waiting (GitHub
would drop the waiting one), and never restarts a run someone cancelled. A daily crawl resumes by itself.

report: which scheduled sources were pulled on time, and why each of the others was not. It reads the workflows' own
runs on main and the catalog, so nothing has to be recorded by a crawl, and a crawl that never started counts as
missed. What is measured is in control_plane/crawl_slo.yaml:

- A source is ok when its pull job, and the job that keeps what was fetched, both passed in a scheduled or manual
  run since the workflow was last due, counting only due times at least the grace ago. Last week's pull is never
  this week's. A workflow with several schedules names the one that starts its window (`due`); where a job can pass
  without reading its source whole (`whole_only`, the private fills: it says so, PARTIAL_TITLE), only a whole read
  counts. A job that read nothing (NOTHING_TITLE) is no pull, and its reason is given only where no run that tried
  the source read part of it or failed. Their jobs that GitHub dropped before they finished are listed.
- Every other scheduled source is a miss, with the reason the job itself gave (its error annotations).
- The share of ok sources is met above the target. The error budget is the misses the target allows over the
  window's weekly reports; below 0 it is overspent.

A catalogued source no workflow pulls (one read live when asked) is listed apart, so it isn't mistaken for a pull.
"""

from __future__ import annotations

import argparse
import os
import re
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

# A sibling script: Python puts this script's own directory (scripts/) first on sys.path.
import _github_api
import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "control_plane" / "crawl_slo.yaml"
FLOWS = ROOT / ".github" / "workflows"
FAILED = ("failure", "timed_out")
OVERTIME = "exceeded the maximum execution time"  # GitHub's note on a job its time limit ended
NARROWED = " only)"  # how a run of chosen years ends its title (run-name in crawl-croi.yml and crawl-doi.yml)
Get = Callable[[str], Any]
GENERIC = re.compile(r"Process completed with exit code \d+\.?|The operation was canceled\.?")
REASON_CHARS = 300
# The job of a refresh that saves each source's own notes (source_notes.py), and the title of its annotations.
# The title of the annotation a job leaves when a publisher refused it (retries.REFUSED_TITLE).
REFUSED_TITLE = "Publisher refused"
# The title of the annotation of a job that passed without reading its source whole (ingest.PARTIAL_TITLE).
PARTIAL_TITLE = "Partial read"
# And of one that passed having read nothing (ingest.NOTHING_TITLE).
NOTHING_TITLE = "Nothing read"
NOTES_FLOW, NOTES_JOB, NOTES_TITLE = "refresh.yml", "Save the publishers' notes", "Publisher notes"


@dataclass(frozen=True)
class Pull:
    source: str
    workflow: str
    ok: bool
    reason: str = ""
    url: str = ""
    idle: bool = False  # the job passed having read nothing, so it says nothing either way


def reader(repo: str, token: str) -> Get:
    get = _github_api.retrying(_github_api.get_json(token))
    return cache(lambda path: get(f"/repos/{repo}/{path}"))


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def settings(path: Path, catalog: Path) -> dict[str, Any]:
    """The config, checked: a wrong value stops the run instead of giving a wrong report."""
    config: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    whole = {"window_weeks": 1, "grace_days": 0, "attempts": 1, "retry_days": 1}
    wrong = [f"{k} must be a whole number, {low} or more" for k, low in whole.items()
             if type(config[k]) is not int or config[k] < low]  # fmt: skip
    if type(config["target"]) is not float or not 0 < config["target"] < 1:
        wrong.append("target must be a share between 0 and 1, such as 0.99")
    waits = config["retry_after_hours"]
    if not isinstance(waits, list) or not all(type(w) is int and w >= 0 for w in waits):
        wrong.append("retry_after_hours must be a list of whole hours")
    elif len(waits) + 1 != config["attempts"]:
        wrong.append("retry_after_hours needs one wait before each attempt after the first")
    wrong += [f"{name}: sources must be public, catalog fields with their values, or catalog ids"
              for name, rule in config["workflows"].items() if not pulled(rule, catalog)]  # fmt: skip
    wrong += [f"{w}: no such workflow" for w in (*config["workflows"], *config["checks"])
              if not (FLOWS / w).is_file()]  # fmt: skip
    wrong += [f"{name}: due must be one of the workflow's own schedules" for name, rule in config["workflows"].items()
              if "due" in rule and (FLOWS / name).is_file()
              and rule["due"].split() not in crons(name)]  # fmt: skip
    if wrong:
        raise ValueError(f"{path.name}: " + "; ".join(wrong))
    return config


def crons(workflow: str) -> list[list[str]]:
    """The workflow's own schedules, each split into its five fields."""
    flow = yaml.safe_load((FLOWS / workflow).read_text(encoding="utf-8"))
    on = flow.get("on", flow.get(True))  # YAML 1.1 reads the key `on` as true
    return [s["cron"].split() for s in on["schedule"]]


def daily(workflow: str) -> bool:
    return any(dom == dow == "*" for _, _, dom, _, dow in crons(workflow))


def last_due(workflow: str, at: datetime, due: str | None = None) -> datetime:
    """The newest time at or before `at` that the workflow was scheduled for. Reads the plain schedules the crawls
    use (one minute, listed hours, any day or one day of the week or month); int() refuses any other."""
    slots = []
    for minute, hours, dom, month, dow in [due.split()] if due else crons(workflow):
        if month != "*":
            raise ValueError(f"{workflow}: a schedule by month isn't read")
        for back in range(32):
            day = at - timedelta(days=back)
            if (dom != "*" and day.day != int(dom)) or (dow != "*" and day.isoweekday() % 7 != int(dow) % 7):
                continue
            slots += [day.replace(hour=int(h), minute=int(minute), second=0, microsecond=0)
                      for h in hours.split(",")]  # fmt: skip
    return max(s for s in slots if s <= at)


def runs(get: Get, workflow: str, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """The workflow's runs on main created in the interval, newest first."""
    query = urlencode({"branch": "main", "per_page": 100,
                       "created": f"{since:%Y-%m-%dT%H:%M:%SZ}..{until:%Y-%m-%dT%H:%M:%SZ}"})  # fmt: skip
    found: list[dict[str, Any]] = get(f"actions/workflows/{workflow}/runs?{query}")["workflow_runs"]
    return sorted(found, key=lambda r: _time(r["created_at"]), reverse=True)


def jobs(get: Get, run: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The run's jobs by name. A job of a called workflow is shown as "caller / called (<source>)" and is kept as
    "called <source>", so "Fetch <source>" is found whether or not the run called a workflow for it."""
    found = _github_api.pages(get, f"actions/runs/{run['id']}/jobs", "jobs")
    return {re.sub(r"^.* / (.+) \((\w+)\)$", r"\1 \2", j["name"]): j for j in found}


def why(get: Get, job: Mapping[str, Any]) -> str:
    """The reason a job gave for not passing, in its own words: its first error annotation, else the failed step."""
    notes = get(f"check-runs/{job['id']}/annotations")
    said = [n["message"] for n in notes if n["annotation_level"] == "failure"]
    if real := [m for m in said if not GENERIC.fullmatch(m.strip())]:
        text = " ".join(real[0].split())
        return text if len(text) <= REASON_CHARS else text[:REASON_CHARS].rstrip() + "…"
    failed = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
    return f'the step "{failed[0]}" failed' if failed else f"the job ended as {job['conclusion']}"


def whole(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Without the runs of chosen years, which say nothing about what was due."""
    return [r for r in found if not r["display_title"].endswith(NARROWED)]


def finished(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in found if r["status"] == "completed"]


def noted(get: Get, job: Mapping[str, Any], title: str) -> str | None:
    """What a job that passed said under this title, or None."""
    notes = get(f"check-runs/{job['id']}/annotations")
    return next((n["message"] for n in notes if n.get("title") == title), None)


def _passed(
    get: Get,
    workflow: str,
    rule: Mapping[str, Any],
    source: str,
    run: Mapping[str, Any],
    job: Mapping[str, Any],
) -> Pull:
    """A run whose jobs passed: a pull, unless the workflow counts whole reads only and the job said it read part,
    or nothing."""
    url = run["html_url"]
    if rule.get("whole_only"):
        if (said := noted(get, job, PARTIAL_TITLE)) is not None:
            return Pull(source, workflow, False, said, url)
        if (said := noted(get, job, NOTHING_TITLE)) is not None:
            return Pull(source, workflow, False, said, url, idle=True)
    return Pull(source, workflow, True, "", url)


def _missed(get: Get, workflow: str, source: str, run: Mapping[str, Any], bad: str) -> Pull:
    """A run one of whose jobs didn't pass, with the reason."""
    job = jobs(get, run).get(bad)
    if job is None:
        reason = f'the run had no job "{bad}"'
    elif job["conclusion"] == "skipped":
        reason = f'"{bad}" was skipped, because an earlier job failed'
    else:
        reason = why(get, job)
    return Pull(source, workflow, False, reason, run["html_url"])


def pull(get: Get, workflow: str, rule: Mapping[str, Any], source: str, found: list[dict[str, Any]]) -> Pull:
    """Whether one source was pulled in any of the runs, and if not, why the newest run that tried it didn't."""
    if not found:
        return Pull(source, workflow, False, "the workflow did not run in this interval")
    if not finished(found):
        return Pull(source, workflow, False, "its run had not finished", found[0]["html_url"])
    named = [rule["job"].format(source=source.removesuffix(rule.get("trim", "")))]
    named += [rule["also"]] if "also" in rule else []
    misses = []
    short: list[Pull] = []  # runs that passed and were no pull, newest first
    for run in finished(found):
        done = jobs(get, run)
        bad = next((n for n in named if done.get(n, {}).get("conclusion") != "success"), None)
        if bad is None:
            passed = _passed(get, workflow, rule, source, run, done[named[0]])
            if passed.ok:
                return passed
            short.append(passed)
            continue
        misses.append((run, bad))
    if part := next((p for p in short if not p.idle), None):
        return part
    # A run that asked for other sources has no job for this one, so it says nothing about why it was missed.
    tried = [(r, b) for r, b in misses if named[0] in jobs(get, r)]
    if short and not tried:
        return short[0]
    return _missed(get, workflow, source, *(tried or misses)[0])


def failed_jobs(get: Get, run: Mapping[str, Any]) -> set[str]:
    """The jobs of a run that failed or ran out of time. GitHub ends a job at its time limit as cancelled, and only
    its annotation tells it from one a person stopped, which is never started again."""
    bad = set()
    for name, job in jobs(get, run).items():
        if job["conclusion"] == "cancelled":
            notes = get(f"check-runs/{job['id']}/annotations")
            if any(OVERTIME in n["message"] for n in notes):
                bad.add(name)
        elif job["conclusion"] in FAILED and run["conclusion"] != "cancelled":
            bad.add(name)
    return bad


def unpassed(get: Get, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The failed runs with a failed job that no later run has passed, newest first."""
    passed: set[str] = set()
    out = []
    for run in found:
        if run["conclusion"] != "success" and failed_jobs(get, run) - passed:
            out.append(run)
        passed |= {n for n, j in jobs(get, run).items() if j["conclusion"] == "success"}
    return out


def refused(get: Get, run: Mapping[str, Any]) -> bool:
    """Whether a publisher refused one of the run's failed jobs: re-running them would ask it again."""
    return any(
        n.get("title") == REFUSED_TITLE
        for job in jobs(get, run).values()
        if job["conclusion"] in FAILED
        for n in get(f"check-runs/{job['id']}/annotations")
    )


def retry_one(
    get: Get, send: _github_api.SendJson, repo: str, config: Mapping[str, Any], workflow: str, at: datetime
) -> list[str]:
    found = runs(get, workflow, at - timedelta(days=config["retry_days"]), at)
    if len(finished(found)) < len(found):
        return [f"{workflow}: a run is under way or waiting, so nothing is rerun now"]
    out = []
    for run in unpassed(get, whole(found)):
        tried, url = run["run_attempt"], run["html_url"]
        if tried >= config["attempts"]:
            out.append(f"{workflow}: still failing after {tried} attempts ({url})")
            continue
        due = _time(run["updated_at"]) + timedelta(hours=config["retry_after_hours"][tried - 1])
        if at < due:
            out.append(f"{workflow}: {url} is tried again after {due:%a %H:%M} UTC")
            continue
        if refused(get, run):
            out.append(f"{workflow}: not rerun, because a publisher refused it ({url})")
            continue
        send("POST", f"/repos/{repo}/actions/runs/{run['id']}/rerun-failed-jobs", {})
        return [*out, f"{workflow}: reran the failed jobs of {url}"]  # one at a time: they would queue
    return out


def retry(
    get: Get, send: _github_api.SendJson, repo: str, config: Mapping[str, Any], at: datetime
) -> tuple[list[str], bool]:
    """Rerun what failed in each crawl that isn't daily: what was done, and whether GitHub took every request. One
    refused request doesn't stop the crawls after it."""
    out, ok = [], True
    for workflow in config["workflows"]:
        if daily(workflow):
            continue
        try:
            out += retry_one(get, send, repo, config, workflow, at)
        except (urllib.error.URLError, TimeoutError) as e:
            out.append(f"::error::{workflow}: GitHub refused the rerun or its lookup ({e})")
            ok = False
    return out, ok


@cache
def entries(catalog: Path) -> list[dict[str, Any]]:
    return [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(catalog.glob("*.yaml"))]


def _field(entry: Any, path: str) -> Any:
    for key in path.split("."):
        entry = entry.get(key) if isinstance(entry, dict) else None
    return entry


def pulled(rule: Mapping[str, Any], catalog: Path) -> list[str]:
    """The sources a workflow pulls: the ids its rule lists, or every catalog entry holding each value it names
    ({source.portal: doi}: the entry's source.portal is doi). `public` is {hosting: public}. None when the rule is
    neither, names a field without a value, or lists an id the catalog doesn't have."""
    sources = rule["sources"]
    if isinstance(sources, list):
        return sources if set(sources) <= {e["id"] for e in entries(catalog)} else []
    wanted = {"hosting": "public"} if sources == "public" else sources
    if not isinstance(wanted, dict) or not wanted or None in wanted.values():
        return []  # no condition holds for every entry, and a field that no entry has reads as None
    return [e["id"] for e in entries(catalog) if all(_field(e, k) == v for k, v in wanted.items())]


def measure(get: Get, config: Mapping[str, Any], catalog: Path, at: datetime) -> list[Pull]:
    out = []
    for workflow, rule in config["workflows"].items():
        since = last_due(workflow, at - timedelta(days=config["grace_days"]), rule.get("due"))
        found = whole(runs(get, workflow, since, at))
        # A source its catalog entry marks blocked has no job: it is a miss, with the entry's own reason.
        held = {e["id"]: _field(e, "history.blocked") for e in entries(catalog)}
        out += [
            Pull(s, workflow, False, held[s]) if held.get(s) else pull(get, workflow, rule, s, found)
            for s in pulled(rule, catalog)
        ]
    return out


def budget_left(weeks: list[list[Pull]], target: float) -> float:
    """The share of the window's allowed misses still unspent; below 0 it is overspent."""
    allowed = (1 - target) * sum(len(w) for w in weeks)
    return 1 - sum(not p.ok for w in weeks for p in w) / allowed


def check_line(get: Get, workflow: str, since: datetime, at: datetime) -> str:
    found = finished(runs(get, workflow, since, at))
    if not found:
        return f"- `{workflow}`: has no finished run since it was due"
    run = found[0]
    if run["conclusion"] == "success":
        return f"- `{workflow}`: passed"
    bad = [j for j in jobs(get, run).values() if j["conclusion"] not in ("success", "skipped")]
    reason = why(get, bad[0]) if bad else f"ended as {run['conclusion']}"
    return f"- `{workflow}`: **failed**, {_plain(reason)} ([run]({run['html_url']}))"


def _plain(text: str) -> str:
    """Log text shown in an issue: no mention, link or markup of its own."""
    return "`" + text.replace("`", "'") + "`"


def notes_lines(get: Get, since: datetime, at: datetime) -> list[str]:
    """What every refresh since then said of the publishers' notes, from that job's annotations. All of them are
    given, because a change is said once, and a job that failed is said as a failure."""
    lines: list[str] = []
    for run in finished(runs(get, NOTES_FLOW, since, at)):
        job = jobs(get, run).get(NOTES_JOB)
        if job is None or job["conclusion"] == "skipped":
            continue
        said = [
            n["message"] for n in get(f"check-runs/{job['id']}/annotations") if n.get("title") == NOTES_TITLE
        ]
        found = [f"- {_plain(' '.join(m.split()))}" for m in said]
        if job["conclusion"] != "success":
            failed = (
                f"- **The notes job failed, so its copies may not have been kept:** {_plain(why(get, job))}"
            )
            found.insert(0, failed)
        new = [x for x in found if x not in lines]
        lines += [*new, f"- [run]({run['html_url']})"] if new else []
    return lines or ["- No refresh since it was due said anything about them, so nothing is known."]


def notes_section(get: Get, config: Mapping[str, Any], at: datetime) -> list[str]:
    """The report's lines on the publishers' notes, when the refresh is one of the crawls it reports."""
    if NOTES_FLOW not in config["workflows"]:
        return []
    since = last_due(NOTES_FLOW, at - timedelta(days=config["grace_days"]))
    return ["", "### Publishers' notes", "", *notes_lines(get, since, at)]


def dropped_section(get: Get, config: Mapping[str, Any], at: datetime) -> list[str]:
    """The private fills' jobs GitHub dropped before they finished: a later run can pass the source, so the drop is
    said here as well."""
    lines = []
    for workflow, rule in config["workflows"].items():
        if not rule.get("whole_only"):
            continue
        since = last_due(workflow, at - timedelta(days=config["grace_days"]), rule.get("due"))
        for run in finished(runs(get, workflow, since, at)):
            names = sorted(n for n, j in jobs(get, run).items() if j["conclusion"] == "cancelled")
            if names:
                lines.append(f"- `{workflow}`: dropped before finishing: {_plain(', '.join(names))} "
                             f"([run]({run['html_url']}))")  # fmt: skip
    return ["", "### Dropped jobs", "", *lines] if lines else []


def report(get: Get, config: Mapping[str, Any], catalog: Path, at: datetime) -> str:
    weeks = [measure(get, config, catalog, at - timedelta(weeks=n)) for n in range(config["window_weeks"])]
    now, grace = weeks[0], timedelta(days=config["grace_days"])
    ok = sum(p.ok for p in now)
    share, target = ok / len(now), config["target"]
    left = budget_left(weeks, target)
    lines = [
        f"## Crawl report, {at:%d %b %Y}", "",
        f"**{'Met' if share > target else 'Missed'}:** {ok} of {len(now)} scheduled sources were pulled on time "
        f"({share:.1%}; the target is above {target:.0%}).",
        f"Error budget over {len(weeks)} weeks: "
        + (f"{left:.0%} left." if left >= 0 else f"overspent, {1 - left:.1f} times what the target allows."), "",
        "| Week to | Pulled | Share |", "|---|---|---|",
    ]  # fmt: skip
    for n, week in enumerate(weeks):
        good = sum(p.ok for p in week)
        lines.append(f"| {at - timedelta(weeks=n):%d %b} | {good} of {len(week)} | {good / len(week):.1%} |")
    missed: dict[tuple[str, str, str], list[str]] = {}
    for p in now:
        if not p.ok:
            missed.setdefault((p.workflow, p.reason, p.url), []).append(p.source)
    lines += ["", "### Not pulled, and why", ""] if missed else []
    for (workflow, reason, url), sources in missed.items():
        link = f" ([run]({url}))" if url else ""
        lines.append(f"- **{', '.join(sources)}** (`{workflow}`): {_plain(reason)}{link}")
    lines += [
        "",
        "### Other scheduled jobs",
        "",
        *(check_line(get, w, last_due(w, at - grace), at) for w in config["checks"]),
    ]
    lines += dropped_section(get, config, at)
    lines += notes_section(get, config, at)
    if counts := [(w, r["counts"]) for w, r in config["workflows"].items() if "counts" in r]:
        lines += ["", "### What a pull means here", "", *(f"- `{w}`: {said}." for w, said in counts)]
    scheduled = {p.source for p in now}
    live = [p.stem for p in sorted(catalog.glob("*.yaml")) if p.stem not in scheduled]
    if live:
        lines += ["", "### Catalogued, with no scheduled pull", "",
                  "Read from the publisher when asked, so no history is kept: " + ", ".join(live) + "."]  # fmt: skip
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The scheduled crawls' second pass and weekly report")
    ap.add_argument("command", choices=["retry", "report"])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    config = settings(CONFIG, ROOT / "catalog")
    token = os.environ.get("GITHUB_TOKEN", "")
    get, now = reader(args.repo, token), datetime.now(UTC)
    if args.command == "retry":
        lines, ok = retry(get, _github_api.send_json(token), args.repo, config, now)
        print("\n".join(lines) or "No crawl to retry.")
        return 0 if ok else 1
    text = report(get, config, ROOT / "catalog", now)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
