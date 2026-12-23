"""The last good pull of each source this refresh didn't pull (.github/workflows/refresh.yml, job last-good).

    uv run python scripts/last_good.py find --repo OWNER/NAME --run-id ID --sources '["a", "b"]'
    uv run python scripts/last_good.py stale --lake kept --sources '["a", "b"]'

find: prints one line, "<source> <artifact id> <pulled at>", for each source whose newest good pull is another run's.
A publisher that is down, or a run that asked for one source, then still gives a whole release, each source at its
own last good pull and dated as it was pulled; and a rerun of an old refresh never puts back an older pull. This
run's own pulls are good (the gate judges them next). Another run's is good only when that run was a refresh of a
commit on main whose release passed the gate and was published. The commit is checked, not the branch name (a tag can be named
main, and a fork can have a main), so data from code nobody reviewed never stands in; nor does a pull that the gate
held. Exits 1, naming them, when a source has no such pull: a release must hold every public source.

stale: prints each source whose kept pull this checkout can't publish, such as one made under an earlier contract.
The workflow pulls those again.

The token is the run's own GITHUB_TOKEN (scripts/_github_api.py).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from functools import cache
from pathlib import Path

# A sibling script: Python puts this script's own directory (scripts/) first on sys.path.
import _github_api

WORKFLOW = ".github/workflows/refresh.yml"
PUBLISH_JOB = "Check and publish the release"


def published(get: _github_api.GetJson, repo: str, run_id: int) -> bool:
    """Whether a run was a refresh of a commit on main that published its release."""
    run = get(f"/repos/{repo}/actions/runs/{run_id}")
    if run["path"] != WORKFLOW:
        return False
    if get(f"/repos/{repo}/compare/main...{run['head_sha']}")["status"] not in ("identical", "behind"):
        return False
    jobs = _github_api.pages(get, f"/repos/{repo}/actions/runs/{run_id}/jobs", "jobs")
    return any(j["name"] == PUBLISH_JOB and j["conclusion"] == "success" for j in jobs)


def find(get: _github_api.GetJson, repo: str, run_id: int, sources: list[str]) -> tuple[list[str], list[str]]:
    """(a line for each source kept at another run's pull, the sources that have no good pull)."""
    good = cache(lambda number: published(get, repo, number))
    kept, missing = [], []
    for source in sources:
        found = get(f"/repos/{repo}/actions/artifacts?name=lake-{source}&per_page=100")["artifacts"]
        usable = (
            a
            for a in sorted(found, key=lambda a: a["created_at"], reverse=True)
            if not a["expired"] and (a["workflow_run"]["id"] == run_id or good(a["workflow_run"]["id"]))
        )
        artifact = next(usable, None)
        if artifact is None:
            missing.append(source)
        elif artifact["workflow_run"]["id"] != run_id:
            kept.append(f"{source} {artifact['id']} {artifact['created_at']}")
    return kept, missing


def stale(lake: Path, sources: list[str]) -> list[str]:
    """The sources whose kept snapshot fails the checks a release makes of it (publish.lake_snapshots)."""
    from health_data_registry.publish import PublishCheckFailed, lake_snapshots
    from health_data_registry.registry import load_registry

    registry = load_registry()
    out = []
    for source in sources:
        try:
            lake_snapshots(registry, lake, only=[source])
        except PublishCheckFailed as e:
            print(e, file=sys.stderr)
            out.append(source)
    return out


def main(argv: list[str] | None = None, get: _github_api.GetJson | None = None) -> int:
    ap = argparse.ArgumentParser(description="The last good pull of each source this run didn't pull")
    ap.add_argument("command", choices=["find", "stale"])
    ap.add_argument("--sources", required=True, type=json.loads)
    ap.add_argument("--repo", default="")
    ap.add_argument("--run-id", type=int, default=0)
    ap.add_argument("--lake", type=Path, default=Path("kept"))
    args = ap.parse_args(argv)
    missing: list[str] = []
    if args.command == "stale":
        lines = stale(args.lake, args.sources)
    else:
        get = get or _github_api.retrying(_github_api.get_json(os.environ.get("GITHUB_TOKEN", "")))
        lines, missing = find(get, args.repo, args.run_id, args.sources)
    for line in lines:
        print(line)
    if missing:
        print(f"::error::No published pull to fall back on: {', '.join(missing)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
