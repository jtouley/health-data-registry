"""Give each fuzzing harness the inputs earlier runs saved, in a handful of API calls (cflite_pr.yml, cflite_batch.yml).

    GH_TOKEN=... python scripts/fuzz_corpus.py --repo OWNER/NAME --build BUILD_OUT --out DIR

ClusterFuzzLite's own lookup lists every artifact of the repository, 100 a page, once per harness, and on 25 Dec 2026
one listing never ended (page 1,647 of 74): it used up the hourly API allowance every workflow here shares. So each
harness's artifact (`cifuzz-corpus-<harness>`, which the weekly run on main uploads) is asked for by name: one lookup
and at most two downloads. Its inputs, without duplicates, are added to a copy of the harness's own seed file, which
the harness starts from.

A lookup that fails never stops the fuzzing: the harness keeps the repository's seeds, and a warning on the run says
so. A weekly run that had to do that uploads a small set, so the two newest sets are used together: the next run
still starts from the full one. Only an artifact made by a run on this repository's main is used.

Standard library only; `gh` makes the requests.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import urllib.parse
import zipfile
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any


class NoCorpus(Exception):
    """No saved inputs can be used; the message says why."""


SEEDS = "_seed_corpus.zip"
MAX_BYTES = 200_000_000  # of one harness's saved inputs, packed or unpacked; today's largest is about 1 MB
SETS = 2  # the newest saved sets used together
# What a damaged or unexpected answer raises: JSON, zip, deflate and tar errors, a cut-off stream, a member it can't read.
UNUSABLE = (
    NoCorpus, OSError, ValueError, KeyError, EOFError, RuntimeError,
    zipfile.BadZipFile, zlib.error, tarfile.TarError,
)  # fmt: skip

Get = Callable[[str], bytes]


def gh(path: str) -> bytes:
    """One API request, authorised by GH_TOKEN."""
    done = subprocess.run(["gh", "api", path], capture_output=True, check=False)
    if done.returncode:
        raise NoCorpus(done.stderr.decode("utf-8", "replace").strip().split("\n")[0][:200] or "gh failed")
    return done.stdout


def _from_main(artifact: dict[str, Any]) -> bool:
    run = artifact.get("workflow_run") or {}
    return (
        not artifact["expired"]
        and run.get("head_branch") == "main"
        and run.get("head_repository_id") == run.get("repository_id")
    )


def saved_inputs(get: Get, repo: str, harness: str) -> list[bytes]:
    """The inputs in the newest `cifuzz-corpus-<harness>` artifacts that runs on main made. One that can't be used is
    reported and left out; with none left, NoCorpus."""
    name = f"cifuzz-corpus-{harness}"
    query = urllib.parse.urlencode({"name": name, "per_page": 100})
    listed = json.loads(get(f"repos/{repo}/actions/artifacts?{query}"))["artifacts"]
    usable = [a for a in listed if a["name"] == name and _from_main(a)]
    newest = sorted(usable, key=lambda a: str(a["created_at"]), reverse=True)[:SETS]
    inputs: list[bytes] = []
    read = 0
    for artifact in newest:
        try:
            if artifact["size_in_bytes"] > MAX_BYTES:
                raise NoCorpus("larger than expected")
            inputs += unpack(get(f"repos/{repo}/actions/artifacts/{int(artifact['id'])}/zip"))
            read += 1
        except UNUSABLE as e:
            made = str(artifact["created_at"])[:10]
            print(f"::warning::{harness}: the inputs saved on {made} can't be used: {type(e).__name__}: {e}")
    if not read:
        raise NoCorpus("no usable saved inputs from a run on main")
    return inputs


def unpack(artifact: bytes) -> list[bytes]:
    """The files in the one tar the artifact holds. Their names and paths are not used."""
    with zipfile.ZipFile(io.BytesIO(artifact)) as outer:
        (member,) = outer.infolist()
        if member.file_size > MAX_BYTES:
            raise NoCorpus("the saved inputs are larger than expected")
        packed = outer.read(member)
    with tarfile.open(fileobj=io.BytesIO(packed), mode="r:") as tar:
        files = [tar.extractfile(m) for m in tar if m.isreg()]
        return [f.read() for f in files if f is not None]


def add(seeds: Path, inputs: list[bytes], out: Path) -> int:
    """A copy of the seed file with each saved input it doesn't already hold. Returns how many were added."""
    shutil.copyfile(seeds, out)
    with zipfile.ZipFile(out, "a", zipfile.ZIP_DEFLATED) as z:
        held = {hashlib.sha256(z.read(n)).digest() for n in z.namelist()}
        new = {d: data for data in inputs if (d := hashlib.sha256(data).digest()) not in held}
        for n, data in enumerate(new.values()):
            z.writestr(f"saved-{n:06d}", data)
    return len(new)


def main(argv: Sequence[str] | None = None, get: Get = gh) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("--repo", required=True)
    p.add_argument("--build", required=True, type=Path, help="ClusterFuzzLite's build-out folder")
    p.add_argument("--out", required=True, type=Path, help="where the new seed files are written")
    a = p.parse_args(argv)
    built = sorted(a.build.glob(f"*{SEEDS}"))
    if not built:
        print(f"::error::No seed file in {a.build}: the harnesses were not built, or were built elsewhere.")
        return 1
    a.out.mkdir(parents=True, exist_ok=True)
    calls = 0

    def counted(path: str) -> bytes:
        nonlocal calls
        calls += 1
        return get(path)

    for seeds in built:
        harness = seeds.name.removesuffix(SEEDS)
        try:
            inputs = saved_inputs(counted, a.repo, harness)
        except UNUSABLE as e:
            print(f"::warning::{harness} fuzzes from the repository's seeds only: {type(e).__name__}: {e}")
            continue
        added = add(seeds, inputs, a.out / seeds.name)
        print(f"{harness}: {added} saved inputs added to the repository's seeds")
    print(f"GitHub API calls made: {calls}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
