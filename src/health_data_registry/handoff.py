"""How one refresh job hands the lake to the next: a private Hugging Face bucket, never a GitHub artifact.

The repository is public, so anyone signed in to GitHub can download a workflow's artifacts. The lake holds the raw
publisher bytes and records, so it goes through the bucket ``<owner>/health-data-registry-ops-refresh-handoff``
instead. Buckets are public unless made otherwise: this one is created private, and every push, pull and delete
first checks that Hugging Face reports it private (naming.assert_private_bucket).

    runs/<run id>/pull/<source>/...     a good pull of one source, a whole lake of its own
    runs/<run id>/blocked/<source>/...  a blocked or failed load, for the raw archive only
    runs/<run id>/kept/...              the pulls reused from earlier refreshes (scripts/last_good.py)
    good/<source>/...                   the last pull of that source that was published, with pulled.json
    streaks/<source>.json               the source's failure streak (access.FailureStreaks), until it next succeeds

A run's folder is cleared when the run succeeds, and otherwise by the next run, so that re-running its failed jobs
still finds it. ``good/`` is written only by the publish job, after the release is uploaded.

    python -m health_data_registry.handoff push --lake lake --to runs/1/pull/a [--drop runs/1/blocked/a] [--require]
    python -m health_data_registry.handoff pull --from runs/1/pull --lake lake [--strip 1] [--require]
    python -m health_data_registry.handoff keep-good --lake lake --sources '["a"]'
    python -m health_data_registry.handoff sweep --run-id 1 --done true
    python -m health_data_registry.handoff take-streak --lake lake --source a
    python -m health_data_registry.handoff keep-streak --lake lake --source a --read true --fetched success

It reads HF_TOKEN.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Final

from health_data_registry import naming
from health_data_registry.access import FailureStreaks
from health_data_registry.landing import ingestion
from health_data_registry.registry import default_root
from health_data_registry.retries import again, hub_passing
from health_data_registry.store import PAGES_SCRATCH

JOB: Final = "refresh-handoff"
PULLED: Final = "pulled.json"
RUNS: Final = "runs"
GOOD: Final = "good"
STREAKS: Final = "streaks"
BATCH: Final = 500  # files per bucket call


class HandoffFailed(RuntimeError):
    """The lake couldn't be handed over. The message is for the maintainer."""


