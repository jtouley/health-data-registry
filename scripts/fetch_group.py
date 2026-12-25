"""One refresh job's sources, all on one publisher host, read one after the other (refresh.yml's fetch job).

    python scripts/fetch_group.py take --sources '["a", "b"]' --run-id 1
    python scripts/fetch_group.py fetch --sources '["a", "b"]' --minutes 45
    python scripts/fetch_group.py hand-on --sources '["a", "b"]' --run-id 1
    python scripts/fetch_group.py report --sources '["a", "b"]'

Each source has a lake of its own (lakes/<source>) and a record of how it went (lakes/<source>.json), so one that
fails or hangs costs only itself. `take` and `hand-on` use the private hand-off bucket and need HF_TOKEN; `fetch`
reads the publisher and runs without it. `report` tells GitHub which sources were pulled and why each other one was
not, in two annotations scripts/crawl_slo.py reads, and fails the job when one was not.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final

LAKES: Final = Path("lakes")
PULLED_TITLE: Final = "Pulled"
NOT_PULLED_TITLE: Final = "Not pulled"
UV: Final = ("uv", "run", "--no-sync", "health-data-registry")


def record(source: str, **changes: Any) -> dict[str, Any]:
    """The source's record, with `changes` written into it. `pulled` is true only for a good pull, and
    `handed` once this run's bucket folder holds it."""
    path = LAKES / f"{source}.json"
    held: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if changes:
        held |= changes
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(held) + "\n", encoding="utf-8")
    return held


def _bucket() -> Any:
    from health_data_registry import handoff

    return handoff.Bucket(handoff.client())


def _why(e: Exception) -> str:
    """What the public log says of a failed bucket call: our own words, or the error's type alone."""
    from health_data_registry import handoff, naming

    ours = (handoff.HandoffFailed, naming.BadName, naming.NotPrivate)
    return str(e) if isinstance(e, ours) else type(e).__name__


def take(sources: Sequence[str], run_id: str) -> int:
    """Before the fetches: which sources this run has already handed on (its failed jobs are being run again), and
    each other one's failure streak. A bucket that can't be read never stops a fetch."""
    from health_data_registry import handoff

    for source in sources:
        try:
            bucket = _bucket()
            if bucket.files(f"{handoff.RUNS}/{run_id}/pull/{source}"):
                print(f"{source}: already pulled in this run")
                record(source, pulled=True, handed=True)
                continue
            handoff.take_streak(bucket, LAKES / source, source)
            record(source, streak_read=True)
        except Exception as e:  # any bucket failure: the source is fetched all the same
            print(f"::warning::{source}'s earlier failures couldn't be read, so it is fetched as if it had none "
                  f"({_why(e)}).")  # fmt: skip
    return 0


def _run(command: Sequence[str], env: dict[str, str], seconds: float) -> str | None:
    """Run it with its output shown as it comes. None when it passed, else why it didn't, in its own words."""
    said, late = "", threading.Event()
    with subprocess.Popen(
        command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", start_new_session=True,
    ) as p:  # fmt: skip

        def stop() -> None:
            late.set()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)  # uv and what it runs

        timer = threading.Timer(seconds, stop)
        timer.start()
        try:
            for line in p.stdout or ():
                print(line, end="", flush=True)
                if line.startswith(("FAIL ", "DRIFT ")):
                    said = line.strip()
        finally:
            timer.cancel()
    if late.is_set():
        return f"it was stopped after {seconds / 60:.0f} minutes"
    return None if p.returncode == 0 else said or f"`{command[len(UV)]}` failed"


