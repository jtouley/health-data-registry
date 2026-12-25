"""Local DEV routing check. Run from a worktree root: uv run python route_check.py OUT.json ; or: ... compare MAIN.json HEAD.json"""

import json
import sys
from pathlib import Path

if sys.argv[1] == "compare":
    a, b = (json.loads(Path(p).read_text()) for p in sys.argv[2:4])
    bad = 0
    for k in a:
        x, y = a[k], b[k]
        if (y or 999) > (x or 999):
            bad += 1
            print("WORSE", k, x, "->", y)
        elif x != y:
            print("better", k, x, "->", y)
    print("worse:", bad, "of", len(a))
    sys.exit(bool(bad))
from health_data_registry import tools as t
from health_data_registry.registry import load_registry

r = load_registry(Path("."))
sub = t._subgroup_tokens(r)
hay = {d.id: t._haystack(d) for d in r}
out = {}
for line in Path("eval/dev/routing_dev.jsonl").read_text().splitlines():
    q = json.loads(line)
    w = t._tokens(q["question"])
    w = (w - sub) or w
    s = [i for n, i in sorted((-len(w & h), i) for i, h in hay.items()) if n < 0]
    out[q["id"]] = min((s.index(e) + 1 for e in q["expected_source_ids"] if e in s), default=None)
Path(sys.argv[1]).write_text(json.dumps(out))
