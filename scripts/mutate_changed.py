"""Mutation-test the modules a change touches (spec: mutation tests on changed functions, during development).

Usage:
  python scripts/mutate_changed.py [--base origin/main] [--floor 70] [--all]       # local: `make mutate`
  python scripts/mutate_changed.py --list [--base origin/main] [--all] [--queue F] [--github-output F]  # CI: shards
  python scripts/mutate_changed.py --module SHARD --base SHA --report out.json     # CI: one shard
  python scripts/mutate_changed.py --aggregate DIR --expect '["m", ...]'           # CI: floor on the total

Finds the Python modules under src/ and eval/ changed since --base (merge-base), runs mutmut on the functions the
change touches (changed_functions: a function holding a changed line, or reading a module-level name a changed
line defines; every function of a new file; --all: every function), prints each mutant it did not kill, and fails
when the share of killed mutants among all of them is below --floor. Every status but `killed` and `caught by type check` counts against the score: `no tests`, `skipped`
and `timeout` are mutants nothing noticed.
A survivor means a test suite that would not notice that change to the code: add or sharpen a test, or say in
the PR why the mutant is equivalent.

CI shards the run, one job per shard, and the aggregate step applies the floor to the summed counts. The shards
of a diff-scoped module are named `<module>#<k>of<n>@<split>~<size>` (split_module, split_hash), `#1of1` included;
only a whole module (--all) that fits one shard is named after the module alone. Each shard is a set of mutmut
name globs, one per top-level function or method (`<module>.x_f__mutmut_*`, `<module>.xǁClassǁm__mutmut_*`), and a
function too big for one shard is split by the last digit of its mutant numbers (`<module>.x_f__mutmut_*[0123]`).
The split is computed from the module's source, the changed functions and the id's size, with the standard library,
so every shard (given the same --base) computes the one --list did, and <split> is a hash of it: a shard whose
module now splits differently (the source or the scope changed, or another Python's ast) is refused. A
shard of a split module checks that every mutant of the module matches exactly one shard of the split, and fails
if one does not. A shard none of whose names matches a generated mutant has nothing to mutate, and passes.

The shard size comes from the work and control_plane/mutation.toml (load_config): the smallest size, at or above a
floor, whose shards fit the jobs of one run, never larger than one job's time budget allows at the measured
throughput. --list never fails for the size of the work.

A plan is partial only when the work does not fit even at the largest size. A partial run mutates whole modules
while they fit and nothing of the rest: it says which it leaves out, its workflow run ends red, and the base stays
where it was. The next run takes what was left out first (--queue, oldest first), so successive runs rotate through
the modules; no one run covers the whole range, their scores are never added up, and a module too big to fit a run
on its own is never mutated (the report names it). A local run has no job limit.

It fails closed: a shard whose baseline failed, whose run left mutants not checked, interrupted or crashed
(segfault), whose module has a mutant no shard covers, or that left no report fails the whole check, and so does
an --expect list that names only some shards of a module. A clean run that finds no mutable function (constants
only, or every function under `# pragma: no mutate`) has nothing to mutate, and passes, in CI and locally alike.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fnmatch
import hashlib
import io
import json
import math
import re
import shutil
import signal
import subprocess
import sys
import threading
import tokenize
import tomllib
from collections.abc import Collection, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "health_data_registry"
# Mutated packages: the server, and the eval scorer that decides release gates. Keep in step with
# [tool.mutmut] source_paths in pyproject.toml.
PACKAGES = (PKG, ROOT / "eval")
# Scripts that decide something on their own (which branches get deleted) are mutated too, one file each.
MUTATED_SCRIPTS = ("scripts/branch_hygiene.py",)
PACKAGE_DIRS = ("src/health_data_registry", "eval", *MUTATED_SCRIPTS)
# mutmut statuses (mutmut/stats.py). Killed ones raise the score; every other status lowers it.
KILLED_STATUSES = frozenset({"killed", "caught by type check"})
# A run that leaves any of these did not finish checking its mutants: the shard fails, whatever its score.
INCOMPLETE_STATUSES = frozenset({"not checked", "check was interrupted by user", "segfault"})
# Module names reach CI job names, artifact names and the mutmut command line: allow nothing else.
MODULE_NAME = re.compile(r"^(?:(?:health_data_registry|eval)(\.[a-z_][a-z0-9_]*)+|scripts\.branch_hygiene)$")
# A shard id: a module name, alone (the whole module) or with `#<k>of<n>@<split>~<size>` (shard k of n of the split
# at <size> estimated mutants, whose hash is <split>, split_hash). `#`, `@` and `~` are valid in a GitHub job name, an artifact name and a file name; the
# workflow and precheck quote the id wherever it reaches a shell.
SHARD_ID = re.compile(
    r"^(?P<module>[a-z_][a-z0-9_.]*)(?:#(?P<k>[1-9][0-9]*)of(?P<n>[1-9][0-9]*)(?:@(?P<split>[0-9a-f]{12})(?:~(?P<size>[1-9][0-9]*))?)?)?$"
)
# mutmut's message when no generated mutant matches the names it was given (mutmut/__main__.py). It comes after
# the stats run, so the baseline passed: the shard has nothing to mutate.
NOTHING_MATCHES = "Filtered for specific mutants, but nothing matches"
# What mutmut never mutates (mutmut/mutation/file_mutation.py): these functions, these calls with their arguments,
# and these methods of an enum class.
NEVER_MUTATE_FUNCTION_NAMES = frozenset({"__getattribute__", "__setattr__", "__new__"})
NEVER_MUTATE_FUNCTION_CALLS = frozenset({"len", "isinstance"})
NEVER_MUTATE_ENUM_FUNCTION_NAMES = frozenset({"__init__", "_generate_next_value_"})
ENUM_BASE_NAMES = frozenset({"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"})
# coverage.py's default exclusion; mutmut ignores the statements it excludes, as under `# pragma: no mutate block`.
NO_COVER = re.compile(r"#\s*(pragma|PRAGMA)[:\s]?\s*(no|NO)\s*(cover|COVER)")
# mutmut's separator in a method's mutant name, x<SEP>Class<SEP>method (mutmut CLASS_NAME_SEPARATOR, U+01C1).
SEP = "ǁ"

# GitHub's limit on the jobs one workflow matrix generates: the default of the config's github_matrix_job_limit.
GITHUB_MATRIX_JOB_LIMIT = 256
# Every size and time limit of a plan (hard rule 16). The keys, and where their figures come from, are in the file.
CONFIG = ROOT / "control_plane" / "mutation.toml"
DIGITS = "0123456789"


@dataclass(frozen=True)
class Config:
    """control_plane/mutation.toml, read and checked (load_config)."""

    github_matrix_job_limit: int
    jobs_per_run: int
    shard_minutes: int
    setup_minutes: float
    estimate_error: float
    min_shard_minutes: float
    mutants_per_minute: float
    slow_modules: dict[str, float]

    def rate(self, module: str) -> float:
        """The module's throughput, in mutants a minute."""
        return self.slow_modules.get(module, self.mutants_per_minute)

    def size(self, module: str, base: int) -> int:
        """The module's shard size, in estimated mutants, when an ordinary module's is `base`: smaller in
        proportion for a slow one, so both take as long."""
        return max(1, int(base * self.rate(module) / self.mutants_per_minute))

    @property
    def smallest(self) -> int:
        """An ordinary module's smallest shard size."""
        return max(1, round(self.min_shard_minutes * self.mutants_per_minute))

    @property
    def largest(self) -> int:
        """An ordinary module's largest shard size: what still ends inside shard_minutes if the estimate is low."""
        minutes = (self.shard_minutes - self.setup_minutes) / self.estimate_error
        return int(minutes * self.mutants_per_minute)


