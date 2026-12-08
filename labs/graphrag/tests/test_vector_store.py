"""The Lance store returns rows on Neo4j's cosine scale, (1 + cos) / 2, and the alias rule needs the whole name."""

from __future__ import annotations

from pathlib import Path

import lancedb
import pyarrow as pa
import pytest

from graphrag import alias_in_question
from vector_store import LanceStore


def test_lance_scores_on_neo4j_scale(tmp_path: Path):
    rows = {
        "chunk": ["a", "b", "c"],
        "kind": ["grain"] * 3,
        "text": ["x", "y", "z"],
        "source": ["s"] * 3,
        "about_label": ["Dataset"] * 3,
        "about_key": ["d1", "d2", "d3"],
    }
    vecs = [[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0]]  # cos to [1, 0]: 1, 0, -1
    lancedb.connect(str(tmp_path)).create_table(
        "chunks", pa.table({**rows, "vector": pa.array(vecs, type=pa.list_(pa.float32(), 2))})
    )
    hits = LanceStore(tmp_path).search([1.0, 0.0], 3)
    assert [h["chunk"] for h in hits] == ["a", "b", "c"]
    assert [h["score"] for h in hits] == pytest.approx([1.0, 0.5, 0.0], abs=1e-6)
    assert set(hits[0]) == {"chunk", "kind", "text", "source", "about_label", "about_key", "score"}


@pytest.mark.parametrize(
    ("alias", "question", "expected"),
    [
        ("MRSA", "Which sources track MRSA?", True),
        ("German measles", "Measles cases in Michigan", False),
        ("C. diff", "C diff infections in hospitals", True),
        ("CRE", "Where is CREST data?", False),
    ],
)
def test_alias_needs_whole_name(alias, question, expected):
    assert alias_in_question(alias, question) is expected
