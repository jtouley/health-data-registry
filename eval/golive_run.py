"""Go-live runs (hard rule 17): seal a newly written question set, open it for the evaluator, and record a run.

A go-live run is a three-agent pipeline the lead runs with Claude Code subagents (eval/README.md, "Go-live runs");
no API key is needed. This module is the part that must not depend on any agent's word:

    seal     check the writer's set (eval/golive/prompts/writer.md: a header line, then about 15 questions with
             expected answers and data), register its sha256 in control_plane/readiness_runs/sets.jsonl, and write
             the questions alone (id and question) for the answerer. With an age recipient (the maintainer's public
             key) it also encrypts the set, so the maintainer can open it later; without one there is no copy at
             all, only the sha256, and the set can never be opened again. Builders never read the plaintext; it is
             deleted once sealed, unless --keep-plaintext says the caller (CI) deletes it after the judge and record
             have read it. The registration names the recipient, and with the config's seal_recipient no other
             key is accepted.
    unseal   decrypt a sealed set for the evaluator only (identity on standard input), checked against its
             registered sha256, written 0600 outside the repo.
    record   take the three agents' files (the set, the harness's call log, the answers, the evaluator's
             evaluation.json), check the set's seal and single use, the contract text, the evaluation against its
             schema and the checks that must pass for the dataset (golive.REQUIRED_CHECKS), and write the readiness
             record (record.json, for `health-data-registry readiness record`) and the fix items (fix_items.json).

Nothing here prints a question, an expected answer or a reply: only counts and its own messages. eval/drive.py
stays an optional unattended path for CI; the gate doesn't depend on it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import jsonschema

from health_data_registry import golive
from health_data_registry.registry import Registry, load_registry

from . import score, scorer

REPO = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent / "golive"
SETS = Path(__file__).resolve().parents[1] / golive.SETS_FILE
PROMPTS = HERE / "prompts"
# The three role prompts, and the system prompt CI's answerer (eval/drive.py) uses in place of answerer.md.
PROMPT_FILES = ("writer.md", "answerer.md", "evaluator.md", "../../drive_prompt.md")
# Bump a version with any change to its files, and pin the new sha256 in tests/test_golive_run.py.
PROMPTS_VERSION = "5"
RUBRIC_VERSION = "3"
RUBRIC_FILES = ("../rubric.md", "evaluation.schema.json")
HEADER_KEY = "golive_set"
ANSWER_KIND = "answer"
# What the writer expects of each question (eval/golive/prompts/writer.md).
KINDS = frozenset({"answer", "decline", "handoff_gbd", "clarify"})
KEY_FIELDS = ("id", "question", "expected_kind", "expected_answer", "data_needed", "must_show", "query")
PLAINTEXT_MODE = 0o600


class RunError(Exception):
    """A step that can't go on; the message never quotes a question, an answer or an expected value."""


def _run(argv: list[str], *, input: bytes | None = None, cwd: Path | None = None) -> Any:
    """Run one program with a fixed argument list (never a shell); its output is captured and never printed."""
    return anyio.run(lambda: anyio.run_process(argv, input=input, cwd=cwd, check=False))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def files_sha256(folder: Path, names: Sequence[str]) -> str:
    """One sha256 over several files, each named, in the order given: a change to any of them changes it."""
    h = hashlib.sha256()
    for name in names:
        data = (folder / name).read_bytes()
        h.update(f"{name}\0{len(data)}\0".encode())
        h.update(data)
    return h.hexdigest()


def prompts_sha256() -> str:
    return files_sha256(PROMPTS, PROMPT_FILES)


def rubric_sha256() -> str:
    return files_sha256(HERE, RUBRIC_FILES)


# ---------------------------------------------------------------------------------------------- the set


@dataclass(frozen=True)
class QuestionSet:
    header: Mapping[str, Any]
    questions: tuple[Mapping[str, Any], ...]

    @property
    def answer_questions(self) -> int:
        return sum(q["expected_kind"] == ANSWER_KIND for q in self.questions)


