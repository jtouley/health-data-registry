"""Local text embeddings (ONNX, no API key): BAAI/bge-small-en-v1.5, 384 dimensions."""

from __future__ import annotations

from functools import lru_cache

from fastembed import TextEmbedding

MODEL_NAME = "BAAI/bge-small-en-v1.5"
DIM = 384
# bge models retrieve best when the question (not the passage) carries this instruction.
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


@lru_cache(maxsize=1)
def _model() -> TextEmbedding:
    return TextEmbedding(MODEL_NAME)


def embed(texts: list[str]) -> list[list[float]]:
    return [v.tolist() for v in _model().embed(texts, batch_size=64)]


def embed_query(text: str) -> list[float]:
    return embed([QUERY_PREFIX + text])[0]
