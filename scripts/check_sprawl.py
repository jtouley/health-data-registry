#!/usr/bin/env python3
"""Ratchet on test and code sprawl: existing debt is listed in a baseline, anything new fails.

Checks (keys are line-number free, so editing a file does not churn the baseline):

  test-imports    a test_*.py module imports from another test_*.py module. Shared setup belongs in
                  conftest.py or a helper module, not in a sibling test file.
  fixture-dupes   one fixture name is defined in more than one file (a copy, or a shadow of conftest).
  dead-code       vulture, configured in pyproject.toml [tool.vulture].            (--ci only)
  dead-fixtures   pytest --dead-fixtures (pytest-deadfixtures): fixtures nothing requests. (--ci only)

The fast checks (the first two) read only the AST of the tests tree and take well under a second, so
pre-commit runs them on every commit that touches tests. --ci adds the two that need vulture and pytest.

The baseline only shrinks. A key in the baseline that no longer occurs also fails, so fixing a finding
means removing it from the baseline (`--update`) in the same change; nothing fixed can quietly return.

Usage:
  check_sprawl.py            fast checks
  check_sprawl.py --ci       every check
  check_sprawl.py --only dead-fixtures   just the named checks
  check_sprawl.py --update   rewrite the baseline from the current tree (every check)

Settings (pyproject.toml, all optional):
  [tool.check_sprawl]
  tests = "tests"                       # tests root
  baseline = ".sprawl-baseline.json"
  checks = ["test-imports", "fixture-dupes", "dead-code", "dead-fixtures"]
  pytest_args = []                      # extra args for the pytest --dead-fixtures run
  dead_code_kinds = ["function", ...]     # count only these vulture findings (default: all)
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

ROOT = Path.cwd()
FAST = ("test-imports", "fixture-dupes")
ALL = (*FAST, "dead-code", "dead-fixtures")


def settings() -> dict[str, object]:
    pyproject = ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text()) if pyproject.exists() else {}
    return dict(data.get("tool", {}).get("check_sprawl", {}))


def test_files(tests: Path) -> list[Path]:
    return sorted(p for p in tests.rglob("*.py") if ".venv" not in p.parts)


def parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return None


def is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if ast.unparse(target).split(".")[-1] == "fixture":
            return True
    return False


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def imported_modules(node: ast.AST) -> list[str]:
    """Every module name an import statement can bind, including `from tests import test_x`."""
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    base = node.module or ""
    # `from tests import test_x` and `from . import test_x`
    return ([base] if base else []) + [f"{base}.{a.name}".lstrip(".") for a in node.names]


def test_modules_imported(path: Path, tree: ast.Module) -> set[str]:
    """The other test_* modules that one test file imports from."""
    lasts = (mod.split(".")[-1] for node in ast.walk(tree) for mod in imported_modules(node))
    return {last for last in lasts if last.startswith("test_") and last != path.stem}


def check_test_imports(tests: Path) -> set[str]:
    found: set[str] = set()
    for path in test_files(tests):
        if path.name.startswith("test_") and (tree := parse(path)) is not None:
            found |= {f"{rel(path)} -> {last}" for last in test_modules_imported(path, tree)}
    return found


def check_fixture_dupes(tests: Path) -> set[str]:
    where: dict[str, set[str]] = defaultdict(set)
    for path in test_files(tests):
        if (tree := parse(path)) is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and is_fixture(node):
                where[node.name].add(rel(path))
    return {f"{name} @ {f}" for name, files in where.items() if len(files) > 1 for f in files}


VULTURE_LINE = re.compile(r"^(?P<file>[^:]+):\d+: (?P<what>.+?) \(\d+% confidence")


def check_dead_code(_: Path) -> set[str]:
    proc = subprocess.run(
        [sys.executable, "-m", "vulture"], capture_output=True, text=True, cwd=ROOT, check=False
    )
    if proc.returncode not in (0, 3):  # 3 = dead code found
        sys.exit(f"vulture failed ({proc.returncode}):\n{proc.stderr or proc.stdout}")
    # dead_code_kinds narrows what counts, e.g. ["function", "method", "class", "unreachable"]: in pydantic and pytest
    # code, "unused variable" and "unused attribute" are mostly model fields and side-effect fixtures. Unset: all.
    kinds = settings().get("dead_code_kinds")
    wanted = tuple(str(k) for k in kinds) if isinstance(kinds, list) else None
    found = {
        f"{m['file']}: {m['what']}" for line in proc.stdout.splitlines() if (m := VULTURE_LINE.match(line))
    }
    return {
        k for k in found if wanted is None or k.split(": ", 1)[1].removeprefix("unused ").startswith(wanted)
    }


FIXTURE_LINE = re.compile(r"^Fixture name: (?P<name>\w+), location: (?P<file>[^:]+):\d+")


def check_dead_fixtures(_: Path) -> set[str]:
    configured = settings().get("pytest_args", [])
    extra = [str(a) for a in configured] if isinstance(configured, list) else []
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--dead-fixtures", "-p", "no:cacheprovider", "-q", *extra],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    # 0 = none dead, 11 = some dead; anything else (collection errors, 4 = usage) makes the result untrustworthy:
    # a test that fails to import makes every fixture only it uses look dead.
    if proc.returncode not in (0, 11):
        sys.exit(
            f"pytest --dead-fixtures failed ({proc.returncode}):\n{proc.stdout[-4000:]}{proc.stderr[-2000:]}"
        )
    return {
        f"{m['file']}::{m['name']}" for line in proc.stdout.splitlines() if (m := FIXTURE_LINE.match(line))
    }


CHECKS: dict[str, Callable[[Path], set[str]]] = {
    "test-imports": check_test_imports,
    "fixture-dupes": check_fixture_dupes,
    "dead-code": check_dead_code,
    "dead-fixtures": check_dead_fixtures,
}

HINTS = {
    "test-imports": "move the shared names into conftest.py or a helper module under tests/ and import that",
    "fixture-dupes": "reuse or extend the existing fixture (a factory fixture or parametrize) instead of a copy",
    "dead-code": "delete it; if something calls it by name, add it to [tool.vulture] ignore_names",
    "dead-fixtures": "delete the fixture (and any doc that tells people to use it)",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--ci", action="store_true", help="run every check, including vulture and pytest")
    parser.add_argument("--update", action="store_true", help="rewrite the baseline from the current tree")
    parser.add_argument("--only", help="comma-separated checks to run, e.g. dead-fixtures")
    return parser.parse_args()


def enabled_checks(cfg: dict[str, object]) -> list[str]:
    listed = cfg.get("checks", ALL)
    return [str(c) for c in listed if c in CHECKS] if isinstance(listed, list | tuple) else list(ALL)


def checks_to_run(args: argparse.Namespace, enabled: list[str]) -> list[str]:
    if args.only:
        wanted: list[str] = args.only.split(",")
        if unknown := [c for c in wanted if c not in enabled]:
            sys.exit(f"unknown or disabled check(s): {unknown}; enabled: {enabled}")
        return wanted
    return enabled if (args.ci or args.update) else [c for c in enabled if c in FAST]


def write_baseline(
    path: Path, enabled: list[str], current: dict[str, set[str]], baseline: dict[str, list[str]]
) -> None:
    out = {name: sorted(current.get(name, set(baseline.get(name, [])))) for name in enabled}
    path.write_text(json.dumps(out, indent=2) + "\n")
    for name, keys in out.items():
        print(f"{name}: {len(keys)} in baseline")


def report(name: str, found: set[str], known: set[str], baseline_name: str) -> bool:
    """Print what changed for one check against its baseline; True when the check fails."""
    new, fixed = sorted(found - known), sorted(known - found)
    if new:
        print(f"\n{name}: {len(new)} new (fix: {HINTS[name]})")
        print("\n".join(f"  + {k}" for k in new))
    if fixed:
        print(f"\n{name}: {len(fixed)} fixed but still in {baseline_name}; run with --update to lock it in")
        print("\n".join(f"  - {k}" for k in fixed))
    if not new and not fixed:
        print(f"{name}: ok ({len(known)} baselined)")
    return bool(new or fixed)


def main() -> int:
    args = parse_args()
    cfg = settings()
    tests = ROOT / str(cfg.get("tests", "tests"))
    baseline_path = ROOT / str(cfg.get("baseline", ".sprawl-baseline.json"))
    enabled = enabled_checks(cfg)
    run = checks_to_run(args, enabled)

    baseline: dict[str, list[str]] = json.loads(baseline_path.read_text()) if baseline_path.exists() else {}
    current = {name: CHECKS[name](tests) for name in run}

    if args.update:
        write_baseline(baseline_path, enabled, current, baseline)
        return 0
    failures = [report(name, current[name], set(baseline.get(name, [])), baseline_path.name) for name in run]
    return 1 if any(failures) else 0


if __name__ == "__main__":
    sys.exit(main())
