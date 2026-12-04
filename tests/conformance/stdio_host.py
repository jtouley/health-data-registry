"""The real MCP server on stdio, over the conformance world: `python -m tests.conformance.stdio_host <work> <ids>`.

Used for a source the plain `health-data-registry serve` can't be pointed at: a live-only source (held in memory, as
a live read holds it) or one whose synthetic rows are served with a check relaxed (tests/conformance/world.py).
The server object is the one build_server makes for every client; only its registry and engine come from here.
"""

from __future__ import annotations

import sys
from pathlib import Path

from health_data_registry.server import build_server
from tests.conformance.world import make_world


def main() -> None:
    work, ids = Path(sys.argv[1]), sys.argv[2].split(",")
    world = make_world(work, only=ids)
    build_server(world.registry, world.engine).run("stdio")


if __name__ == "__main__":
    main()
