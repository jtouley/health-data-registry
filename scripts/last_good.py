"""The last good pull of each source this refresh didn't pull (.github/workflows/refresh.yml, job last-good).

    uv run python scripts/last_good.py find --lake kept --run-id ID --sources '["a", "b"]'
    uv run python scripts/last_good.py stale --lake kept --sources '["a", "b"]'
    uv run python scripts/last_good.py rebuild --lake kept --out again --sources '["a"]'

find: for each source this run didn't pull, downloads its last published pull from the private hand-off bucket
(good/, health_data_registry/handoff.py) into --lake and prints "<source> <pulled at>". A publisher that is down, or
a run that asked for one source, then still gives a whole release, each source at its own last good pull and dated
as it was pulled. Only the publish job writes good/, after a release from main passed the gate and was uploaded, so
data from code nobody reviewed, or from a pull the gate held, never stands in. Exits 1, naming them, when a source
has no such pull: a release must hold every public source.

stale: prints each source whose kept pull this checkout can't publish, such as one made under an earlier contract.
The workflow rebuilds or pulls those again.

rebuild: a new snapshot under --out of each named source's kept pull, read again from the pull's own raw bytes
under the current contract, with no network (crawl.rebuild_dataset). It is dated as it was pulled. Exits 1 when one
can't be rebuilt or fails a check, leaving nothing of it under --out; the workflow then asks its publisher. Exits 3
when the row guard refuses a kept pull as person-level (hard rule 4): its files are deleted from --lake and the
workflow stops.

find reads HF_TOKEN.
"""

from __future__ import annotations

import argparse
import json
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


def discard(kept: Path, source: str) -> None:
    """Delete a source's kept pull: its raw files (unless another source cites the same bytes), records and
    snapshots."""
    from health_data_registry.handoff import raw_cited

    others = {p.name for base in ("datasets", "raw_records") for p in kept.glob(f"{base}/*")} - {source}
    shared: set[str] = set()
    for other in others:
        shared |= raw_cited(kept, other)
    for sha in raw_cited(kept, source) - shared:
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


def main(argv: list[str] | None = None, api: Any = None) -> int:
    ap = argparse.ArgumentParser(description="The last good pull of each source this run didn't pull")
    ap.add_argument("command", choices=["find", "stale", "rebuild"])
    ap.add_argument("--sources", required=True, type=json.loads)
    ap.add_argument("--run-id", default="")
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
        from health_data_registry.handoff import Bucket, client

        lines, missing = find(Bucket(api or client()), args.run_id, args.sources, args.lake)
    for line in lines:
        print(line)
    if missing:
        print(f"::error::No published pull to fall back on: {', '.join(missing)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
