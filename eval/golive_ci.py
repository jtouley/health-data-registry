"""The go-live pipeline's unattended steps, for CI (.github/workflows/golive-eval.yml): plan, write, judge, summarize.

The maintainer's rule (2 Dec 2026): "If it's not in CI for new datasets then it's never going to get done, this is
why we have eval, why would I review these". So the three-agent pipeline of eval/README.md ("Go-live runs") runs in
CI with the Claude API, in the GitHub environment `eval`:

    plan       the datasets to run: every `hosting: public` dataset that hasn't passed the gate for its current
               contract text (or the ones asked for), whose dbt models are complete, up to the config's cap.
    write      the question writer: one API call per set, each with its own focus (control_plane/golive.yaml,
               ci.focuses). Every query in the key is run read-only on the lake's snapshot, and its result is kept
               with the key, so expected answers are computed from the lake. Questions whose query fails, or that
               expect an answer and get no rows, are dropped. Then the set is sealed (golive_run.seal).
    judge      the evaluator: one API call per set with the rubric, the key, the transcript and the answers;
               its JSON is checked against evaluation.schema.json.
    summarize  the job summary (each dataset's scores, answered rates, pass or fail, prompt-cache totals) and
               the ranked fix items, from the records only.

The answerer is eval/drive.py through the real stdio server; golive_run.record writes the readiness record.

Prompt caching on every call (the maintainer's requirement): each request puts its stable part first, with an
explicit cache breakpoint on it, and sets the top-level `cache_control` too, as eval/drive.py does. For the writer
the stable part is the versioned writer prompt and the dataset's context pack, byte-identical across its three
sets, with only the set's focus after; for the judge, the versioned evaluator prompt, rubric and schema, then the
set's key, with the transcript and answers after. Nothing in a cached prefix changes between calls (no time, no
run id). Each call's input_tokens, cache_read_input_tokens and cache_creation_input_tokens go to usage.jsonl.

Nothing here prints a question, a key or an answer: only counts and its own messages.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import golive
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import latest_snapshot

from . import golive_run as gr

EPHEMERAL = {"type": "ephemeral"}
QUERY_ROWS = 50
Create = Callable[..., Any]  # anthropic's messages.create, or a test's stand-in


class CiError(Exception):
    """A step that can't go on; the message never quotes a question, a key or an answer."""


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------------- requests


def writer_request(model: str, max_tokens: int, pack_text: str, focus: str) -> dict[str, Any]:
    """The writer's request: [writer prompt | pack] cached, then the focus. The prefix is the same for every set."""
    return {
        "model": model,
        "max_tokens": max_tokens,
        "cache_control": EPHEMERAL,
        "system": [{"type": "text", "text": _text(gr.PROMPTS / "writer.md"), "cache_control": EPHEMERAL}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Context pack:\n\n" + pack_text, "cache_control": EPHEMERAL},
                    {"type": "text", "text": "This set's focus: " + focus},
                ],
            }
        ],
    }


def judge_request(
    model: str, max_tokens: int, key_text: str, transcript_text: str, answers_text: str
) -> dict[str, Any]:
    """The judge's request: [evaluator prompt, rubric, schema] cached, then [key] cached, then the run's files."""
    stable = "\n\n".join(
        [
            _text(gr.PROMPTS / "evaluator.md"),
            "## Rubric\n\n" + _text(gr.HERE.parent / "rubric.md"),
            "## Number tolerance\n\nRelative tolerance: "
            + str(golive.load_config(gr.REPO).scoring.number_tolerance),
            "## Output schema\n\n" + _text(gr.HERE / "evaluation.schema.json"),
        ]
    )
    return {
        "model": model,
        "max_tokens": max_tokens,
        "cache_control": EPHEMERAL,
        "system": [{"type": "text", "text": stable, "cache_control": EPHEMERAL}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "The key:\n\n" + key_text, "cache_control": EPHEMERAL},
                    {"type": "text", "text": "The transcript:\n\n" + transcript_text},
                    {"type": "text", "text": "The answers:\n\n" + answers_text},
                ],
            }
        ],
    }