def parse_set(data: bytes) -> QuestionSet:
    try:
        lines = [json.loads(x) for x in data.decode("utf-8").splitlines() if x.strip()]
    except ValueError as e:
        raise RunError("the question set must be one JSON object per line") from e
    if not lines or not isinstance(lines[0], dict) or HEADER_KEY not in lines[0]:
        raise RunError(f'the question set must start with a header line {{"{HEADER_KEY}": {{...}}}}')
    header = lines[0][HEADER_KEY]
    need = {
        "dataset_id",
        "contract_version",
        "contract_sha256",
        "writer_model",
        "context_pack_sha256",
        "written_at",
    }
    if not isinstance(header, dict) or not need <= set(header):
        raise RunError(f"the set's header names {', '.join(sorted(need))}")
    questions = []
    for n, q in enumerate(lines[1:], start=2):
        if not isinstance(q, dict) or not set(KEY_FIELDS) <= set(q):
            raise RunError(f"line {n}: a key entry has {', '.join(KEY_FIELDS)}")
        if q["expected_kind"] not in KINDS:
            raise RunError(f"line {n}: expected_kind must be one of {', '.join(sorted(KINDS))}")
        if not str(q["question"]).strip() or not isinstance(q["data_needed"], dict):
            raise RunError(f"line {n}: the question is empty, or data_needed is not an object")
        questions.append(q)
    if len({q["id"] for q in questions}) != len(questions):
        raise RunError("the set repeats a question id")
    return QuestionSet(header, tuple(questions))


def check_set(qs: QuestionSet, registry: Registry, cfg: golive.Config) -> None:
    """The set is for a catalogued dataset at its current contract text, and big and answerable enough."""
    ds_id = str(qs.header["dataset_id"])
    if ds_id not in registry.datasets:
        raise RunError(f"the set is for {ds_id!r}, which is not catalogued")
    ds = registry.get(ds_id)
    if qs.header["contract_sha256"] != ds.contract_sha256:
        raise RunError(
            f"the set was written for another text of {ds_id}'s contract; a new contract text needs new sets"
        )
    q = cfg.question_sets
    if len(qs.questions) < q.min_questions:
        raise RunError(f"the set has {len(qs.questions)} questions; at least {q.min_questions} are needed")
    if qs.answer_questions < q.min_answer_share * len(qs.questions):
        raise RunError(
            f"{qs.answer_questions} of {len(qs.questions)} questions expect an answer with numbers; at least "
            f"{q.min_answer_share:.0%} must"
        )


def registered() -> dict[str, dict[str, Any]]:
    if not SETS.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for line in SETS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            doc = json.loads(line)
            out[str(doc["set_sha256"])] = doc
    return out


