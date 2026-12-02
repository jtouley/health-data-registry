"""Commit-time checks that need a little set-up before they run (pre-commit hooks in .pre-commit-config.yaml).

  python scripts/commit_checks.py contract-versions    # CI's "Contract versions bumped" step, at commit
  python scripts/commit_checks.py ci-budgets           # CI's "Budgets only tighten" step, at commit
  python scripts/commit_checks.py generated FILE...    # CI's "Generated files are current" step, and validate

contract-versions and ci-budgets compare the working tree (at commit time, pre-commit has set the unstaged
changes aside, so the tree is what is being committed) with the merge base of origin/main and HEAD, as
`make contract-versions` does. They read origin/main as it was last fetched and never fetch: run
`git fetch origin main` when main has moved.

generated takes the files being committed and runs, side by side, each check those files can affect (GENERATED):
`make contracts` would change nothing in transform/ (transform_gen --check), `make docs` would change none of
its files (write_template.py --check), and `health-data-registry validate` passes. Each of them loads the whole
registry, a few seconds apiece, so running them at once keeps a commit of Python source to about the time of the
slowest. validate runs against an empty lake, so a snapshot in your own lake can neither fail nor pass a commit;
`uv run health-data-registry validate` still checks your lake's snapshots. None of them writes a file.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "origin/main"
PACKAGE = "src/health_data_registry/"
# Each check `generated` can run: the files whose change can make it fail, and its arguments to Python.
GENERATED: dict[str, tuple[re.Pattern[str], list[str]]] = {
    "make contracts would change nothing": (
        re.compile(rf"^(contracts/|catalog/|semantic/|control_plane/|transform/models/|{PACKAGE})"),
        ["-m", "health_data_registry.transform_gen", "--check"],
    ),
    "make docs would change nothing": (
        re.compile(
            rf"^({PACKAGE}|catalog/|scripts/write_template\.py$|docs/(helpers|tools|data-conventions)\.md$"
            r"|README\.md$|CLAUDE\.md$|template/|plugin/|\.claude-plugin/|pyproject\.toml$)"
        ),
        ["scripts/write_template.py", "--check"],
    ),
    "validate": (
        re.compile(rf"^(catalog/|contracts/|semantic/|control_plane/|{PACKAGE})"),
        ["-m", "health_data_registry.cli", "validate"],
    ),
}


def merge_base(base: str = BASE) -> str | None:
    proc = subprocess.run(
        ["git", "merge-base", base, "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def against_merge_base(what: str, cmd: list[str]) -> int:
    """Run cmd + [--base, <merge base of origin/main and HEAD>]; refuse when there is none."""
    commit = merge_base()
    if commit is None and os.environ.get("GITHUB_ACTIONS") == "true":
        # CI's Checks job runs every hook (pre-commit run --all-files), also where it fetched no main to compare
        # with (a push to main, nightly, a manual run on another branch). Its own step runs this check with the
        # merge base it chose, or --allow-no-base on purpose; here there is nothing to compare with.
        print(f"{what}: no {BASE} in this CI checkout; the job's own step checks this run.")
        return 0
    if commit is None:
        print(
            f"{what}: no merge base with {BASE}, so what changed is unknown. "
            "Fetch it (git fetch origin main) and commit again.",
            file=sys.stderr,
        )
        return 1
    return subprocess.run([*cmd, "--base", commit], cwd=ROOT, check=False).returncode


def contract_versions() -> int:
    cmd = [sys.executable, "-m", "health_data_registry.contract_check", "--root", str(ROOT)]
    return against_merge_base("contract versions", cmd)


def ci_budgets() -> int:
    return against_merge_base("CI budgets", [sys.executable, "scripts/ci_budget.py", "ratchet"])


def checks_for(files: list[str]) -> list[str]:
    """The GENERATED checks the files can affect, in GENERATED's order."""
    return [name for name, (pattern, _) in GENERATED.items() if any(pattern.search(f) for f in files)]


def generated(files: list[str]) -> int:
    names = checks_for(files)
    with tempfile.TemporaryDirectory(prefix="hdr-empty-lake-") as lake:
        env = {**os.environ, "HDR_LAKE": lake}
        procs = {
            name: subprocess.Popen(
                [sys.executable, *GENERATED[name][1]],
                cwd=ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )  # fmt: skip
            for name in names
        }
        results = {name: (p.communicate()[0], p.returncode) for name, p in procs.items()}
    failed = 0
    for name, (out, code) in results.items():
        if code == 0:
            continue
        failed += 1
        if name == "validate":  # only the problems: the ok and skip lines of every dataset would bury them
            out = "".join(ln for ln in out.splitlines(True) if not ln.startswith(("ok   ", "skip ")))
        print(f"FAIL {name}:\n{out.rstrip()}", file=sys.stderr)
    if failed:
        print(
            "Run `make contracts` or `make docs` and stage what it wrote, or fix what validate names; then commit"
            " again.",
            file=sys.stderr,
        )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("check", choices=["ci-budgets", "contract-versions", "generated"])
    ap.add_argument("files", nargs="*", help="with generated: the files being committed")
    a = ap.parse_args(argv)
    if a.check == "generated":
        return generated(a.files)
    return contract_versions() if a.check == "contract-versions" else ci_budgets()


if __name__ == "__main__":
    sys.exit(main())
