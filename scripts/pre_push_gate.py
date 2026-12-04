"""The pre-PR gate's local half at push time: fast checks before a pre-pr push, a green verdict before a PR push.

Installed by `make hooks` as a pre-commit `pre-push` hook (.pre-commit-config.yaml). pre-commit tells it where
the push goes (PRE_COMMIT_REMOTE_BRANCH, PRE_COMMIT_TO_REF, PRE_COMMIT_REMOTE_URL), but runs it at most once per
`git push`, for the first pushed ref that brings commits the remote does not have yet. So it does not run when a
branch is created at a commit the remote already has (a PR branch made at the commit pushed to pre-pr/), and in
a push of several refs only the first such ref is checked.

- A push to a PR branch (any branch but pre-pr/**, wip/**, dependabot/** and main) is refused unless that exact
  commit already has a completed, green run of CI (.github/workflows/ci.yml) from a push to a pre-pr/** branch of
  this repository. Only ci.yml's run is read: CodeQL and the other workflows are the pusher's to check. It asks
  the GitHub API through the GitHub CLI (`gh api`, with gh's own login). Any error, gh missing included, refuses
  the push: it fails closed.
- A push to pre-pr/** first runs the checks too slow for a commit, scoped to what the push changes (PUSH_CHECKS):
  ruff (lint and format), mypy, the offline tests of the modules the push changes (no coverage floor), the dbt
  build on the fixtures (`make transform`) and the Claude Projects kit (`make kit`) when scripts/ci_impact.py says
  CI's Checks job would run them, and mutmut's stats pass on the tests it runs (the changed tests and the tests
  of changed modules) when they read a mutated file's text (`scripts/mutate_changed.py --stats-check`), which the
  nightly mutation run needs to pass for every module. The checks that take seconds run at commit instead
  (.pre-commit-config.yaml).
- A push to wip/**, dependabot/** or main, a tag, or a branch deletion passes. Run without the hook's variables
  and without --branch and --sha, it refuses.

This hook is fast feedback only, with the gaps above. The rule that counts is meant to be on the server: a
PR-branch ruleset requiring the "CI result" check on a commit before any push may move a PR branch to it, once the
maintainer applies it (docs/dev/README.md#the-pre-pr-gate).
Usage outside pre-commit: python scripts/pre_push_gate.py --branch ci/x --sha <sha> [--repo OWNER/NAME]
"""

from __future__ import annotations

import argparse
import functools
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# Branches the PR rule leaves alone; every other branch is a PR branch, so a new prefix is covered by default.
EXEMPT_PREFIXES = ("wip/", "dependabot/")
EXEMPT_BRANCHES = frozenset({"main"})
PRE_PR = "pre-pr/"
ZERO_SHA = "0" * 40
SHA = re.compile(r"^[0-9a-f]{40}$")
CI_WORKFLOW = ".github/workflows/ci.yml"
PER_PAGE = 100
# A commit pushed to a handful of pre-pr branches has a handful of runs; stop paging long before anything absurd.
MAX_PAGES = 5
GetJson = Callable[[str], Any]
Run = Callable[[Sequence[str]], int]


def kind(branch: str) -> str:
    """'pr', 'pre-pr' or 'other' for a remote ref: every branch is a PR branch but pre-pr/**, the exempt ones and
    refs that are not branches (tags)."""
    if branch.startswith("refs/") and not branch.startswith("refs/heads/"):
        return "other"
    name = branch.removeprefix("refs/heads/")
    if name.startswith(PRE_PR):
        return "pre-pr"
    if name in EXEMPT_BRANCHES or name.startswith(EXEMPT_PREFIXES):
        return "other"
    return "pr"