def _write_private(path: Path, data: bytes) -> None:
    """A new file, owner-only: an existing file (its mode may be wider) or a symlink is refused, never followed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, PLAINTEXT_MODE)
    except FileExistsError as e:
        raise RunError(f"{path} already exists; choose a new file, nothing was written") from e
    with os.fdopen(fd, "wb") as fh:
        os.fchmod(fh.fileno(), PLAINTEXT_MODE)
        fh.write(data)


def check_recipient(recipient: str, cfg: golive.Config) -> None:
    """The age key is the config's seal_recipient, when it names one. CI asks this before anything is spent; `seal`
    asks it again."""
    if cfg.seal_recipient not in (None, recipient):
        raise RunError(
            f"the recipient is not the one {golive.CONFIG_PATH.as_posix()} names (seal_recipient); nothing was "
            "sealed"
        )


def seal(
    plaintext: Path,
    recipient: str | None,
    ciphertext: Path | None,
    questions_out: Path,
    *,
    age: str = "age",
    keep_plaintext: bool = False,
) -> dict[str, Any]:
    """Check, register, and encrypt when given an age recipient; write the questions alone for the answerer.
    Returns the registration. Without a recipient (and ciphertext) nothing but the sha256 outlives the set."""
    if (recipient is None) != (ciphertext is None):
        raise RunError("give both an age recipient and a ciphertext path, or neither")
    data = plaintext.read_bytes()
    qs = parse_set(data)
    registry = load_registry()
    cfg = golive.load_config(registry.root)
    check_set(qs, registry, cfg)
    if recipient is not None:
        check_recipient(recipient, cfg)
    set_sha = sha256_bytes(data)
    if set_sha in registered():
        raise RunError("this set is already sealed; a set is sealed and used once")
    ciphertext_sha: str | None = None
    if recipient is not None and ciphertext is not None:
        if not recipient.startswith("age1"):
            raise RunError("the recipient must be an age public key (age1...)")
        try:
            proc = _run([age, "--encrypt", "--recipient", recipient, "--output", str(ciphertext)], input=data)
        except FileNotFoundError as e:
            raise RunError("the age command is not installed") from e
        if proc.returncode != 0 or not ciphertext.is_file():
            raise RunError("age could not encrypt the set; nothing was registered")
        ciphertext_sha = sha256_bytes(ciphertext.read_bytes())
    entry = {
        "set_sha256": set_sha,
        # None: the set was never encrypted, so no copy of it exists anywhere and it can't be unsealed.
        "ciphertext_sha256": ciphertext_sha,
        "recipient": recipient,  # the public key the set was encrypted to (None with no ciphertext)
        "dataset_id": qs.header["dataset_id"],
        "contract_version": qs.header["contract_version"],
        "contract_sha256": qs.header["contract_sha256"],
        "questions": len(qs.questions),
        "answer_questions": qs.answer_questions,
        "writer_model": qs.header["writer_model"],
        "context_pack_sha256": qs.header["context_pack_sha256"],
        "prompts_sha256": prompts_sha256(),
        "sealed_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    _write_private(
        questions_out,
        "".join(
            json.dumps({"id": q["id"], "question": q["question"]}, ensure_ascii=False) + "\n"
            for q in qs.questions
        ).encode(),
    )
    SETS.parent.mkdir(parents=True, exist_ok=True)
    with SETS.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    # Registered: the answer key now lives only in the ciphertext, if there is one, as the module docstring
    # promises. CI keeps the file for the judge and record, in a temporary directory the job deletes.
    if not keep_plaintext:
        plaintext.unlink()
    return entry


def unseal(ciphertext: Path, set_sha: str, out: Path, identity: str, *, age: str = "age") -> None:
    from .sealed_run import SealedRunError, decrypt

    if out.resolve().is_relative_to(REPO):
        raise RunError("write the unsealed set outside the repository, where no builder reads it")
    reg = registered().get(set_sha)
    if reg is None:
        raise RunError("that set is not registered in control_plane/readiness_runs/sets.jsonl")
    if reg.get("ciphertext_sha256") is None:
        raise RunError("that set was sealed without an age recipient, so no copy of it exists to open")
    if sha256_bytes(ciphertext.read_bytes()) != reg["ciphertext_sha256"]:
        raise RunError("the ciphertext is not the one registered for that set")
    try:
        decrypt(ciphertext, out, identity, expect_sha=set_sha, age=age)
    except SealedRunError as e:
        raise RunError(str(e)) from e


# ---------------------------------------------------------------------------------------------- record


def load_evaluation(path: Path) -> dict[str, Any]:
    schema = json.loads((HERE / "evaluation.schema.json").read_text(encoding="utf-8"))
    doc = json.loads(path.read_text(encoding="utf-8"))
    try:
        jsonschema.validate(doc, schema)
    except jsonschema.ValidationError as e:
        raise RunError(
            f"evaluation.json doesn't follow evaluation.schema.json (at {list(e.absolute_path)})"
        ) from e
    return dict(doc)


def _jsonl(path: Path) -> list[dict[str, Any]]:
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    if not all(isinstance(r, dict) for r in rows):
        raise RunError(f"{path.name} must hold one JSON object per line")
    return rows


def run_checks(server_dir: Path, dataset_id: str, cfg: golive.Config, registry: Registry) -> str:
    """Every check golive.REQUIRED_CHECKS names, for this dataset, in the server checkout; refuses on the first
    that fails or is missing. Returns the record's `checks` value."""
    ds = registry.get(dataset_id)

    def ok(argv: list[str]) -> bool:
        return bool(_run(argv, cwd=server_dir).returncode == 0)

    if not ok(["uv", "run", "--no-sync", "health-data-registry", "validate"]):
        raise RunError("health-data-registry validate fails in the server checkout")
    if bad := golive.missing_models(ds, server_dir, cfg):
        raise RunError(f"{dataset_id} has no complete set of models: {'; '.join(bad)}")
    if not (server_dir / "tests" / "conformance").is_dir():
        raise RunError(
            "the conformance tests (tests/conformance) are not in this checkout, so the run can't count"
        )
    if not ok(
        [
            "uv",
            "run",
            "--no-sync",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/conformance",
            "-k",
            dataset_id,
        ]
    ):
        raise RunError(f"the conformance tests fail (or find no case) for {dataset_id}")
    guard = server_dir / "scripts" / "hardcode_guard.py"
    if not guard.is_file():
        raise RunError("the no-hard-coding guard (scripts/hardcode_guard.py) is not in this checkout")
    if not ok(["uv", "run", "--no-sync", "python", str(guard), "check"]):
        raise RunError("the no-hard-coding guard fails")
    return ",".join(golive.REQUIRED_CHECKS)


