"""Commit-time checks that need a little set-up before they run (pre-commit hooks in .pre-commit-config.yaml).

  python scripts/commit_checks.py contract-versions    # CI's "Contract versions bumped" step, at commit
  python scripts/commit_checks.py ci-budgets           # CI's "Budgets only tighten" step, at commit
  python scripts/commit_checks.py generated FILE...    # CI's "Generated files are current" step, and validate
  python scripts/commit_checks.py mutation-shards      # the shard headroom test in tests/test_mutate_changed.py
  python scripts/commit_checks.py model-completeness   # tests/test_model_completeness.py
  python scripts/commit_checks.py not-on-main          # every change lands through a pull request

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

mutation-shards runs on every commit and returns at once unless the staged change adds, deletes or edits a Python
file under src/, scripts/ or eval/ (an edit can add functions, and a module is split by its estimated mutants).
Then it asks scripts/mutate_changed.py's own headroom_failure, as tests/test_mutate_changed.py does, whether
`--list --all` still leaves SHARD_HEADROOM shards under the matrix limit: a pull request that adds modules or
functions otherwise fails that test in CI, half an hour in. It reads the working tree, as the test does (about a
second). Deleted files are why it is not given the staged files: pre-commit leaves them out of the list.

model-completeness runs tests/test_model_completeness.py (about four seconds) when pre-commit sees a staged file it
reads. Both it and mutation-shards read the working tree; pre-commit stashes unstaged edits before the hooks run,
but leaves untracked files in place, so each refuses, as generated does, while an untracked file sits where it
reads.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
BASE = "origin/main"
PACKAGE = "src/health_data_registry/"
# The paths each merge-base check reads: when the branch changes none of them, the check has nothing to judge.
BRANCH_PATHS: dict[str, re.Pattern[str]] = {
    "contract versions": re.compile(r"^(contracts/|catalog/|control_plane/)"),
    "CI budgets": re.compile(r"^(ci/budgets\.yml|scripts/ci_budget\.py)$"),
}
# mutation-shards: a module added to, deleted from or edited in a mutated package (or a script, which may join
# mutate_changed.MUTATED_SCRIPTS) can change how many shards `--list --all` gives: modules are split by their
# estimated mutants, so new functions can add a shard. scripts/mutate_changed.py, the splitter, is under scripts/.
SHARD_INPUTS = re.compile(r"^(src|scripts|eval)/.*\.py$")
MUTATE_CHANGED = "scripts/mutate_changed.py"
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


def shard_inputs_changed() -> list[str]:
    """The staged changes that can change how many mutation shards `--list --all` gives (SHARD_INPUTS): adds,
    deletes and edits alike, since an edit can add functions to a module and so a shard."""
    status = _git_lines("diff", "--cached", "--name-status", "--no-renames")
    return [path for _, _, path in (line.partition("\t") for line in status) if SHARD_INPUTS.search(path)]


def load_mutate_changed() -> ModuleType:
    """scripts/mutate_changed.py as a module (registered first: its dataclasses look themselves up there)."""
    spec = importlib.util.spec_from_file_location("mutate_changed", ROOT / MUTATE_CHANGED)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {MUTATE_CHANGED}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mutate_changed"] = mod
    spec.loader.exec_module(mod)
    return mod


def mutation_shards() -> int:
    """CI's "--list --all stays SHARD_HEADROOM under MAX_SHARDS" (tests/test_mutate_changed.py), at commit, when
    the staged change adds, deletes or edits a module, or changes the splitter; otherwise it returns at once."""
    if not shard_inputs_changed():
        return 0
    if stray := [f for f in untracked() if SHARD_INPUTS.search(f)]:
        return refuse_untracked(stray)
    mc = load_mutate_changed()
    try:
        failure = mc.headroom_failure(mc.list_shards(mc.all_modules()))
    except ValueError as e:  # more shards than one matrix runs, or a strange module name
        failure = str(e)
    if failure:
        print(f"mutation shards: {failure}", file=sys.stderr)
        return 1
    return 0


def model_completeness() -> int:
    """tests/test_model_completeness.py, at commit; pre-commit runs this only when a file it reads is staged."""
    if stray := [f for f in untracked() if MODEL_INPUTS.search(f)]:
        return refuse_untracked(stray)
    return subprocess.run([sys.executable, *MODEL_COMPLETENESS], cwd=ROOT, check=False).returncode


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
            "ci-budgets",
            "contract-versions",
            "generated",
            "model-completeness",
            "mutation-shards",
            "not-on-main",
        ],
    )
    ap.add_argument("files", nargs="*", help="with generated: the files being committed")
    a = ap.parse_args(argv)
    if a.check == "generated":
        return generated(a.files)
    if a.check == "mutation-shards":
        return mutation_shards()
    if a.check == "model-completeness":
        return model_completeness()
    if a.check == "not-on-main":
        return not_on_main()
    return contract_versions() if a.check == "contract-versions" else ci_budgets()


if __name__ == "__main__":
    sys.exit(main())
