"""The go-live pipeline's unattended steps, for CI (.github/workflows/golive-eval.yml): plan, write, judge, summarize.

The three-agent pipeline of eval/README.md ("Go-live runs"), in CI with the Claude API, in the GitHub environment
`eval`. It is optional and gates nothing; only the maintainer starts it, naming the datasets (hard rule 17):

    plan       the datasets to run: of the ones asked for (without any, every `hosting: public` dataset that hasn't
               passed for its current contract text), those whose dbt models are complete, up to the config's cap.
    write      the question writer: one API call per set, each with its own focus (control_plane/golive.yaml,
               ci.focuses). Every query in the key is run read-only on the lake's snapshot, and its result is kept
               with the key, so expected answers are computed from the lake. Questions whose query fails, or that
               expect an answer and get no rows, are dropped. Then the set is sealed (golive_run.seal).
    judge      the evaluator: one API call per set with the rubric, the key, the transcript and the answers;
               its JSON is checked against evaluation.schema.json.
    redact     a run's fix items without the judge's words: where, a file the repository holds, how many
               questions, and a key. The judge wrote each item after reading the whole key, so its text can quote
               a sealed question: with an age recipient the full items go to the private ops dataset encrypted to
               the maintainer's key, as the set does; without one they are deleted with the run. Only the redacted
               items leave the run job.
    summarize  the job summary (each dataset's scores, answered rates, pass or fail, prompt-cache totals) and
               the ranked fix items, from the records and the redacted items only.

The answerer is eval/drive.py through the real stdio server; golive_run.record writes the readiness record.

Prompt caching on every call (the maintainer's requirement): each request puts its stable part first, with an
explicit cache breakpoint on it, and sets the top-level `cache_control` too, as eval/drive.py does. For the writer
the stable part is the versioned writer prompt and the dataset's context pack, byte-identical across its three
sets, with only the set's focus after; for the judge, the versioned evaluator prompt, rubric and schema, then the
set's key, with the transcript and answers after. Nothing in a cached prefix changes between calls (no time, no
run id). Each call's input_tokens, cache_read_input_tokens and cache_creation_input_tokens go to usage.jsonl.

Nothing here prints a question, a key, an answer or a fix item's text: only counts, keys and its own messages.
Every model, cap and limit comes from the config's ci block (control_plane/golive.yaml, hard rule 16); without
one, every step refuses.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from health_data_registry import golive
from health_data_registry.registry import Dataset, Registry, load_registry
from health_data_registry.store import latest_snapshot

from . import golive_run as gr
from .drive import DriveError, api_client_options

# The places a fix item can name (evaluation.schema.json); anything else is redacted to "unknown".
FIX_WHERE = frozenset(
    json.loads((gr.HERE / "evaluation.schema.json").read_text(encoding="utf-8"))["properties"]["fix_items"][
        "items"
    ]["properties"]["where"]["enum"]
)

EPHEMERAL = {"type": "ephemeral"}
# A fix item's file, as a repository path an issue may name (anything else is left out).
_REPO_PATH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}$")
Create = Callable[..., Any]  # anthropic's messages.create, or a test's stand-in


class CiError(Exception):
    """A step that can't go on; the message never quotes a question, a key or an answer."""


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def ci_config(cfg: golive.Config) -> golive.Ci:
    """The config's ci block; every CI step refuses without one (fails closed)."""
    if cfg.ci is None:
        raise CiError(f"the go-live config ({golive.CONFIG_PATH}) has no ci block, so the pipeline can't run")
    return cfg.ci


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


