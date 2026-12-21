#!/usr/bin/env python3
"""Fail when .jscpd-baseline.json lists clones that no longer exist, so that baseline only shrinks too.

`jscpd --fail-on-new-clones` fails only on clones missing from the baseline. A fixed clone left in it would let the
same copy come back unnoticed. This builds a fresh baseline in a temporary copy (`--update-baseline`) and fails on each
fingerprint whose count in the committed baseline is higher than the tree's. To fix, run `make sprawl-update` and
commit the smaller baseline. (`jscpd --update-baseline` on its own also adds new clones; `make sprawl-update` runs
the new-clones check first, so it only ever drops entries.)

Usage: check_jscpd_baseline.py [--config .jscpd.json] [--baseline .jscpd-baseline.json] [--jscpd CMD]
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def fingerprints(path: Path) -> dict[str, int]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): int(v) for k, v in dict(data.get("fingerprints", {})).items()}


def current_fingerprints(jscpd: list[str], config: Path, baseline: Path) -> dict[str, int]:
    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp) / "baseline.json"
        shutil.copy(baseline, fresh)
        cmd = [*jscpd, "--config", str(config), "--baseline", str(fresh), "--update-baseline", "--silent"]
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, check=False)
        if proc.returncode != 0:
            sys.exit(f"jscpd failed ({proc.returncode}):\n{proc.stdout}{proc.stderr}")
        return fingerprints(fresh)


def default_jscpd() -> list[str]:
    sys.path.insert(0, str(ROOT / "scripts"))
    import jscpd  # scripts/jscpd.py: the lockfile-pinned install

    return jscpd.command()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--config", type=Path, default=ROOT / ".jscpd.json")
    parser.add_argument("--baseline", type=Path, default=ROOT / ".jscpd-baseline.json")
    parser.add_argument("--jscpd", help="the jscpd command (default: scripts/jscpd.py's pinned install)")
    args = parser.parse_args(argv)
    known = fingerprints(args.baseline)
    jscpd = shlex.split(args.jscpd) if args.jscpd else default_jscpd()
    found = current_fingerprints(jscpd, args.config, args.baseline)
    stale = sorted(k for k, n in known.items() if n > found.get(k, 0))
    if stale:
        print(
            f"jscpd: {len(stale)} fixed clone(s) still in {args.baseline.name}; run `make sprawl-update` and commit"
        )
        print("\n".join(f"  - {k}" for k in stale))
        return 1
    print(f"jscpd baseline: ok ({sum(known.values())} baselined, none fixed but still listed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