def _server_commit(log: Sequence[Mapping[str, Any]], answer_rows: Sequence[Mapping[str, Any]]) -> str:
    """The one clean server commit a run's call log names, or a RunError."""
    headers = [r["drive_header"] for r in log if "drive_header" in r]
    if headers or any("drive_header" in r for r in answer_rows):
        # eval/drive.py's files: one header each, on line 1, from the same run (#170). The harness's call log has
        # no header (it names the commit on every call), so only drive's pair is held to this.
        try:
            scorer.check_same_run(log, answer_rows)
        except scorer.ScorerError as e:
            raise RunError(str(e)) from e
    # The harness logs the commit on every call; eval/drive.py's transcript names it once, in its header.
    named = headers or log
    commits = {str(h.get("server_commit")) for h in named} - {"None"}
    if any(h.get("server_dirty") for h in headers) or any(r.get("server_dirty") for r in log):
        raise RunError(
            "the call log comes from a server checkout with uncommitted changes, so the run can't be credited to "
            "its commit; commit them and run again with a new set"
        )
    if len(commits) != 1:
        raise RunError("the call log must come from one server commit (it has none or several)")
    return commits.pop()


def _calls_by_question(
    log: Sequence[Mapping[str, Any]],
) -> dict[str, tuple[list[scorer.ToolCall], list[str]]]:
    """Each question's tool calls and their results, from a call log, in order (headers skipped)."""
    calls_by_q: dict[str, tuple[list[scorer.ToolCall], list[str]]] = {}
    for r in log:
        qid = r.get("id", r.get("question"))
        if "drive_header" in r or qid is None:
            continue
        cs, rs = calls_by_q.setdefault(str(qid), ([], []))
        cs.append(scorer.ToolCall(str(r["tool"]), dict(r.get("args") or {})))
        rs.append(str(r.get("result", "")))
    return calls_by_q


