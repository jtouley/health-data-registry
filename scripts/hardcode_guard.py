"""Hard rule 16: nothing is hard-coded; everything is dynamic (the maintainer's decision of 2 Dec 2026).

Usage:
  uv run python scripts/hardcode_guard.py check                       # src/ against the baseline, exactly
  uv run python scripts/hardcode_guard.py shrink                      # rewrite the baseline after a fix
  uv run python scripts/hardcode_guard.py ratchet --base MERGE_BASE [--allow-no-base]

The vocabulary comes from the declarations at run time, so the guard grows with the catalog: every catalogued
dataset id, every condition label, alias and series condition or label (catalog conditions and gbd.causes, the
semantic models' series), every place label a contract declares (partialPlaces, renamedLabels, and the examples of
a column a series reads places from), and every declared measure, series measure, metric, dimension and column
name (semantic models and contracts, with each column's sourceField).

check: every string literal in src/health_data_registry/ is compared with that vocabulary, ignoring case and
repeated spaces; a dataset id is also found inside a longer literal (a message naming it). Docstrings and the
values of a typing.Literal (the schema's own enums) are not code that decides anything and are not read; nor are
the mutant copies mutmut writes beside each function. A literal that matches is a finding unless
ci/hardcode-allowlist.yaml lists it as generic vocabulary. The findings must equal ci/hardcode-baseline.yaml
exactly: a new one fails at once, and a fixed one fails until its entry is removed (shrink does that), so the
baseline records what is left to move into a declaration and who owns it.

shrink: lowers each baseline count to what src/ still holds and drops entries that reach zero. It never adds an
entry or raises a count.

ratchet: the baseline only shrinks against the merge base: no new (file, value) entry and no larger count in a file
the change touches (in a file it leaves alone, growth comes from a declaration that now names a literal the code
already had, and is recorded). The allowlist only changes in a change that touches it alone, for the maintainer to approve. Without a merge base (a
push to main, nightly) --allow-no-base passes, as contract_check does.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import re
import subprocess
import sys
import typing
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = "src/health_data_registry"
BASELINE = "ci/hardcode-baseline.yaml"
ALLOWLIST = "ci/hardcode-allowlist.yaml"
SHA = re.compile(r"^[0-9a-f]{40}$")


def key(text: str) -> str:
    """A literal compared ignoring case and repeated or edge whitespace."""
    return " ".join(str(text).casefold().split())


# ------------------------------------------------------------------------------------------------ vocabulary


@dataclass
class Vocabulary:
    """What the declarations name, by key: each value with the kinds of declaration that name it."""

    terms: dict[str, set[str]] = field(default_factory=dict)
    dataset_ids: frozenset[str] = frozenset()

    def add(self, value: Any, kind: str) -> None:
        if value is None:
            return
        k = key(str(value))
        if k:
            self.terms.setdefault(k, set()).add(kind)


def vocabulary(registry: Any) -> Vocabulary:
    """Every name the catalog, contracts and semantic models declare (registry: health_data_registry.Registry)."""
    v = Vocabulary()
    ids = set()
    for ds in registry:
        entry, contract, sem = ds.entry, ds.contract, ds.semantic
        ids.add(entry.id)
        v.add(entry.id, "dataset id")
        cond = entry.conditions
        for label in cond.labels:
            v.add(label, "condition label")
        for alias in cond.aliases:
            v.add(alias.alias, "condition alias")
        for cause in entry.gbd.causes:
            v.add(cause.condition, "condition label")
        for s in sem.series:
            v.add(s.condition, "condition label")
            v.add(s.label, "condition label")
        for s in [*sem.series, *sem.generic_series]:
            v.add(s.measure, "series measure")
        for d in sem.dimensions:
            v.add(d.name, "dimension name")
            v.add(d.column, "column name")
        for m in sem.measures:
            v.add(m.name, "measure name")
            v.add(m.column, "column name")
        for metric in sem.metrics:
            v.add(metric.name, "metric name")
        place_dims = {
            s.location_dimension for s in [*sem.series, *sem.generic_series] if s.location_dimension
        }
        place_columns = {d.column for d in sem.dimensions if d.name in place_dims}
        for col in contract.columns:
            v.add(col.name, "column name")
            v.add(col.source_field, "column name")
            for label, _ in col.partial_places:
                if label != "*":
                    v.add(label, "place label")
            for later, earlier in col.renamed_labels:
                v.add(later, "place label")
                v.add(earlier, "place label")
            if col.name in place_columns:
                for prop in contract_properties(contract.raw, col.name):
                    for example in prop.get("examples") or []:
                        v.add(example, "place label")
    v.dataset_ids = frozenset(ids)
    return v


def contract_properties(raw: Mapping[str, Any], name: str) -> Iterator[Mapping[str, Any]]:
    for table in raw.get("schema") or []:
        for prop in table.get("properties") or []:
            if isinstance(prop, Mapping) and prop.get("name") == name:
                yield prop


# --------------------------------------------------------------------------------------------------- literals


def _is_literal_type(node: ast.Subscript) -> bool:
    target = node.value
    return (isinstance(target, ast.Name) and target.id == "Literal") or (
        isinstance(target, ast.Attribute) and target.attr == "Literal"
    )


def _is_mutant_copy(name: str) -> bool:
    """A function mutmut wrote beside the original (x_f__mutmut_3); its x_f__mutmut_orig copy is the original."""
    return "__mutmut_" in name and not name.endswith("__mutmut_orig")


def literals(source: str) -> Iterator[tuple[int, str]]:
    """(line, text) of every string literal that is code: not a docstring, not a typing.Literal value, not in a
    mutant copy of a function."""
    tree = ast.parse(source)
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        if (isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _is_mutant_copy(node.name)) or (
            isinstance(node, ast.Subscript) and _is_literal_type(node)
        ):
            skip.update(id(n) for n in ast.walk(node))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.lineno, node.value


# -------------------------------------------------------------------------------------------------- allowlist


@dataclass(frozen=True)
class Allowed:
    values: frozenset[str]
    paths: tuple[str, ...]
    reason: str

    def covers(self, path: str, value_key: str) -> bool:
        return value_key in self.values and (
            not self.paths or any(fnmatch.fnmatch(path, p) for p in self.paths)
        )


def parse_allowlist(text: str) -> list[Allowed]:
    """ci/hardcode-allowlist.yaml: `schema_enums` names typing.Literal aliases of health_data_registry.registry whose
    values are generic vocabulary everywhere; `generic` lists values (optionally only in some paths), each group with
    the reason it is not a fact about a source."""
    data = yaml.safe_load(text) or {}
    out: list[Allowed] = []
    if data.get("schema_enums"):
        from health_data_registry import registry

        for name in data["schema_enums"]:
            alias = getattr(registry, name["name"])
            out.append(Allowed(frozenset(key(v) for v in typing.get_args(alias)), (), name["reason"]))
    for group in data.get("generic") or []:
        reason = str(group.get("reason") or "").strip()
        if not reason:
            raise ValueError(f"{ALLOWLIST}: every group needs a reason: {group!r}")
        out.append(
            Allowed(frozenset(key(v) for v in group["values"]), tuple(group.get("paths") or ()), reason)
        )
    return out


# ------------------------------------------------------------------------------------------------------- scan


@dataclass
class Hit:
    path: str
    value: str
    kinds: set[str]
    lines: list[int] = field(default_factory=list)


def scan(root: Path, vocab: Vocabulary, allowed: Iterable[Allowed]) -> dict[tuple[str, str], Hit]:
    """Every literal in src/ that repeats a declared name, by (path, value key)."""
    allowed = list(allowed)
    ids = sorted(vocab.dataset_ids, key=len, reverse=True)
    id_pattern = (
        re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(map(re.escape, ids)) + r")(?![A-Za-z0-9_])")
        if ids
        else None
    )
    hits: dict[tuple[str, str], Hit] = {}

    def record(path: str, value: str, kinds: set[str], line: int) -> None:
        k = key(value)
        if any(a.covers(path, k) for a in allowed):
            return
        hit = hits.setdefault((path, k), Hit(path, value, set()))
        hit.kinds |= kinds
        hit.lines.append(line)

    for file in sorted((root / SRC).rglob("*.py")):
        path = file.relative_to(root).as_posix()
        for line, text in literals(file.read_text(encoding="utf-8")):
            k = key(text)
            if k in vocab.terms:
                record(path, text, vocab.terms[k], line)
            elif id_pattern is not None:
                for m in id_pattern.finditer(text):
                    record(path, m.group(1), {"dataset id"}, line)
    return hits


# --------------------------------------------------------------------------------------------------- baseline


def parse_baseline(text: str | None) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, str]]:
    """(entries by (path, value key), owners): each entry has file, value, count and owner."""
    if text is None:
        return {}, {}
    data = yaml.safe_load(text) or {}
    owners = {str(k): str(v) for k, v in (data.get("owners") or {}).items()}
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    for e in data.get("findings") or []:
        k = (str(e["file"]), key(e["value"]))
        if k in entries:
            raise ValueError(f"{BASELINE}: {e['file']} {e['value']!r} is listed twice")
        if not isinstance(e.get("count"), int) or e["count"] < 1:
            raise ValueError(f"{BASELINE}: {e['file']} {e['value']!r} needs a count of at least 1")
        if e.get("owner") not in owners:
            raise ValueError(
                f"{BASELINE}: {e['file']} {e['value']!r} names owner {e.get('owner')!r}, not in owners"
            )
        entries[k] = e
    return entries, owners


def compare(
    hits: Mapping[tuple[str, str], Hit], entries: Mapping[tuple[str, str], Mapping[str, Any]]
) -> list[str]:
    """Why src/ and the baseline differ, one line each; empty when they agree exactly."""
    out = []
    for k in sorted(set(hits) | set(entries)):
        found = len(hits[k].lines) if k in hits else 0
        listed = int(entries[k]["count"]) if k in entries else 0
        if found > listed:
            h = hits[k]
            out.append(
                f"NEW {h.path}:{','.join(map(str, sorted(h.lines)))}: {h.value!r} is a declared "
                f"{' and '.join(sorted(h.kinds))}, written into the code ({found} found, {listed} in the baseline). "
                "Read it from the catalog, contract or semantic model instead (hard rule 16)."
            )
        elif found < listed:
            out.append(
                f"FIXED {k[0]}: {entries[k]['value']!r} is in the code {found} times, the baseline says {listed}. "
                f"Run `uv run python scripts/hardcode_guard.py shrink` and commit {BASELINE}."
            )
    return out


def shrunk(text: str, hits: Mapping[tuple[str, str], Hit]) -> str:
    """The baseline text with each count lowered to what src/ still holds; entries at zero removed."""
    data = yaml.safe_load(text) or {}
    kept = []
    for e in data.get("findings") or []:
        k = (str(e["file"]), key(e["value"]))
        n = min(int(e["count"]), len(hits[k].lines) if k in hits else 0)
        if n:
            kept.append({**e, "count": n})
    header = "".join(line + "\n" for line in text.splitlines() if line.startswith("#"))
    body = yaml.safe_dump(
        {"owners": data.get("owners") or {}, "findings": kept},
        sort_keys=False,
        allow_unicode=True,
        width=1000,
    )
    return header + body


def ratchet(
    base: Mapping[tuple[str, str], Mapping[str, Any]],
    head: Mapping[tuple[str, str], Mapping[str, Any]],
    changed: Iterable[str],
) -> list[str]:
    """How the head's baseline grew against the merge base's, in a file the change touches: a new entry or a larger
    count. In a file the change leaves alone the code is the same, so growth there means a declaration now names a
    literal the code already had (the guard grows with the catalog): it is recorded, not refused."""
    touched = set(changed)
    out = []
    for k, e in sorted(head.items()):
        before = int(base[k]["count"]) if k in base else 0
        if int(e["count"]) > before and k[0] in touched:
            out.append(
                f"{BASELINE}: {k[0]} {e['value']!r} grew from {before} to {e['count']}. The baseline only shrinks: "
                "read the value from a declaration instead of adding it (hard rule 16)."
            )
    return out


# ------------------------------------------------------------------------------------------------------- main


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)


def _show(rev: str, path: str) -> str | None:
    r = _git("show", f"{rev}:{path}")
    return r.stdout if r.returncode == 0 else None


def current(root: Path = ROOT) -> dict[tuple[str, str], Hit]:
    from health_data_registry.registry import load_registry

    allow = parse_allowlist((root / ALLOWLIST).read_text(encoding="utf-8"))
    return scan(root, vocabulary(load_registry(root)), allow)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("shrink")
    r = sub.add_parser("ratchet")
    r.add_argument("--base", default="")
    r.add_argument("--allow-no-base", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "ratchet":
        if not args.base:
            if args.allow_no_base:
                print(
                    "hard-coded values: no merge base (not a pull request), so nothing to compare; passing."
                )
                return 0
            print("hard-coded values: no merge base given (--base)", file=sys.stderr)
            return 2
        if not SHA.match(args.base):
            print("hard-coded values: --base must be a full commit sha", file=sys.stderr)
            return 2
        diff = _git("diff", "--name-only", args.base, "HEAD")
        if diff.returncode != 0:
            print(f"hard-coded values: git diff against {args.base} failed; fetch the base", file=sys.stderr)
            return 2
        changed = diff.stdout.split()
        problems = ratchet(
            parse_baseline(_show(args.base, BASELINE))[0], parse_baseline(_show("HEAD", BASELINE))[0], changed
        )
        before, after = _show(args.base, ALLOWLIST), _show("HEAD", ALLOWLIST)
        if before is not None and after != before and set(changed) != {ALLOWLIST}:
            problems.append(
                f"{ALLOWLIST} changed together with {len(set(changed) - {ALLOWLIST})} other file(s). The allowlist "
                "changes only in a pull request of its own, for the maintainer to approve."
            )
        for line in problems:
            print(f"FAIL {line}")
        return 1 if problems else 0

    hits = current()
    path = ROOT / BASELINE
    if args.command == "shrink":
        path.write_text(shrunk(path.read_text(encoding="utf-8"), hits), encoding="utf-8")
        return 0
    problems = compare(hits, parse_baseline(path.read_text(encoding="utf-8"))[0])
    for line in problems:
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
