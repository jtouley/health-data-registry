"""The last good pull of each source this refresh didn't pull (.github/workflows/refresh.yml, job last-good).

    uv run python scripts/last_good.py find --lake kept --run-id ID --sources '["a", "b"]' --left-out left.json
    uv run python scripts/last_good.py stale --lake kept --sources '["a", "b"]'
    uv run python scripts/last_good.py rebuild --lake kept --out again --sources '["a"]'

find: for each source this run didn't pull, downloads its last published pull from the private hand-off bucket
(good/, health_data_registry/handoff.py) into --lake and prints "<source> <pulled at>". A publisher that is down, or
a run that asked for one source, then still gives a whole release, each source at its own last good pull and dated
as it was pulled. Only the publish job writes good/, after a release from main passed the gate and was uploaded, so
data from code nobody reviewed, or from a pull the gate held, never stands in.

A source with no such pull that no published release ever held data for has never been published: it is left out of
this release, named in --left-out, and the others are published without it. It exits 1, and nothing is published,
when a source some release did hold has no pull to fall back on (its good/ folder is gone or unreadable), when no
source has a pull at all, and when the bucket or any release can't be read.

stale: prints each source whose kept pull this checkout can't publish, such as one made under an earlier contract.
The workflow rebuilds or pulls those again.

rebuild: a new snapshot under --out of each named source's kept pull, read again from the pull's own raw bytes
under the current contract, with no network (crawl.rebuild_dataset). It is dated as it was pulled. Exits 1 when one
can't be rebuilt or fails a check, leaving nothing of it under --out; the workflow then asks its publisher. Exits 3
when the row guard flags a kept pull as person-level (hard rule 4): nothing is deleted and the run goes on; the
pull is left out of this release (ADR 0029).

find reads HF_TOKEN and HDR_HF_OWNER.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any


def find(bucket: Any, run_id: str, sources: list[str], lake: Path) -> tuple[list[str], list[str]]:
    """(a line for each source taken at its last good pull, the sources that have none). A source this run pulled
    needs no stand-in; the others' last published pulls (handoff.py, good/) are downloaded into `lake`."""
    from health_data_registry.handoff import GOOD, PULLED, RUNS

    pulled = {p.split("/", 4)[3] for p in bucket.files(f"{RUNS}/{run_id}/pull")}
    kept, missing = [], []
    with tempfile.TemporaryDirectory() as tmp:
        for source in sources:
            if source in pulled:
                continue
            note = bucket.read_json(f"{GOOD}/{source}/{PULLED}", Path(tmp))
            if note is None:
                missing.append(source)
                continue
            bucket.download(f"{GOOD}/{source}", lake)
            kept.append(f"{source} {note['retrieved_at']}")
    return kept, missing


def released(hub: Any) -> set[str]:
    """The sources any published release ever held data for. Anything that stops one being read raises."""
    from health_data_registry import naming
    from health_data_registry.hub import RELEASE_TAG

    owner = naming.owner(env=naming.PUBLIC_OWNER_ENV) or naming.DEFAULT_OWNER
    repo = naming.public_dataset(owner)
    held: set[str] = set()
    for tag in [t.name for t in hub.list_repo_refs(repo, repo_type="dataset").tags]:
        if RELEASE_TAG.fullmatch(tag):
            path = hub.hf_hub_download(repo, "manifest.json", repo_type="dataset", revision=tag)
            sources = json.loads(Path(path).read_text(encoding="utf-8"))["sources"]
            held |= {source for source, entry in sources.items() if entry["hosted"]}
    return held


def never_published(sources: list[str], missing: list[str], hub: Any) -> list[str]:
    """The missing sources this release may leave out: all of them, when no release ever held one and some
    other source has a pull. Otherwise raises ValueError, saying why nothing is published."""
    if not missing:
        return []
    if len(missing) == len(sources):
        raise ValueError("No source has a pull, new or published before, so nothing is published.")
    if lost := sorted(released(hub) & set(missing)):
        raise ValueError(
            f"In a published release, but with no last good pull to fall back on: {', '.join(lost)}. "
            "Nothing is published."
        )
    return missing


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


def rebuild(kept: Path, out: Path, sources: list[str]) -> tuple[list[str], list[str]]:
    """(the sources whose kept pull couldn't be rebuilt, those flagged person-level), the reasons on stderr."""
    from health_data_registry.crawl import rebuild_dataset
    from health_data_registry.publish import lake_snapshots
    from health_data_registry.quality import PersonLevelFlagged
    from health_data_registry.registry import load_registry

    registry = load_registry()
    failed, flagged = [], []
    for source in sources:
        with tempfile.TemporaryDirectory() as tmp:  # a rebuild that fails leaves nothing behind
            try:
                rebuild_dataset(registry.get(source), kept, Path(tmp))
                lake_snapshots(registry, Path(tmp), only=[source])
            except PersonLevelFlagged as e:
                print(f"::warning::{e}", file=sys.stderr)
                flagged.append(source)
                continue
            except Exception as e:  # whatever else stops it, the publisher is asked instead
                print(f"{source}: not rebuilt: {e}", file=sys.stderr)
                failed.append(source)
                continue
            shutil.copytree(tmp, out, dirs_exist_ok=True)
    return failed, flagged


def main(argv: list[str] | None = None, api: Any = None, hub: Any = None) -> int:
    ap = argparse.ArgumentParser(description="The last good pull of each source this run didn't pull")
    ap.add_argument("command", choices=["find", "stale", "rebuild"])
    ap.add_argument("--sources", required=True, type=json.loads)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--lake", type=Path, default=Path("kept"))
    ap.add_argument("--out", type=Path, default=Path("again"))
    ap.add_argument("--left-out", type=Path, default=Path("left_out.json"))
    args = ap.parse_args(argv)
    if args.command == "rebuild":
        failed, flagged = rebuild(args.lake, args.out, args.sources)
        return 3 if flagged else 1 if failed else 0
    if args.command == "stale":
        for line in stale(args.lake, args.sources):
            print(line)
        return 0
    from health_data_registry.handoff import Bucket, client

    lines, missing = find(Bucket(api or client()), args.run_id, args.sources, args.lake)
    for line in lines:
        print(line)
    if missing and hub is None:
        from huggingface_hub import HfApi

        hub = HfApi(token=os.environ.get("HF_TOKEN"))
    try:
        left_out = never_published(args.sources, missing, hub)
    except ValueError as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    for source in left_out:
        print(
            f"::warning::{source} has never been published and this run has no pull of it, so this release leaves "
            "it out. It is added at the next refresh that downloads it.",
            file=sys.stderr,
        )
    args.left_out.write_text(json.dumps(left_out) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
