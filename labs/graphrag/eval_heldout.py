"""Score retrieval on the sealed held-out question set without showing anyone the questions.

    uv run python eval_heldout.py --out eval/heldout_run.json [--stores neo4j,lance]
    uv run python eval_heldout.py --code /path/to/old/labs/graphrag --stores neo4j --out eval/heldout_baseline.json
    uv run python verify_baseline.py --baseline eval/heldout_baseline.json --run eval/heldout_run.json

eval/heldout/questions.yaml was written by an agent that saw only catalog/, never this lab's code, questions or
results, and its gold datasets were checked by a second such agent (eval/heldout/README.md). Whoever develops the
retrieval must not read it: like the repo's eval/sealed/ (hard rule 14), it is a held-out set, and a question
seen while tuning is no longer held out.

So this script checks the file against the sha256 in eval/heldout/SEAL before scoring, refuses on any change, and
writes and prints nothing but aggregate metrics and per-question metrics keyed by an opaque id (the first 12 hex
digits of the question's sha256): never a question, a gold dataset or a ranking.

--code scores another version of the retrieval (e.g. the baseline commit's, from a git worktree) against the
graph currently loaded in Neo4j.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
HELDOUT = HERE / "eval" / "heldout"


def qid(question: str) -> str:
    return hashlib.sha256(question.encode("utf-8")).hexdigest()[:12]


def load_sealed(path: Path = HELDOUT / "questions.yaml", seal: Path = HELDOUT / "SEAL") -> list[dict]:
    import yaml

    raw = path.read_bytes()
    expected = json.loads(seal.read_text())["sha256"]
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected:
        raise SystemExit(f"{path} does not match its seal ({actual[:12]} != {expected[:12]}): not scoring")
    qs = yaml.safe_load(raw)["questions"]
    if len({qid(q["q"]) for q in qs}) != len(qs):
        raise SystemExit("two held-out questions share an id")
    return qs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--code", type=Path, default=HERE, help="the lab directory whose retrieval code to score")
    ap.add_argument("--stores", default="neo4j")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--label", default="", help="what this run is, recorded in the output (e.g. a commit)")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    qs = load_sealed()
    sys.path.insert(0, str(args.code.resolve()))
    from build_graph import driver
    from eval_retrieval import score
    from graphrag import graph_rag, vector_rag

    takes_store = "store" in inspect.signature(graph_rag).parameters
    stores = args.stores.split(",")
    if not takes_store and stores != ["neo4j"]:
        raise SystemExit("that code has no vector store choice: use --stores neo4j")

    runs: dict[str, dict[str, dict]] = {}
    with driver() as drv:
        for st in stores:
            kw = {}
            if takes_store:
                from vector_store import store

                kw["store"] = store(st, drv)
            runs[st] = {}
            for item in qs:
                gold = set(item["gold"])
                v = [h.dataset for h in vector_rag(drv, item["q"], **kw)]
                g = [h.dataset for h in graph_rag(drv, item["q"], **kw)[0]]
                runs[st][qid(item["q"])] = {"vector": score(v, gold, args.k), "graph": score(g, gold, args.k)}

    n = len(qs)
    print(f"held-out set: {n} questions, seal ok, k={args.k}")
    for st, per_q in runs.items():
        for m in ("vector", "graph"):
            mean = {k: sum(r[m][k] for r in per_q.values()) / n for k in ("recall", "hit1", "mrr")}
            print(
                f"  {st:6} {m:6} recall@{args.k} {mean['recall']:.3f}  hit@1 {mean['hit1']:.3f}  MRR {mean['mrr']:.3f}"
            )
    args.out.write_text(
        json.dumps({"k": args.k, "label": args.label, "n": n, "stores": runs}, indent=1, sort_keys=True)
        + "\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