def fetch(
    sources: Sequence[str], minutes: float, *, pause_s: float, sleep: Callable[[float], None] = time.sleep
) -> int:
    """Each source into its own lake, then the check that its publisher still serves the contract's fields, so a
    changed table costs only its own pull. A failure is recorded and the next source is read; `report` fails the job."""
    left = [s for s in sources if not record(s).get("handed")]
    for i, source in enumerate(left):
        if i:
            sleep(pause_s)  # each source is a process of its own, so our pause between requests is kept here
        lake = LAKES / source
        lake.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "HDR_LAKE": str(lake.resolve())}
        record(source, reason="its fetch hadn't ended when the job's time ran out")
        print(f"::group::{source}", flush=True)
        failed = _run([*UV, "fetch", source], env, minutes * 60)
        fetched = failed is None
        failed = failed or _run([*UV, "check-contracts", "--source", source], env, minutes * 60)
        print("::endgroup::", flush=True)
        record(source, fetched=fetched, pulled=failed is None, reason=failed)
    return 0


def hand_on(sources: Sequence[str], run_id: str) -> int:
    """Each source's lake to the later jobs, and its failure streak kept or ended. A failed load goes under blocked/,
    so nothing takes it for a pull. One source that can't be handed on doesn't stop the others."""
    from health_data_registry import handoff

    for source in sources:
        held = record(source)
        if held.get("handed"):
            continue
        kind, other = ("pull", "blocked") if held.get("pulled") else ("blocked", "pull")
        lake, run = LAKES / source, f"{handoff.RUNS}/{run_id}"
        lake.mkdir(parents=True, exist_ok=True)
        sent = handoff.main(
            [
                "push",
                "--lake",
                str(lake),
                "--to",
                f"{run}/{kind}/{source}",
                "--drop",
                f"{run}/{other}/{source}",
            ]
        )
        if sent:
            record(source, pulled=False, reason="it couldn't be handed to the later jobs")
        else:
            record(source, handed=True)
        try:
            handoff.keep_streak(
                _bucket(), lake, source, read=bool(held.get("streak_read")), fetched=bool(held.get("fetched"))
            )
        except Exception as e:  # the load is already handed on, so this never fails the job
            print(f"::warning::{source}'s failure streak couldn't be saved; the next run reads the one before "
                  f"({_why(e)}).")  # fmt: skip
    return 0


def _escaped(text: str) -> str:
    """Text for a workflow command: one annotation, whatever it holds."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def report(sources: Sequence[str], *, handed: bool) -> int:
    """One annotation for the pulled sources and one for the others with why, since GitHub keeps ten a step. With
    ``handed`` (a run of main) a source counts only once the later jobs can take it."""
    pulled, missed = [], {}
    for source in sources:
        held = record(source)
        if not held.get("pulled"):
            missed[source] = held.get("reason") or "it wasn't reached before the job's time ran out"
        elif handed and not held.get("handed"):
            missed[source] = "it couldn't be handed to the later jobs"
        else:
            pulled.append(source)
    if pulled:
        print(f"::notice title={PULLED_TITLE}::{', '.join(pulled)}")
    if missed:
        lines = "\n".join(f"{s}: {' '.join(why.split())}" for s, why in missed.items())
        print(f"::error title={NOT_PULLED_TITLE}::{_escaped(lines)}")
    return 1 if missed else 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Fetch the public sources on one publisher host, one after the other"
    )
    ap.add_argument("command", choices=("take", "fetch", "hand-on", "report"))
    ap.add_argument("--sources", type=json.loads, required=True)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--minutes", type=float, default=0.0)
    args = ap.parse_args(argv)
    if args.command == "fetch":
        from health_data_registry.crawl import MIN_INTERVAL_S

        if not args.minutes > 0:
            ap.error("fetch needs --minutes, the longest one source may take")
        return fetch(args.sources, args.minutes, pause_s=MIN_INTERVAL_S)
    if args.command == "report":
        return report(args.sources, handed=os.environ.get("GITHUB_REF") == "refs/heads/main")
    if not args.run_id:
        ap.error(f"{args.command} needs --run-id")
    return (take if args.command == "take" else hand_on)(args.sources, args.run_id)


if __name__ == "__main__":
    sys.exit(main())
