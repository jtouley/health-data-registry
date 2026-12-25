"""The no-hard-coding guard (hard rule 16; golive.REQUIRED_CHECKS "guard"): no catalogued dataset id is written in
the server's code.

Lists of datasets are control-plane config or catalog facts, read by the code that applies them. This guard reads
every string literal in src/health_data_registry/ (with the standard library's ast module, so comments and
docstrings that name a dataset are not code) and fails on any that is exactly a catalogued dataset id.

    uv run python scripts/hardcode_guard.py check

Exit 0 when the code names no dataset id, 1 when it does (each file, line and id printed), 2 when the catalog
can't be read. It writes nothing.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODE = ROOT / "src" / "health_data_registry"


def literals(path: Path) -> Iterable[tuple[int, str]]:
    """Every string literal in one module, with its line, except docstrings."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


def hard_coded(ids: frozenset[str], code: Path = CODE) -> list[tuple[str, int, str]]:
    """(file, line, id) for each string literal under `code` that is exactly a catalogued dataset id."""
    return sorted(
        (str(p.relative_to(code.parents[1])), line, value)
        for p in sorted(code.rglob("*.py"))
        for line, value in literals(p)
        if value in ids
    )


def catalogued_ids(root: Path = ROOT) -> frozenset[str]:
    from health_data_registry.registry import load_registry

    return frozenset(ds.id for ds in load_registry(root))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["check"]:
        sys.stderr.write("usage: python scripts/hardcode_guard.py check\n")
        return 2
    try:
        ids = catalogued_ids()
    except (OSError, ValueError) as e:  # the registry's own errors are ValueErrors: a plain "can't run"
        sys.stderr.write(
            f"hardcode_guard: the catalog can't be read ({type(e).__name__}), so nothing was checked\n"
        )
        return 2
    found = hard_coded(ids)
    for file, line, value in found:
        print(
            f"{file}:{line}: the dataset id {value!r} is written in code; read it from the catalog or config"
        )
    if found:
        return 1
    print(
        f"hardcode_guard: no catalogued dataset id ({len(ids)} checked) is written in src/health_data_registry/"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
