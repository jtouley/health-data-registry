"""A read-only MCP server over the knowledge graph, so an agent can route a question before it calls the
registry's own data tools.

    uv run python mcp_server.py          # stdio
    claude mcp add hdr-graph -- uv run --project /path/to/labs/graphrag python /path/to/labs/graphrag/mcp_server.py

Tools take no Cypher from the caller: every query is fixed here and parameterised. HDR_VECTOR_STORE=lance reads
the chunk vectors from the Lance table instead of Neo4j's index (vector_store.py).
"""

from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer

from build_graph import driver
from graphrag import fact_cards, graph_rag, plan
from vector_store import store

mcp = MCPServer("hdr-graph")
_drv = driver()
_store = store(os.environ.get("HDR_VECTOR_STORE", "neo4j"), _drv)


@mcp.tool()
def route_question(question: str, top: int = 5) -> dict:
    """Which public infectious-disease datasets can answer this question, ranked, with the graph path or text
    match that put each one there and a fact card (publisher, licence, years, geography, conditions, metrics,
    dimensions never to add across, caveats). It names sources; it does not return counts or rates."""
    ranked, linked = graph_rag(_drv, question, store=_store)
    top_hits = ranked[: max(1, min(top, 10))]
    cards = {c["id"]: c for c in fact_cards(_drv, [h.dataset for h in top_hits])}
    return {
        "linked_entities": [{"type": e["label"], "name": e["name"]} for e in linked],
        "datasets": [
            {
                "id": h.dataset,
                "score": round(h.score, 2),
                "why": list(dict.fromkeys(h.why)),
                "card": cards.get(h.dataset),
            }
            for h in top_hits
        ],
    }


@mcp.tool()
def plan_query(question: str, top: int = 3) -> dict:
    """Before reading any numbers: for the places and years a question names, what each of the best-ranked
    datasets declares it covers (and the publisher's or reviewer's basis for it), which years have rows, and which
    dbt mart to read with which place and time columns. Coverage that is not declared is reported as not
    declared, not as missing. It plans the query; it returns no counts or rates."""
    ranked, _ = graph_rag(_drv, question, store=_store)
    return plan(_drv, question, [h.dataset for h in ranked[: max(1, min(top, 10))]])


@mcp.tool()
def related_datasets(dataset_id: str) -> list[dict]:
    """Datasets that share a condition, pathogen or GBD cause with this one, and what they share: the other
    sources to check before trusting one source alone."""
    with _drv.session() as s:
        return s.run(
            """
            MATCH (a:Dataset {key: $id})-[:REPORTS]->(c:Condition)
            OPTIONAL MATCH (c)-[:CAUSED_BY|ALIGNS_TO_GBD_CAUSE]->(hub)
            WITH a, collect(DISTINCT c) + collect(DISTINCT hub) AS hubs
            UNWIND hubs AS h
            MATCH (h)<-[:REPORTS|CAUSED_BY|ALIGNS_TO_GBD_CAUSE*1..2]-(b:Dataset) WHERE b <> a
            RETURN b.key AS id, b.title AS title, collect(DISTINCT labels(h)[0] + ': ' + coalesce(h.name, h.key))[..8] AS shared
            ORDER BY size(shared) DESC LIMIT 15
            """,
            id=dataset_id,
        ).data()


@mcp.tool()
def governing_decisions(topic: str, k: int = 3) -> list[dict]:
    """The registry's architecture decisions (ADRs) most relevant to a topic, e.g. 'can a model extract numbers
    from a PDF' or 'may WHO data be mirrored', with the passage that applies."""
    from embed import embed_query

    with _drv.session() as s:
        return s.run(
            "CALL db.index.vector.queryNodes('chunk_embedding', 40, $v) YIELD node, score "
            "MATCH (node)-[:DESCRIBES]->(adr:ADR) "
            "RETURN adr.key AS adr, adr.title AS title, adr.status AS status, node.text AS passage, score "
            "ORDER BY score DESC LIMIT $k",
            v=embed_query(topic),
            k=k,
        ).data()


if __name__ == "__main__":
    mcp.run()
