"""Two vector stores behind one interface: Neo4j's vector index and an embedded LanceDB table.

    uv run python vector_store.py --repo ../.. [--path lance]    # build the Lance table (~2 min, embedding)

Both hold the same chunks (load_sources.py) embedded by the same model (embed.py), and both return rows of
chunk, kind, text, source, about_label, about_key and score, so retrieval code doesn't know which one it reads.
Scores are on Neo4j's cosine scale, (1 + cos) / 2: Lance returns a cosine distance d = 1 - cos, so its score is
1 - d / 2, and the same query gives the same number from either store.

Neo4j's index is approximate (HNSW); with no index built, Lance searches exactly, so small differences in the
ranking come from the approximation, not the embeddings. Lance writes a new table version on every build, so a
retrieval run can name exactly which chunks it searched.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Protocol

from neo4j import Driver

LANCE_PATH = Path(__file__).parent / "lance"
LANCE_TABLE = "chunks"


class VectorStore(Protocol):
    name: str

    def search(self, vector: list[float], k: int) -> list[dict]: ...


class Neo4jStore:
    name = "neo4j"

    def __init__(self, drv: Driver) -> None:
        self.drv = drv

    def search(self, vector: list[float], k: int) -> list[dict]:
        with self.drv.session() as s:
            return s.run(
                "CALL db.index.vector.queryNodes('chunk_embedding', $k, $v) YIELD node, score "
                "MATCH (node)-[:DESCRIBES]->(about) "
                "RETURN node.key AS chunk, node.kind AS kind, node.text AS text, node.source AS source, score, "
                "       labels(about)[0] AS about_label, about.key AS about_key",
                k=k,
                v=vector,
            ).data()


class LanceStore:
    name = "lance"

    def __init__(self, path: Path = LANCE_PATH, table: str = LANCE_TABLE) -> None:
        import lancedb

        self.table = lancedb.connect(str(path)).open_table(table)

    @property
    def version(self) -> int:
        return self.table.version

    def search(self, vector: list[float], k: int) -> list[dict]:
        rows = (
            self.table.search(vector)
            .distance_type("cosine")
            .limit(k)
            .select(["chunk", "kind", "text", "source", "about_label", "about_key", "_distance"])
            .to_list()
        )
        return [
            {**{c: r[c] for c in r if c not in {"_distance", "vector"}}, "score": 1 - r["_distance"] / 2}
            for r in rows
        ]


def store(name: str, drv: Driver | None = None) -> VectorStore:
    if name == "neo4j":
        if drv is None:
            raise ValueError("the neo4j store needs a driver")
        return Neo4jStore(drv)
    if name == "lance":
        return LanceStore()
    raise ValueError(f"unknown vector store {name!r}: neo4j or lance")


def build_lance(repo: Path, path: Path = LANCE_PATH, table: str = LANCE_TABLE) -> tuple[int, int]:
    """Embed every chunk and write the Lance table (a new version each time). Returns (rows, version)."""
    import lancedb
    import pyarrow as pa

    from embed import DIM, MODEL_NAME, embed
    from load_sources import load_all

    chunks = load_all(repo).chunks
    vectors = embed([c.text for c in chunks])
    data = pa.table(
        {
            "chunk": [c.id for c in chunks],
            "kind": [c.kind for c in chunks],
            "text": [c.text for c in chunks],
            "source": [c.source for c in chunks],
            "about_label": [c.about_label for c in chunks],
            "about_key": [c.about_key for c in chunks],
            "vector": pa.array([list(map(float, v)) for v in vectors], type=pa.list_(pa.float32(), DIM)),
        }
    ).replace_schema_metadata({"embedding_model": MODEL_NAME})
    db = lancedb.connect(str(path))
    t = db.create_table(table, data, mode="overwrite")
    return t.count_rows(), t.version


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the Lance chunk table")
    ap.add_argument("--repo", default="../..")
    ap.add_argument("--path", type=Path, default=LANCE_PATH)
    args = ap.parse_args()
    rows, version = build_lance(Path(args.repo), args.path)
    print(f"lance: {rows} chunks in {args.path}/{LANCE_TABLE}.lance, version {version}")


if __name__ == "__main__":
    main()