def call(create: Create, request: Mapping[str, Any], role: str, set_index: int, usage_log: Path) -> str:
    """One API call; its usage (never its content) is appended to usage_log. Returns the reply's text."""
    reply = create(**request)
    usage = getattr(reply, "usage", None)
    record = {"role": role, "set_index": set_index, "model": request["model"]}
    for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        v = getattr(usage, k, None)
        record[k] = v if isinstance(v, int) else 0
    with usage_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return "".join(getattr(b, "text", "") for b in getattr(reply, "content", []) or [])


def json_object(text: str) -> dict[str, Any]:
    """The one JSON object a reply holds (a fenced block or the whole text)."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise CiError("the model's reply held no JSON object")
    try:
        doc = json.loads(m.group(0))
    except ValueError as e:
        raise CiError("the model's reply was not valid JSON") from e
    if not isinstance(doc, dict):
        raise CiError("the model's reply was not a JSON object")
    return doc


# ---------------------------------------------------------------------------------------------- the lake


def run_query(db: Path, sql: str, timeout_s: float) -> list[dict[str, Any]]:
    """One read-only SELECT on the snapshot, no file or network access, stopped at `timeout_s`; the first rows."""
    statements = duckdb.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise CiError("a key's query must be one SELECT")
    con = duckdb.connect(str(db), read_only=True, config={"enable_external_access": False})
    timer = threading.Timer(timeout_s, con.interrupt)
    timer.start()
    try:
        cur = con.execute(sql)
        names = [d[0] for d in cur.description or []]
        return [
            dict(zip(names, (str(v) if v is not None else None for v in r), strict=True))
            for r in cur.fetchmany(QUERY_ROWS)
        ]
    finally:
        timer.cancel()
        con.close()


def write_set(
    registry: Registry,
    dataset_id: str,
    lake: Path,
    pack_text: str,
    focus: str,
    *,
    model: str,
    create: Create,
    usage_log: Path,
    set_index: int,
    written_at: str,
) -> bytes:
    """One set's plaintext (a header line, then the key), with every query's result from the lake."""
    cfg = golive.load_config(registry.root)
    if cfg.ci is None:
        raise CiError("the go-live config has no ci block")
    ds = registry.get(dataset_id)
    found = latest_snapshot(lake, dataset_id)
    if found is None:
        raise CiError(f"no snapshot of {dataset_id} in the lake")
    reply = call(
        create,
        writer_request(model, cfg.ci.writer_max_tokens, pack_text, focus),
        "writer",
        set_index,
        usage_log,
    )
    questions = json_object(reply).get("questions")
    if not isinstance(questions, list):
        raise CiError("the writer's reply has no questions list")
    kept = []
    for q in questions:
        if not isinstance(q, dict) or not set(gr.KEY_FIELDS) <= set(q):
            continue
        try:
            rows = run_query(found[0] / "data.duckdb", str(q["query"]), cfg.ci.query_timeout_s)
        except (CiError, duckdb.Error):
            continue
        if q["expected_kind"] == gr.ANSWER_KIND and not rows:
            continue
        kept.append({**{k: q[k] for k in gr.KEY_FIELDS}, "query_result": rows})
    header = {
        gr.HEADER_KEY: {
            "dataset_id": ds.id,
            "contract_version": ds.contract.version,
            "contract_sha256": ds.contract_sha256,
            "writer_model": model,
            "context_pack_sha256": hashlib.sha256(pack_text.encode()).hexdigest(),
            "written_at": written_at,
            "focus": focus,
        }
    }
    data = "".join(json.dumps(x, ensure_ascii=False, sort_keys=True) + "\n" for x in [header, *kept]).encode()
    gr.check_set(gr.parse_set(data), registry, cfg)
    return data


def judge_set(
    plaintext: bytes,
    transcript: Path,
    answers: Path,
    *,
    model: str,
    create: Create,
    usage_log: Path,
    set_index: int,
    max_tokens: int,
) -> dict[str, Any]:
    """The evaluation of one run, checked against its schema; set and dataset are filled in from the seal."""
    qs = gr.parse_set(plaintext)
    key_text = "\n".join(json.dumps(q, ensure_ascii=False, sort_keys=True) for q in qs.questions)
    request = judge_request(model, max_tokens, key_text, _text(transcript), _text(answers))
    doc = json_object(call(create, request, "judge", set_index, usage_log))
    doc.update(
        {
            "schema_version": 3,
            "set_sha256": hashlib.sha256(plaintext).hexdigest(),
            "dataset_id": str(qs.header["dataset_id"]),
        }
    )
    return doc


# ---------------------------------------------------------------------------------------------- plan and summary


def plan(registry: Registry, asked: Sequence[str]) -> tuple[list[str], dict[str, str]]:
    """The datasets to run now, and why each other unready one is not run."""
    cfg = golive.load_config(registry.root)
    if cfg.ci is None:
        raise CiError("the go-live config has no ci block")
    run: list[str] = []
    skipped: dict[str, str] = {}
    for ds in registry:
        if asked and ds.id not in asked:
            continue
        if ds.golive.ready:
            continue
        if not ds.entry.hosted:
            skipped[ds.id] = "not `hosting: public`: its lake copy can't be built in CI"
            continue
        if bad := golive.missing_models(ds, registry.root, cfg):
            skipped[ds.id] = "; ".join(bad)
            continue
        if len(run) >= cfg.ci.max_datasets_per_run:
            skipped[ds.id] = f"over this run's cap of {cfg.ci.max_datasets_per_run} datasets (next run)"
            continue
        run.append(ds.id)
    for name in asked:
        if name not in registry.datasets:
            skipped[name] = "not a catalogued dataset"
    return run, skipped


def summarize(
    records: Sequence[Mapping[str, Any]], fixes: Sequence[Mapping[str, Any]], cfg: golive.Config
) -> str:
    """The job summary: scores, answered rates, pass or fail and cache totals per dataset; ranked fix items."""
    lines = ["## Go-live runs", "", "| dataset | set | score | answered | pass | cache read | cache written | input |",
             "|---|---|---|---|---|---|---|---|"]  # fmt: skip
    totals: dict[str, list[int]] = {}
    for r in records:
        run = golive.Run(seq=1, **r)
        t = totals.setdefault(run.dataset_id, [0, 0, 0])
        t[0] += run.cache_read_input_tokens
        t[1] += run.cache_creation_input_tokens
        t[2] += run.input_tokens
        lines.append(
            f"| {run.dataset_id} | {run.set_sha256[:12]} | {run.score:.0%} | {run.answered_rate:.0%} | "
            f"{'pass' if run.passes(cfg) else 'fail'} | {run.cache_read_input_tokens} | "
            f"{run.cache_creation_input_tokens} | {run.input_tokens} |"
        )
    lines += [
        "",
        "| dataset | cache read | cache written | input | share read from cache |",
        "|---|---|---|---|---|",
    ]
    for k, (read, made, plain) in sorted(totals.items()):
        whole = read + made + plain
        lines.append(
            f"| {k} | {read} | {made} | {plain} | {read / whole:.0%} |"
            if whole
            else f"| {k} | 0 | 0 | 0 | - |"
        )
    ranked = sorted(fixes, key=lambda f: -len(f.get("question_ids") or []))
    lines += ["", "## Fix items, ranked by how many questions each would fix", ""]
    lines += [f"{i}. [{f['where']}] {f.get('file', '')}: {f['item']} ({len(f['question_ids'])} questions)"
              for i, f in enumerate(ranked, start=1)]  # fmt: skip
    return "\n".join(lines) + "\n"


def issue_key(fix: Mapping[str, Any]) -> str:
    """A fix item's identity for de-duplicating issues: where, file and the item's words, case and spaces ignored."""
    words = " ".join(str(fix.get("item", "")).casefold().split())
    return hashlib.sha256(f"{fix.get('where')}|{fix.get('file', '')}|{words}".encode()).hexdigest()[:16]


def issues(fixes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One issue per distinct fix item (merged across sets and datasets), labelled by type, area and priority; the
    body carries a marker the workflow de-duplicates on against open issues."""
    merged: dict[str, dict[str, Any]] = {}
    for f in fixes:
        k = issue_key(f)
        m = merged.setdefault(k, {"fix": f, "questions": 0, "datasets": set()})
        m["questions"] += len(f.get("question_ids") or [])
        if f.get("dataset_id"):
            m["datasets"].add(str(f["dataset_id"]))
    out = []
    for k, m in sorted(merged.items(), key=lambda kv: -int(kv[1]["questions"])):
        f, n = m["fix"], int(m["questions"])
        priority = "priority:high" if n >= 3 else "priority:medium" if n == 2 else "priority:low"
        out.append(
            {
                "key": k,
                "title": f"Go-live eval: {str(f['item'])[:90]}",
                "body": (
                    f"Found by the go-live eval (hard rule 17) in {', '.join(sorted(m['datasets'])) or 'a run'}; it would "
                    f"fix {n} question(s).\n\nWhere: {f['where']}\nFile: {f.get('file', '')}\n\n{f['item']}\n\n"
                    f"<!-- golive-fix:{k} -->"
                ),
                "labels": ["type:eval-fix", f"area:{f['where']}", priority],
            }
        )
    return out


