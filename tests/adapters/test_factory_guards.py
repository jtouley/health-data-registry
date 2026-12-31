"""The crawler factory's guard tests (ADR 0016; the #118 review round's must-haves).

- Adapter and extension code names no source: no catalog id and no catalogued host in code (docstrings and
  comments are ignored; hosts an adapter type owns itself, the bibliographic APIs, are allowed), and no
  ``source_id ==`` / ``entry.id ==`` comparison.
- The files this PR converted compare no ``portal`` or ``type`` to a string: behaviour that differs by type is a
  declared capability.
- Every config model and extension argument model is strict.
- The registries agree with the catalog schema.
- Extensions are pure (their imports), and their tests run with sockets disabled.
- Every type and every record-producing extension's output passes the hard-rule-4 guard.
"""

from __future__ import annotations

import ast
import dataclasses
import io
import socket
import tokenize
from collections.abc import Iterator
from pathlib import Path

import pytest

from health_data_registry import adapters
from health_data_registry.adapters import TYPES, Page, pages
from health_data_registry.adapters.extensions import EXTENSIONS, _load
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.registry import CatalogEntry, load_registry
from health_data_registry.source_config import CONFIG_MODELS, TYPE_HOOKS, TYPE_NAMES, HtmlTableConfig
from tests.adapters.helpers import config_of, entry, fetch_of

SRC = Path(__file__).resolve().parents[2] / "src" / "health_data_registry"
ADAPTERS = SRC / "adapters"
# Hosts an adapter type owns itself: the same for every source of the type, never one source's (the DOI type's
# bibliographic APIs).
TYPE_OWNED_HOSTS = {
    "doi_abstracts.py": {"api.crossref.org", "api.openalex.org", "www.ebi.ac.uk"},
    # The openalex type reads one service, and its key goes to that host alone (ADR 0032).
    "openalex.py": {"api.openalex.org"},
    "_types.py": {"api.openalex.org"},
}
# The files this PR converted from portal tests to declared capabilities.
CONVERTED = ["adapters/__init__.py", "adapters/_types.py", "crawl.py", "cli.py", "live.py", "store.py", "staging.py",
             "sitemaps.py", "doi_harvest.py", "registry.py", "access.py", "listing.py", "transform_gen.py"]  # fmt: skip