def repo_from_url(url: str) -> str:
    """OWNER/NAME from a remote URL (https, ssh or a proxy path ending in /OWNER/NAME[.git])."""
    m = re.search(r"[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    if not m:
        raise ValueError(f"cannot tell the GitHub repository from the remote URL {url!r}")
    return f"{m[1]}/{m[2]}"


def push_runs(get_json: GetJson, repo: str, sha: str) -> list[dict[str, Any]]:
    """CI's push runs for sha, newest first (the API's order)."""
    runs: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        query = urllib.parse.urlencode({"head_sha": sha, "event": "push", "per_page": PER_PAGE, "page": page})
        body = get_json(f"/repos/{repo}/actions/workflows/{CI_WORKFLOW.rsplit('/', 1)[-1]}/runs?{query}")
        batch = body.get("workflow_runs") or []
        runs.extend(batch)
        if len(batch) < PER_PAGE:
            break
    return runs


def is_pre_pr_run(run: dict[str, Any], repo: str, sha: str) -> bool:
    """A push run of this repository's CI workflow, on a pre-pr/** branch of this repository, for exactly sha."""
    return (
        run.get("event") == "push"
        and run.get("head_sha") == sha
        and str(run.get("head_branch") or "").startswith(PRE_PR)
        and run.get("path") == CI_WORKFLOW
        and (run.get("repository") or {}).get("full_name") == repo
        and (run.get("head_repository") or {}).get("full_name") == repo
    )


def green_pre_pr_run(get_json: GetJson, repo: str, sha: str) -> dict[str, Any] | None:
    """The newest completed, successful CI run for exactly sha from a push to pre-pr/** of repo, or None."""
    if not SHA.fullmatch(sha):
        raise ValueError(f"not a full lowercase commit SHA: {sha!r}")
    for run in push_runs(get_json, repo, sha):
        if (
            is_pre_pr_run(run, repo, sha)
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
        ):
            return run
    return None


def gh_get_json(path: str) -> Any:
    """GET an API path with the GitHub CLI (`gh api`), which brings its own login."""
    proc = subprocess.run(["gh", "api", path], capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:300] or f"gh api exited {proc.returncode}")
    return json.loads(proc.stdout)


def changed_files(old: str, sha: str, run_git: Callable[[Sequence[str]], str]) -> list[str]:
    """Files the push changes: since the branch's old commit, or since its merge base with origin/main if new."""
    since = old if old and old != ZERO_SHA else run_git(["merge-base", "origin/main", sha]).strip()
    out = run_git(["diff", "--name-only", since, sha, "--"])
    return [line for line in out.splitlines() if line]


def affected_tests(files: list[str], root: Path = ROOT) -> list[str]:
    """Test modules for the changed files: changed tests/test_*.py, and tests/test_<name>.py for a changed module."""
    found = set()
    for path in files:
        p = Path(path)
        if path.startswith("tests/") and p.name.startswith("test_") and p.suffix == ".py":
            found.add(path)
        elif p.suffix == ".py" and path.startswith(("src/", "eval/", "scripts/", "tools/")):
            candidate = f"tests/test_{p.stem}.py"
            if (root / candidate).is_file():
                found.add(candidate)
    return sorted(p for p in found if (root / p).is_file())


# Every check a pre-pr push can run, by name. tests/test_ci_hooks.py maps each step of CI's Checks job to one of
# these or to a pre-commit hook, so a new CI check needs a local one (or a stated reason it has none).
PUSH_CHECKS = ("ruff", "ruff format", "mypy", "tests", "dbt build", "Projects kit", "mutmut stats")
Impact = Callable[[list[str]], tuple[bool, bool]]


@functools.cache
def _ci_impact_module() -> ModuleType:
    """scripts/ci_impact.py, loaded once from its file. It puts scripts/ on sys.path to import its sibling
    mutate_changed; that entry is taken out again, so no script can shadow a library module for the rest of the
    process."""
    spec = importlib.util.spec_from_file_location("_pre_push_ci_impact", ROOT / "scripts" / "ci_impact.py")
    if spec is None or spec.loader is None:
        raise ImportError("scripts/ci_impact.py cannot be loaded")
    ci = importlib.util.module_from_spec(spec)
    path = list(sys.path)
    sys.modules[spec.name] = ci  # its dataclasses look their module up here
    try:
        spec.loader.exec_module(ci)
    finally:
        sys.modules.pop(spec.name, None)
        sys.path[:] = path
    return ci


def ci_impact(files: list[str]) -> tuple[bool, bool]:
    """(dbt, kit): whether CI's Checks job would build dbt and the kit for these files (scripts/ci_impact.py)."""
    result = _ci_impact_module().impact(files, ROOT)
    return result.full or result.dbt, result.full or result.kit


