"""Rank the catalogued datasets for each routing question, with one checkout's search_datasets and suggest_datasets.

This is the half of the routing check (eval/routing.py) that runs the code under test. It imports
`health_data_registry` from whatever environment runs it and loads the catalog from `--root`, so the same file ranks
main's code and a pull request's code alike. It needs the standard library and the package, nothing from `eval/`,
so CI can run it as a single file inside a container that holds the checkout under test and nothing else:

    python -P eval/routing_rank.py --root <checkout> --questions <file> --out <rankings.json>

`--questions` is a JSON-lines file; only each line's `id` and `question` are read, so a labels file or a questions
file both work. Nothing is printed but counts: never a question, an id or a ranking (hard rule 14).

How each tool is asked, as a client would ask it with the whole question:

- `search_datasets(topic=<question>, limit=20)`: its rows in order. The MCP tool's default limit is 5; 20 (the
  tool's cap) keeps ranks below 5 visible to MRR.
- `suggest_datasets(<question>)`: its rows in order, keeping only those marked `yes` or `unknown`. A `no` row says
  the source can't answer, so it never counts as found.

A reply with no table (a refusal), or a tool that raises, is an empty ranking. Only ids of the checkout's own
catalog are kept, each once.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

FORMAT = 1
SEARCH = "search_datasets"
SUGGEST = "suggest_datasets"
TOOLS = (SEARCH, SUGGEST)
SEARCH_LIMIT = 20
FOUND = frozenset({"yes", "unknown"})  # suggest_datasets rows that count as offered
MAX_QUESTIONS = 1000
MAX_QUESTION_CHARS = 2000


class RankError(Exception):
    """A run that can't go on. Its message is written here and never quotes a question."""


def ranked_ids(out: object, tool: str, catalog: Iterable[str]) -> list[str]:
    """The catalog ids in a tool's JSON reply, in the reply's order, each once. A reply without a table is empty.
    For suggest_datasets only the rows marked yes or unknown count."""
    if not isinstance(out, Mapping):
        return []
    columns, rows = out.get("columns"), out.get("rows")
    if not isinstance(columns, list) or not isinstance(rows, list) or "source_id" not in columns:
        return []
    col = columns.index("source_id")
    verdict = columns.index("can_answer") if tool == SUGGEST and "can_answer" in columns else None
    known = set(catalog)
    seen: list[str] = []
    for r in rows:
        if not isinstance(r, list | tuple) or len(r) <= col:
            continue
        if tool == SUGGEST and (verdict is None or len(r) <= verdict or r[verdict] not in FOUND):
            continue
        sid = r[col]
        if isinstance(sid, str) and sid in known and sid not in seen:
            seen.append(sid)
    return seen


def read_questions(path: Path) -> list[tuple[str, str]]:
    """(id, question) for each line; any other key is ignored. Messages never quote a line."""
    out: list[tuple[str, str]] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise RankError(f"line {n} of the questions file is not JSON") from None
        qid, text = (rec.get("id"), rec.get("question")) if isinstance(rec, dict) else (None, None)
        if not isinstance(qid, str) or not qid or not isinstance(text, str) or not text.strip():
            raise RankError(f"line {n} of the questions file has no id or no question text")
        if len(text) > MAX_QUESTION_CHARS:
            raise RankError(f"line {n} of the questions file is longer than {MAX_QUESTION_CHARS} characters")
        out.append((qid, text))
    if not out:
        raise RankError("the questions file holds no question")
    if len(out) > MAX_QUESTIONS:
        raise RankError(f"the questions file holds more than {MAX_QUESTIONS} questions")
    if len({q for q, _ in out}) != len(out):
        raise RankError("two questions share an id")
    return out


Caller = Callable[[str], object]


def rank(
    questions: Sequence[tuple[str, str]], calls: Mapping[str, Caller], catalog: Sequence[str]
) -> dict[str, Any]:
    """Each question's ranking from each tool, and how many calls raised (an empty ranking each)."""
    rankings: dict[str, dict[str, list[str]]] = {}
    errors = 0
    for qid, text in questions:
        row: dict[str, list[str]] = {}
        for tool in TOOLS:
            try:
                row[tool] = ranked_ids(calls[tool](text), tool, catalog)
            except Exception:  # the code under test failed: an empty ranking, counted, never its message
                row[tool] = []
                errors += 1
        rankings[qid] = row
    return {"format": FORMAT, "catalog_ids": sorted(catalog), "errors": errors, "rankings": rankings}


def _calls(root: Path) -> tuple[dict[str, Caller], list[str]]:
    from health_data_registry import tools
    from health_data_registry.registry import load_registry

    reg = load_registry(root)
    catalog = [ds.id for ds in reg]
    calls: dict[str, Caller] = {
        SEARCH: lambda q: tools.search_datasets(reg, topic=q, limit=SEARCH_LIMIT, fmt="json"),
        SUGGEST: lambda q: tools.suggest_datasets(reg, q, fmt="json"),
    }
    return calls, catalog


def main(
    argv: Sequence[str] | None = None, load: Callable[[Path], tuple[dict[str, Caller], list[str]]] = _calls
) -> int:
    ap = argparse.ArgumentParser(prog="routing_rank.py", description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True, type=Path, help="the checkout whose catalog to load")
    ap.add_argument("--questions", required=True, type=Path, help="JSON lines with id and question")
    ap.add_argument("--out", required=True, type=Path, help="where to write the rankings (JSON)")
    a = ap.parse_args(argv)
    try:
        questions = read_questions(a.questions)
        calls, catalog = load(a.root)
        result = rank(questions, calls, catalog)
        a.out.write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
    except RankError as exc:
        sys.stdout.write(f"::error::{exc}\n")
        return 1
    except Exception as exc:  # the message could quote a question, so only its type is shown
        sys.stdout.write(f"::error::ranking failed ({type(exc).__name__}); details withheld.\n")
        return 1
    sys.stdout.write(f"ranked={len(questions)} errors={result['errors']} catalog={len(catalog)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
