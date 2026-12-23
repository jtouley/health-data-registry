# 0028. The MCP server, the HTTP API and the CLI are thin adapters over one core

- **Status:** Accepted (the maintainer's confirmation of the architecture, 25 Nov 2026, recorded in #51)
- **Date:** 2026-12-20
- **Related:** [#51](https://github.com/jtouley/health-data-registry/issues/51), hard rule 18 in
  [CLAUDE.md](../../CLAUDE.md#hard-rules), `tests/test_surfaces.py`

## Context

The registry answers the same questions through three surfaces: the MCP server on stdio (`server.py`), the hosted
Streamable HTTP server for the claude.ai connector (`hosted.py`), and the command line (`cli.py`). Each answer's
numbers, refusals, caveats and provenance are the registry's promise to a physician (hard rules 2, 8 and 12). If a
surface built any of that itself, two surfaces could give one question two different answers, and a fix made in
one place would leave the others behind.

## Decision

1. **One core.** The registry (`registry.py`), the read path (`query.py`, with `sql_guard.py`) and the tools
   (`tools.py`, `analysis.py`, with `stats.py`) hold every query, aggregation, refusal and provenance line.
2. **Thin surfaces.** The MCP server, the HTTP server and the CLI only parse a request, call the core's tool, and
   hand back what it returned, with their own transport concerns around it: paging on the wire, deadlines, rate
   limits, the result cap, content-free counters, process isolation and plain-words wrapping of a failure. None of
   them imports the core's machinery (duckdb, sqlglot, the SQL guard, the statistics), asks the engine for rows
   itself, or writes a provenance field.
3. **Checked, statically and by answer, as far as a test can.** `tests/test_surfaces.py` fails a surface module
   that imports that machinery (directly, relatively or through another module), calls any engine method but
   opening and closing it other than through the core's tools, or (for the two answering servers) names a
   provenance field; each of those checks is also run on code that breaks it. It also checks that the same request
   gets the same answer through the MCP server and the CLI on one synthetic lake, and through the hosted server over
   HTTP and the core on one hub release. Aggregation or a refusal written in a surface's own Python can't be told
   apart from a transport concern statically, so those checks catch it only for the requests they send; review
   catches the rest. The surfaces are listed in the test (`SURFACES`): a new one is added there.

## Consequences

- A new tool is written once, in the core, and each surface registers it.
- A change to an answer's wording, a refusal or provenance happens in the core and reaches every surface at once.
- The CLI's maintainer commands (refresh, fetch, pin-build, gate, decide, export-public) are operations on the
  lake and the control plane, not answers; they call their own modules and are not answer surfaces in this sense.
