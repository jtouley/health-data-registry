"""The scheduled crawls' second pass, and the weekly report on them (.github/workflows/crawl-report.yml).

    uv run python scripts/crawl_slo.py retry --repo OWNER/NAME
    uv run python scripts/crawl_slo.py report --repo OWNER/NAME [--out report.md]

retry: reruns only the failed jobs of each crawl's latest run. The sources already pulled are kept from that run, so
one publisher being down doesn't cost the week's release. A crawl run daily or more often resumes by itself.

report: which scheduled sources were pulled on time, and why each of the others was not. It reads the workflows' own
runs on main and the catalog, so nothing has to be recorded by a crawl, and a crawl that never started counts as
missed. What is measured is in control_plane/crawl_slo.yaml:

- A source is ok when its pull job, and the job that keeps what was fetched, both passed in a scheduled or manual
  run within its workflow's interval plus the grace.
- Every other scheduled source is a miss, with the reason the job itself gave (its error annotations).
- The share of ok sources is met above the target. The error budget is the misses the target allows over the
  window's weekly reports; below 0 it is overspent.

A catalogued source no workflow pulls (one read live when asked) is listed apart, so it isn't mistaken for a pull.
"""

from __future__ import annotations

import argparse
import os
import re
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
Get = Callable[[str], Any]
GENERIC = re.compile(r"Process completed with exit code \d+\.?|The operation was canceled\.?")
REASON_CHARS = 300


@dataclass(frozen=True)
class Pull:
    source: str
    workflow: str
    ok: bool
    reason: str = ""
    url: str = ""


def reader(repo: str, token: str) -> Get:
    get = _github_api.get_json(token)
    return cache(lambda path: get(f"/repos/{repo}/{path}"))


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def runs(get: Get, workflow: str, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """The workflow's finished runs on main created in the interval, newest first."""
    query = urlencode({"branch": "main", "status": "completed", "per_page": 100,
                       "created": f"{since:%Y-%m-%dT%H:%M:%SZ}..{until:%Y-%m-%dT%H:%M:%SZ}"})  # fmt: skip
    found: list[dict[str, Any]] = get(f"actions/workflows/{workflow}/runs?{query}")["workflow_runs"]
    return sorted(found, key=lambda r: _time(r["created_at"]), reverse=True)


def jobs(get: Get, run: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    page = 1
    while True:
        got = get(f"actions/runs/{run['id']}/jobs?per_page=100&page={page}")
        out |= {j["name"]: j for j in got["jobs"]}
        if len(got["jobs"]) < 100:
            return out
        page += 1


def why(get: Get, job: Mapping[str, Any]) -> str:
    """The reason a job gave for not passing, in its own words: its first error annotation, else the failed step."""
    notes = get(f"check-runs/{job['id']}/annotations")
    said = [n["message"] for n in notes if n["annotation_level"] == "failure"]
    if real := [m for m in said if not GENERIC.fullmatch(m.strip())]:
        text = " ".join(real[0].split())
        return text if len(text) <= REASON_CHARS else text[:REASON_CHARS].rstrip() + "…"
    failed = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
    return f'the step "{failed[0]}" failed' if failed else f"the job ended as {job['conclusion']}"


def pull(get: Get, workflow: str, rule: Mapping[str, Any], source: str, found: list[dict[str, Any]]) -> Pull:
    """Whether one source was pulled in any of the runs, and if not, why the newest run didn't."""
    if not found:
        return Pull(source, workflow, False, "the workflow did not run in this interval")
    named = [rule["job"].format(source=source.removesuffix(rule.get("trim", "")))]
    named += [rule["also"]] if "also" in rule else []
    misses = []
    for run in found:
        done = jobs(get, run)
        bad = next((n for n in named if done.get(n, {}).get("conclusion") != "success"), None)
        if bad is None:
            return Pull(source, workflow, True, url=run["html_url"])
        misses.append((run, bad))
    run, bad = misses[0]
    job = jobs(get, run).get(bad)
    if job is None:
        reason = f'the run had no job "{bad}"'
    elif job["conclusion"] == "skipped":
        reason = f'"{bad}" was skipped, because an earlier job failed'
    else:
        reason = why(get, job)
    return Pull(source, workflow, False, reason, run["html_url"])


def retry(
    get: Get, send: _github_api.SendJson, repo: str, config: Mapping[str, Any], at: datetime
) -> list[str]:
    """Rerun the failed jobs of each weekly or rarer crawl's latest run, up to the config's attempts in all."""
    out = []
    for workflow, rule in config["workflows"].items():
        if rule["every_days"] <= 1:
            continue
        found = runs(get, workflow, at - timedelta(days=config["retry_days"]), at)
        if not found or found[0]["conclusion"] == "success":
            continue
        run = found[0]
        if run["run_attempt"] >= config["attempts"]:
            out.append(f"{workflow}: still failing after {run['run_attempt']} attempts ({run['html_url']})")
            continue
        send("POST", f"/repos/{repo}/actions/runs/{run['id']}/rerun-failed-jobs", {})
        out.append(f"{workflow}: reran the failed jobs of {run['html_url']}")
    return out


def public_sources(catalog: Path) -> list[str]:
    entries = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(catalog.glob("*.yaml"))]
    return [e["id"] for e in entries if e.get("hosting") == "public"]


def measure(get: Get, config: Mapping[str, Any], public: list[str], at: datetime) -> list[Pull]:
    out = []
    for workflow, rule in config["workflows"].items():
        since = at - timedelta(days=rule["every_days"] + config["grace_days"])
        found = runs(get, workflow, since, at)
        sources = public if rule["sources"] == "public" else rule["sources"]
        out += [pull(get, workflow, rule, s, found) for s in sources]
    return out


def budget_left(weeks: list[list[Pull]], target: float) -> float:
    """The share of the window's allowed misses still unspent; below 0 it is overspent."""
    allowed = (1 - target) * sum(len(w) for w in weeks)
    return 1 - sum(not p.ok for w in weeks for p in w) / allowed


def check_line(get: Get, workflow: str, at: datetime) -> str:
    found = runs(get, workflow, at - timedelta(days=8), at)
    if not found:
        return f"- `{workflow}`: did not run this week"
    run = found[0]
    if run["conclusion"] == "success":
        return f"- `{workflow}`: passed"
    bad = [j for j in jobs(get, run).values() if j["conclusion"] not in ("success", "skipped")]
    reason = why(get, bad[0]) if bad else f"ended as {run['conclusion']}"
    return f"- `{workflow}`: **failed**, {_plain(reason)} ([run]({run['html_url']}))"


def _plain(text: str) -> str:
    """Log text shown in an issue: no mention, link or markup of its own."""
    return "`" + text.replace("`", "'") + "`"


def report(get: Get, config: Mapping[str, Any], catalog: Path, at: datetime) -> str:
    public = public_sources(catalog)
    weeks = [measure(get, config, public, at - timedelta(weeks=n)) for n in range(config["window_weeks"])]
    now = weeks[0]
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
    lines += ["", "### Other scheduled jobs", "", *(check_line(get, w, at) for w in config["checks"])]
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
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    token = os.environ.get("GITHUB_TOKEN", "")
    get, now = reader(args.repo, token), datetime.now(UTC)
    if args.command == "retry":
        lines = retry(get, _github_api.send_json(token), args.repo, config, now)
        print("\n".join(lines) or "No crawl to retry.")
        return 0
    text = report(get, config, ROOT / "catalog", now)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
