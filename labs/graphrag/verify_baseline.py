"""Is a retrieval run above the frozen baseline? The bar for anything in this lab to go to main.

    uv run python eval_retrieval.py && uv run python verify_baseline.py [--store neo4j] [--method graph]

Compares eval/run.json (written by eval_retrieval.py) with eval/baseline.json, question by question. A run passes
only if no question gets worse on recall@k, hit@1 or MRR, and at least one gets better. A mean that rises while one
question falls does not pass: the averages hide which questions moved. Exit 0 on a pass, 1 otherwise.

eval/baseline.json is the run of commit acdd8e1 (metadata graph, Neo4j store) on the visible questions;
eval/heldout_baseline.json is the same commit on the sealed held-out set (eval_heldout.py), keyed by opaque ids. A
baseline changes only when a run passes, in a commit that says so.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

METRICS = ("recall", "hit1", "mrr")
EPS = 1e-9


def compare(base: dict[str, dict], run: dict[str, dict]) -> tuple[list[str], list[str]]:
    """Per-question gains and regressions, as readable lines."""
    if set(base) != set(run):
        raise SystemExit("the run and the baseline cover different questions: rerun eval_retrieval.py")
    better, worse = [], []
    for q in sorted(base):
        for m in METRICS:
            d = run[q][m] - base[q][m]
            if d > EPS:
                better.append(f"+ {m} {base[q][m]:.3f} -> {run[q][m]:.3f}  {q}")
            elif d < -EPS:
                worse.append(f"- {m} {base[q][m]:.3f} -> {run[q][m]:.3f}  {q}")
    return better, worse


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--baseline", type=Path, default=Path("eval/baseline.json"))
    ap.add_argument("--run", type=Path, default=Path("eval/run.json"))
    ap.add_argument("--store", default="neo4j")
    ap.add_argument("--method", default="graph", choices=["vector", "graph"])
    args = ap.parse_args()
    base = json.loads(args.baseline.read_text())
    run = json.loads(args.run.read_text())
    if run["k"] != base["k"]:
        raise SystemExit(f"run k={run['k']} but baseline k={base['k']}")
    if args.store not in run["stores"]:
        raise SystemExit(f"no {args.store} run in {args.run}")
    if "questions" in base:
        b = {q: v[args.method] for q, v in base["questions"].items()}
    else:  # a run file (held-out): its Neo4j run, the baseline's only store
        b = {q: v[args.method] for q, v in base["stores"]["neo4j"].items()}
    r = {q: v[args.method] for q, v in run["stores"][args.store].items()}
    better, worse = compare(b, r)
    for line in better + worse:
        print(line)
    ok = bool(better) and not worse
    print(
        f"{args.store} {args.method} vs baseline {base.get('commit') or base.get('label')}: {len(better)} gains, {len(worse)} regressions "
        f"-> {'ABOVE BASELINE' if ok else 'NOT ABOVE BASELINE'}"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
