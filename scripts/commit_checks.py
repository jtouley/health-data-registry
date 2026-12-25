"""Commit-time checks that need a little set-up before they run (pre-commit hooks in .pre-commit-config.yaml).

  python scripts/commit_checks.py contract-versions    # CI's "Contract versions bumped" step, at commit
  python scripts/commit_checks.py generated FILE...    # what CI's Checks job runs as this same hook, and validate
  python scripts/commit_checks.py model-completeness   # tests/test_model_completeness.py
  python scripts/commit_checks.py impacted-tests       # the tests the staged files affect
  python scripts/commit_checks.py not-on-main          # every change lands through a pull request

contract-versions runs on every commit, because the CI step it mirrors judges the whole branch against its merge
base: a commit of unrelated files after a decision export can break it. It first asks which paths the branch changes (the working tree and untracked files against the
merge base of origin/main and HEAD, or, while a merge is being committed, of origin/main and the merge
of HEAD and every MERGE_HEAD) and returns at once when none is a path it reads (BRANCH_PATHS); otherwise it
runs its check against that merge base, as `make contract-versions` does, and also looks for
decided contract texts in the history of each MERGE_HEAD. Only a true merge (`git merge`, with or without
--no-commit) is recognised: `git merge --squash` leaves no MERGE_HEAD, so its commit is judged against the old fork
point and main's own changes count as the branch's. Merge main with `git merge`, as CLAUDE.md says. At commit time pre-commit has set the
unstaged changes to tracked files aside, so tracked files are what is being committed. They read origin/main as it
was last fetched and never fetch: run `git fetch origin main` when main has moved.

generated takes the files being committed and runs, side by side, each check those files can affect (GENERATED):
`make contracts` would change nothing in transform/ or the generated parts of contracts/ (transform_gen --check), `make docs` would change none of
its files (write_template.py --check), and `health-data-registry validate` passes. Each of them loads the whole
registry, a few seconds apiece, so running them at once keeps a commit of Python source to about the time of the
slowest. They read the working tree, and pre-commit leaves untracked files in it: a file `make docs` or
`make contracts` just wrote but that is not staged would pass here and fail CI. So generated first refuses when
any untracked file sits where a check it runs reads. validate runs against an empty lake, so a snapshot in your
own lake can neither fail nor pass a commit; `uv run health-data-registry validate` still checks your lake's
snapshots. None of them writes a file.

model-completeness runs tests/test_model_completeness.py (about four seconds) when pre-commit sees a staged file it
reads. It reads the working tree; pre-commit stashes unstaged edits before the hooks run, but leaves untracked
files in place, so it refuses, as generated does, while an untracked file sits where it reads.

impacted-tests runs, in parallel, the test files the staged changes affect (scripts/impacted_tests.py says which),
and prints what it leaves to CI. It has no CI step: CI runs every test, so it stands aside in GitHub Actions, where
the hooks run on every file. While a merge is being committed it looks only at files that differ from every parent.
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
# A pull request's own base, as CI's "Contract versions bumped" step takes it (so a stacked pull request is compared
# with the branch it goes into, not with main); main everywhere else.
BASE = f"origin/{os.environ.get('GITHUB_BASE_REF') or 'main'}"
PACKAGE = "src/health_data_registry/"
# The paths each merge-base check reads: when the branch changes none of them, the check has nothing to judge.
BRANCH_PATHS: dict[str, re.Pattern[str]] = {
    "contract versions": re.compile(r"^(contracts/|catalog/|control_plane/)"),
}
# model-completeness: what tests/test_model_completeness.py reads (the registry loads through the whole package).
MODEL_INPUTS = re.compile(
    rf"^(catalog/|contracts/|semantic/|control_plane/|transform/models/|{PACKAGE}|tests/test_model_completeness\.py$)"
)
MODEL_COMPLETENESS = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_model_completeness.py"]
# Each check `generated` can run: the files whose change can make it fail, and its arguments to Python.
GENERATED: dict[str, tuple[re.Pattern[str], list[str]]] = {
    "make contracts would change nothing": (
        re.compile(rf"^(contracts/|catalog/|semantic/|control_plane/|transform/models/|{PACKAGE})"),
        ["-m", "health_data_registry.transform_gen", "--check"],
    ),
    "make docs would change nothing": (
        re.compile(
            rf"^({PACKAGE}|catalog/|scripts/write_template\.py$|docs/(helpers|tools|data-conventions|setup)\.md$"
            r"|docs/site\.yaml$|site/|CITATION\.cff$|CHANGELOG\.md$"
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
            "Fetch it (git fetch origin +main:refs/remotes/origin/main, or git fetch --unshallow origin "
            "+main:refs/remotes/origin/main in a shallow clone) and commit again.",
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


def checks_for(files: list[str]) -> list[str]:
    """The GENERATED checks the files can affect, in GENERATED's order."""
    return [name for name, (pattern, _) in GENERATED.items() if any(pattern.search(f) for f in files)]


