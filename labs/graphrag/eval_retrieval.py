"""Score vector RAG against GraphRAG on eval/questions.yaml.

    uv run python eval_retrieval.py [--k 5] [--out eval/results.md]

Metrics per method, averaged over questions:
  recall@k  share of a question's gold datasets in the top k
  hit@1     the top dataset is gold
  MRR       1 / rank of the first gold dataset (0 when none is retrieved)
"""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from build_graph import driver
from graphrag import graph_rag, vector_rag


def score(ranked: list[str], gold: set[str], k: int) -> dict[str, float]:
    top = ranked[:k]
    first = next((i for i, d in enumerate(ranked, 1) if d in gold), None)
    return {
        "recall": len(gold & set(top)) / len(gold),
        "hit1": float(bool(ranked) and ranked[0] in gold),
        "mrr": 1 / first if first else 0.0,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--questions", default="eval/questions.yaml")
    ap.add_argument("--out", default="eval/results.md")
    args = ap.parse_args()

    qs = yaml.safe_load(Path(args.questions).read_text())["questions"]
    rows = []
    totals = {m: {"recall": 0.0, "hit1": 0.0, "mrr": 0.0} for m in ("vector", "graph")}
    with driver() as drv:
        for item in qs:
            gold = set(item["gold"])
            v = [h.dataset for h in vector_rag(drv, item["q"])]
            g = [h.dataset for h in graph_rag(drv, item["q"])[0]]
            sv, sg = score(v, gold, args.k), score(g, gold, args.k)
            for m, s in (("vector", sv), ("graph", sg)):
                for key in s:
                    totals[m][key] += s[key]
            rows.append((item["q"], sv, sg, v[: args.k], g[: args.k], gold))

    n = len(qs)
    lines = [
        f"# Retrieval eval: vector RAG vs GraphRAG ({n} questions, k={args.k})",
        "",
        "| Method | recall@k | hit@1 | MRR |",
        "|---|---|---|---|",
    ]
    for m, label in (("vector", "Vector RAG"), ("graph", "GraphRAG")):
        t = totals[m]
        lines.append(f"| {label} | {t['recall'] / n:.2f} | {t['hit1'] / n:.2f} | {t['mrr'] / n:.2f} |")
    lines += [
        "",
        "| Question | Vector recall | Graph recall | Gold missed by vector | Gold missed by graph |",
        "|---|---|---|---|---|",
    ]
    for q, sv, sg, v, g, gold in rows:
        lines.append(
            f"| {q} | {sv['recall']:.2f} | {sg['recall']:.2f} | {', '.join(sorted(gold - set(v))) or '-'} | "
            f"{', '.join(sorted(gold - set(g))) or '-'} |"
        )
    report = "\n".join(lines) + "\n"
    Path(args.out).write_text(report)
    print(report)


if __name__ == "__main__":
    main()
