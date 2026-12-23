"""The last good pull of each source this refresh didn't pull (.github/workflows/refresh.yml, job last-good).

    uv run python scripts/last_good.py find --repo OWNER/NAME --run-id ID --sources '["a", "b"]'
    uv run python scripts/last_good.py stale --lake kept --sources '["a", "b"]'
    uv run python scripts/last_good.py rebuild --lake kept --out again --sources '["a"]'

find: prints one line, "<source> <artifact id> <pulled at>", for each source whose newest good pull is another run's.
A publisher that is down, or a run that asked for one source, then still gives a whole release, each source at its
own last good pull and dated as it was pulled; and a rerun of an old refresh never puts back an older pull. This
run's own pulls are good (the gate judges them next). Another run's is good only when that run was a refresh of a
commit on main whose release passed the gate and was published. The commit is checked, not the branch name (a tag can be named
main, and a fork can have a main), so data from code nobody reviewed never stands in; nor does a pull that the gate
held. Exits 1, naming them, when a source has no such pull: a release must hold every public source.

stale: prints each source whose kept pull this checkout can't publish, such as one made under an earlier contract.
The workflow rebuilds or pulls those again.

rebuild: a new snapshot under --out of each named source's kept pull, read again from the pull's own raw bytes
under the current contract, with no network (crawl.rebuild_dataset). It is dated as it was pulled. Exits 1 when one
can't be rebuilt or fails a check, leaving nothing of it under --out; the workflow then asks its publisher. Exits 3
when the row guard refuses a kept pull as person-level (hard rule 4): its files are deleted from --lake and the
workflow stops.

The token is the run's own GITHUB_TOKEN (scripts/_github_api.py).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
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


def _raw_cited(kept: Path, source: str) -> set[str]:
    """The sha256 of every raw file a source's kept snapshots and fetch records name."""
    cited: set[str] = set()
    for path in kept.glob(f"datasets/{source}/**/manifest.json"):
        cited.update(json.loads(path.read_text(encoding="utf-8"))["raw_sha256"])
    for path in kept.glob(f"raw_records/{source}/*.meta.json"):
        cited.update(f["sha256"] for f in json.loads(path.read_text(encoding="utf-8"))["fetches"])
    return cited


def discard(kept: Path, source: str) -> None:
    """Delete a source's kept pull: its raw files (unless another source cites the same bytes), records and
    snapshots."""
    others = {p.name for base in ("datasets", "raw_records") for p in kept.glob(f"{base}/*")} - {source}
    shared: set[str] = set()
    for other in others:
        shared |= _raw_cited(kept, other)
    for sha in _raw_cited(kept, source) - shared:
        (kept / "raw" / sha).unlink(missing_ok=True)
    for base in ("raw_records", "datasets"):
        shutil.rmtree(kept / base / source, ignore_errors=True)


def rebuild(kept: Path, out: Path, sources: list[str]) -> tuple[list[str], list[str]]:
    """(the sources whose kept pull couldn't be rebuilt, those refused as person-level), the reasons on stderr."""
    from health_data_registry.adapters.row_guard import RowLevelRefused
    from health_data_registry.crawl import rebuild_dataset
    from health_data_registry.publish import lake_snapshots
    from health_data_registry.registry import load_registry

    registry = load_registry()
    failed, refused = [], []
    for source in sources:
        with tempfile.TemporaryDirectory() as tmp:  # a rebuild that fails leaves nothing behind
            try:
                rebuild_dataset(registry.get(source), kept, Path(tmp))
                lake_snapshots(registry, Path(tmp), only=[source])
            except RowLevelRefused as e:
                discard(kept, source)
                print(
                    f"::error::{source}: its kept pull is refused as person-level, so it was deleted from this run "
                    f"and nothing is published: {e}",
                    file=sys.stderr,
                )
                refused.append(source)
                continue
            except Exception as e:  # whatever else stops it, the publisher is asked instead
                print(f"{source}: not rebuilt: {e}", file=sys.stderr)
                failed.append(source)
                continue
            shutil.copytree(tmp, out, dirs_exist_ok=True)
    return failed, refused


def main(argv: list[str] | None = None, get: _github_api.GetJson | None = None) -> int:
    ap = argparse.ArgumentParser(description="The last good pull of each source this run didn't pull")
    ap.add_argument("command", choices=["find", "stale", "rebuild"])
    ap.add_argument("--sources", required=True, type=json.loads)
    ap.add_argument("--repo", default="")
    ap.add_argument("--run-id", type=int, default=0)
    ap.add_argument("--lake", type=Path, default=Path("kept"))
    ap.add_argument("--out", type=Path, default=Path("again"))
    args = ap.parse_args(argv)
    if args.command == "rebuild":
        failed, refused = rebuild(args.lake, args.out, args.sources)
        return 3 if refused else 1 if failed else 0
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
