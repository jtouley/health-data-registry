"""Ranking metrics shared by every eval script; standard library only."""

from __future__ import annotations


def score(ranked: list[str], gold: set[str], k: int) -> dict[str, float]:
    """recall@k, hit@1 and MRR (1 / rank of the first gold dataset, 0 when none is retrieved)."""
    top = ranked[:k]
    first = next((i for i, d in enumerate(ranked, 1) if d in gold), None)
    return {
        "recall": len(gold & set(top)) / len(gold),
        "hit1": float(bool(ranked) and ranked[0] in gold),
        "mrr": 1 / first if first else 0.0,
    }
