"""The same conformance cases through the MCP server on stdio, for one source of each adapter type.

The client is the MCP SDK's stdio client: each case's tool calls go over the protocol exactly as a clinician's
client sends them, so an argument the tool schema doesn't declare fails here as it would for them. A stored source
whose synthetic rows pass every check is served by the plain `health-data-registry serve` over a lake built here; a
live-only or relaxed source is served by tests/conformance/stdio_host.py, which builds the same server object.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from health_data_registry.live import is_live
from health_data_registry.registry import Registry, load_registry
from tests.conformance.cases import Case, Miss, World, all_cases
from tests.conformance.known_failures import STDIO, param
from tests.conformance.world import ROOT, build_lake, with_denominators

REGISTRY = load_registry(ROOT)


def one_per_adapter(registry: Registry) -> list[str]:
    """The first source (by id) of each adapter type the catalog uses, among those with a series to ask about."""
    picked: dict[str, str] = {}
    for ds in registry:
        if ds.entry.tier != "private" and ds.semantic.series:
            picked.setdefault(ds.entry.source.kind, ds.id)
    return sorted(picked.values())


CHOSEN = one_per_adapter(REGISTRY)
CASES = [c for c in all_cases(REGISTRY) if c.dataset in CHOSEN]


class StdioServer:
    """One MCP server process on stdio and one client session, driven from synchronous tests."""

    def __init__(self, params: StdioServerParameters) -> None:
        self.params = params
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.session: ClientSession | None = None
        self._closed: asyncio.Event | None = None
        ready: Future[None] = Future()
        asyncio.run_coroutine_threadsafe(self._serve(ready), self.loop)
        ready.result(timeout=600)

    async def _serve(self, ready: Future[None]) -> None:
        self._closed = asyncio.Event()
        try:
            async with stdio_client(self.params) as (read, write), ClientSession(read, write) as s:
                await s.initialize()
                self.session = s
                ready.set_result(None)
                await self._closed.wait()
        except BaseException as e:
            if not ready.done():
                ready.set_exception(e)

    def call(self, tool: str, **args: Any) -> Any:
        assert self.session is not None
        args = {k: (list(v) if isinstance(v, tuple) else v) for k, v in args.items()}
        out = asyncio.run_coroutine_threadsafe(self.session.call_tool(tool, args), self.loop).result(
            timeout=600
        )
        text = "".join(getattr(c, "text", "") for c in out.content)
        if out.is_error:
            raise Miss(f"the server refused the call {tool}({sorted(args)}): {text[:400]}")
        try:
            return json.loads(text)
        except ValueError:
            return text

    def close(self) -> None:
        if self._closed is not None:
            self.loop.call_soon_threadsafe(self._closed.set)
        self.thread.join(timeout=0.1)


def _env(tmp: Path, lake: Path) -> dict[str, str]:
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "SYSTEMROOT")}
    return {
        **keep,
        "HDR_LAKE": str(lake),
        "HDR_HUB": "off",
        "HDR_FETCH_AT_RUN_TIME": "0",
        "HDR_CACHE": str(tmp / "cache"),
        "XDG_DATA_HOME": str(tmp / "data-home"),
        "PYTHONPATH": str(ROOT),
    }


@pytest.fixture(scope="module")
def stdio_worlds(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, World]]:
    tmp = tmp_path_factory.mktemp("stdio")
    fixtures, relax = build_lake(REGISTRY, tmp / "lake", tmp, CHOSEN)
    hosted = sorted(d for d in CHOSEN if d in relax or is_live(REGISTRY.get(d)))
    if hosted:  # the host serves its sources with their denominators, as the plain server does
        hosted = sorted(with_denominators(REGISTRY, hosted))
    plain = StdioServer(
        StdioServerParameters(
            command=sys.executable,
            args=["-m", "health_data_registry.cli", "serve"],
            env=_env(tmp, tmp / "lake"),
            cwd=str(ROOT),
        )  # fmt: skip
    )
    host = (
        StdioServer(
            StdioServerParameters(
                command=sys.executable,
                args=["-m", "tests.conformance.stdio_host", str(tmp / "host"), ",".join(hosted)],
                env=_env(tmp, tmp / "host" / "lake"),
                cwd=str(ROOT),
            )  # fmt: skip
        )
        if hosted
        else None
    )

    def world(server: StdioServer) -> World:
        return World(registry=REGISTRY, engine=None, fixtures=fixtures, call=server.call)

    try:
        yield {d: world(host if host is not None and d in hosted else plain) for d in CHOSEN}
    finally:
        plain.close()
        if host is not None:
            host.close()


def test_one_source_of_each_adapter_type_is_chosen() -> None:
    kinds = {REGISTRY.get(d).entry.source.kind for d in CHOSEN}
    used = {d.entry.source.kind for d in REGISTRY if d.entry.tier != "private" and d.semantic.series}
    assert kinds == used


# Over stdio, every kind of case but the analysis tools other than get_rate (the same code path as in-process).
STDIO_CASES = [c for c in CASES if c.kind != "analysis" or c.detail.startswith("get_rate:")]


@pytest.mark.parametrize("case", [param(c, STDIO) for c in STDIO_CASES])
def test_declared_is_reachable_over_stdio(stdio_worlds: dict[str, World], case: Case) -> None:
    case.run(stdio_worlds[case.dataset])
