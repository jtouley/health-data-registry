"""Commit-time checks that need a little set-up before they run (pre-commit hooks in .pre-commit-config.yaml).

  python scripts/commit_checks.py contract-versions    # CI's "Contract versions bumped" step, at commit
  python scripts/commit_checks.py ci-budgets           # CI's "Budgets only tighten" step, at commit
  python scripts/commit_checks.py generated FILE...    # CI's "Generated files are current" step, and validate

contract-versions and ci-budgets run on every commit, because the CI steps they mirror judge the whole branch
against its merge base: a commit of unrelated files after a lone ci/budgets.yml change, or after a decision export,
can break them. Each first asks which paths the branch changes (the working tree and untracked files against the
merge base of origin/main and HEAD, or, while a merge is being committed, of origin/main and the merge
of HEAD and every MERGE_HEAD) and returns at once when none is a path it reads (BRANCH_PATHS); otherwise it
runs its check against that merge base, as `make contract-versions` does, and contract-versions also looks for
decided contract texts in the history of each MERGE_HEAD. Only a true merge (`git merge`, with or without
--no-commit) is recognised: `git merge --squash` leaves no MERGE_HEAD, so its commit is judged against the old fork
point and main's own changes count as the branch's. Merge main with `git merge`, as CLAUDE.md says. At commit time pre-commit has set the
unstaged changes to tracked files aside, so tracked files are what is being committed. They read origin/main as it
was last fetched and never fetch: run `git fetch origin main` when main has moved.

generated takes the files being committed and runs, side by side, each check those files can affect (GENERATED):
`make contracts` would change nothing in transform/ (transform_gen --check), `make docs` would change none of
its files (write_template.py --check), and `health-data-registry validate` passes. Each of them loads the whole
registry, a few seconds apiece, so running them at once keeps a commit of Python source to about the time of the
slowest. They read the working tree, and pre-commit leaves untracked files in it: a file `make docs` or
`make contracts` just wrote but that is not staged would pass here and fail CI. So generated first refuses when
any untracked file sits where a check it runs reads. validate runs against an empty lake, so a snapshot in your
own lake can neither fail nor pass a commit; `uv run health-data-registry validate` still checks your lake's
snapshots. None of them writes a file.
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
# The paths each merge-base check reads: when the branch changes none of them, the check has nothing to judge.
BRANCH_PATHS: dict[str, re.Pattern[str]] = {
    "contract versions": re.compile(r"^(contracts/|catalog/|control_plane/)"),
    "CI budgets": re.compile(r"^(ci/budgets\.yml|scripts/ci_budget\.py)$"),
}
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


def _git_lines(*args: str) -> list[str]:
    proc = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True)
    return [ln for ln in proc.stdout.splitlines() if ln]


def merge_heads() -> list[str]:
    """Every commit being merged in, while a merge is in progress: the MERGE_HEAD file holds one per line, more than
    one for an octopus merge (`git rev-parse MERGE_HEAD` gives only the first). Empty otherwise."""
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", "MERGE_HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    path = ROOT / proc.stdout.strip()
    if not path.is_file():
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def merge_base(base: str = BASE) -> str | None:
    """The merge base of `base` and what is being committed. While a merge is in progress, HEAD is still the branch's
    old tip, so that is the merge base of `base` with the would-be merge of HEAD and every MERGE_HEAD (git merge-base
    with more than two commits): merging main into a branch gives main's tip, and main's own changes are not counted
    as the branch's."""
    heads = ["HEAD", *merge_heads()]
    proc = subprocess.run(
        ["git", "merge-base", base, *heads], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def untracked() -> list[str]:
    """Untracked files git does not ignore: on disk, so the checks read them, but not in the commit."""
    return _git_lines("ls-files", "--others", "--exclude-standard")


def branch_changes(commit: str) -> list[str]:
    """Every path the branch changes against `commit`: the working tree's tracked changes and untracked files."""
    return sorted({*_git_lines("diff", "--name-only", commit), *untracked()})


def in_github_actions() -> bool:
    """A GitHub Actions run, not a shell that happens to export GITHUB_ACTIONS (act, a devcontainer copied from a
    workflow): the runner always sets all three."""
    env = os.environ
    return (
        env.get("GITHUB_ACTIONS") == "true"
        and bool(env.get("GITHUB_RUN_ID"))
        and bool(env.get("GITHUB_WORKFLOW"))
    )


def against_merge_base(what: str, cmd: list[str]) -> int:
    """Run cmd + [--base, <merge_base()>]: the merge base of origin/main and HEAD, or, while a merge is being
    committed, of origin/main and the would-be merge of HEAD and every MERGE_HEAD. Refuse when there is none."""
    commit = merge_base()
    if commit is None and in_github_actions():
        # CI's Checks job runs every hook (pre-commit run --all-files), also where it fetched no main to compare
        # with (a manual run on another branch). Its own step runs this check with the merge base it chose, or
        # --allow-no-base on purpose; here there is nothing to compare with. In CI that step's verdict is the one
        # that counts, also where this hook does compare: on a merge-queue run the step takes its merge base with
        # the queue's base_sha and this hook with origin/main, which agree while main moves only through the queue.
        print(f"{what}: no {BASE} in this CI checkout; the job's own step checks this run.")
        return 0
    if commit is None:
        print(
            f"{what}: no merge base with {BASE}, so what changed is unknown. "
            "Fetch it (git fetch origin main) and commit again.",
            file=sys.stderr,
        )
        return 1
    if not any(BRANCH_PATHS[what].search(path) for path in branch_changes(commit)):
        return 0  # the branch changes nothing this check reads
    return subprocess.run([*cmd, "--base", commit], cwd=ROOT, check=False).returncode


def contract_versions() -> int:
    cmd = [sys.executable, "-m", "health_data_registry.contract_check", "--root", str(ROOT)]
    # While a merge is being committed, HEAD's history lacks main's: a new decision may name a text only it holds.
    cmd += [f"--also-history={head}" for head in merge_heads()]
    return against_merge_base("contract versions", cmd)


def ci_budgets() -> int:
    return against_merge_base("CI budgets", [sys.executable, "scripts/ci_budget.py", "ratchet"])


def checks_for(files: list[str]) -> list[str]:
    """The GENERATED checks the files can affect, in GENERATED's order."""
    return [name for name, (pattern, _) in GENERATED.items() if any(pattern.search(f) for f in files)]


def untracked_inputs(names: list[str], files: list[str]) -> list[str]:
    """Untracked files the named checks would read, which the commit leaves out."""
    return [f for f in files if any(GENERATED[name][0].search(f) for name in names)]


def generated(files: list[str]) -> int:
    names = checks_for(files)
    if names and (stray := untracked_inputs(names, untracked())):
        print(
            "These files are not tracked, but the checks would read them, so the result would not be the"
            " commit's: "
            + ", ".join(stray)
            + ". Stage the ones the commit needs (git add; a file `make docs` or"
            " `make contracts` wrote belongs in it) and move the rest aside, then commit again.",
            file=sys.stderr,
        )
        return 1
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
