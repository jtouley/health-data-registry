"""One refresh job's sources, all on one publisher host, read one after the other (refresh.yml's fetch job).

    python scripts/fetch_group.py take --sources '["a", "b"]' --run-id 1
    python scripts/fetch_group.py fetch --sources '["a", "b"]' --minutes 30 --total 90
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

from health_data_registry.retries import REFUSED_TITLE

LAKES: Final = Path("lakes")
PULLED_TITLE: Final = "Pulled"
NOT_PULLED_TITLE: Final = "Not pulled"
REFUSED: Final = f"::error title={REFUSED_TITLE}::"
MESSAGE_CHARS: Final = 4000  # GitHub cuts an annotation at 4,096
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


def _marker(run_id: str, source: str) -> str:
    """The bucket file that says this run holds the source's whole pull. It is outside pull/, which the later jobs
    take, and written only once every file of the pull is up."""
    from health_data_registry import handoff

    return f"{handoff.RUNS}/{run_id}/handed/{source}.json"


def take(sources: Sequence[str], run_id: str) -> int:
    """Before the fetches: which sources this run has already handed on (its failed jobs are being run again), and
    each other one's failure streak. A bucket that can't be read never stops a fetch."""
    from health_data_registry import handoff

    for source in sources:
        try:
            bucket = _bucket()
            if _held(bucket, run_id, source):
                print(f"{source}: already pulled in this run")
                record(source, pulled=True, handed=True)
                continue
            handoff.take_streak(bucket, LAKES / source, source)
            record(source, streak_read=True)
        except Exception as e:  # any bucket failure: the source is fetched all the same
            print(f"::warning::{source}'s earlier failures couldn't be read, so it is fetched as if it had none "
                  f"({_why(e)}).")  # fmt: skip
    return 0


def _run(command: Sequence[str], env: dict[str, str], until: float) -> tuple[str | None, bool]:
    """Run it with its output shown as it comes, no longer than ``until`` (seconds since 1970): None when it passed,
    else why it didn't, in its own words; and whether the publisher refused us."""
    said, refused, late = "", False, threading.Event()
    with subprocess.Popen(
        command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", start_new_session=True,
    ) as p:  # fmt: skip

        def stop() -> None:
            late.set()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)  # uv and what it runs

        timer = threading.Timer(max(until - time.time(), 0), stop)
        timer.start()
        try:
            for line in p.stdout or ():
                print(line, end="", flush=True)
                refused = refused or line.startswith(REFUSED)
                if line.startswith(("FAIL ", "DRIFT ")):
                    said = line.strip()
        finally:
            timer.cancel()
    if late.is_set():
        return "it was stopped, because its time ran out", refused
    return (None if p.returncode == 0 else said or f"`{command[len(UV)]}` failed"), refused


