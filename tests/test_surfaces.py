"""The MCP server, the hosted HTTP server and the CLI are thin adapters over one core (ADR 0028, #51).

Statically, no surface module imports the engine's own machinery (duckdb, sqlglot, the SQL guard, the statistics),
calls an engine method other than opening and closing it, or (for the answering servers) names a provenance field:
those live in the core (registry, query, tools, analysis). Each static check is also run on code that breaks it, so a
check that can't fail is seen failing here. Aggregation or a refusal written in a surface's own Python is not
something a static check can tell apart from a transport concern; the answer checks cover it for the requests they
send: one request on one synthetic lake gets the same answer through each surface, its contract constraint included.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import cli
from health_data_registry.query import Engine
from health_data_registry.registry import Constraint, ConstraintNote, Context, Registry
from health_data_registry.server import build_server

SRC = Path(__file__).resolve().parents[1] / "src" / "health_data_registry"
PACKAGE = "health_data_registry"
# Every answer surface. A new one (a module that serves the tools some other way) is added here, so it is checked too.
SURFACES = ("server.py", "hosted.py", "cli.py")
# The core's machinery: a surface that imports one of these, or anything under one, is doing the core's work itself.
CORE_ONLY = ("duckdb", "sqlglot", f"{PACKAGE}.sql_guard", f"{PACKAGE}.stats")
# The engine members a surface may call: opening and closing it. Every other Engine method (query_metric, select,
# run_guarded, row_profile, and any added later) reads or builds rows, which only the core's tools do.
ENGINE_MAY_CALL = frozenset({"connect", "close"})
ENGINE_METHODS = (
    frozenset(n for n in dir(Engine) if not n.startswith("__") and callable(getattr(Engine, n, None)))
    - ENGINE_MAY_CALL
)
# The core's own modules, whose functions a surface calls to answer: tools.query_sql is the core's tool.
CORE_TOOLS = ("tools", "analysis")
# Provenance is built by the core and travels with every answer (hard rule 8); an answering surface never writes it.
PROVENANCE_FIELDS = ("retrieved_at", "raw_sha256")


def _tree(name: str) -> ast.Module:
    return ast.parse((SRC / name).read_text(encoding="utf-8"), filename=name)


def _imported(tree: ast.Module) -> set[str]:
    """Every name an import binds, in full: relative imports resolved inside the package, `from m import n` as m.n."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:  # a surface sits at the package's top level: one dot is the package itself
                module = ".".join(p for p in (PACKAGE, module) if p)
            names.add(module)
            names |= {f"{module}.{a.name}" for a in node.names}
    return names


def _machinery(names: set[str]) -> list[str]:
    """The imported names that are, or sit under, the core's machinery, or bring a piece of it in by its own name."""
    pieces = {c.rsplit(".", 1)[-1] for c in CORE_ONLY}
    return sorted(
        n
        for n in names
        if any(n == c or n.startswith(c + ".") for c in CORE_ONLY) or n.rsplit(".", 1)[-1] in pieces
    )


@pytest.mark.parametrize("surface", SURFACES)
def test_a_surface_imports_none_of_the_cores_machinery(surface: str) -> None:
    assert not _machinery(_imported(_tree(surface))), surface


@pytest.mark.parametrize(
    "snippet",
    [
        "import duckdb",
        "import duckdb.typing",
        "import sqlglot.expressions",
        "from . import stats",
        "from .sql_guard import guard",
        "from health_data_registry import sql_guard",
        "from health_data_registry.query import duckdb",
    ],
)
def test_the_machinery_check_catches_each_way_of_importing_it(snippet: str) -> None:
    assert _machinery(_imported(ast.parse(snippet))), snippet


@pytest.mark.parametrize("snippet", ["from . import tools", "from health_data_registry.query import Engine"])
def test_the_machinery_check_lets_the_core_in(snippet: str) -> None:
    assert not _machinery(_imported(ast.parse(snippet))), snippet


def _is_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _module_names(tree: ast.Module) -> set[str]:
    """The names a surface binds to an imported module, other than the engine's own (query): `bm` for build_manifest."""
    engine_module = f"{PACKAGE}.query"
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.asname or a.name.split(".")[0] for a in node.names if a.name != engine_module}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                full = f"{node.module}.{a.name}"
                if full != engine_module and _is_module(full):
                    names.add(a.asname or a.name)
    return names


def _engine_calls(tree: ast.Module) -> list[str]:
    """Calls of an engine method a surface may not make. A call on one of the core's tool modules is the core's own,
    and one on another imported module (build_manifest's engines()) is that module's function, not the engine's."""
    allowed = set(CORE_TOOLS) | _module_names(tree)
    calls = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ENGINE_METHODS
            and not (isinstance(node.func.value, ast.Name) and node.func.value.id in allowed)
        ):
            calls.append(f"{ast.unparse(node.func)} at line {node.lineno}")
    return calls