def run_query(db: Path, sql: str, limits: golive.Ci) -> list[dict[str, Any]]:
    """One read-only SELECT on the snapshot, with no file or network access, within the config's memory and thread
    limits (locked, so the query can't raise them), stopped at its timeout; its first `query_rows` rows."""
    statements = duckdb.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise CiError("a key's query must be one SELECT")
    con = duckdb.connect(
        str(db),
        read_only=True,
        config={
            "enable_external_access": False,
            "memory_limit": f"{limits.query_memory_mb}MB",
            "threads": limits.query_threads,
            "lock_configuration": True,
        },
    )
    timer = threading.Timer(limits.query_timeout_s, con.interrupt)
    timer.start()
    try:
        cur = con.execute(sql)
        names = [d[0] for d in cur.description or []]
        return [
            dict(zip(names, (str(v) if v is not None else None for v in r), strict=True))
            for r in cur.fetchmany(limits.query_rows)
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
    limits = ci_config(cfg)
    ds = registry.get(dataset_id)
    found = latest_snapshot(lake, dataset_id)
    if found is None:
        raise CiError(f"no snapshot of {dataset_id} in the lake")
    reply = call(
        create,
        writer_request(model, limits.writer_max_tokens, pack_text, focus),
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
            rows = run_query(found[0] / "data.duckdb", str(q["query"]), limits)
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


def _when(run: golive.Run) -> datetime:
    return datetime.fromisoformat(run.run_at)


def pending_runs(files: Sequence[Path]) -> list[golive.Run]:
    """The runs of each `files` export (an open bot pull request's). A file that can't be read, or holds a run the
    log would refuse, is left out with a warning, so one bad pull request never stops all planning."""
    out: list[golive.Run] = []
    for f in files:
        try:
            runs = golive.parse_runs(_text(f))
            if bad := [p for r in runs for p in golive.check_run(r)]:
                raise golive.GoLiveError(bad[0])
        except (OSError, UnicodeDecodeError, golive.GoLiveError) as e:
            print(
                f"::warning::{f.name} is not a usable run export, so planning is without it: {e}",
                file=sys.stderr,
            )
            continue
        out.extend(runs)
    return out


def _tried(registry: Registry, runs: Sequence[golive.Run]) -> dict[str, list[golive.Run]]:
    """Each dataset's runs at its current contract text, oldest first, one per set (a pending run repeats one in
    the export when it was merged since)."""
    tried: dict[str, list[golive.Run]] = {}
    for r in sorted({r.set_sha256: r for r in runs}.values(), key=_when):
        ds = registry.datasets.get(r.dataset_id)
        if ds is not None and r.contract_sha256 == ds.contract_sha256:
            tried.setdefault(r.dataset_id, []).append(r)
    return tried


def _not_runnable(
    ds: Dataset, registry: Registry, cfg: golive.Config, attempts: Sequence[golive.Run], now: datetime
) -> str | None:
    """Why an unready dataset can't be run now, or None when it can."""
    if not ds.entry.hosted:
        return "not `hosting: public`: its lake copy can't be built in CI"
    if bad := golive.missing_models(ds, registry.root, cfg):
        return "; ".join(bad)
    if len({r.set_sha256 for r in attempts if r.passes(cfg)}) >= cfg.question_sets.required_passing_sets:
        return "its passing runs wait to be merged (an open bot pull request holds them)"
    return _cooling_down(ci_config(cfg).cooldown, cfg, attempts, now)


def _cooling_down(
    cool: golive.Cooldown | None, cfg: golive.Config, attempts: Sequence[golive.Run], now: datetime
) -> str | None:
    """ci.cooldown (#459): why a dataset whose last runs at its contract text all failed waits, or None."""
    # Neither is a failure of the contract's: a run judged under a rubric, prompts or scorer no longer accepted
    # (#406), and one that fails only because the writer's key errors left too many questions unscored (#407).
    attempts = [r for r in attempts if r.versions_are_accepted(cfg) and not r.fails_only_on_unscored(cfg)]
    if cool is None or len(attempts) < cool.failed_runs:
        return None
    last = attempts[-cool.failed_runs :]
    until = _when(last[-1]) + timedelta(days=cool.days)
    if any(r.passes(cfg) for r in last) or now >= until:
        return None
    return (
        f"cooling down: its last {cool.failed_runs} runs at this contract text failed; planned again "
        f"from {until:%Y-%m-%d}, or sooner when its contract changes (ci.cooldown)"
    )


def _order(
    registry: Registry,
    priority: Sequence[str],
    eligible: Sequence[str],
    tried: Mapping[str, Sequence[golive.Run]],
    start: int = 0,
) -> list[str]:
    """ci.priority first, in its order; then the fewest attempts, the oldest last attempt, registry order (#719).
    Ties start at registry position `start` and wrap: a dataset that fails before a run is recorded counts no
    attempt, so without turns it would head every plan."""
    first = [i for i in priority if i in eligible]
    order = {ds_id: n for n, ds_id in enumerate(registry.datasets)}
    rest = sorted(
        (i for i in eligible if i not in first),
        key=lambda i: (
            len(tried.get(i, [])),
            _when(tried[i][-1]).isoformat() if tried.get(i) else "",
            (order[i] - start) % len(order),
        ),
    )
    return first + rest


def plan(
    registry: Registry,
    asked: Sequence[str],
    pending: Sequence[golive.Run] = (),
    now: datetime | None = None,
    turn: int = 0,
) -> tuple[list[str], dict[str, str]]:
    """The datasets to run now, and why each other one is not run: every unready one, and every one named in
    ci.priority or asked for that is not run. The config's ci.priority datasets come first, in its order, then every
    other eligible one, fewest attempts at its current contract text first, then the oldest last attempt, then
    registry order (#719: a dataset that keeps failing never starves the rest); the cap applies to that order.

    `pending` are runs not yet in main's export (an open bot pull request's, #830): with them, a dataset whose
    passing runs wait to be merged is not run again. `turn` (the workflow's run number) moves where ties start by
    a plan's cap each run. With ci.cooldown (#459), a dataset whose last runs at its
    contract text all failed waits out the cool-down."""
    cfg = golive.load_config(registry.root)
    limits = ci_config(cfg)
    now = now or datetime.now(UTC)
    tried = _tried(registry, (*golive.load_export(registry.root).runs, *pending))
    priority = [i for i in limits.priority if not asked or i in asked]
    eligible: list[str] = []
    skipped: dict[str, str] = {}

    def skip(ds_id: str, why: str) -> None:
        skipped[ds_id] = f"in ci.priority, but {why}" if ds_id in priority else why

    for ds in registry.served():  # a list no tool reads has no question to answer
        if asked and ds.id not in asked:
            continue
        if ds.golive.ready:
            if ds.id in priority or ds.id in asked:
                skip(ds.id, "it has already passed the go-live gate")
            continue
        why = _not_runnable(ds, registry, cfg, tried.get(ds.id, []), now)
        if why:
            skip(ds.id, why)
        else:
            eligible.append(ds.id)
    ordered = _order(registry, priority, eligible, tried, turn * limits.max_datasets_per_run)
    run = ordered[: limits.max_datasets_per_run]
    for ds_id in ordered[limits.max_datasets_per_run :]:
        skip(ds_id, f"over this run's cap of {limits.max_datasets_per_run} datasets; name it in another run")
    for name, why in _never_planned(registry, [*priority, *asked]).items():
        skip(name, why)
    return run, skipped


def _never_planned(registry: Registry, names: Sequence[str]) -> dict[str, str]:
    """Why each of `names` that the plan's loop never reaches is not run: not catalogued, or a list no tool reads."""
    served = registry.served().datasets
    return {
        n: "a place-code reference list: no tool reads it, so it has no questions"
        if n in registry.datasets
        else "not a catalogued dataset"
        for n in names
        if n not in served
    }


def _repo_file(file: str, root: Path) -> str:
    """`file` when it is a plain path to a file the repository holds, else blank. The judge writes the file name
    after reading the key, so a made-up path could carry a question's words; a real file's name can't."""
    if not _REPO_PATH.fullmatch(file) or ".." in file.split("/"):
        return ""
    return file if (root / file).is_file() else ""


def redact(
    record: Mapping[str, Any], fixes: Sequence[Mapping[str, Any]], *, kept: bool, root: Path = gr.REPO
) -> list[dict[str, Any]]:
    """A run's fix items without the judge's words (which can quote a sealed question): where, a file the
    repository holds (else blank), how many questions each would fix, and its key. `kept` says whether the full
    items were stored encrypted in the private ops dataset (at ops_path) or deleted with the run."""
    out = []
    for f in fixes:
        out.append(
            {
                "key": issue_key(f),
                "where": str(f.get("where")) if str(f.get("where")) in FIX_WHERE else "unknown",
                "file": _repo_file(str(f.get("file") or ""), root),
                "questions": len(f.get("question_ids") or []),
                "dataset_id": str(record["dataset_id"]),
                "set_sha256": str(record["set_sha256"]),
                "kept": kept,
            }
        )
    return out


def ops_path(dataset_id: str, set_sha256: str) -> str:
    """Where a run's full fix items are kept in the private ops dataset, encrypted with age to the maintainer."""
    return f"golive/{dataset_id}/fix_items/{set_sha256}.json.age"


NOT_KEPT = "not kept (no age recipient: the judge's words were deleted with the run)"


def _where_kept(f: Mapping[str, Any]) -> str:
    return f"`{ops_path(f['dataset_id'], f['set_sha256'])}`" if f.get("kept") else NOT_KEPT


def summarize(
    records: Sequence[Mapping[str, Any]], fixes: Sequence[Mapping[str, Any]], cfg: golive.Config
) -> str:
    """The job summary: scores, answered rates, pass or fail and cache totals per dataset; ranked fix items, redacted
    (where, file and key only)."""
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
    ranked = sorted(fixes, key=lambda f: -int(f["questions"]))
    lines += [
        "",
        "## Fix items, ranked by how many questions each would fix",
        "",
        "Each item's words can quote a sealed question, so they are kept only encrypted to the maintainer's age key "
        "in the private ops dataset, at the path shown, or not at all.",
        "",
    ]
    lines += [f"{i}. `{f['key']}` [{f['where']}] {f['file'] or '(no file)'}: {f['questions']} questions, "
              f"{_where_kept(f)}"
              for i, f in enumerate(ranked, start=1)]  # fmt: skip
    return "\n".join(lines) + "\n"


def issue_key(fix: Mapping[str, Any]) -> str:
    """A fix item's identity for de-duplicating issues: where, file and the item's words, case and spaces ignored."""
    words = " ".join(str(fix.get("item", "")).casefold().split())
    return hashlib.sha256(f"{fix.get('where')}|{fix.get('file', '')}|{words}".encode()).hexdigest()[:16]


def issues(fixes: Sequence[Mapping[str, Any]], limit: int) -> list[dict[str, Any]]:
    """One issue per distinct redacted fix item, merged across sets and datasets: the `limit` that would fix the most
    questions, labelled by type, area and priority. No issue carries the judge's words; each points to where the
    maintainer reads them. The body ends in a marker the workflow de-duplicates on."""
    merged: dict[str, dict[str, Any]] = {}
    for f in fixes:
        m = merged.setdefault(str(f["key"]), {"fix": f, "questions": 0, "paths": set()})
        m["questions"] += int(f["questions"])
        m["paths"].add(_where_kept(f))
    out = []
    for k, m in sorted(merged.items(), key=lambda kv: (-int(kv[1]["questions"]), kv[0]))[:limit]:
        f, n = m["fix"], int(m["questions"])
        priority = "priority:high" if n >= 3 else "priority:medium" if n == 2 else "priority:low"
        place = f" in `{f['file']}`" if f["file"] else ""
        out.append(
            {
                "key": k,
                "title": f"Go-live eval fix {k}: {f['where']}{place}",
                "body": (
                    f"Found by the go-live eval (hard rule 17); it would fix {n} question(s).\n\n"
                    f"Where: {f['where']}\nFile: {f['file'] or '(none named)'}\n\n"
                    "The item's words can quote a sealed question, so they are kept only encrypted to the "
                    "maintainer's age key in the private ops dataset, or not at all: "
                    + ", ".join(sorted(m["paths"]))
                    + f" (key `{k}`).\n\n<!-- golive-fix:{k} -->"
                ),
                "labels": ["type:eval-fix", f"area:{f['where']}", priority],
            }
        )
    return out


# ---------------------------------------------------------------------------------------------- CLI


def _anthropic_create() -> Create:
    import anthropic

    return anthropic.Anthropic(**api_client_options(os.environ), max_retries=4).messages.create


def plan_outputs(
    registry: Registry, asked: Sequence[str], pending: Sequence[golive.Run] = (), turn: int = 0
) -> dict[str, Any]:
    """plan's JSON for the workflow: the datasets, why others wait, and the config's set indexes, parallelism and
    models, so the workflow holds no model id or cap of its own (hard rule 16)."""
    run, skipped = plan(registry, asked, pending, turn=turn)
    cfg = golive.load_config(registry.root)
    limits = ci_config(cfg)
    return {
        "datasets": run,
        "skipped": skipped,
        "sets": list(range(cfg.question_sets.required_passing_sets)),
        # No more than the datasets planned: each job also slows its fetches by this much (HDR_PACE_SCALE).
        "max_parallel": max(1, min(limits.max_parallel, len(run))),
        "writer_model": limits.writer_model,
        "answerer_model": limits.answerer_model,
        "judge_model": limits.judge_model,
    }


def run_files(runs: Path, pattern: str) -> list[Path]:
    """The files one run job left (`<runs>/<artifact>/<pattern>`); none when the folder is missing or empty."""
    return sorted(runs.glob(f"*/{pattern}")) if runs.is_dir() else []


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m eval.golive_ci", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("--datasets", default="", help="comma-separated ids (blank: every unready dataset)")
    pl.add_argument("--turn", type=int, default=0, help="the workflow's run number: ties take turns")
    pl.add_argument(
        "--pending",
        type=Path,
        action="append",
        default=[],
        help="a run export not yet on main (an open bot pull request's events.ndjson); may repeat",
    )
    w = sub.add_parser("write", help="the config's writer model writes one set")
    w.add_argument("dataset")
    w.add_argument("--lake", type=Path, required=True)
    w.add_argument("--pack", type=Path, required=True)
    w.add_argument("--set-index", type=int, required=True)
    w.add_argument("--written-at", required=True)
    w.add_argument("--out", type=Path, required=True)
    w.add_argument("--usage", type=Path, required=True)
    j = sub.add_parser("judge", help="the config's judge model evaluates one run")
    j.add_argument("--set", type=Path, required=True)
    j.add_argument("--transcript", type=Path, required=True)
    j.add_argument("--answers", type=Path, required=True)
    j.add_argument("--set-index", type=int, required=True)
    j.add_argument("--out", type=Path, required=True)
    j.add_argument("--usage", type=Path, required=True)
    r = sub.add_parser("redact", help="a run's fix items without the judge's words")
    r.add_argument("--record", type=Path, required=True)
    r.add_argument("--fixes", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument(
        "--kept",
        action="store_true",
        help="the full items were stored encrypted in the private ops dataset (else they were deleted)",
    )
    s = sub.add_parser("summarize")
    s.add_argument(
        "--runs", type=Path, required=True, help="the run jobs' artifacts: */record-*.json, */fixes-*.json"
    )
    s.add_argument("--issues-out", type=Path, default=None, help="write the issues to file (JSON) here")
    a = p.parse_args(argv)
    try:
        registry = load_registry()
        cfg = golive.load_config(registry.root)
        if a.cmd == "plan":
            pending = pending_runs(a.pending)
            asked = [x.strip() for x in a.datasets.split(",") if x.strip()]
            print(json.dumps(plan_outputs(registry, asked, pending, a.turn)))
            return 0
        if a.cmd == "redact":
            redacted = redact(json.loads(_text(a.record)), json.loads(_text(a.fixes)), kept=a.kept)
            a.out.write_text(json.dumps(redacted), encoding="utf-8")
            print(f"{len(redacted)} fix items redacted")
            return 0
        if a.cmd == "summarize":
            records = [json.loads(_text(f)) for f in run_files(a.runs, "record-*.json")]
            fixes = [f for path in run_files(a.runs, "fixes-*.json") for f in json.loads(_text(path))]
            print(summarize(records, fixes, cfg))
            if a.issues_out:
                filed = issues(fixes, ci_config(cfg).max_issues_per_run)
                a.issues_out.write_text(json.dumps(filed, ensure_ascii=False), encoding="utf-8")
            return 0
        limits = ci_config(cfg)
        if a.cmd == "write":
            if not 0 <= a.set_index < len(limits.focuses):
                raise CiError("set index outside the config's focuses")
            data = write_set(
                registry, a.dataset, a.lake, _text(a.pack), limits.focuses[a.set_index], model=limits.writer_model,
                create=_anthropic_create(), usage_log=a.usage, set_index=a.set_index, written_at=a.written_at,
            )  # fmt: skip
            gr._write_private(a.out, data)
            print(f"set {a.set_index} for {a.dataset}: {len(gr.parse_set(data).questions)} questions kept")
            return 0
        doc = judge_set(
            a.set.read_bytes(), a.transcript, a.answers, model=limits.judge_model, create=_anthropic_create(),
            usage_log=a.usage, set_index=a.set_index, max_tokens=limits.judge_max_tokens,
        )  # fmt: skip
        gr._write_private(a.out, json.dumps(doc, ensure_ascii=False).encode())
        print(f"judged set {a.set_index}: {len(doc.get('questions') or [])} questions")
        return 0
    except (CiError, DriveError, gr.RunError, golive.GoLiveError, OSError, ValueError, KeyError) as e:
        safe = isinstance(e, CiError | DriveError | gr.RunError | golive.GoLiveError)
        print(f"golive_ci {a.cmd}: {type(e).__name__}" + (f": {e}" if safe else ""), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