# ---------------------------------------------------------------------------------------------- CLI


def _anthropic_create() -> Create:
    import anthropic

    return anthropic.Anthropic(max_retries=4).messages.create


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m eval.golive_ci", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("--datasets", default="", help="comma-separated ids (blank: every unready dataset)")
    w = sub.add_parser("write")
    w.add_argument("dataset")
    w.add_argument("--lake", type=Path, required=True)
    w.add_argument("--pack", type=Path, required=True)
    w.add_argument("--set-index", type=int, required=True)
    w.add_argument("--model", required=True)
    w.add_argument("--written-at", required=True)
    w.add_argument("--out", type=Path, required=True)
    w.add_argument("--usage", type=Path, required=True)
    j = sub.add_parser("judge")
    j.add_argument("--set", type=Path, required=True)
    j.add_argument("--transcript", type=Path, required=True)
    j.add_argument("--answers", type=Path, required=True)
    j.add_argument("--set-index", type=int, required=True)
    j.add_argument("--model", required=True)
    j.add_argument("--out", type=Path, required=True)
    j.add_argument("--usage", type=Path, required=True)
    s = sub.add_parser("summarize")
    s.add_argument("--records", type=Path, nargs="*", default=[])
    s.add_argument("--fixes", type=Path, nargs="*", default=[])
    s.add_argument("--issues-out", type=Path, default=None, help="write the issues to file (JSON) here")
    a = p.parse_args(argv)
    try:
        registry = load_registry()
        if a.cmd == "plan":
            run, skipped = plan(registry, [x.strip() for x in a.datasets.split(",") if x.strip()])
            print(json.dumps({"datasets": run, "skipped": skipped}))
            return 0
        if a.cmd == "write":
            cfg = golive.load_config(registry.root)
            focuses = cfg.ci.focuses if cfg.ci else []
            if not 0 <= a.set_index < len(focuses):
                raise CiError("set index outside the config's focuses")
            data = write_set(
                registry, a.dataset, a.lake, _text(a.pack), focuses[a.set_index], model=a.model,
                create=_anthropic_create(), usage_log=a.usage, set_index=a.set_index, written_at=a.written_at,
            )  # fmt: skip
            gr._write_private(a.out, data)
            print(f"set {a.set_index} for {a.dataset}: {len(gr.parse_set(data).questions)} questions kept")
            return 0
        if a.cmd == "judge":
            cfg = golive.load_config(registry.root)
            doc = judge_set(
                a.set.read_bytes(), a.transcript, a.answers, model=a.model, create=_anthropic_create(),
                usage_log=a.usage, set_index=a.set_index, max_tokens=cfg.ci.judge_max_tokens if cfg.ci else 16000,
            )  # fmt: skip
            gr._write_private(a.out, json.dumps(doc, ensure_ascii=False).encode())
            print(f"judged set {a.set_index}: {len(doc.get('questions') or [])} questions")
            return 0
        cfg = golive.load_config(registry.root)
        records = [json.loads(_text(r)) for r in a.records]
        fixes = [f for path in a.fixes for f in json.loads(_text(path))]
        print(summarize(records, fixes, cfg))
        if a.issues_out:
            a.issues_out.write_text(json.dumps(issues(fixes), ensure_ascii=False), encoding="utf-8")
        return 0
    except (CiError, gr.RunError, golive.GoLiveError, OSError, ValueError, KeyError) as e:
        safe = isinstance(e, CiError | gr.RunError | golive.GoLiveError)
        print(f"golive_ci {a.cmd}: {type(e).__name__}" + (f": {e}" if safe else ""), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