@pytest.mark.parametrize("surface", SURFACES)
def test_a_surface_reads_rows_only_through_the_cores_tools(surface: str) -> None:
    assert not _engine_calls(_tree(surface)), surface


@pytest.mark.parametrize(
    "snippet",
    [
        "eng.select('x', 'SELECT sum(cases) FROM x')",
        "self.engine.query_metric('a', 'b')",
        "engine.run_guarded('SELECT 1')",
        "engine.row_profile('a')",
    ],
)
def test_the_engine_check_catches_a_surface_reading_rows_itself(snippet: str) -> None:
    assert _engine_calls(ast.parse(snippet)), snippet


def test_the_engine_check_allows_opening_the_engine_and_the_cores_tools() -> None:
    allowed = (
        "from health_data_registry import build_manifest as bm\n"
        "self.engine.connect()\nengine.close()\ntools.query_sql(eng, 'SELECT 1')\nbm.engines()"
    )
    assert not _engine_calls(ast.parse(allowed))
    # The engine's own module is not one to call through: query.select is still the engine's read.
    assert _engine_calls(ast.parse("from health_data_registry import query\nquery.select('x', 'SELECT 1')"))


@pytest.mark.parametrize("surface", ("server.py", "hosted.py"))
def test_an_answering_surface_writes_no_provenance_of_its_own(surface: str) -> None:
    text = (SRC / surface).read_text(encoding="utf-8")
    assert not [f for f in PROVENANCE_FIELDS if f in text], surface


SAID = "with these figures: Do not add them up."


def _with_a_constraint(reg: Registry) -> Registry:
    """The toy source with one contract constraint declared to travel with its figures."""
    ds = reg.get("toy_cases")
    held = replace(
        ds,
        contract=replace(
            ds.contract, context=Context(constraints=(Constraint("sum", "Do not add them up."),))
        ),
        semantic=ds.semantic.model_copy(update={"constraint_notes": [ConstraintNote(constraint="sum")]}),
    )
    return replace(reg, datasets={**reg.datasets, ds.id: held})


def test_the_same_request_gets_the_same_answer_through_mcp_and_the_cli(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    reg = _with_a_constraint(registry)
    monkeypatch.setenv("HDR_LAKE", str(lake))
    monkeypatch.setenv("HDR_HUB", "off")
    monkeypatch.setattr(cli, "load_registry", lambda: reg)  # the CLI reads the same registry as the server
    server = build_server(reg, Engine(registry=reg, lake=lake))
    request = {"condition": "legionellosis", "locations": ["Michigan"]}
    out = asyncio.run(server.call_tool("get_series", request))
    mcp_text = out.content[0].text  # type: ignore[union-attr]
    capsys.readouterr()
    assert cli.main(["get-series", "legionellosis", "--location", "Michigan"]) == 0
    cli_text = capsys.readouterr().out
    assert mcp_text.startswith("Place,Year,Reported value,"), mcp_text[:200]
    assert cli_text.strip() == mcp_text.strip()
    assert mcp_text.count(SAID) == 1


async def _http_get_series(url: str, request: dict[str, Any]) -> str:
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(url + "/mcp") as (read, write), ClientSession(read, write) as s:
        await s.initialize()
        out = await s.call_tool("get_series", request)
    return str(out.content[0].text)  # type: ignore[union-attr]


def test_the_hosted_server_over_http_answers_as_the_core_does(tmp_path: Path) -> None:
    """The HTTP surface on a hub release: the same request over a real round trip is the core's own answer."""
    from health_data_registry import tools
    from health_data_registry.hosted import build_hosted
    from health_data_registry.hub import Hub
    from health_data_registry.publish import export_public
    from health_data_registry.registry import load_registry
    from tests.hosted_helpers import Running, cfg
    from tests.publish_helpers import RUN, make_lake, write_hub_registry

    reg = _with_a_constraint(load_registry(write_hub_registry(tmp_path / "reg")))
    release = tmp_path / "hub-release"
    export_public(reg, make_lake(tmp_path / "maint-lake", reg, tmp_path), str(release), run_date=RUN)
    engine = Engine(registry=reg, lake=tmp_path / "no-local-lake", hub=Hub(url=str(release), cache=tmp_path / "c"),
                    cache=tmp_path / "c")  # fmt: skip
    request = {"condition": "legionellosis", "locations": ["Michigan"]}
    app, _state = build_hosted(cfg(tmp_path), reg, engine)
    with Running(app) as srv:
        over_http = asyncio.run(_http_get_series(srv.url, request))
    core = tools.get_series(reg, engine, condition="legionellosis", locations=["Michigan"])
    assert over_http.startswith("Place,Year,Reported value,"), over_http[:200]
    assert over_http.strip() == str(core).strip()
    assert over_http.count(SAID) == 1