def _code_strings(path: Path) -> Iterator[tuple[int, str]]:
    """String literals in code, leaving out docstrings (comments are not tokens of the AST)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docs.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            yield node.lineno, node.value


def _adapter_modules() -> list[Path]:
    return sorted(p for p in ADAPTERS.rglob("*.py") if "__pycache__" not in p.parts)


def test_no_source_ids_or_hosts_in_adapter_code() -> None:
    reg = load_registry()
    ids = {ds.id for ds in reg}
    hosts = set(reg.hosts)
    found = []
    for path in _adapter_modules():
        allowed = TYPE_OWNED_HOSTS.get(path.name, set())
        for line, text in _code_strings(path):
            for name in ids | (hosts - allowed):
                if name in text:
                    found.append(f"{path.relative_to(SRC)}:{line} names {name!r}")
    assert not found, "adapter code must not name a source; put it in catalog/:\n" + "\n".join(found)


def test_no_source_id_comparisons_in_adapter_code() -> None:
    found = []
    for path in _adapter_modules():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Compare):
                left = ast.unparse(node.left)
                if (left.endswith(".id") or left in ("source_id", "dataset_id")) and any(
                    isinstance(c, ast.Constant) and isinstance(c.value, str) for c in node.comparators
                ):
                    found.append(f"{path.relative_to(SRC)}:{node.lineno}: {ast.unparse(node)}")
    assert not found, "\n".join(found)


def test_the_guard_ignores_comments_and_docstrings(tmp_path: Path) -> None:
    sample = '"""Reads data.cdc.gov."""\nX = 1  # census_county_pop\ndef f():\n    """www2.census.gov"""\n    return "ok"\n'
    path = tmp_path / "_sample_for_guard.py"
    path.write_text(sample, encoding="utf-8")
    assert [t for _l, t in _code_strings(path)] == ["ok"]


def _type_comparisons(path: Path) -> list[str]:
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Compare):
            continue
        sides = [node.left, *node.comparators]
        named = [ast.unparse(s) for s in sides]
        if any(n.endswith((".portal", "source.kind", "source.type")) or n == "portal" for n in named) and any(
            isinstance(s, ast.Constant) and isinstance(s.value, str) for s in sides
        ):
            out.append(f"{path.name}:{node.lineno}: {ast.unparse(node)}")
    return out


def test_no_portal_or_type_branches_in_converted_files() -> None:
    found = [hit for rel in CONVERTED for hit in _type_comparisons(SRC / rel)]
    assert not found, "behaviour that differs by type is a declared capability:\n" + "\n".join(found)


def test_the_branch_guard_catches_a_portal_test(tmp_path: Path) -> None:
    p = tmp_path / "_probe_branch.py"
    p.write_text(
        'def f(e):\n    return e.source.portal == "tableau" or "doi" != e.source.kind\n', encoding="utf-8"
    )
    assert len(_type_comparisons(p)) == 2


def test_registries_agree_with_the_catalog_schema() -> None:
    _load()
    assert set(TYPES) == set(TYPE_NAMES) == set(CONFIG_MODELS) == set(TYPE_HOOKS)
    for name, t in TYPES.items():
        assert t.config_model is CONFIG_MODELS[name]
    for ext in EXTENSIONS.values():
        assert ext.hook in {h for hooks in TYPE_HOOKS.values() for h in hooks}, ext.name


def test_every_config_and_argument_model_is_strict() -> None:
    _load()
    models = [t.config_model for t in TYPES.values()] + [e.args_model for e in EXTENSIONS.values()]
    for m in models:
        assert m.model_config.get("extra") == "forbid" and m.model_config.get("frozen"), m.__name__


def test_every_real_catalog_entry_loads_through_its_type() -> None:
    for ds in load_registry():
        assert ds.entry.source.kind in TYPES
        assert isinstance(ds.entry.source.config(), CONFIG_MODELS[ds.entry.source.kind])


# ------------------------------------------------------------------------------------------- purity

# Not the standard ``re``: a backtracking engine has no place on publisher text (source_config.match_whole is RE2).
ALLOWED_IMPORTS = {"__future__", "collections", "collections.abc", "dataclasses", "typing", "pydantic",
                   "health_data_registry.source_config", "health_data_registry.adapters.extensions", "math",
                   # The one layout refusal, in a module of its own with no imports (checked below).
                   "health_data_registry.adapters.errors",
                   # The one SQL identifier quoter (#9): string work only, no imports (tests/test_sql_quoting.py).
                   "health_data_registry.sql_quoting",
                   "decimal", "unicodedata", "string", "itertools", "functools", "html", "json",
                   # The HTML reader parse extensions use: a pure parser (checked below), no network or files.
                   "health_data_registry.adapters.html"}  # fmt: skip
FORBIDDEN_CALLS = {"open", "eval", "exec", "__import__", "input"}
# Mutation testing runs these tests on a mutated copy of the package, where mutmut adds an import of its own
# trampoline to every mutated module; that is the test harness, not the extension's code.
MUTATION_HARNESS = "mutmut."


def _allowed(name: str, extra: frozenset[str] = frozenset()) -> bool:
    return name in ALLOWED_IMPORTS or name in extra or name.startswith(MUTATION_HARNESS)


def _called(node: ast.Call) -> str:
    """The name a call ends in: ``open(...)``, ``builtins.open(...)`` and ``io.open(...)`` all call ``open``."""
    f = node.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def test_extensions_are_pure() -> None:
    bad = []
    for path in sorted((ADAPTERS / "extensions").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in FORBIDDEN_CALLS
            ):
                bad.append(f"{path.name}:{node.lineno} calls {node.func.id}")
            bad += [f"{path.name}:{node.lineno} imports {n}" for n in names if not _allowed(n)]
    assert not bad, "extensions are pure: no network, file system, clock or environment\n" + "\n".join(bad)


def test_the_html_reader_extensions_may_use_is_pure() -> None:
    """adapters/html.py is on the extensions' allowlist, so it is held to the same rule: it imports only pure
    modules (html.parser, re, typing ...) and calls nothing that reaches the network, files or the clock."""
    path = ADAPTERS / "html.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    # re reads the catalog's selectors here, and of publisher text only the first 1024 bytes and a raised number's start
    assert names and not [n for n in names if not _allowed(n, frozenset({"html.parser", "re"}))]
    calls = [_called(n) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert not set(calls) & FORBIDDEN_CALLS


def test_the_layout_error_module_imports_nothing() -> None:
    tree = ast.parse((ADAPTERS / "errors.py").read_text(encoding="utf-8"))
    imports = [n for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom)]
    # Under mutation testing the file is mutmut's rewritten copy, which imports mutmut's trampoline; nothing else.
    modules = [getattr(n, "module", None) for n in imports]
    assert [m for m in modules if m != "mutmut.mutation.trampoline"] == ["__future__"]


def test_the_purity_lint_catches_attribute_calls() -> None:
    tree = ast.parse("import builtins\nbuiltins.open('x')\nio.open('y')\n")
    assert [_called(n) for n in ast.walk(tree) if isinstance(n, ast.Call)] == ["open", "open"]


def test_the_purity_lint_catches_an_impure_import() -> None:
    tree = ast.parse("import socket\nfrom pathlib import Path\nimport time\nimport mutmutx\n")
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not [n for n in names if _allowed(n)]
    assert _allowed("mutmut.mutation.trampoline")  # the mutation harness only, by its package


def test_extension_tests_run_without_sockets(no_sockets: None) -> None:
    with pytest.raises(RuntimeError, match="sockets are disabled"):
        socket.create_connection(("example.org", 443))


def test_comment_tokens_are_not_code() -> None:
    toks = list(tokenize.generate_tokens(io.StringIO("x = 1  # data.cdc.gov\n").readline))
    assert any(t.type == tokenize.COMMENT for t in toks)


# ------------------------------------------------------------------------------------------- the guard

ROW_LEVEL = [{"Patient Name": "X", "Age": "40", "Sex": "F"}]


@pytest.mark.parametrize("kind", sorted(TYPES))
def test_every_type_output_passes_the_row_guard(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    t = TYPES[kind]
    page = Page(fetch=fetch_of("https://data.example.gov/toy/data", b"x"), records=ROW_LEVEL)
    monkeypatch.setitem(TYPES, kind, dataclasses.replace(t, pages=lambda read: iter([page])))
    e = _entry_of(kind)
    (flagged,) = pages(e, lambda u: page.fetch)  # ingestion: handed on, flagged
    assert "Patient Name" in flagged.person_level and flagged.records == ROW_LEVEL
    with pytest.raises(RowLevelRefused):  # a live read serves the page itself
        list(pages(e, lambda u: page.fetch, live=True))


def _entry_of(kind: str) -> CatalogEntry:
    blocks = {
        "https_file": {"format": "csv"},
        "html_table": {"shape": "table", "table_selector": "table"},
        "pdf_table": {"index_link_pattern": "/x"},
        "eutils": {"database": "pubmed", "term": "x", "first_year": 2000},
        "openalex": {"store_of": "toy_works"},
        "dashboard_export": {"flavour": "atlasplus", "atlasplus": {
            "codebook_url": "https://data.example.gov/api/book", "notes_url": "https://data.example.gov/api/notes",
            "row_width": 3, "request": {"method": "POST", "encoding": "json",
                                        "bodies": [{"VariableIDs": {"id_text": [[1, 2]]}}]}}},
    }  # fmt: skip
    extra: dict[str, object] = {}
    if kind == "tableau":
        extra = {"tableau": {"views": [{"view": "V", "worksheets": {"W": "a" * 64}}]}}
    if kind == "dashboard_export":
        extra = {"read_timeout_s": 130}  # required for this type (ADR 0023 section 4)
    if kind == "doi":
        extra = {"conference": "toyconf", "conference_name": "Toy", "supplements": [
            {"year": 2024, "issn": "1234-5678", "volume": "1", "from_pub_date": "2024-01-01",
             "until_pub_date": "2024-12-31", "evidence": "e"}]}  # fmt: skip
    return entry(kind, blocks.get(kind), **extra)


def test_every_record_producing_extension_passes_the_row_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """parse extensions run inside a type's reader, so their records pass the page guard; staging extensions'
    output fields pass the guard in staging.stage_entry. Each one registered is exercised here."""
    from health_data_registry.adapters.extensions import Extension
    from health_data_registry.source_config import Strict

    _load()
    producing = [e for e in EXTENSIONS.values() if e.hook in ("parse", "staging")]
    assert producing, "at least wide_to_long produces records"
    probe = Extension("probe_parse", "parse", Strict, lambda args, content, url: ROW_LEVEL, "test only")
    monkeypatch.setitem(EXTENSIONS, "probe_parse", probe)
    from tests.adapters.listing_helpers import item_html, listing_entry

    e = listing_entry(extensions=[{"name": "probe_parse", "hook": "parse"}])
    from health_data_registry.adapters.html_table import item_records

    listing = config_of(e, HtmlTableConfig).listing
    assert listing is not None
    recs = item_records(e, listing, item_html("a"), "https://data.example.gov/abstract/a/")
    page = Page(fetch=fetch_of("https://data.example.gov/abstract/a/", b""), records=recs)
    assert "Patient Name" in adapters.guard_page("probe", page).person_level
    with pytest.raises(RowLevelRefused):
        adapters.guard_page("probe", page, live=True)
    for ext in producing:
        if ext.hook == "staging":
            from tests.adapters.staging_extensions_helpers import row_level_staging_is_refused

            row_level_staging_is_refused(ext.name)


def test_a_type_missing_from_the_registry_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry_of("https_file")
    monkeypatch.delitem(TYPES, "https_file")
    with pytest.raises(ValueError, match="no adapter type is named 'https_file'"):
        adapters.adapter_type(e)


@pytest.mark.parametrize("kind", ["https_file", "html_table", "pdf_table"])
def test_publisher_fields_refuses_another_types_config(kind: str) -> None:
    import importlib

    module = importlib.import_module(f"health_data_registry.adapters.{kind}")
    with pytest.raises(TypeError, match=f"read as socrata, not {kind}"):
        module.publisher_fields(entry("socrata"), lambda url: fetch_of(url, b""))