def untracked_inputs(names: list[str], files: list[str]) -> list[str]:
    """Untracked files the named checks would read, which the commit leaves out."""
    return [f for f in files if any(GENERATED[name][0].search(f) for name in names)]


def refuse_untracked(stray: list[str]) -> int:
    """Refuse a commit while untracked files sit where a check reads: its result would not be the commit's."""
    print(
        "These files are not tracked, but the checks would read them, so the result would not be the"
        " commit's: " + ", ".join(stray) + ". Stage the ones the commit needs (git add; a file `make docs` or"
        " `make contracts` wrote belongs in it) and move the rest aside, then commit again.",
        file=sys.stderr,
    )
    return 1


def generated(files: list[str]) -> int:
    names = checks_for(files)
    if names and (stray := untracked_inputs(names, untracked())):
        return refuse_untracked(stray)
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


def model_completeness() -> int:
    """tests/test_model_completeness.py, at commit; pre-commit runs this only when a file it reads is staged."""
    if stray := [f for f in untracked() if MODEL_INPUTS.search(f)]:
        return refuse_untracked(stray)
    return subprocess.run([sys.executable, *MODEL_COMPLETENESS], cwd=ROOT, check=False).returncode


IMPACTED_PYTEST = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "auto", "-m", "not network"]
# Untracked files here would be run or imported by the tests, so the result would not be the commit's.
TEST_INPUTS = re.compile(
    r"^(src|scripts|tools|eval|tests|catalog|contracts|semantic|transform|control_plane|config|docs|template|plugin"
    r"|packaging|npm|\.github|\.claude)/"
)


def staged_changes() -> list[str]:
    """What is being committed, deletions included; in a merge, only what differs from every parent."""
    paths = set(_git_lines("diff", "--cached", "--name-only", "--no-renames"))
    for head in merge_heads():
        paths &= set(_git_lines("diff", "--cached", "--name-only", "--no-renames", head))
    return sorted(paths)


def impacted_tests() -> int:
    if in_github_actions():
        print("impacted tests: CI's Tests jobs run every test.")
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import impacted_tests as impacted

    chosen = impacted.select(staged_changes(), ROOT)
    for line in chosen.broad:
        print(f"{line}; CI runs the rest.")
    if not chosen.tests:
        return 0
    if stray := [f for f in untracked() if TEST_INPUTS.search(f)]:
        return refuse_untracked(stray)
    print(f"Running {len(chosen.tests)} test files the staged changes affect.", flush=True)
    # A commit hook inherits GIT_DIR and GIT_INDEX_FILE: a test that makes its own repository must not see them.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    code = subprocess.run(
        [sys.executable, *IMPACTED_PYTEST, *sorted(chosen.tests)], cwd=ROOT, env=env, check=False
    ).returncode
    return 0 if code == 5 else code  # 5: every selected test was deselected


def not_on_main() -> int:
    """Refuse a commit on main: every change lands through a pull request (CLAUDE.md). pre-commit-hooks'
    no-commit-to-branch would do the same, but it also fails CI's `pre-commit run --all-files`, which checks a
    checkout of main (a push to main, the nightly run) and commits nothing; so in GitHub Actions this stands aside."""
    if in_github_actions():
        return 0
    proc = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip() == "main":
        print(
            "This commit is on main, and every change lands through a pull request. Move the work to a branch"
            " (git switch -c <topic>) and commit there.",
            file=sys.stderr,
        )
        return 1
    return 0  # another branch, or a detached HEAD


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument(
        "check",
        choices=[
            "contract-versions",
            "generated",
            "model-completeness",
            "impacted-tests",
            "not-on-main",
        ],
    )
    ap.add_argument("files", nargs="*", help="with generated: the files being committed")
    a = ap.parse_args(argv)
    if a.check == "generated":
        return generated(a.files)
    if a.check == "model-completeness":
        return model_completeness()
    if a.check == "impacted-tests":
        return impacted_tests()
    if a.check == "not-on-main":
        return not_on_main()
    return contract_versions()


if __name__ == "__main__":
    sys.exit(main())
