"""Load the graph from load_sources.py into Neo4j, with a vector index over chunk embeddings.

    uv run python build_graph.py --repo ../.. [--wipe]

Connection comes from NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD (defaults: bolt://localhost:7687, neo4j,
graphrag-demo). Every write is a MERGE, so a rerun is idempotent.
"""

from __future__ import annotations

import argparse
import collections
import os
from pathlib import Path

from neo4j import Driver, GraphDatabase

from embed import DIM, MODEL_NAME, embed
from load_sources import Graph, load_all

BATCH = 500
# Names a question is matched against for entity linking. Alias comes from load_marts.py (dim_condition).
ENTITY_LABELS = ["Condition", "Pathogen", "GBDCause", "Dataset", "Publisher", "Alias"]


def driver() -> Driver:
    return GraphDatabase.driver(
        os.environ.get("NEO4J_URI", "bolt://localhost:7687"),
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ.get("NEO4J_PASSWORD", "graphrag-demo")),
    )


def _batches(rows: list, n: int = BATCH):
    for i in range(0, len(rows), n):
        yield rows[i : i + n]


def create_schema(drv: Driver, labels: set[str]) -> None:
    with drv.session() as s:
        for label in sorted(labels | {"Chunk"}):
            s.run(
                f"CREATE CONSTRAINT {label.lower()}_key IF NOT EXISTS FOR (n:{label}) REQUIRE n.key IS UNIQUE"
            )
        s.run(
            "CREATE VECTOR INDEX chunk_embedding IF NOT EXISTS FOR (c:Chunk) ON (c.embedding) "
            "OPTIONS {indexConfig: {`vector.dimensions`: $dim, `vector.similarity_function`: 'cosine'}}",
            dim=DIM,
        )
        current = s.run(
            "SHOW FULLTEXT INDEXES YIELD name, labelsOrTypes WHERE name = 'entity_names'"
        ).single()
        if current and sorted(current["labelsOrTypes"]) != sorted(ENTITY_LABELS):
            s.run("DROP INDEX entity_names")
        s.run(
            "CREATE FULLTEXT INDEX entity_names IF NOT EXISTS "
            f"FOR (n:{'|'.join(ENTITY_LABELS)}) ON EACH [n.name, n.title, n.key]"
        )
        s.run("CALL db.awaitIndexes(120)")


def write_graph(drv: Driver, g: Graph) -> None:
    by_label: dict[str, list[dict]] = collections.defaultdict(list)
    for n in g.nodes.values():
        by_label[n.label].append({"key": n.key, "props": n.props})
    by_rel: dict[tuple[str, str, str], list[dict]] = collections.defaultdict(list)
    for e in g.edges:
        by_rel[(e.src_label, e.rel, e.dst_label)].append(
            {"src": e.src_key, "dst": e.dst_key, "props": e.props}
        )

    with drv.session() as s:
        for label, rows in by_label.items():
            for b in _batches(rows):
                s.run(f"UNWIND $rows AS r MERGE (n:{label} {{key: r.key}}) SET n += r.props", rows=b)
        for (src, rel, dst), rows in by_rel.items():
            for b in _batches(rows):
                s.run(
                    f"UNWIND $rows AS r MATCH (a:{src} {{key: r.src}}) MATCH (b:{dst} {{key: r.dst}}) "
                    f"MERGE (a)-[x:{rel}]->(b) SET x += r.props",
                    rows=b,
                )


def write_chunks(drv: Driver, g: Graph) -> None:
    vectors = embed([c.text for c in g.chunks])
    rows = [
        {
            "key": c.id,
            "kind": c.kind,
            "text": c.text,
            "source": c.source,
            "about_label": c.about_label,
            "about_key": c.about_key,
            "embedding": v,
        }
        for c, v in zip(g.chunks, vectors, strict=True)
    ]
    by_label: dict[str, list[dict]] = collections.defaultdict(list)
    for r in rows:
        by_label[r["about_label"]].append(r)
    with drv.session() as s:
        for label, lrows in by_label.items():
            for b in _batches(lrows, 200):
                s.run(
                    f"UNWIND $rows AS r MATCH (n:{label} {{key: r.about_key}}) "
                    "MERGE (c:Chunk {key: r.key}) "
                    "SET c.kind = r.kind, c.text = r.text, c.source = r.source, c.embedding = r.embedding, "
                    "    c.model = $model "
                    "MERGE (c)-[:DESCRIBES]->(n)",
                    rows=b,
                    model=MODEL_NAME,
                )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default="../..", help="path to a health-data-registry checkout")
    ap.add_argument("--wipe", action="store_true", help="delete every node first")
    args = ap.parse_args()

    g = load_all(Path(args.repo))
    with driver() as drv:
        if args.wipe:
            with drv.session() as s:
                s.run("MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS")
        create_schema(drv, {n.label for n in g.nodes.values()})
        write_graph(drv, g)
        write_chunks(drv, g)
        with drv.session() as s:
            counts = s.run("MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n ORDER BY n DESC").data()
            rels = s.run("MATCH ()-[r]->() RETURN count(r) AS n").single()["n"]
    print({c["label"]: c["n"] for c in counts}, "relationships:", rels)


if __name__ == "__main__":
    main()
