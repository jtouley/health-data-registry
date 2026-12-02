"""Commit-time checks that need a little set-up before they run (pre-commit hooks in .pre-commit-config.yaml).

  python scripts/commit_checks.py contract-versions    # CI's "Contract versions bumped" step, at commit
  python scripts/commit_checks.py ci-budgets           # CI's "Budgets only tighten" step, at commit
  python scripts/commit_checks.py generated FILE...    # CI's "Generated files are current" step, and validate

contract-versions and ci-budgets compare the working tree with the merge base of origin/main and HEAD, as
`make contract-versions` does, so they judge the whole branch, not only the commit: they run on every commit,
because a later commit of other files can break what they check (a budget loosened alone, the decision export in
a PR of its own). They read origin/main as it was last fetched and never fetch: run `git fetch origin main` when
main has moved.

Every check here reads the working tree. At commit, pre-commit sets the unstaged changes to tracked files aside,
but it leaves untracked files in place, and a check would count them although the commit does not hold them (a
skill folder `make docs` wrote but nobody staged, a new contract not yet added). So each check first refuses
while an untracked file sits where it reads (READS): stage the file, or move it out of the way.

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


# Where the merge-base checks read: an untracked file here would be counted although the commit lacks it.
READS: dict[str, re.Pattern[str]] = {
    "contract versions": re.compile(r"^(contracts/|catalog/|control_plane/)"),
    "CI budgets": re.compile(r"^(ci/budgets\.yml|scripts/ci_budget\.py)$"),
}


def untracked(patterns: list[re.Pattern[str]]) -> list[str]:
    """The untracked, not ignored files that match any of the patterns: in the tree the checks read, not in the
    commit. Fails closed: when git cannot list them, the error is returned as the one entry."""
    proc = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return [f"(git ls-files failed: {proc.stderr.strip()})"]
    return [f for f in proc.stdout.splitlines() if any(p.search(f) for p in patterns)]


def refuse_untracked(what: str, files: list[str]) -> int:
    print(
        f"{what}: these untracked files would be checked, but the commit does not hold them:\n"
        + "".join(f"  {f}\n" for f in files)
        + "Stage them (git add) or move them out of the way, then commit again.",
        file=sys.stderr,
    )
    return 1


def in_github_actions() -> bool:
    """A CI run of GitHub Actions: the runner sets all three. GITHUB_ACTIONS alone is easy to export by hand (act,
    a devcontainer copied from a workflow), and here it turns a refusal into a pass."""
    return os.environ.get("GITHUB_ACTIONS") == "true" and all(
        os.environ.get(v) for v in ("GITHUB_RUN_ID", "GITHUB_WORKFLOW")
    )


def merge_base(base: str = BASE) -> str | None:
    proc = subprocess.run(
        ["git", "merge-base", base, "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def against_merge_base(what: str, cmd: list[str]) -> int:
    """Run cmd + [--base, <merge base of origin/main and HEAD>]; refuse when there is none."""
    stray = untracked([READS[what]])
    if stray:
        return refuse_untracked(what, stray)
    commit = merge_base()
    if commit is None and in_github_actions():
        # CI's Checks job runs every hook (pre-commit run --all-files), also where it fetched no main to compare
        # with (a push to main, nightly, a manual run on another branch). Its own step runs this check with the
        # merge base it chose, or --allow-no-base on purpose; here there is nothing to compare with. In CI that
        # step's verdict is the one that counts, also where both run: on a merge-queue run it compares with
        # merge_group.base_sha, this hook with origin/main, which agree while main moves only through the queue.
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
    stray = untracked([GENERATED[name][0] for name in names])
    if stray:
        return refuse_untracked("generated-current", stray)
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