def load_config() -> Config:
    """CONFIG, checked. A ValueError, in plain words, for a missing file or key or a value that can't be right."""
    where = f"control_plane/{CONFIG.name}"
    try:
        data = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"{where} could not be read ({type(e).__name__}).") from None

    def number(key: str, value: object, whole: bool = False) -> Any:
        kinds = int if whole else (int, float)
        if isinstance(value, bool) or not isinstance(value, kinds) or not 0 < value < math.inf:
            kind = "a whole number" if whole else "a number"
            raise ValueError(f"{where}: {key} must be {kind} above 0, not {value!r}.")
        return value

    data.setdefault("github_matrix_job_limit", GITHUB_MATRIX_JOB_LIMIT)
    slow = data.get("slow_modules", {})
    if not isinstance(slow, dict):
        raise ValueError(f"{where}: slow_modules must be a table of module to mutants a minute.")
    whole = ("github_matrix_job_limit", "jobs_per_run", "shard_minutes")
    other = ("setup_minutes", "estimate_error", "min_shard_minutes", "mutants_per_minute")
    values = {k: number(k, data.get(k), k in whole) for k in (*whole, *other)}
    values["slow_modules"] = {m: number(f"slow_modules.{m}", v) for m, v in slow.items()}
    config = Config(**values)
    if config.jobs_per_run > config.github_matrix_job_limit:
        raise ValueError(f"{where}: jobs_per_run is over github_matrix_job_limit.")
    if config.largest < config.smallest:
        raise ValueError(f"{where}: shard_minutes leaves no room for min_shard_minutes.")
    return config


@dataclass
class ShardResult:
    """What one mutmut run checked. baseline_ok is False when the tests failed on the unmutated copy.

    survived counts every mutant not killed (survived, timeout, no tests, skipped, ...); incomplete counts the
    ones the run never finished (not checked, interrupted, segfault), which fail the shard. survivors holds
    one `name: status` line per mutant not killed. unassigned holds the module's mutants that match no shard of
    the split, or more than one; any fails the shard.
    """

    modules: list[str]
    killed: int = 0
    survived: int = 0
    baseline_ok: bool = True
    survivors: list[str] = field(default_factory=list)
    incomplete: int = 0
    unassigned: list[str] = field(default_factory=list)

    @property
    def checked(self) -> int:
        return self.killed + self.survived