class Bucket:
    """The hand-off bucket, checked private before every read or write."""

    def __init__(self, api: Any, bucket_id: str | None = None) -> None:
        self.api = api
        self.id = bucket_id or naming.ops_dataset(JOB, naming.private_owner())

    def _checked(self) -> str:
        return naming.assert_private_bucket(self.api, self.id)

    def files(self, prefix: str) -> list[str]:
        """Every file under the folder `prefix`, as bucket paths."""
        folder = prefix.strip("/") + "/"
        found = self.api.list_bucket_tree(self._checked(), prefix=folder, recursive=True)
        return sorted(
            f.path for f in found if getattr(f, "type", "file") == "file" and f.path.startswith(folder)
        )

    def upload(self, files: Sequence[tuple[Path, str]], *, delete: Sequence[str] = ()) -> None:
        add: list[tuple[str | Path | bytes, str]] = [(local, remote) for local, remote in files]
        for at in range(0, max(len(add), 1), BATCH):
            if add[at : at + BATCH]:
                self.api.batch_bucket_files(self._checked(), add=add[at : at + BATCH])
        self.delete(delete)

    def delete(self, paths: Sequence[str]) -> None:
        for at in range(0, len(paths), BATCH):
            self.api.batch_bucket_files(self._checked(), delete=list(paths[at : at + BATCH]))

    def download(self, prefix: str, lake: Path, *, strip: int = 0) -> int:
        """Every file under `prefix` into `lake`, dropping the first `strip` folders below the prefix."""
        folder = prefix.strip("/") + "/"
        wanted = []
        for path in self.files(prefix):
            parts = PurePosixPath(path[len(folder) :]).parts[strip:]
            if not parts or ".." in parts or "/" in parts or parts == (PULLED,):  # "/": an anchored path
                continue
            target = lake.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            wanted.append((path, target))
        for at in range(0, len(wanted), BATCH):
            self.api.download_bucket_files(
                self._checked(), wanted[at : at + BATCH], raise_on_missing_files=True
            )
        return len(wanted)

    def read_json(self, path: str, scratch: Path) -> dict[str, Any] | None:
        if path not in self.files(str(PurePosixPath(path).parent)):
            return None
        target = scratch / PurePosixPath(path).name
        self.api.download_bucket_files(self._checked(), [(path, target)], raise_on_missing_files=True)
        doc = json.loads(target.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None


def lake_files(lake: Path) -> list[Path]:
    """The lake's files: not the temporary ones (a killed load can leave its pages behind, store.PAGES_SCRATCH), and
    not the release gate's state, which has its own home."""
    return sorted(
        p
        for p in lake.rglob("*")
        if p.is_file()
        and not p.is_symlink()
        and p.suffix != ".tmp"
        and p.relative_to(lake).parts[0] != "ops"
        and not p.relative_to(lake).parts[0].startswith(PAGES_SCRATCH)
    )


def push(bucket: Bucket, lake: Path, to: str, *, drop: str | None = None, require: bool = False) -> int:
    """Put the lake under `to`, replacing what was there (a re-run of a job replaces its own pull)."""
    to = to.strip("/")
    files = [(p, f"{to}/{p.relative_to(lake).as_posix()}") for p in lake_files(lake)]
    if require and not files:
        raise HandoffFailed(f"there is nothing in {lake} to hand over")
    stale = sorted(set(bucket.files(to)) - {remote for _, remote in files})
    bucket.upload(files, delete=stale + (bucket.files(drop) if drop else []))
    return len(files)


def raw_cited(lake: Path, source: str) -> set[str]:
    """The sha256 of every raw file a source's snapshots and fetch records name."""
    cited: set[str] = set()
    for path in lake.glob(f"datasets/{source}/**/manifest.json"):
        cited.update(json.loads(path.read_text(encoding="utf-8"))["raw_sha256"])
    for path in lake.glob(f"raw_records/{source}/*.meta.json"):
        cited.update(f["sha256"] for f in json.loads(path.read_text(encoding="utf-8"))["fetches"])
    return cited


def source_files(lake: Path, source: str) -> list[Path]:
    """One source's part of a merged lake: its snapshots, records, load manifests, fetch log and the raw files they name."""
    own = [f"datasets/{source}", f"raw_records/{source}", f"landing/{source}", f"fetch_log/source={source}"]
    files = [p for p in lake_files(lake) if any(p.is_relative_to(lake / folder) for folder in own)]
    return files + [p for sha in sorted(raw_cited(lake, source)) if (p := lake / "raw" / sha).is_file()]


def pulled_at(lake: Path, source: str) -> str:
    """When the snapshot LATEST names was fetched."""
    from health_data_registry.store import latest_snapshot

    found = latest_snapshot(lake, source)
    if found is None:
        raise HandoffFailed(f"{source} has no snapshot in {lake}")
    return found[1].retrieved_at


def keep_good(bucket: Bucket, lake: Path, sources: Sequence[str], scratch: Path) -> list[str]:
    """Keep each published source's pull as its last good one, unless a newer one is already kept (a re-run of an
    old refresh never puts back an older pull). Returns the sources kept."""
    kept = []
    for source in sources:
        folder = f"{GOOD}/{naming.source_slug(source).replace('-', '_')}"
        at = pulled_at(lake, source)
        held = bucket.read_json(f"{folder}/{PULLED}", scratch)
        if held is not None and str(held.get("retrieved_at", "")) > at:
            continue
        note = scratch / PULLED
        note.write_text(json.dumps({"retrieved_at": at}) + "\n", encoding="utf-8")
        files = [(p, f"{folder}/{p.relative_to(lake).as_posix()}") for p in source_files(lake, source)]
        files.append((note, f"{folder}/{PULLED}"))
        stale = sorted(set(bucket.files(folder)) - {remote for _, remote in files})
        bucket.upload(files, delete=stale)
        kept.append(source)
    return kept


def take_streak(bucket: Bucket, lake: Path, source: str) -> bool:
    """The source's failure streak, into the lake: each refresh fetches into an empty one, so without this the
    8-week stop rule would never act. False when none is kept."""
    held = f"{STREAKS}/{source}.json"
    if held not in bucket.files(STREAKS):
        return False
    target = FailureStreaks(lake).path(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    bucket.api.download_bucket_files(bucket._checked(), [(held, target)], raise_on_missing_files=True)
    return True


def keep_streak(bucket: Bucket, lake: Path, source: str, *, read: bool, fetched: bool) -> None:
    """After the fetch, make the bucket's streak match the lake's: the load has already decided there whether the
    streak ended (a load stored but flagged ends it, though its step fails). When take_streak couldn't ``read`` the
    bucket's, the lake's lacks the earlier failures, so nothing is stored over it; only a source that was ``fetched``
    ends it."""
    held = f"{STREAKS}/{source}.json"
    path = FailureStreaks(lake).path(source)
    if path.is_file():
        if read:
            bucket.upload([(path, held)])
    elif read or fetched:
        bucket.delete([held] if held in bucket.files(STREAKS) else [])


def sweep(bucket: Bucket, run_id: str, *, done: bool) -> int:
    """Delete earlier runs' folders, and this run's too when it succeeded. Every other run's folder goes, which is
    safe only because refreshes run one at a time (refresh.yml's concurrency group)."""
    mine = f"{RUNS}/{run_id}/"
    gone = [p for p in bucket.files(RUNS) if done or not p.startswith(mine)]
    bucket.delete(gone)
    return len(gone)


def client() -> Any:
    from huggingface_hub import HfApi

    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise HandoffFailed("no HF_TOKEN is set, so the lake can't be handed over")
    return HfApi(token=token)


def _streak(bucket: Bucket, args: argparse.Namespace) -> None:
    if args.command == "take-streak":
        found = take_streak(bucket, args.lake, args.source)
        print("earlier failures on record" if found else "no earlier failure on record")
    else:
        keep_streak(
            bucket, args.lake, args.source, read=args.read == "true", fetched=args.fetched == "success"
        )


def main(argv: Sequence[str] | None = None, *, api: Any = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m health_data_registry.handoff", description="Hand the lake over"
    )
    sub = ap.add_subparsers(dest="command", required=True)
    pushing = sub.add_parser("push")
    pushing.add_argument("--lake", type=Path, required=True)
    pushing.add_argument("--to", required=True)
    pushing.add_argument("--drop")
    pushing.add_argument("--require", action="store_true")
    pulling = sub.add_parser("pull")
    pulling.add_argument("--from", dest="source", required=True)
    pulling.add_argument("--lake", type=Path, required=True)
    pulling.add_argument("--strip", type=int, default=0)
    pulling.add_argument("--require", action="store_true")
    keeping = sub.add_parser("keep-good")
    keeping.add_argument("--lake", type=Path, required=True)
    keeping.add_argument("--sources", type=json.loads, required=True)
    sweeping = sub.add_parser("sweep")
    sweeping.add_argument("--run-id", required=True)
    sweeping.add_argument("--done", choices=["true", "false"], required=True)
    for name in ("take-streak", "keep-streak"):
        streak = sub.add_parser(name)
        streak.add_argument("--lake", type=Path, required=True)
        streak.add_argument("--source", required=True)
    streak.add_argument(
        "--read", required=True, choices=("true", "false")
    )  # whether take-streak could read it
    # The fetch step's outcome, as GitHub names it.
    streak.add_argument("--fetched", required=True, choices=("success", "failure", "cancelled", "skipped"))
    args = ap.parse_args(argv)
    try:
        bucket = Bucket(api or client())
        if args.command == "push":
            config = ingestion(default_root())
            # A push replaces its own folder, so a second try after a half-done one leaves the same files.
            sent = again(
                partial(push, bucket, args.lake, args.to, drop=args.drop, require=args.require),
                [] if config is None else config.crawl.retry_waits_s,
                hub_passing, what="the hand-off upload",
            )  # fmt: skip
            print(f"{sent} files handed over")
        elif args.command == "pull":
            count = bucket.download(args.source, args.lake, strip=args.strip)
            if args.require and not count:
                raise HandoffFailed(f"the hand-off holds nothing under {args.source}")
            print(f"{count} files taken")
        elif args.command == "keep-good":
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                kept = keep_good(bucket, args.lake, args.sources, Path(tmp))
            print("kept as the last good pull:", ", ".join(kept) or "nothing")
        elif args.command in ("take-streak", "keep-streak"):
            _streak(bucket, args)
        else:
            print(f"{sweep(bucket, args.run_id, done=args.done == 'true')} files cleared")
    except (HandoffFailed, naming.BadName, naming.NotPrivate) as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