def build_record(
    *,
    plaintext: Path,
    calls: Path,
    answers: Path,
    evaluation: Path,
    answerer_model: str,
    evaluator_model: str,
    checks: str,
    registry: Registry,
    used: Sequence[str] = (),
    usage: Sequence[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The readiness record and the fix items, from the three agents' files. Pure apart from reading them."""
    data = plaintext.read_bytes()
    set_sha = sha256_bytes(data)
    reg = registered().get(set_sha)
    if reg is None:
        raise RunError(
            "the set was never sealed (control_plane/readiness_runs/sets.jsonl doesn't register it); the run is void"
        )
    if set_sha in used:
        raise RunError("this set was used in an earlier run; a set is used once")
    qs = parse_set(data)
    ds = registry.get(str(qs.header["dataset_id"]))
    if ds.contract_sha256 != reg["contract_sha256"]:
        raise RunError(
            "the dataset's contract changed since the set was sealed; a new contract text needs new sets"
        )
    # The record's prompts_sha256 decides whether the run counts (accepted_versions), so it must be the set's too.
    if reg.get("prompts_sha256") != prompts_sha256():
        raise RunError("the prompts changed since the set was sealed; write a new set with the current ones")
    ev = load_evaluation(evaluation)
    if ev["set_sha256"] != set_sha or ev["dataset_id"] != ds.id:
        raise RunError("evaluation.json is for another set or dataset")
    ids = [q["id"] for q in qs.questions]
    verdicts = {v["id"]: v for v in ev["questions"]}
    if sorted(verdicts) != sorted(ids) or len(verdicts) != len(ev["questions"]):
        raise RunError("evaluation.json must judge every question of the set exactly once")
    answer_rows, log = _jsonl(answers), _jsonl(calls)
    replies = {str(r["id"]): str(r.get("answer") or "") for r in answer_rows if "drive_header" not in r}
    commit = _server_commit(log, answer_rows)
    # The score is computed here, from the judge's criteria, by eval/score.py (eval/rubric.md); never by the judge.
    s = score.score_set(qs.questions, ev, replies, _calls_by_question(log), golive.load_config(registry.root))
    fixes = list(ev["fix_items"])
    fix_text = json.dumps(fixes, sort_keys=True, ensure_ascii=False).encode()
    n = len(ids)
    scored = n - s.not_scored
    record = {
        "dataset_id": ds.id,
        "contract_version": ds.contract.version,
        "contract_sha256": ds.contract_sha256,
        "set_sha256": set_sha,
        "questions": n,
        "not_scored": s.not_scored,
        "answer_questions": qs.answer_questions,
        "correct": s.correct,
        "answered": s.answered,
        "score": golive.rate(s.correct, scored),
        "answered_rate": golive.rate(s.answered, scored),
        "writer_model": str(qs.header["writer_model"]),
        "answerer_model": answerer_model,
        "evaluator_model": evaluator_model,
        "prompts_sha256": prompts_sha256(),
        "rubric_sha256": rubric_sha256(),
        "server_commit": commit,
        "checks": checks,
        "scorer_version": score.SCORER_VERSION,
        "precheck_disagreements": s.disagreements,
        "fix_items": len(fixes),
        "fix_items_sha256": sha256_bytes(fix_text),
        **usage_totals([*usage, *(r.get("usage") or {} for r in _jsonl(answers) if "drive_header" not in r)]),
        "run_at": golive.now_utc(),
    }
    # A key error is the writer's, never the server's: each becomes a fix item against the writer prompt.
    key_fixes = [
        {"question_ids": [q], "where": "key_error", "file": "eval/golive/prompts/writer.md",
         "item": "The writer's key was wrong for this question (see the judge's fix_detail); fix the writer prompt.",
         "dataset_id": ds.id}
        for q in s.key_errors
    ]  # fmt: skip
    return record, [*({**f, "dataset_id": ds.id} for f in fixes), *key_fixes]


USAGE_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def usage_totals(calls: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The run's input tokens, from the cache and written to it, summed over every API call (the writer's share,
    the answerer's per question, the judge's), as the API reported them."""
    return {k: sum(int(c.get(k) or 0) for c in calls) for k in USAGE_KEYS}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m eval.golive_run", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seal")
    s.add_argument("plaintext", type=Path)
    s.add_argument(
        "--recipient",
        default=None,
        help="the maintainer's age public key (age1...); without it (and --ciphertext) only the sha256 is kept",
    )
    s.add_argument("--ciphertext", type=Path, default=None, help="where the encrypted set is written")
    s.add_argument("--questions-out", type=Path, required=True, help="the questions alone, for the answerer")
    s.add_argument(
        "--keep-plaintext",
        action="store_true",
        help="leave the set in place for the judge and record (CI, whose temporary directory is deleted after)",
    )
    c = sub.add_parser("check-recipient", help="refuse an age key that is not the config's seal_recipient")
    c.add_argument("recipient")
    u = sub.add_parser("unseal", help="the age identity is read from standard input")
    u.add_argument("ciphertext", type=Path)
    u.add_argument("--set-sha256", required=True)
    u.add_argument("--out", type=Path, required=True)
    r = sub.add_parser("record")
    r.add_argument("--set", dest="plaintext", type=Path, required=True, help="the unsealed set")
    r.add_argument("--calls", type=Path, required=True, help="the harness's call log (eval.mcp_harness)")
    r.add_argument(
        "--answers", type=Path, required=True, help="the answerer's final answers, {id, answer} per line"
    )
    r.add_argument("--evaluation", type=Path, required=True)
    r.add_argument("--answerer-model", required=True)
    r.add_argument("--evaluator-model", required=True)
    r.add_argument("--server-dir", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True, help="where record.json and fix_items.json are written")
    r.add_argument(
        "--usage",
        type=Path,
        default=None,
        help="the writer's and judge's per-call usage (usage.jsonl), if any",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        if a.cmd == "seal":
            entry = seal(
                a.plaintext, a.recipient, a.ciphertext, a.questions_out, keep_plaintext=a.keep_plaintext
            )
            how = "encrypted with age" if entry["ciphertext_sha256"] else "sha256 only, no copy kept"
            print(
                f"sealed set {entry['set_sha256']} for {entry['dataset_id']}: {entry['questions']} questions ({how})"
            )
            return 0
        if a.cmd == "check-recipient":
            check_recipient(a.recipient, golive.load_config(load_registry().root))
            return 0
        if a.cmd == "unseal":
            unseal(a.ciphertext, a.set_sha256, a.out, sys.stdin.read())
            print(f"unsealed for the evaluator: {a.out}")
            return 0
        registry = load_registry()
        cfg = golive.load_config(registry.root)
        qs = parse_set(a.plaintext.read_bytes())
        used = [r.set_sha256 for r in golive.load_export(registry.root).runs]
        checks = run_checks(a.server_dir.resolve(), str(qs.header["dataset_id"]), cfg, registry)
        record, fixes = build_record(
            plaintext=a.plaintext, calls=a.calls, answers=a.answers, evaluation=a.evaluation,
            answerer_model=a.answerer_model, evaluator_model=a.evaluator_model, checks=checks,
            registry=registry, used=used, usage=_jsonl(a.usage) if a.usage else (),
        )  # fmt: skip
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "record.json").write_text(
            json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )
        _write_private(a.out / "fix_items.json", json.dumps(fixes, indent=1, ensure_ascii=False).encode())
        q = cfg.question_sets
        verdict = "passes" if golive.Run(seq=1, **record).passes(cfg) else "does not pass"
        print(
            f"{record['dataset_id']}: {record['correct']}/{record['questions']} correct, {record['answered']}/"
            f"{record['questions']} answered, {record['fix_items']} fix items; this run {verdict} (needs "
            f"{q.min_correct_rate:.0%} correct and {q.min_answered_rate:.0%} answered"
            + (
                ""
                if q.max_not_scored_share is None
                else f", with at most {q.max_not_scored_share:.0%} of questions unscored"
            )
            + "). Record it with: "
            f"health-data-registry readiness record {a.out / 'record.json'}"
        )
        return 0
    except (RunError, golive.GoLiveError, OSError, ValueError, KeyError) as e:
        print(f"golive_run {a.cmd}: {type(e).__name__}: {e}" if isinstance(e, RunError | golive.GoLiveError)
              else f"golive_run {a.cmd}: {type(e).__name__}", file=sys.stderr)  # fmt: skip
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
