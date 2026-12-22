"""The last good pull of each source this refresh didn't pull (.github/workflows/refresh.yml, job last-good).

    python3 scripts/last_good.py --repo OWNER/NAME --run-id ID --sources '["a", "b"]'

Prints one line, "<source> <artifact id> <pulled at>", for each source with no `lake-<source>` artifact in this run:
its newest one from an earlier refresh on main. A publisher that is down, or a run that asked for one source, then
still gives a whole release, each source at its own last good pull and dated as it was pulled.

Only artifacts of refresh.yml runs on this repository's main are used. A pull request's run, a fork's branch also
named main, or another workflow could upload an artifact of the same name. Exits 1, naming them, when a source has
no such pull: a release must hold every public source.

Standard library only; the token is the run's own GITHUB_TOKEN (scripts/_github_api.py).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from typing import Any

# A sibling script: Python puts this script's own directory (scripts/) first on sys.path.
import _github_api

WORKFLOW = ".github/workflows/refresh.yml"


def last_good(get: Callable[[str], Any], repo: str, run_id: int, source: str) -> dict[str, Any] | None:
    """The source's newest usable artifact: this run's own if it has one, else an earlier refresh's on main."""
    found = get(f"/repos/{repo}/actions/artifacts?name=lake-{source}&per_page=100")["artifacts"]
    for artifact in sorted(found, key=lambda a: a["created_at"], reverse=True):
        run = artifact["workflow_run"]
        if run["id"] == run_id:
            return dict(artifact)
        if (
            not artifact["expired"]
            and run["head_branch"] == "main"
            and run["head_repository_id"] == run["repository_id"]
            and get(f"/repos/{repo}/actions/runs/{run['id']}")["path"] == WORKFLOW
        ):
            return dict(artifact)
    return None


def main(argv: list[str] | None = None, get: Callable[[str], Any] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Find the last good pull of each source this run didn't pull")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--run-id", required=True, type=int)
    ap.add_argument("--sources", required=True, type=json.loads)
    args = ap.parse_args(argv)
    get = get or _github_api.get_json(os.environ.get("GITHUB_TOKEN", ""))
    missing = []
    for source in args.sources:
        artifact = last_good(get, args.repo, args.run_id, source)
        if artifact is None:
            missing.append(source)
        elif artifact["workflow_run"]["id"] != args.run_id:
            print(source, artifact["id"], artifact["created_at"])
    if missing:
        print(
            f"::error::Never pulled, so no release can hold them yet: {', '.join(missing)}", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
