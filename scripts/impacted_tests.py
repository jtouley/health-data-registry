"""Which test files a set of changed files affects, for the impacted-tests commit hook (commit_checks.py).

Worked out from the files each time (imports and names), with no hand-kept list:

- a changed test file runs;
- a changed Python module runs the tests that import it directly (scripts/mutate_changed.py's import graph, which
  also counts a module loaded by path or named in a string) and the tests named for it (test_<module>.py,
  test_<module>_*.py); a module in a folder under tests/, the tests that quote the folder's name too;
- a source's catalog, contract, semantic model or fixture runs the tests named for the source, or, when none is,
  the tests that quote its id; any other fixture, the tests that quote its file or folder name;
- a dbt file under transform/models runs the tests named for its model or that quote the model's name;
- a rules file in .claude/rules or the land-pr skill runs tests/test_claude_md.py, which reads them by folder;
- any other file (a workflow, the ratchet allowlist, a doc) runs the tests that quote its name.

A change that reaches more than `broad-share` of the test files ([tool.impacted-tests] in pyproject.toml), and any
conftest.py, runs only the tests named for it; CI runs the rest. Tests that run dbt (they import dbt.cli) and the
live checks in tests/integration are left out: CI's jobs run them.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# A sibling script: whoever loads this module has scripts/ on the path (commit_checks.py, the tests).
import mutate_changed as mc

LEFT_OUT = "tests/integration/"
RUNS_DBT = re.compile(r"^\s*(from|import) dbt\.cli\b", re.MULTILINE)
# A source's declarations: its id is the file's stem (a model contract's is the model's name).
DECLARATION = re.compile(r"^(?:catalog|semantic|contracts(?:/models)?)/([^/_][^/]*?)(?:\.odcs)?\.yaml$")
FIXTURES = "tests/fixtures/"
DBT_MODELS = "transform/models/"
# Split out of CLAUDE.md, and read by its test.
CLAUDE_MD_PARTS = re.compile(r"^\.claude/(rules/[^/]+\.md|skills/land-pr/SKILL\.md)$")


@dataclass
class Selection:
    tests: set[str] = field(default_factory=set)
    broad: list[str] = field(default_factory=list)  # one line per change CI has to finish


class Suite:
    """The checkout's test files and what each says, and the import graph when a Python file needs it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sources = {
            p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted((root / "tests").rglob("test_*.py"))
        }
        self.tests = {
            path: text
            for path, text in self.sources.items()
            if not path.startswith(LEFT_OUT) and not RUNS_DBT.search(text)
        }
        config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        self.broad_over = config["tool"]["impacted-tests"]["broad-share"] * len(self.sources)
        self.ids = {p.stem for p in (root / "catalog").glob("*.yaml")}
        self._graph: tuple[dict[str, Path], dict[str, set[str]]] | None = None

    def graph(self) -> tuple[dict[str, Path], dict[str, set[str]]]:
        if self._graph is None:
            self._graph = mc.import_graph(self.root)
        return self._graph

    def named_for(self, name: str) -> set[str]:
        stem = re.compile(rf"^test_(source_)?{re.escape(name)}(_\w+)?$")
        return {t for t in self.tests if stem.match(Path(t).stem)}

    def quoting(self, word: str) -> set[str]:
        quoted = re.compile(rf"""["'/]{re.escape(word)}["'/]""")
        return {t for t, text in self.tests.items() if quoted.search(text)}

    def importing(self, path: str) -> set[str]:
        files, deps = self.graph()
        module = next((n for n, rel in files.items() if rel.as_posix() == path), None)
        if module is None:  # deleted: the tests that still import or load it
            gone = path.removeprefix("src/").removesuffix(".py").replace("/", ".").removesuffix(".__init__")
            by_name = {Path(path).name: {gone}}
            return {
                t
                for t, text in self.tests.items()
                if mc.imports_of(t.removesuffix(".py").replace("/", "."), Path(t), text, {gone}, by_name)
            }
        return {rel.as_posix() for n, rel in files.items() if module in deps[n]} & set(self.tests)

    def add(self, out: Selection, path: str, reached: set[str], own: set[str]) -> None:
        """`reached` and `own`, or `own` alone when the change reaches too much of the suite to run at commit."""
        if len(reached) <= self.broad_over:
            out.tests |= reached | own
            return
        out.tests |= own
        out.broad.append(
            f"{path} reaches {len(reached)} of {len(self.sources)} test files: running the {len(own)} named for it"
        )


def _module(suite: Suite, out: Selection, path: str) -> None:
    file = Path(path)
    name = file.parent.name if file.stem == "__init__" else file.stem
    if name == "conftest":
        out.broad.append(f"{path} reaches every test under it: running none for it")
        return
    reached = suite.importing(path)
    if (
        file.parts[0] == "tests" and len(file.parts) > 2
    ):  # tests/<folder>/: a test may load the folder's modules by id
        reached |= suite.quoting(file.parts[1])
    suite.add(out, path, reached, suite.named_for(name))


def _source(suite: Suite, out: Selection, path: str, source_id: str) -> None:
    own = suite.named_for(source_id)
    suite.add(out, path, set() if own else suite.quoting(source_id), own)


def _fixture(suite: Suite, out: Selection, path: str) -> None:
    file = Path(path)
    named = {file.stem, *file.parts} & suite.ids
    if named:
        for source_id in sorted(named):
            _source(suite, out, path, source_id)
        return
    words = [file.name, *file.parts[2:-1]]  # below tests/fixtures/
    suite.add(out, path, set().union(*(suite.quoting(w) for w in words)), set())


def _model(suite: Suite, out: Selection, path: str) -> None:
    file = Path(path)
    suite.add(out, path, suite.quoting(file.stem) | suite.quoting(file.name), suite.named_for(file.stem))


def select(paths: list[str], root: Path) -> Selection:
    """The test files the changed `paths` (repository-relative) affect."""
    out = Selection()
    suite: Suite | None = None
    for path in paths:
        if path.startswith("eval/sealed/"):
            continue
        declared = DECLARATION.match(path)
        suite = suite or Suite(root)
        if path in suite.sources:
            out.tests |= {path} & set(suite.tests)  # dbt and live tests stay CI's
        elif path.startswith(FIXTURES):
            _fixture(suite, out, path)
        elif declared:
            _source(suite, out, path, declared[1])
        elif CLAUDE_MD_PARTS.match(path):
            out.tests |= {"tests/test_claude_md.py"} & set(suite.tests)
        elif path.startswith(DBT_MODELS):
            _model(suite, out, path)
        elif path.endswith(".py"):
            _module(suite, out, path)
        else:
            suite.add(out, path, suite.quoting(Path(path).name), set())
    return out
