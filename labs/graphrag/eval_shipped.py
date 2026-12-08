"""Score what the registry ships today (search_datasets and suggest_datasets, from tools.py) on the same questions
as the graph, blind on the held-out set.

Run it in the registry's own environment, from a checkout of the code to score (e.g. a worktree of origin/main):

    uv run --project /path/to/registry python eval_shipped.py --registry /path/to/registry [--set heldout|visible]
        [--compare eval/heldout_run.json] --out eval/shipped_heldout.json

The ranking of each tool is the order of its rows: search_datasets by number of topic words matched (given the
whole question as its topic, with limit 20: it is meant for a short topic, so this is the way a client could
misuse it, not its best case); suggest_datasets by fits, then unknown, then doesn't fit, as it orders them. A
refusal counts as an empty ranking. On the held-out set it prints only aggregates and paired win/loss counts.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from eval_heldout import load_sealed, qid
from metrics import score

HERE = Path(__file__).resolve().parent


def ranked_ids(out: object, ids: set[str]) -> list[str]:
    if not isinstance(out, dict) or "rows" not in out:
        return []
    col = out["columns"].index("source_id") if "source_id" in out.get("columns", []) else 0
    return [r[col] for r in out["rows"] if r[col] in ids]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--registry", type=Path, required=True, help="the registry checkout whose tools to score")
    ap.add_argument("--set", choices=["heldout", "visible"], default="heldout")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--compare", type=Path, help="an eval_heldout.py run to pair against (its neo4j store)")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    if args.set == "heldout":
        qs = load_sealed()
    else:
        qs = yaml.safe_load((HERE / "eval" / "questions.yaml").read_text())["questions"]
    sys.path.insert(0, str((args.registry / "src").resolve()))
    from health_data_registry import tools
    from health_data_registry.registry import load_registry

    reg = load_registry(args.registry)
    ids = {ds.entry.id for ds in reg}
    calls = {
        "search_datasets": lambda q: tools.search_datasets(reg, topic=q, limit=20, fmt="json"),
        "suggest_datasets": lambda q: tools.suggest_datasets(reg, q, fmt="json"),
    }
    runs: dict[str, dict[str, dict]] = {name: {} for name in calls}
    for item in qs:
        gold = set(item["gold"])
        for name, call in calls.items():
            runs[name][qid(item["q"])] = {"ranked": score(ranked_ids(call(item["q"]), ids), gold, args.k)}

    n = len(qs)
    print(f"{args.set} set: {n} questions, k={args.k}")
    for name, per_q in runs.items():
        mean = {m: sum(r["ranked"][m] for r in per_q.values()) / n for m in ("recall", "hit1", "mrr")}
        print(
            f"  {name:17} recall@{args.k} {mean['recall']:.3f}  hit@1 {mean['hit1']:.3f}  MRR {mean['mrr']:.3f}"
        )
    if args.compare:
        other = json.loads(args.compare.read_text())["stores"]["neo4j"]
        for name, per_q in runs.items():
            for method in ("vector", "graph"):
                line = []
                for m in ("recall", "hit1", "mrr"):
                    d = [other[q][method][m] - per_q[q]["ranked"][m] for q in per_q]
                    line.append(f"{m} {sum(x > 1e-9 for x in d)}/{sum(x < -1e-9 for x in d)}")
                print(f"  {method:6} (neo4j) vs {name}: better/worse per question: {', '.join(line)}")
    args.out.write_text(
        json.dumps({"k": args.k, "set": args.set, "n": n, "tools": runs}, indent=1, sort_keys=True) + "\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
