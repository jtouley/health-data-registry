"""Score vector RAG against GraphRAG on eval/questions.yaml, with each vector store.

    uv run python eval_retrieval.py [--k 5] [--stores neo4j,lance] [--out eval/results.md]

Metrics per method, averaged over questions:
  recall@k  share of a question's gold datasets in the top k
  hit@1     the top dataset is gold
  MRR       1 / rank of the first gold dataset (0 when none is retrieved)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from build_graph import driver
from graphrag import graph_rag, vector_rag
from vector_store import store as open_store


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
    ap.add_argument("--stores", default="neo4j,lance")
    ap.add_argument("--questions", default="eval/questions.yaml")
    ap.add_argument("--out", default="eval/results.md")
    ap.add_argument("--json", default="eval/run.json", help="per-question metrics, for verify_baseline.py")
    args = ap.parse_args()

    qs = yaml.safe_load(Path(args.questions).read_text())["questions"]
    stores = args.stores.split(",")
    methods = [(st, m) for st in stores for m in ("vector", "graph")]
    totals = {sm: {"recall": 0.0, "hit1": 0.0, "mrr": 0.0} for sm in methods}
    per_q: list[tuple[str, set[str], dict[tuple[str, str], tuple[dict, list[str]]]]] = []
    with driver() as drv:
        vs = {st: open_store(st, drv) for st in stores}
        for item in qs:
            gold = set(item["gold"])
            res = {}
            for st, m in methods:
                fn = vector_rag if m == "vector" else lambda *a, **kw: graph_rag(*a, **kw)[0]
                ranked = [h.dataset for h in fn(drv, item["q"], store=vs[st])]
                s = score(ranked, gold, args.k)
                for key in s:
                    totals[(st, m)][key] += s[key]
                res[(st, m)] = (s, ranked[: args.k])
            per_q.append((item["q"], gold, res))

    n = len(qs)
    label = {"vector": "Vector RAG", "graph": "GraphRAG"}
    lines = [
        f"# Retrieval eval: vector RAG vs GraphRAG ({n} questions, k={args.k})",
        "",
        "| Vector store | Method | recall@k | hit@1 | MRR |",
        "|---|---|---|---|---|",
    ]
    for st, m in methods:
        t = totals[(st, m)]
        lines.append(
            f"| {st} | {label[m]} | {t['recall'] / n:.2f} | {t['hit1'] / n:.2f} | {t['mrr'] / n:.2f} |"
        )
    lines += ["", "Recall@k per question, and the gold datasets each method missed:", ""]
    head = " | ".join(f"{st} {m}" for st, m in methods)
    lines += [f"| Question | {head} | Missed |", "|---|" + "---|" * len(methods) + "---|"]
    for q, gold, res in per_q:
        cells = " | ".join(f"{res[sm][0]['recall']:.2f}" for sm in methods)
        missed = "; ".join(
            f"{st} {m}: {', '.join(sorted(gold - set(res[(st, m)][1])))}"
            for st, m in methods
            if gold - set(res[(st, m)][1])
        )
        lines.append(f"| {q} | {cells} | {missed or '-'} |")
    report = "\n".join(lines) + "\n"
    runs = {
        st: {q: {m: res[(st, m)][0] for m in ("vector", "graph")} for q, _, res in per_q} for st in stores
    }
    Path(args.json).write_text(json.dumps({"k": args.k, "stores": runs}, indent=1, sort_keys=True) + "\n")
    Path(args.out).write_text(report)
    print(report)


if __name__ == "__main__":
    main()