def fetch(
    sources: Sequence[str],
    minutes: float,
    total: float,
    *,
    pause_s: float,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Each source into its own lake, then the check that its publisher still serves the contract's fields, so a
    changed table costs only its own pull. A failure is recorded and the next source is read; `report` fails the job.
    One source gets ``minutes`` for both, its own tries again included, and all of them together ``total``: past it no
    source is started, so this ends by itself before the step's own limit.

    A host that refuses two sources in a row (a 401, a 403 or lasting 429s) is not asked again: a run asks nothing
    more of a host that refuses us (crawl.Robots). One refusal alone can be that page's: a file that was moved, or a
    table made private, often answers 403."""
    ends, refusals = time.time() + total * 60, 0
    left = [s for s in sources if not record(s).get("handed")]
    for i, source in enumerate(left):
        if refusals == 2:
            record(source, reason="not asked, because its host had just refused two other sources")
            continue
        if i:
            sleep(pause_s)  # each source is a process of its own, so our pause between requests is kept here
        until = min(time.time() + minutes * 60, ends)
        if until <= time.time():
            break
        lake = LAKES / source
        lake.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "HDR_LAKE": str(lake.resolve()), "HDR_RETRY_UNTIL": str(until)}
        record(source, reason="its fetch hadn't ended when the job's time ran out")
        print(f"::group::{source}", flush=True)
        failed, refused = _run([*UV, "fetch", source], env, until)
        fetched = failed is None
        if fetched:
            failed, refused = _run([*UV, "check-contracts", "--source", source], env, until)
        refusals = refusals + 1 if refused else 0
        print("::endgroup::", flush=True)
        record(source, fetched=fetched, pulled=failed is None, reason=failed)
    return 0


def _held(bucket: Any, run_id: str, source: str) -> bool:
    """Whether this run's folder holds a whole pull of the source."""
    marker = _marker(run_id, source)
    return marker in bucket.files(marker.rpartition("/")[0])


def _hand_on(source: str, run_id: str, *, good: bool) -> bool:
    """Put the source's lake in this run's folder, and say so there once a good pull is whole. A pull that couldn't be
    put there whole is taken away again, so no later job takes the part for it. A whole pull this run already holds
    (`take` couldn't see it) is left as it is, whatever came of reading the source again. Returns whether the run now
    holds a good pull."""
    from health_data_registry import handoff

    bucket = _bucket()
    if _held(bucket, run_id, source):
        return True
    kind, other = ("pull", "blocked") if good else ("blocked", "pull")
    lake, run = LAKES / source, f"{handoff.RUNS}/{run_id}"
    lake.mkdir(parents=True, exist_ok=True)
    push = [
        "push",
        "--lake",
        str(lake),
        "--to",
        f"{run}/{kind}/{source}",
        "--drop",
        f"{run}/{other}/{source}",
    ]
    try:
        if handoff.main(push):
            raise handoff.HandoffFailed("the hand-off refused it")
        if good:
            bucket.upload([(LAKES / f"{source}.json", _marker(run_id, source))])
    except Exception:
        bucket.delete(bucket.files(f"{run}/pull/{source}"))
        raise
    return good


def hand_on(sources: Sequence[str], run_id: str) -> int:
    """Each source's lake to the later jobs, and its failure streak kept or ended. A failed load goes under blocked/,
    so nothing takes it for a pull. One source that can't be handed on doesn't stop the others."""
    from health_data_registry import handoff

    for source in sources:
        held = record(source)
        if held.get("handed"):
            continue
        try:
            record(source, pulled=_hand_on(source, run_id, good=bool(held.get("pulled"))), handed=True)
        except Exception as e:  # whatever the bucket answered, the next source is handed on
            why = f"it couldn't be handed to the later jobs ({_why(e)})"
            record(source, pulled=False, reason=held.get("reason") or why)
        try:
            handoff.keep_streak(
                _bucket(),
                LAKES / source,
                source,
                read=bool(held.get("streak_read")),
                fetched=bool(held.get("fetched")),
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
        room = MESSAGE_CHARS // len(missed) - 1  # each source's line fits, however many there are
        lines = "\n".join(f"{s}: {' '.join(why.split())}"[:room] for s, why in missed.items())
        print(f"::error title={NOT_PULLED_TITLE}::{_escaped(lines)}")
    return 1 if missed else 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Fetch the public sources on one publisher host, one after the other"
    )
    ap.add_argument("command", choices=("take", "fetch", "hand-on", "report"))
    ap.add_argument("--sources", type=json.loads, required=True)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--minutes", type=float, default=0.0, help="the longest one source may take")
    ap.add_argument("--total", type=float, default=0.0, help="the longest all of them may take")
    args = ap.parse_args(argv)
    if args.command == "fetch":
        from health_data_registry.crawl import MIN_INTERVAL_S

        if not 0 < args.minutes <= args.total:
            ap.error("fetch needs --minutes for one source and --total, no shorter, for all of them")
        return fetch(args.sources, args.minutes, args.total, pause_s=MIN_INTERVAL_S)
    if args.command == "report":
        return report(args.sources, handed=os.environ.get("GITHUB_REF") == "refs/heads/main")
    if not args.run_id:
        ap.error(f"{args.command} needs --run-id")
    return (take if args.command == "take" else hand_on)(args.sources, args.run_id)


if __name__ == "__main__":
    sys.exit(main())