def push_steps(files: list[str], tests: list[str], impact: Impact) -> list[tuple[str, list[str]]]:
    """The checks for a pre-pr push of `files`, named as in PUSH_CHECKS, in the order they run."""
    steps: list[tuple[str, list[str]]] = [
        ("ruff", ["uv", "run", "ruff", "check", "src", "tests", "eval", "tools"]),
        ("ruff format", ["uv", "run", "ruff", "format", "--check", "src", "tests", "eval", "tools"]),
        ("mypy", ["uv", "run", "mypy"]),
    ]
    if tests:
        steps.append(
            (
                "tests",
                ["uv", "run", "pytest", "-m", "not network", "-q", "-x", "-p", "no:cacheprovider", *tests],
            )
        )
    dbt, kit = impact(files)
    if dbt:
        steps.append(("dbt build", ["make", "--no-print-directory", "transform"]))
    if kit:
        steps.append(("Projects kit", ["make", "--no-print-directory", "kit"]))
    if tests:
        cmd = ["uv", "run", "python", "scripts/mutate_changed.py", "--stats-check", *tests]
        steps.append(("mutmut stats", cmd))
    return steps


def fast_checks(
    tests: list[str], run: Run, files: list[str] | None = None, impact: Impact | None = None
) -> int:
    """push_steps for the changed files; stops at the first failure."""
    for _name, step in push_steps(files or [], tests, impact or ci_impact):
        print("==> " + " ".join(step), file=sys.stderr)
        code = run(step)
        if code != 0:
            print(
                f"Push refused: `{' '.join(step)}` failed. Fix it, commit, and push again.", file=sys.stderr
            )
            return code
    if not tests:
        print(
            "No test module matches the changed files; CI runs the whole suite on the pre-pr push.",
            file=sys.stderr,
        )
    return 0


def check_pr_push(get_json: GetJson, repo: str, branch: str, sha: str) -> int:
    try:
        run = green_pre_pr_run(get_json, repo, sha)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, AttributeError, TypeError) as e:
        print(
            f"Push to {branch} refused: could not ask GitHub whether {sha[:12]} passed on pre-pr/ "
            f"({type(e).__name__}: {e}). Try again when GitHub answers; nothing was pushed.",
            file=sys.stderr,
        )
        return 1
    if run is None:
        print(
            f"Push to {branch} refused: {sha[:12]} has no completed, all-green CI run on a pre-pr/ branch.\n"
            f"Run the fast checks, push this commit to pre-pr/{branch.removeprefix('refs/heads/')}, wait for every "
            "check to go green, then push the same commit here (docs/dev/README.md#the-pre-pr-gate).",
            file=sys.stderr,
        )
        return 1
    print(
        f"{sha[:12]} passed CI on {run.get('head_branch')} (run {run.get('id')}); push allowed.",
        file=sys.stderr,
    )
    return 0


def _git(args: Sequence[str]) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def _run(cmd: Sequence[str]) -> int:
    # Without git's hook variables (GIT_DIR, GIT_INDEX_FILE, ...): a test that builds a throwaway repository must
    # not reach the repository being pushed.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(list(cmd), cwd=ROOT, check=False, env=env).returncode


def main(
    argv: list[str] | None = None,
    get_json: GetJson | None = None,
    run: Run = _run,
    run_git: Callable[[Sequence[str]], str] = _git,
    impact: Impact | None = None,
) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--branch", default=os.environ.get("PRE_COMMIT_REMOTE_BRANCH", ""))
    ap.add_argument("--sha", default=os.environ.get("PRE_COMMIT_TO_REF", ""))
    ap.add_argument("--from-sha", default=os.environ.get("PRE_COMMIT_FROM_REF", ""))
    ap.add_argument("--repo", default="")
    a = ap.parse_args(argv)
    if not a.branch or not a.sha:
        print(
            "Push refused: the hook was not told where the push goes. Run it from `git push` (make hooks installs"
            " it), or pass --branch and --sha.",
            file=sys.stderr,
        )
        return 1
    if a.sha == ZERO_SHA:
        return 0  # a branch deletion
    what = kind(a.branch)
    if what == "pr":
        try:
            repo = a.repo or repo_from_url(os.environ.get("PRE_COMMIT_REMOTE_URL", ""))
        except ValueError as e:
            print(f"Push to {a.branch} refused: {e}. Pass --repo OWNER/NAME.", file=sys.stderr)
            return 1
        return check_pr_push(get_json or gh_get_json, repo, a.branch, a.sha)
    if what == "pre-pr":
        try:
            files = changed_files(a.from_sha, a.sha, run_git)
        except subprocess.CalledProcessError as e:
            print(
                f"Push refused: could not list the changed files ({e}). Run git fetch origin main.",
                file=sys.stderr,
            )
            return 1
        return fast_checks(affected_tests(files), run, files, impact)
    return 0


if __name__ == "__main__":
    sys.exit(main())