def merge_base(base: str) -> str:
    """The commit HEAD branched from `base` (git merge-base). A ValueError when git finds none: diffing against
    the tip of `base` would count the base branch's newer changes as this branch's."""
    found = subprocess.run(
        ["git", "merge-base", base, "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False
    ).stdout.strip()
    if not found:
        raise ValueError(
            f"No merge base of {base} and HEAD, so the changed functions are unknown. Fetch {base} and more"
            " history (git fetch --unshallow, or a deeper fetch) and run again."
        )
    return found


def changed_modules(base: str) -> list[str]:
    merge_base_ = merge_base(base)
    out = subprocess.run(
        ["git", "diff", "--name-only", merge_base_, "--", *PACKAGE_DIRS],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", *PACKAGE_DIRS],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    return sorted(
        {_module(p) for p in (out + untracked).split() if p.endswith(".py") and (ROOT / p).exists()}
    )


def _module(path: str) -> str:
    """src/health_data_registry/x.py -> health_data_registry.x; eval/x.py -> eval.x."""
    rel = Path(path).with_suffix("")
    if rel.parts[0] == "src":
        rel = rel.relative_to("src")
    return ".".join(rel.parts)


def module_path(module: str) -> Path:
    """health_data_registry.x -> src/health_data_registry/x.py; eval.x -> eval/x.py."""
    parts = module.split(".")
    base = ROOT / "src" if parts[0] == "health_data_registry" else ROOT
    return base.joinpath(*parts[:-1], parts[-1] + ".py")


# Diff scope: only the functions a change touches -----------------------------------------------------------

# Module -> the mutmut keys of its changed functions, for the modules set_scope scoped. A module not in it is
# mutated whole (`--all`). module_shards, shard_ids, shard_globs and run_mutmut all read it, so --list, every
# shard and the local run split the same functions.
SCOPE: dict[str, frozenset[str]] = {}
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")


def changed_lines(path: str, base_commit: str) -> set[int] | None:
    """The lines of `path` (in the working tree) a change since `base_commit` added or edited, and, for a pure
    deletion, the lines on either side of it. None when the file is new there (untracked, or added since the
    base), so every function in it counts as changed. --no-renames makes a moved file a new one."""
    status = subprocess.run(
        ["git", "diff", "--name-status", "--no-renames", base_commit, "--", path],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    if status and status[0].startswith("A"):
        return None
    if not status:  # unchanged since the base, or untracked (new)
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", path], cwd=ROOT, capture_output=True, check=False
        ).returncode == 0  # fmt: skip
        return set() if tracked else None
    diff = subprocess.run(
        ["git", "diff", "-U0", "--no-renames", "--no-color", base_commit, "--", path],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    lines: set[int] = set()
    for line in diff.splitlines():
        m = HUNK.match(line)
        if not m:
            continue
        start, count = int(m["start"]), int(m["count"] if m["count"] is not None else 1)
        lines.update(range(start, start + count) if count else (start, start + 1))
    return lines


FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def mutmut_functions(tree: ast.Module) -> Iterator[tuple[str, FunctionNode, ast.ClassDef | None]]:
    """(mutmut key, function, its class or None) for the top-level functions (`x_f`) and the methods of top-level
    classes (`xǁClassǁm`), in source order. A nested function is part of its outer one, as in mutmut. Both the
    diff scope (function_spans) and the split (mutated_functions) take their keys from here."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield f"x_{node.name}", node, None
        elif isinstance(node, ast.ClassDef):
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield f"x{SEP}{node.name}{SEP}{m.name}", m, node


def _span(fn: FunctionNode) -> tuple[int, int]:
    first = min([fn.lineno, *(d.lineno for d in fn.decorator_list)])
    return first, fn.end_lineno or fn.lineno


def function_spans(source: str) -> dict[str, list[tuple[int, int]]]:
    """The lines each mutmut key spans (decorators included), with the keys mutated_functions uses: top-level
    functions and the methods of top-level classes. An `@overload`ed name has one span per definition."""
    out: dict[str, list[tuple[int, int]]] = {}
    for key, fn, _ in mutmut_functions(ast.parse(source)):
        out.setdefault(key, []).append(_span(fn))
    return out


def _loads(nodes: list[ast.AST]) -> set[str]:
    """The names these nodes read (ast.Name in a Load context), nested functions included."""
    return {
        n.id
        for node in nodes
        for n in ast.walk(node)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }


def _binds(stmt: ast.stmt) -> set[str]:
    """The module-level names a top-level statement (not a class) defines: assignment targets, imports, and the
    functions and classes it defines (under `if`, `try`, ...)."""
    out: set[str] = set()
    for n in ast.walk(stmt):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            out.add(n.id)
        elif isinstance(n, ast.alias):
            out.add((n.asname or n.name).split(".")[0])
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
    return out


def _class_level(cls: ast.ClassDef) -> list[ast.AST]:
    """A class's own code outside its methods: bases, keywords, decorators and the class-body statements."""
    body = [s for s in cls.body if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return [*cls.bases, *cls.keywords, *cls.decorator_list, *body]


def changed_functions(source: str, lines: set[int] | None) -> frozenset[str]:
    """The keys of the functions a change touches; every function when `lines` is None (a new file).

    A function holding a changed line is in. mutmut mutates function bodies only, so a change outside every
    function (a constant such as an allowlist, an import, a class attribute) makes no mutant of its own; instead
    the functions it can change the behaviour of are in: every function that reads a module-level name a changed
    statement defines, through other module-level definitions built from it (`_ALL = _A + _B`), and every method of
    a class whose own code (outside its methods) changed. A changed top-level statement that defines nothing (a
    bare call) puts every function in. A changed docstring, comment or blank line puts none in."""
    tree = ast.parse(source)
    functions = list(mutmut_functions(tree))
    if lines is None:
        return frozenset(k for k, _, _ in functions)
    spans = [_span(fn) for _, fn, _ in functions]
    inside = {n for n in lines if any(a <= n <= b for a, b in spans)}
    scope = {
        k for (k, _, _), (a, b) in zip(functions, spans, strict=True) if any(a <= n <= b for n in inside)
    }
    outside = lines - inside
    if not outside:
        return frozenset(scope)

    def touched(stmt: ast.stmt) -> bool:
        return any(stmt.lineno <= n <= (stmt.end_lineno or stmt.lineno) for n in outside)

    names: set[str] = set()
    classes: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) or not touched(stmt):
            continue  # a function's own lines are in its span, decorators included
        if isinstance(stmt, ast.ClassDef):
            classes.add(stmt.name)
            names.add(stmt.name)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue  # a docstring
        elif bound := _binds(stmt):
            names |= bound
        else:  # a top-level statement that defines nothing, such as a registration call: anything may change
            return frozenset(k for k, _, _ in functions)
    grew = True
    while grew:  # module-level definitions built from a changed name change too
        grew = False
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(stmt, ast.ClassDef):
                if stmt.name not in classes and _loads(_class_level(stmt)) & names:
                    classes.add(stmt.name)
                    names.add(stmt.name)
                    grew = True
            elif _loads([stmt]) & names and not _binds(stmt) <= names:
                names |= _binds(stmt)
                grew = True
    for key, fn, cls in functions:
        if (cls is not None and cls.name in classes) or _loads([fn]) & names:
            scope.add(key)
    return frozenset(scope)


def set_scope(mods: list[str], base: str) -> None:
    """Scope each module to the functions changed since the merge base of `base` and HEAD. A changed module that
    scopes to no function is named on stderr (stdout carries --list's JSON), so a run with no shard says why."""
    commit = merge_base(base)
    for module in mods:
        path = module_path(module)
        rel = str(path.relative_to(ROOT))
        SCOPE[module] = changed_functions(path.read_text(encoding="utf-8"), changed_lines(rel, commit))
        if not SCOPE[module]:
            print(
                f"{module} changed, but no function holds or reads the change (only comments, docstrings or"
                " unused definitions), so it has no mutant to test.",
                file=sys.stderr,
            )


def mutant_key(name: str, module: str) -> str:
    """`<module>.<key>__mutmut_<n>` -> <key>; '' for a name of another module."""
    if not name.startswith(module + "."):
        return ""
    return name[len(module) + 1 :].rpartition("__mutmut_")[0]


def select_modules(mods: list[str]) -> list[str]:
    """The modules to mutate: sorted, without package __init__ files. A strange file name is an error."""
    picked = sorted({m for m in mods if not m.endswith("__init__")})
    bad = [m for m in picked if not MODULE_NAME.fullmatch(m)]
    if bad:
        raise ValueError(f"not a plain module name: {', '.join(bad)}")
    return picked


# Splitting a module into shards ----------------------------------------------------------------------------


def _skipped_by_mutmut(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """mutmut leaves decorated functions alone, except a lone @staticmethod or @classmethod."""
    decs = fn.decorator_list
    if not decs:
        return False
    return not (
        len(decs) == 1 and isinstance(decs[0], ast.Name) and decs[0].id in ("staticmethod", "classmethod")
    )


def _pragma_kind(comment: str) -> str | None:
    """'block', 'start', 'end' or 'bare' for a `# pragma: no mutate` comment, else None (as mutmut reads it)."""
    if "# pragma:" not in comment or "no mutate" not in comment:
        return None
    tokens = comment.partition("no mutate")[-1].strip().lstrip(": ").split(",", 1)[0].split()
    return tokens[0] if tokens and tokens[0] in ("block", "start", "end") else "bare"


def _spans(stmts: list[ast.stmt]) -> set[int]:
    return {n for s in stmts for n in range(s.lineno, (s.end_lineno or s.lineno) + 1)}


def _end(node: ast.AST) -> int:
    return getattr(node, "end_lineno", None) or 0


def _bodies(node: ast.AST) -> list[list[ast.stmt]]:
    out = [
        getattr(node, f) for f in ("body", "orelse", "finalbody") if isinstance(getattr(node, f, None), list)
    ]
    out += [h.body for h in getattr(node, "handlers", [])] + [c.body for c in getattr(node, "cases", [])]
    return [b for b in out if b and isinstance(b[0], ast.stmt)]


def ignored_lines(source: str, tree: ast.Module) -> set[int]:
    """The lines mutmut does not mutate: under `# pragma: no mutate` (bare, block, start ... end) or excluded
    from coverage (`# pragma: no cover`). An estimate for the split only; mutmut itself decides what it mutates."""
    stmts = [n for n in ast.walk(tree) if isinstance(n, ast.stmt)]
    compound = [(n, b[0][0].lineno) for n in [tree, *stmts] if (b := _bodies(n))]
    lines = source.splitlines()
    out: set[int] = set()
    start: int | None = None
    try:
        comments = [
            t for t in tokenize.generate_tokens(io.StringIO(source).readline) if t.type == tokenize.COMMENT
        ]
    except (tokenize.TokenError, SyntaxError):
        return out
    for tok in comments:
        line = tok.start[0]
        standalone = not lines[line - 1][: tok.start[1]].strip()
        kind = _pragma_kind(tok.string)
        if NO_COVER.search(tok.string) and not standalone:
            out |= _spans([s for s in stmts if s.lineno == line])
            continue
        if kind == "bare":
            out.add(line)
        elif kind == "start":
            start = line
        elif kind == "end" and start is not None:
            out.update(range(start, line + 1))
            start = None
        elif kind == "block" and not standalone:
            # on a compound statement's header: the whole statement
            out |= _spans(
                [n for n, first in compound if isinstance(n, ast.stmt) and n.lineno <= line < first]
            )
            out.add(line)
        elif kind == "block":
            # on a line of its own: the rest of the innermost block that holds it
            holders = [n for n, _ in compound if n is tree or getattr(n, "lineno", 0) < line <= _end(n)]
            inner = max(holders, key=lambda n: getattr(n, "lineno", 0))
            out |= _spans([s for b in _bodies(inner) for s in b if s.lineno > line])
            out.add(line)
    return out


def _never_mutated_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in NEVER_MUTATE_FUNCTION_CALLS
    )


def estimate_mutants(
    fn: ast.FunctionDef | ast.AsyncFunctionDef, ignored_at: frozenset[int] = frozenset()
) -> int:
    """About how many mutants mutmut makes of one function: its constants, call arguments, operators,
    comparisons, assignments and conditional expressions, leaving out the docstring, annotations, decorators,
    `len` and `isinstance` calls, and lines in `ignored_at` (ignored_lines). 0 for a function mutmut never mutates.
    Only the balance of the split depends on it, never which mutants are run or counted."""
    if _skipped_by_mutmut(fn) or fn.name in NEVER_MUTATE_FUNCTION_NAMES:
        return 0
    ignored: set[int] = set()
    if fn.body and isinstance(fn.body[0], ast.Expr) and isinstance(fn.body[0].value, ast.Constant):
        ignored.add(id(fn.body[0].value))
    for node in ast.walk(fn):
        for sub in (getattr(node, "annotation", None), getattr(node, "returns", None)):
            if isinstance(sub, ast.AST):
                ignored.update(id(n) for n in ast.walk(sub))
        if _never_mutated_call(node) or (node is not fn and getattr(node, "lineno", None) in ignored_at):
            ignored.update(id(n) for n in ast.walk(node))
    n = 0
    for node in ast.walk(fn):
        if id(node) in ignored:
            continue
        if isinstance(node, ast.Constant):
            n += 1
        elif isinstance(node, ast.Call):
            n += len(node.args) + len(node.keywords)
        elif isinstance(node, (ast.BinOp, ast.UnaryOp, ast.AugAssign, ast.Lambda, ast.Break, ast.Continue)):
            n += 1
        elif isinstance(node, ast.BoolOp):
            n += len(node.values) - 1
        elif isinstance(node, ast.Compare):
            n += len(node.ops)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            n += 1
        elif isinstance(node, ast.IfExp):
            n += 2
    return n


def mutated_functions(source: str) -> list[tuple[str, int]]:
    """(mutmut key, estimated mutants) for every function mutmut can mutate, in source order: the top-level
    functions (`x_f`) and the methods of top-level classes (`xǁClassǁm`). A nested function is part of its outer
    one, as in mutmut. A name defined more than once (`@overload` stubs and the function itself) is one key, with
    the estimates summed, so each mutant name falls in one shard. A function mutmut never mutates (under
    `# pragma: no mutate`, `__new__`, an enum's `__init__`, ...) weighs 0."""
    tree = ast.parse(source)
    ignored = frozenset(ignored_lines(source, tree))
    out: dict[str, int] = {}

    def add(key: str, fn: ast.FunctionDef | ast.AsyncFunctionDef, never: bool = False) -> None:
        out[key] = out.get(key, 0) + (0 if never else estimate_mutants(fn, ignored))

    for key, fn, cls in mutmut_functions(tree):
        enum = cls is not None and any(
            (b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", None)) in ENUM_BASE_NAMES
            for b in cls.bases
        )
        add(key, fn, enum and fn.name in NEVER_MUTATE_ENUM_FUNCTION_NAMES)
    return list(out.items())


def digit_groups(parts: int) -> list[str]:
    """The ten last digits in `parts` contiguous groups, as even as possible: 3 -> 0123, 456, 789."""
    size, extra = divmod(len(DIGITS), parts)
    groups, start = [], 0
    for i in range(parts):
        end = start + size + (1 if i < extra else 0)
        groups.append(DIGITS[start:end])
        start = end
    return groups


@dataclass(frozen=True)
class Unit:
    """A function's mutants, or the part of them whose number ends in one of `digits` (empty: all of them)."""

    key: str
    weight: float
    digits: str = ""

    def glob(self, module: str) -> str:
        base = f"{module}.{self.key}__mutmut_*"
        return f"{base}[{self.digits}]" if self.digits else base


def _units(functions: list[tuple[str, int]], target: int) -> list[Unit]:
    out: list[Unit] = []
    for key, est in functions:
        parts = min(len(DIGITS), max(1, math.ceil(est / target)))
        if parts == 1:
            out.append(Unit(key, float(est)))
        else:
            out += [Unit(key, est / parts, d) for d in digit_groups(parts)]
    return out


def _pack(units: list[Unit], k: int) -> list[list[Unit]]:
    """Largest unit first into the lightest shard (ties go to the lower index): the same source gives the same
    shards, whatever order the functions are in."""
    bins: list[list[Unit]] = [[] for _ in range(k)]
    loads = [0.0] * k
    for u in sorted(units, key=lambda u: (-u.weight, u.key, u.digits)):
        i = min(range(k), key=lambda j: (loads[j], j))
        bins[i].append(u)
        loads[i] += u.weight
    return bins


def split_module(source: str, target: int, keys: frozenset[str] | None = None) -> list[list[Unit]]:
    """The module's shards, each a list of units; a single shard when the estimated total fits `target`.
    With `keys` (diff scope, see changed_functions), only those functions are split; with none of them in the
    module, there is no shard at all.

    Uses the fewest shards, from total / target up, whose heaviest stays within `target`, and never more shards
    than units, so no shard is empty (a function too big for one shard is at most ten units). Each function is in exactly one shard, or each of its last-digit parts is, and every mutant name ends in one
    digit, so every mutant of the module matches exactly one shard. Functions with no estimated mutant go in the
    first shard, so no shard is made of them alone.
    """
    functions = mutated_functions(source)
    if keys is not None:
        functions = [(key, est) for key, est in functions if key in keys]
        if not functions:
            return []
    total = sum(est for _, est in functions)
    if total <= target:
        return [[Unit(key, float(est)) for key, est in functions]]
    units = _units(functions, target)
    weighted = [u for u in units if u.weight > 0]
    k = min(math.ceil(total / target), len(weighted))
    while True:
        bins = _pack(weighted, k)
        if k >= len(weighted) or max(sum(u.weight for u in b) for b in bins) <= target:
            break
        k += 1
    bins = [b for b in bins if b]  # none is empty while k <= len(weighted); kept so an empty one never runs
    bins[0] += [u for u in units if u.weight <= 0]
    return bins


def module_shards(module: str, size: int | None = None) -> list[list[Unit]]:
    """The module's shards of at most `size` estimated mutants (default: the config's smallest for it): of its
    changed functions only when set_scope has scoped it, else of all of them."""
    if size is None:
        config = load_config()
        size = config.size(module, config.smallest)
    return split_module(module_path(module).read_text(encoding="utf-8"), size, SCOPE.get(module))


def split_hash(module: str, bins: list[list[Unit]]) -> str:
    """12 hex digits of the sha256 of the split's globs, shard by shard: any change to which mutants a shard runs
    changes it, so a shard listed from another version of the source (or another Python's ast) is refused."""
    globs = [[u.glob(module) for u in b] for b in bins]
    return hashlib.sha256(json.dumps(globs, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def shard_ids(module: str, bins: list[list[Unit]], size: int) -> list[str]:
    """`module` for a whole module that is one shard; `module#<k>of<n>@<split hash>~<size>` for each shard of a
    split one (split at `size`), and for every shard of a diff-scoped module (`#1of1@...` when one shard holds its
    changed functions)."""
    if len(bins) == 1 and module not in SCOPE:
        return [module]
    h = split_hash(module, bins)
    return [f"{module}#{k}of{len(bins)}@{h}~{size}" for k in range(1, len(bins) + 1)]


def _match_shard_id(shard: str) -> re.Match[str]:
    m = SHARD_ID.fullmatch(shard)
    if not m or not MODULE_NAME.fullmatch(m["module"]):
        raise ValueError(f"not a plain module name or shard id: {shard}")
    return m


def shard_split(shard: str) -> str | None:
    """The split hash an id carries (`@<hash>`), or None."""
    return _match_shard_id(shard)["split"]


def parse_shard_id(shard: str) -> tuple[str, int, int]:
    """(module, k, n) of a shard id; a bare module name is shard 1 of 1. A malformed id is a ValueError."""
    m = _match_shard_id(shard)
    if m["k"] is None:
        return m["module"], 1, 1
    k, n = int(m["k"]), int(m["n"])
    if (n < 2 and m["split"] is None) or k > n:
        raise ValueError(
            f"not a shard id: {shard} (shard k of n needs 1 <= k <= n, and n >= 2 or a split hash)"
        )
    return m["module"], k, n


def shard_globs(shard: str) -> list[str]:
    """The mutmut name globs one shard runs, never none. A ValueError when the id carries no split hash, or the
    module now splits into a different number of shards or a different split than the id says (the id was listed
    from another version of the source, or by another Python)."""
    module, k, n = parse_shard_id(shard)
    listed = shard_split(shard)
    if n == 1 and listed is None:
        if module in SCOPE:
            raise ValueError(
                f"{shard}: the module is diff-scoped, so its shard needs a split hash; list the shards again"
            )
        return [f"{module}.*"]
    if listed is None:
        raise ValueError(
            f"{shard}: a shard of a split module needs its split hash (@...); list the shards again"
        )
    return [u.glob(module) for u in listed_split(shard)[k - 1]]


def listed_split(shard: str) -> list[list[Unit]]:
    """The split a split shard's id was listed from: the module's split at the id's size, with the id's shard count
    and split hash. A ValueError when it has another (the id was listed from another version of the source, or by
    another Python)."""
    size = _match_shard_id(shard)["size"]
    module, _, n = parse_shard_id(shard)
    if size is None:
        raise ValueError(f"{shard}: a shard of a split module needs its size (~...); list the shards again")
    bins = module_shards(module, int(size))
    if len(bins) != n:
        raise ValueError(
            f"{shard}: {module} now splits into {len(bins)} shards, not {n}; list the shards again"
        )
    h = split_hash(module, bins)
    if h != shard_split(shard):
        raise ValueError(
            f"{shard}: {module} now splits differently (split {h}, listed {shard_split(shard)}): the source or the"
            " Python changed since --list; list the shards again with the same source and Python"
        )
    return bins


def unassigned_mutants(names: list[str], module: str, bins: list[list[Unit]]) -> list[str]:
    """The mutants of `module` among `names` that match no shard of the split, or more than one."""
    globs = [[u.glob(module) for u in b] for b in bins]
    out = []
    for name in names:
        if not name.startswith(module + "."):
            continue
        hits = sum(any(fnmatch.fnmatchcase(name, g) for g in shard) for shard in globs)
        if hits != 1:
            out.append(f"{name}: matches {hits} shards")
    return out


@dataclass
class Plan:
    """The shards of one run: an ordinary module's shard size, the ids, the jobs they had to fit, a job's time
    budget, and the modules there was no room for (name to the shards each would have taken), in the order the next
    run should take them. left_out is empty when the plan is complete."""

    size: int
    shards: list[str]
    jobs: int
    shard_minutes: int
    left_out: dict[str, int] = field(default_factory=dict)


def plan_shards(
    mods: list[str], changed: Collection[str] = (), limit: int | None = None, queue: Sequence[str] = ()
) -> Plan:
    """The plan for the modules to mutate, shards module by module and in order. The size is computed from the work:
    the smallest, between the config's smallest and largest, whose shards number at most `limit` (default
    jobs_per_run), starting from the work divided by the jobs. When even the largest has more, the plan is partial:
    whole modules only (aggregate refuses part of one), taken while they fit, those of `queue` first and in its
    order, then those in `changed`, then the rest by name."""
    config = load_config()
    limit = config.jobs_per_run if limit is None else limit
    picked = select_modules(mods)

    def at(base: int) -> dict[str, list[str]]:
        sizes = {m: config.size(m, base) for m in picked}
        return {m: shard_ids(m, module_shards(m, size), size) for m, size in sizes.items()}

    def count(per_module: dict[str, list[str]]) -> int:
        return sum(map(len, per_module.values()))

    size, per_module = config.largest, at(config.largest)
    if count(per_module) <= limit:  # it fits: search for the smallest size that still does
        # The work in an ordinary module's mutants (a slow module's count for more), over the jobs: no smaller fits.
        work = sum(
            u.weight * config.mutants_per_minute / config.rate(m)
            for m in picked
            for shard in module_shards(m, config.size(m, size))
            for u in shard
        )
        low = min(size, max(config.smallest, math.ceil(work / limit)))
        if count(tried := at(low)) <= limit:
            size, per_module = low, tried
        while size - low > 1:  # `size` always fits, `low` never does
            middle = (low + size) // 2
            if count(tried := at(middle)) <= limit:
                size, per_module = middle, tried
            else:
                low = middle
    age = {m: i for i, m in enumerate(queue)}
    order = sorted(picked, key=lambda m: (age.get(m, len(age)), m not in changed, m))
    kept: set[str] = set()
    room = limit
    for m in order:
        if len(per_module[m]) <= room:
            kept.add(m)
            room -= len(per_module[m])
    return Plan(
        size,
        [s for m in picked if m in kept for s in per_module[m]],
        limit,
        config.shard_minutes,
        {m: len(per_module[m]) for m in order if m not in kept},
    )


def partial_report(plan: Plan) -> str:
    """What a partial plan says about itself: how much it runs, and every module it leaves out."""
    planned = len({parse_shard_id(s)[0] for s in plan.shards})
    left = "".join(
        f"\n  left out: {m} ({n} shard{'s' if n > 1 else ''}{', too big for any run' if n > plan.jobs else ''})"
        for m, n in plan.left_out.items()
    )
    return (
        f"PARTIAL RUN: the work does not fit {plan.jobs} jobs of {plan.shard_minutes} minutes, even at the largest"
        f" shard size. Planned {len(plan.shards)} shards of {planned} modules. Not mutated by this run:"
        f" {len(plan.left_out)} modules, which the next run takes first."
        f"{left}"
    )


def list_shards(mods: list[str]) -> list[str]:
    """Every shard one run plans for the modules to mutate (plan_shards)."""
    return plan_shards(mods).shards


def all_modules() -> list[str]:
    """Every module `--all` mutates: each file of PACKAGES and MUTATED_SCRIPTS that select_modules keeps."""
    return select_modules(
        [_module(str(p.relative_to(ROOT))) for pkg in PACKAGES for p in pkg.rglob("*.py")]
        + [_module(s) for s in MUTATED_SCRIPTS]
    )


def list_json(mods: list[str]) -> str:
    """The `--list` output: one JSON array of shard ids on one line, ready for a CI matrix."""
    return _one_line(list_shards(mods))


def _one_line(items: list[str]) -> str:
    return json.dumps(items, separators=(",", ":"))


def read_queue(path: Path | None) -> list[str]:
    """The modules an earlier partial run left out, oldest first (a JSON array); none when there is no file."""
    if path is None or not path.is_file():
        return []
    queue = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(queue, list) or not all(isinstance(m, str) for m in queue):
        raise ValueError(f"{path.name} is not a JSON array of module names.")
    return queue


def print_plan(
    mods: list[str], every_module: bool, base: str, queue: Path | None, github_output: Path | None
) -> int:
    """`--list`: the matrix on stdout and what a partial plan leaves out on stderr; with `github_output`, the plan
    job's outputs too (modules, left_out, shard_minutes). With --all, a partial plan puts the modules changed since
    `base` ahead of the rest; when git can't say which those are, it says so and goes by name."""
    queued = read_queue(queue)
    plan = plan_shards(mods, () if every_module else mods, queue=queued)
    if every_module and plan.left_out:
        try:
            plan = plan_shards(mods, changed_modules(base), queue=queued)
        except (ValueError, subprocess.CalledProcessError):
            print(
                f"The modules changed since {base} are unknown (no merge base): planned by name.",
                file=sys.stderr,
            )
    matrix, left_out = _one_line(plan.shards), _one_line(list(plan.left_out))
    if plan.left_out:
        print(partial_report(plan), file=sys.stderr)
    if github_output:
        if plan.left_out:  # an annotation on the run, so whoever started it can cancel before the shards
            print(
                f"::warning::Partial mutation run: {len(plan.left_out)} modules are left out and the run will end"
                " red. Cancel it now to save the runner time.",
                file=sys.stderr,
            )
        with github_output.open("a", encoding="utf-8") as f:
            f.write(f"modules={matrix}\nleft_out={left_out}\nshard_minutes={plan.shard_minutes}\n")
    print(matrix)
    return 0


def select_shards(ids: list[str]) -> list[str]:
    """The shard ids of an --expect list, validated, without duplicates, in their order."""
    for s in ids:
        parse_shard_id(s)
    return list(dict.fromkeys(ids))


def split_gaps(expected: list[str]) -> list[str]:
    """Modules the expected ids do not cover as one whole split: some shards of n only, or mixed counts."""
    by_module: dict[str, list[tuple[int, int, str | None]]] = {}
    for s in expected:
        module, k, n = parse_shard_id(s)
        by_module.setdefault(module, []).append((k, n, shard_split(s)))
    gaps = []
    for module, kn in sorted(by_module.items()):
        counts = {(n, h) for _, n, h in kn}
        ks = sorted(k for k, _, _ in kn)
        if len(counts) != 1 or ks != list(range(1, counts.pop()[0] + 1)):
            gaps.append(f"{module}: the expected shards {ks} are not one complete split of it")
    return gaps


# Running and scoring ---------------------------------------------------------------------------------------


def parse_results(text: str, shards: list[str], globs: list[str] | None = None) -> ShardResult:
    """Count the mutants of `shards` in `mutmut results` output (`name: status` lines). Fails closed: any
    status but a kill, including one this script has never seen, counts as not killed."""
    patterns = globs if globs is not None else [g for s in shards for g in shard_globs(s)]
    r = ShardResult(modules=shards)
    for line in text.splitlines():
        name, _, status = line.strip().rpartition(": ")
        if not any(fnmatch.fnmatchcase(name, p) for p in patterns):
            continue
        if status in KILLED_STATUSES:
            r.killed += 1
            continue
        r.survived += 1
        r.survivors.append(f"{name}: {status}")
        if status in INCOMPLETE_STATUSES:
            r.incomplete += 1
    return r


# Which tests can reach a module: the static import graph ---------------------------------------------------

# The test files mutmut never runs: the --ignore entries of pytest_add_cli_args_test_selection in pyproject.toml,
# which mutmut_scope replaces with the selected files (a test checks the two match).
MUTMUT_SKIPPED_TESTS = ("tests/integration/", "tests/test_metamorphic.py", "tests/test_fuzz_harnesses.py")
# The project's top-level code directories tests can reach, by import or by loading a file by path.
LOCAL_DIRS = ("src/health_data_registry", "eval", "tools", "scripts", "fuzz", "transform", "tests")
DOTTED_NAME = re.compile(
    r"\b(?:health_data_registry|eval|tools|scripts|fuzz|transform|tests)(?:\.[A-Za-z_][A-Za-z0-9_]*)+"
)
# A Python file named in a string (`ROOT / "scripts" / "crawl_doi.py"`, "tools/readme_svg/gen.py"), as a test
# loading it by path names it (importlib's spec_from_file_location, runpy.run_path, a subprocess).
PY_FILE_NAME = re.compile(r"(?:^|/)(?P<name>[A-Za-z_][A-Za-z0-9_]*\.py)$")


def _dotted(rel: Path) -> str:
    """src/health_data_registry/x.py -> health_data_registry.x; tests/conftest.py -> tests.conftest; a package's
    __init__.py is the package."""
    parts = list(rel.with_suffix("").parts)
    if parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def local_modules(root: Path) -> dict[str, Path]:
    """Every Python module of the project that tests can import or load by path (LOCAL_DIRS)."""
    out: dict[str, Path] = {}
    for top in LOCAL_DIRS:
        for f in sorted((root / top).rglob("*.py")):
            rel = f.relative_to(root)
            if "sealed" not in rel.parts:
                out[_dotted(rel)] = rel
    return out


def imports_of(
    name: str, rel: Path, source: str, known: set[str], by_file_name: dict[str, set[str]] | None = None
) -> set[str]:
    """The project modules one file imports, statically: `import a.b`, `from a import b` (b a module or a name in
    a), relative imports, any dotted project module named in a string (monkeypatch targets, `-m` runs), and any
    project file named in a string (loaded by path; `by_file_name` maps a file name such as `gen.py` to the
    modules of that name, all of which count). Importing a.b.c imports the packages a and a.b too."""
    package = name if rel.name == "__init__.py" else name.rpartition(".")[0]
    found: set[str] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set(known)  # unreadable: assume it reaches everything
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - node.level + 1]
                mod = ".".join([*base, node.module] if node.module else base)
            else:
                mod = node.module or ""
            found.add(mod)
            found.update(f"{mod}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and by_file_name:
            m = PY_FILE_NAME.search(node.value)
            if m and m["name"] != "__init__.py":
                found.update(by_file_name.get(m["name"], ()))
    found.update(DOTTED_NAME.findall(source))
    out: set[str] = set()
    for f in found:
        parts = f.split(".")
        out.update(".".join(parts[:i]) for i in range(1, len(parts) + 1) if ".".join(parts[:i]) in known)
    return out


def import_graph(root: Path) -> tuple[dict[str, Path], dict[str, set[str]]]:
    """Every project module (local_modules) and the project modules each one imports (imports_of), files loaded by
    path included."""
    files = local_modules(root)
    known = set(files)
    by_file_name: dict[str, set[str]] = {}
    for n, rel in files.items():
        by_file_name.setdefault(rel.name, set()).add(n)
    deps = {
        n: imports_of(n, rel, (root / rel).read_text(encoding="utf-8"), known, by_file_name)
        for n, rel in files.items()
    }
    return files, deps


def importers_closure(modules: set[str], deps: dict[str, set[str]]) -> set[str]:
    """`modules` and every module that imports one of them, however indirectly."""
    importers: dict[str, set[str]] = {}
    for n, ds in deps.items():
        for d in ds:
            importers.setdefault(d, set()).add(n)
    reached = set(modules)
    todo = list(reached)
    while todo:
        for n in importers.get(todo.pop(), ()):
            if n not in reached:
                reached.add(n)
                todo.append(n)
    return reached


def test_files_reached(files: dict[str, Path], reached: set[str], skip: tuple[str, ...] = ()) -> list[str]:
    """The test files (tests/**/test_*.py) that are in `reached`, or sit under a conftest.py that is, minus any
    path starting with one of `skip`."""
    conftests = [c for c in files if c.endswith(".conftest")]
    out = []
    for n, rel in files.items():
        posix = rel.as_posix()
        if not (rel.name.startswith("test_") and posix.startswith("tests/")):
            continue
        if any(posix.startswith(x) for x in skip):
            continue
        above = {c for c in conftests if n.startswith(c.rpartition(".")[0] + ".")}
        if reached & {n, *above}:
            out.append(posix)
    return sorted(out)


def tests_reaching(modules: list[str], root: Path) -> list[str]:
    """The test files whose imports reach any of `modules`, directly or through other project modules (scripts/ and
    tools/ included, and files loaded by path) or a conftest.py above them, minus the files mutmut never runs.
    Leaving a test out can only let a mutant survive (a lower score), never count one as killed, so a narrow
    selection fails safe."""
    files, deps = import_graph(root)
    return test_files_reached(files, importers_closure(set(modules), deps), MUTMUT_SKIPPED_TESTS)


def _exit_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


TEST_SELECTION_LINE = re.compile(r"^pytest_add_cli_args_test_selection = .*$", re.MULTILINE)


@contextlib.contextmanager
def mutmut_scope(paths: list[str], tests: list[str]) -> Iterator[None]:
    """While the block runs, mutmut generates mutants for `paths` only (its `only_mutate`), and its stats run (the
    test pass before any mutant) runs only `tests` (tests_reaching) instead of every test file; with no tests, the
    configured selection stays. Both go into pyproject.toml's [tool.mutmut], the only place mutmut reads them, and
    come out again afterwards, whatever happens. Generating every module's mutants and running every test took
    most of a shard's setup. The other files are copied unmutated; the mutant names run and the scoring do not
    depend on either setting, and a test left out can only lower the score."""
    pyproject = ROOT / "pyproject.toml"
    original = pyproject.read_text(encoding="utf-8")
    if "\nonly_mutate" in original:
        raise ValueError(
            "pyproject.toml already sets only_mutate, most likely left by an interrupted run. Restore the file"
            " (git checkout -- pyproject.toml) and run again; this script sets only_mutate for each run."
        )
    header = "[tool.mutmut]\n"
    if original.count(header) != 1 or len(TEST_SELECTION_LINE.findall(original)) != 1:
        raise ValueError(
            "pyproject.toml needs exactly one [tool.mutmut] table with exactly one"
            " pytest_add_cli_args_test_selection line; check for a duplicate or a missing one."
        )
    text = original.replace(header, header + f"only_mutate = {json.dumps(paths)}\n")
    if tests:
        line = f"pytest_add_cli_args_test_selection = {json.dumps(tests)}"
        text = TEST_SELECTION_LINE.sub(lambda _: line, text)
    # SIGTERM and SIGHUP (a stopped job, a closed terminal) end the run through SystemExit, so `finally` restores
    # the file; only SIGKILL skips it, and the only_mutate check above then refuses the next run.
    previous: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)):
            previous[sig] = signal.signal(sig, _exit_on_signal)
    pyproject.write_text(text, encoding="utf-8")
    try:
        yield
    finally:
        pyproject.write_text(original, encoding="utf-8")
        for sig, handler in previous.items():
            signal.signal(sig, handler)


# Warm stats: mutmut's map of which tests call which function, from main ----------------------------------------

STATS_FILE = "mutmut-stats.json"  # in mutants/, where mutmut reads and writes it (mutmut/stats.py)
NO_MUTANT = "health_data_registry.x_no_such_function_for_stats__mutmut_*"


def collect_stats(out: Path) -> int:
    """Run mutmut's stats pass over every module and every test, mutating nothing, and copy the stats to `out`.
    The manual mutation run (.github/workflows/mutation.yml) does this once, on the commit it mutates, and hands
    the file to every shard of the same run, so each shard starts from it (warm_stats)."""
    shutil.rmtree(ROOT / "mutants", ignore_errors=True)
    run = subprocess.run(
        ["mutmut", "run", NO_MUTANT], cwd=ROOT, check=False, stderr=subprocess.PIPE, text=True
    )
    sys.stderr.write(run.stderr or "")
    stats = ROOT / "mutants" / STATS_FILE
    if NOTHING_MATCHES not in (run.stderr or "") or not stats.is_file():
        print(
            f"mutmut's stats pass did not finish (exit code {run.returncode}), so there are no stats to keep."
        )
        return 1
    data = json.loads(stats.read_text(encoding="utf-8"))
    if not data.get("tests_by_mangled_function_name") or not data.get("duration_by_test"):
        print("mutmut's stats map no test to any function; not keeping them.")
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(stats, out)
    tests, functions = len(data["duration_by_test"]), len(data["tests_by_mangled_function_name"])
    print(f"Stats for {tests} tests and {functions} functions.")
    return 0


def changed_test_files(base: str) -> set[str]:
    """Test files changed since the merge base of `base` and HEAD (and untracked ones)."""
    commit = merge_base(base)
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", commit, "--", "tests"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "tests"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    return {p for p in (out + untracked).split() if p.endswith(".py")}


def warm_stats(stats: dict[str, Any], changed_keys: set[str], test_files: set[str]) -> set[str]:
    """Make mutmut collect stats again for the tests a change can affect, and keep the rest of the map.

    mutmut re-runs its stats pass for every test missing from `duration_by_test` (it calls them new tests). So
    the tests that main's map links to a changed function (`<module>.<key>`), and every test in a changed test
    file, are taken out of the map and the durations: mutmut records afresh which functions they call. A new
    function is reached through a changed caller, whose tests are among them. A test the map misses can only let a
    mutant survive (a lower score), never count one as killed: each kill is a real test failing on the mutant
    after it passed on the clean code. Returns the tests taken out."""
    by_fn: dict[str, list[str]] = stats["tests_by_mangled_function_name"]
    durations: dict[str, float] = stats["duration_by_test"]
    refresh = {t for k in changed_keys for t in by_fn.get(k, [])}
    refresh |= {t for t in durations if t.partition("::")[0] in test_files}
    for k, tests in by_fn.items():
        by_fn[k] = [t for t in tests if t not in refresh]
    for t in refresh:
        durations.pop(t, None)
    return refresh


def scope_keys() -> set[str]:
    """`<module>.<key>` of every function in SCOPE (every changed function of the change, not one shard's)."""
    return {f"{m}.{k}" for m, keys in SCOPE.items() for k in keys}


def run_mutmut(shards: list[str], stats: Path | None = None, base: str | None = None) -> ShardResult:
    """Run mutmut on the shards' mutants. With `stats` (from collect_stats, on this same commit) and `base`, start
    from them (warm_stats); otherwise mutmut's stats pass runs on the test files that import the shards'
    modules."""
    print("Mutating:", ", ".join(shards))
    globs = [g for s in shards for g in shard_globs(s)]
    if not globs:  # mutmut run with no names runs every mutant of the package: never do that
        raise ValueError(f"{', '.join(shards)}: no mutant names to run; refusing to run mutmut on everything")
    shutil.rmtree(ROOT / "mutants", ignore_errors=True)
    modules = sorted({parse_shard_id(s)[0] for s in shards})
    paths = [module_path(m).relative_to(ROOT).as_posix() for m in modules]
    tests: list[str] = []
    names = ", ".join(modules)
    if stats is not None and base is not None and stats.is_file():
        data = json.loads(stats.read_text(encoding="utf-8"))
        set_scope(changed_modules(base), base)
        refresh = warm_stats(data, scope_keys(), changed_test_files(base))
        (ROOT / "mutants").mkdir()
        (ROOT / "mutants" / STATS_FILE).write_text(json.dumps(data), encoding="utf-8")
        print(f"Warm stats: mutmut collects stats again for {len(refresh)} tests only.")
    else:
        tests = tests_reaching(modules, ROOT)
        if tests:
            files = "1 test file" if len(tests) == 1 else f"{len(tests)} test files"
            print(
                f"Cold stats: a stats run on the {files} that import {names}, directly or through other modules."
            )
        else:
            print(f"No test file imports {names}; the stats run uses the configured test selection.")
    with mutmut_scope(paths, tests):
        run = subprocess.run(
            ["mutmut", "run", *globs], cwd=ROOT, check=False, stderr=subprocess.PIPE, text=True
        )
    sys.stderr.write(run.stderr or "")
    if run.returncode != 0 and NOTHING_MATCHES in (run.stderr or ""):
        # The stats run passed and no generated mutant matches the shard's names: nothing to mutate. The results
        # below still check that no mutant of the module is in no shard, or in several.
        print("No generated mutant matches this shard's names: nothing to mutate here.")
    elif run.returncode != 0:
        # A failed baseline (the tests fail on the unmutated copy) checks nothing: never report it as a score.
        print(
            f"mutmut run failed (exit code {run.returncode}), so no mutant was checked. Fix the run above first."
        )
        return ShardResult(modules=shards, baseline_ok=False)
    res = subprocess.run(
        ["mutmut", "results", "--all", "true"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if res.returncode != 0:
        print(f"mutmut results failed (exit code {res.returncode}), so the run cannot be scored.")
        return ShardResult(modules=shards, baseline_ok=False)
    result = parse_results(res.stdout, shards, globs)
    names = [line.strip().rpartition(": ")[0] for line in res.stdout.splitlines()]
    split_shards = {parse_shard_id(s)[0]: s for s in shards if shard_split(s) is not None}
    for module, one_shard in sorted(split_shards.items()):
        scoped = SCOPE.get(module)
        in_scope = [n for n in names if scoped is None or mutant_key(n, module) in scoped]
        result.unassigned += unassigned_mutants(in_scope, module, listed_split(one_shard))
    for s in result.survivors:
        print("not killed:", s)
    for s in result.unassigned:
        print("in no shard, or in several:", s)
    return result


def shard_failure(r: ShardResult) -> str | None:
    """Why a shard counts as failed (fail closed), or None. The floor is applied to the total, not here."""
    if not r.baseline_ok:
        return f"{', '.join(r.modules)}: mutmut failed its baseline run, so no mutant was checked"
    if r.incomplete:
        return (
            f"{', '.join(r.modules)}: {r.incomplete} mutant(s) not checked, interrupted or crashed, so the run"
            " did not finish"
        )
    if r.unassigned:
        return (
            f"{', '.join(r.modules)}: {len(r.unassigned)} mutant(s) of the module are in no shard, or in several,"
            " so the split does not cover the module once"
        )
    return None


def aggregate(results: list[ShardResult], floor: float, expected: list[str]) -> tuple[bool, list[str]]:
    """Sum every shard's counts and apply the floor to the total.

    Fails when an expected shard has no report, the expected shards of a module are not one complete split, any
    shard failed its baseline, left mutants unchecked or found a mutant no shard covers, or the total score is
    under the floor. Clean shards that found no mutant pass: there was nothing to mutate.
    """
    lines: list[str] = []
    covered = {m for r in results for m in r.modules}
    missing = [m for m in expected if m not in covered]
    failures = split_gaps(expected)
    failures += [f"{m}: no shard report (the shard was cancelled, timed out or never ran)" for m in missing]
    failures += [f for f in map(shard_failure, results) if f]
    if not expected and not results:
        return True, ["No changed functions to mutate."]
    killed = sum(r.killed for r in results)
    checked = sum(r.checked for r in results)
    for r in sorted(results, key=lambda r: r.modules):
        lines.append(f"{', '.join(r.modules)}: {r.killed} killed of {r.checked}")
    lines += [f"not killed: {s}" for r in sorted(results, key=lambda r: r.modules) for s in r.survivors]
    lines += [f"FAILED {f}" for f in failures]
    if not checked:
        if failures:
            lines.append("No mutant was scored, and a shard failed. Failing.")
            return False, lines
        lines.append("Nothing to mutate: the changed modules have no mutable function.")
        return True, lines
    score = 100.0 * killed / checked
    lines.append(
        f"Mutation score on changed modules: {score:.1f}% ({killed} killed of {checked}); floor {floor:.0f}%"
    )
    return (not failures and score >= floor), lines


def load_reports(directory: Path) -> list[ShardResult]:
    """Every shard report (*.json) under `directory`. An unreadable report is an error, never a zero."""
    out = []
    for p in sorted(directory.rglob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        out.append(
            ShardResult(
                modules=[str(m) for m in d["modules"]],
                killed=int(d["killed"]),
                survived=int(d["survived"]),
                baseline_ok=d["baseline_ok"] is True,
                survivors=[str(s) for s in d.get("survivors", [])],
                incomplete=int(d["incomplete"]),
                unassigned=[str(s) for s in d["unassigned"]],
            )
        )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--base",
        help="compare with the merge base of this and HEAD (default origin/main for --list and the local run)."
        " With --module, scope the shard to the functions changed since then, as --list did; without --base,"
        " --module mutates the whole module.",
    )
    ap.add_argument("--floor", type=float, default=70.0)
    ap.add_argument("--all", action="store_true", help="every module, not only changed ones (slow)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="print the shards to run as a JSON array")
    mode.add_argument("--module", help="CI shard: a module, or one shard of it (module#KofN); needs --report")
    mode.add_argument("--aggregate", type=Path, metavar="DIR", help="CI: combine the shard reports in DIR")
    mode.add_argument(
        "--collect-stats",
        type=Path,
        metavar="FILE",
        help="nightly CI: mutmut's stats over every test, to FILE",
    )
    ap.add_argument(
        "--queue",
        type=Path,
        metavar="FILE",
        help="with --list: what an earlier partial run left out (a JSON array), planned first; may not exist",
    )
    ap.add_argument(
        "--github-output",
        type=Path,
        metavar="FILE",
        help="with --list: append the plan job's outputs to FILE",
    )
    ap.add_argument("--report", type=Path, help="with --module: write the shard's counts here as JSON")
    ap.add_argument(
        "--stats",
        type=Path,
        help="with --module and --base: start from these stats (--collect-stats), if present",
    )
    ap.add_argument("--expect", help="with --aggregate (required): the --list output, as JSON")
    a = ap.parse_args(argv)

    if a.collect_stats:
        return collect_stats(a.collect_stats)

    if a.aggregate:
        if a.expect is None:  # without it a missing shard could never be noticed
            ap.error("--aggregate needs --expect (the --list output; pass '[]' explicitly for none)")
        try:
            expected = select_shards(json.loads(a.expect))
        except (ValueError, TypeError) as e:  # json.JSONDecodeError is a ValueError
            ap.error(f"--expect: {e}")
        ok, lines = aggregate(load_reports(a.aggregate), a.floor, expected)
        print("\n".join(lines))
        return 0 if ok else 1

    if a.module:
        if not a.report:
            ap.error("--module needs --report")
        try:
            module, _, _ = parse_shard_id(a.module)
        except ValueError as e:
            ap.error(str(e))
        if module.endswith("__init__"):  # mutmut would find nothing named after it
            ap.error(f"--module {a.module} names no module to mutate")
        try:
            if a.base:
                set_scope([module], a.base)
            result = run_mutmut([a.module], a.stats, a.base)
        except ValueError as e:  # the split changed since --list, or no names: fail, never run other mutants
            print(e)
            result = ShardResult(modules=[a.module], baseline_ok=False)
        a.report.parent.mkdir(parents=True, exist_ok=True)
        a.report.write_text(json.dumps(asdict(result), indent=1) + "\n", encoding="utf-8")
        failure = shard_failure(result)
        summary = (
            f"{a.module}: {result.killed} killed of {result.checked} (floor applied to the total)"
            if result.checked
            else f"{a.module}: nothing to mutate (no mutable function)"
        )
        print(failure or summary)
        return 1 if failure else 0

    base = a.base or "origin/main"
    try:
        mods = all_modules() if a.all else changed_modules(base)
        if not a.all:
            set_scope(mods, base)  # only the functions the change touches (--all: every function)
        if a.list:
            return print_plan(mods, a.all, base, a.queue, a.github_output)
        # A local run has no matrix, so no limit: every module runs.
        shards = plan_shards(mods, limit=sys.maxsize).shards
    except ValueError as e:  # no merge base, a strange file name, a bad config or queue: never a traceback
        print(e, file=sys.stderr)
        return 1
    if not shards:
        print("No changed functions to mutate.")
        return 0
    result = run_mutmut(shards)
    ok, lines = aggregate([result], a.floor, shards)
    print("\n".join(lines))
    print("Inspect one with: uv run mutmut show <name>")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
