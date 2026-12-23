"""The MCP server, the hosted HTTP server and the CLI are thin adapters over one core (ADR 0028, #51).

Statically, no surface module imports the engine's own machinery (duckdb, sqlglot, the SQL guard, the statistics),
asks the query engine for rows itself, or names a provenance field: those live in the core (registry, query, tools,
analysis). Dynamically, one request on one synthetic lake gets the same answer through each surface.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import cli
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from health_data_registry.server import build_server

SRC = Path(__file__).resolve().parents[1] / "src" / "health_data_registry"
SURFACES = ("server.py", "hosted.py", "cli.py")
# The core's machinery: a surface that imports one of these is doing the core's work itself.
CORE_ONLY = {"duckdb", "sqlglot", "health_data_registry.sql_guard", "health_data_registry.stats"}
# Rows come from the core's tools; a surface never asks the engine for them itself.
ENGINE_READS = {"query_metric", "query_sql", "_run", "distinct_values", "loaded_values"}
# Provenance is built by the core and travels with every answer (hard rule 8); an answering surface never writes it.
PROVENANCE_FIELDS = ("retrieved_at", "raw_sha256")


def _tree(name: str) -> ast.Module:
    return ast.parse((SRC / name).read_text(encoding="utf-8"), filename=name)


@pytest.mark.parametrize("surface", SURFACES)
def test_a_surface_imports_none_of_the_cores_machinery(surface: str) -> None:
    imported: set[str] = set()
    for node in ast.walk(_tree(surface)):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported |= {f"{node.module}.{a.name}" for a in node.names}
    assert not imported & CORE_ONLY, (surface, sorted(imported & CORE_ONLY))


@pytest.mark.parametrize("surface", SURFACES)
def test_a_surface_reads_rows_only_through_the_cores_tools(surface: str) -> None:
    calls = []
    for node in ast.walk(_tree(surface)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ENGINE_READS
        ):
            owner = node.func.value
            if not (isinstance(owner, ast.Name) and owner.id in ("tools", "analysis")):
                calls.append(f"{ast.unparse(node.func)} at line {node.lineno}")
    assert not calls, (surface, calls)


@pytest.mark.parametrize("surface", ("server.py", "hosted.py"))
def test_an_answering_surface_writes_no_provenance_of_its_own(surface: str) -> None:
    text = (SRC / surface).read_text(encoding="utf-8")
    assert not [f for f in PROVENANCE_FIELDS if f in text], surface


def test_the_same_request_gets_the_same_answer_through_mcp_and_the_cli(
    registry: Registry, lake: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    reg = registry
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
    assert mcp_text.startswith("location,year,value"), mcp_text[:200]
    assert cli_text.strip() == mcp_text.strip()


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

    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    release = tmp_path / "hub-release"
    export_public(reg, make_lake(tmp_path / "maint-lake", reg, tmp_path), str(release), run_date=RUN)
    engine = Engine(registry=reg, lake=tmp_path / "no-local-lake", hub=Hub(url=str(release), cache=tmp_path / "c"),
                    cache=tmp_path / "c")  # fmt: skip
    request = {"condition": "legionellosis", "locations": ["Michigan"]}
    app, _state = build_hosted(cfg(tmp_path), reg, engine)
    with Running(app) as srv:
        over_http = asyncio.run(_http_get_series(srv.url, request))
    core = tools.get_series(reg, engine, condition="legionellosis", locations=["Michigan"])
    assert over_http.startswith("location,year,value"), over_http[:200]
    assert over_http.strip() == str(core).strip()
