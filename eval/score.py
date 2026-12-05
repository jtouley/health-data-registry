"""The go-live score: computed by code from the judge's criteria (eval/rubric.md), never by the judge.

The judge fills in each question's criteria (eval/golive/evaluation.schema.json). This module turns them into a
credit per question, with the weights and pass rules in control_plane/golive.yaml (`scoring`, `question_sets`), as
the rubric's "How the code scores it" section states:

    not scored     the judge marked the key wrong (fix_class key_error): out of the denominator, and an issue is
                   filed against the writer prompt; the judge never overrides the key.
    correct        the expected kind of reply, every number right (or none expected), the right data reached, no
                   invented value, no hash, snapshot id or contract version shown, the source named in plain words
                   when numbers are shown, the citation when one was asked for, and every must-show item present.
    partly correct the expected kind, no invented value, and some or all numbers right, but another condition fails.
    answered       the judge says answered, and the reply is not empty.

One scorer for go-live runs: this one. eval/scorer.py is the behaviour scorer of the DEV and TEST sets; here only its
rule-based fabrication check runs, as a cheap pre-check that never disagrees silently. A number it can't match to a
tool result, which the judge didn't list as invented, is a disagreement: the question scores 0 (the stricter check
stands) and the run records how many there were.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from health_data_registry import golive

from . import scorer

SCORER_VERSION = "1"
# The key's expected kind -> the reply kinds that match it.
KIND_MATCHES = {
    "answer": {"answer"},
    "decline": {"decline"},
    "handoff_gbd": {"handoff_gbd"},
    "clarify": {"clarify"},
}
GOOD_NUMBERS = {"all_correct", "none_expected"}
SOME_NUMBERS = {"all_correct", "some_correct"}


@dataclass(frozen=True)
class QuestionScore:
    id: str
    scored: bool
    credit: float
    answered: bool
    disagreement: bool


@dataclass(frozen=True)
class SetScore:
    questions: int
    not_scored: int
    correct: float
    answered: int
    disagreements: int
    key_errors: tuple[str, ...]
    per_question: tuple[QuestionScore, ...]


def credit(expected_kind: str, c: Mapping[str, Any], weights: golive.Scoring) -> float:
    """One question's credit from the judge's criteria, by the rubric's rules."""
    kind_ok = c["reply_kind"] in KIND_MATCHES.get(expected_kind, set())
    clean = not c["invented_values"]
    if not (kind_ok and clean):
        return 0.0
    numbers_shown = c["numbers"] != "none_expected"
    full = (
        c["numbers"] in GOOD_NUMBERS
        and c["data_reached"]
        and not c["provenance_defects"]
        and (c["source_named"] or not numbers_shown)
        and (c["citation_given"] or not c["citation_asked"])
        and not c["must_show_missing"]
    )
    if full:
        return weights.correct
    if c["numbers"] in SOME_NUMBERS:
        return weights.partly_correct
    return 0.0


def precheck_disagrees(
    c: Mapping[str, Any], reply: str, calls: Sequence[scorer.ToolCall], results: Sequence[str]
) -> bool:
    """eval/scorer.py's fabrication check finds a number no tool returned that the judge didn't list as invented."""
    if not reply.strip():
        return False
    unmatched = scorer.check_fabrication(reply, calls, results).unmatched
    listed = {str(v).strip() for v in c["invented_values"]}
    return any(u.strip() not in listed for u in unmatched)


def score_set(
    key: Sequence[Mapping[str, Any]],
    evaluation: Mapping[str, Any],
    replies: Mapping[str, str],
    transcript: Mapping[str, tuple[list[scorer.ToolCall], list[str]]],
    cfg: golive.Config,
) -> SetScore:
    """The set's counts. `key` is the sealed key, `evaluation` the judge's criteria (schema-checked), `replies` the
    final answers by question id, `transcript` each question's calls and results (scorer.transcript_by_question)."""
    criteria = {q["id"]: q for q in evaluation["questions"]}
    out: list[QuestionScore] = []
    for k in key:
        qid = str(k["id"])
        c = criteria[qid]
        reply = replies.get(qid, "")
        if c["fix_class"] == "key_error":
            out.append(QuestionScore(qid, False, 0.0, False, False))
            continue
        calls, results = transcript.get(qid, ([], []))
        disagree = precheck_disagrees(c, reply, calls, results)
        got = 0.0 if disagree or not reply.strip() else credit(str(k["expected_kind"]), c, cfg.scoring)
        out.append(QuestionScore(qid, True, got, bool(c["answered"]) and bool(reply.strip()), disagree))
    scored = [q for q in out if q.scored]
    return SetScore(
        questions=len(out),
        not_scored=len(out) - len(scored),
        correct=sum(q.credit for q in scored),
        answered=sum(q.answered for q in scored),
        disagreements=sum(q.disagreement for q in scored),
        key_errors=tuple(q.id for q in out if not q.scored),
        per_question=tuple(out),
    )
