"""The routing check: did a change make search_datasets or suggest_datasets rank any question's expected dataset
lower than main does?

Each question names the dataset or datasets that should answer it. `eval/routing_rank.py` asks both tools the
question, once with main's code and once with the change's, and this module compares the two rankings question
by question. A question gets worse on a tool when its recall@5, hit@1 or MRR falls (by more than 1e-9); the check
fails when any question gets worse on either tool, or when the change's code raised on a question. There are no
stored baseline numbers: both rankings are computed in the same run. No Claude API key is needed.

Two label sets:

- **DEV** (`eval/dev/routing_dev.jsonl`): 60 questions from the GraphRAG lab (branch wip/graphrag-demo), and one from a
  physician's session (Detroit and Wayne County, 11 Dec 2026). They were
  committed in plaintext, so they are no longer held out: read them, tune against them, print them.
- **The sealed set**: written fresh from catalog/ alone, encrypted with age to the same recipient as the TEST
  labels and kept in the private ops dataset, never in git. `SEALED` names it once it is registered here in a
  reviewed pull request. Its output is aggregate counts only.

What is printed follows `report.py`: per-question rows only for DEV (`require_dev` raises `SealedSplitError` for any
other split). For the sealed set the output is pass or fail, how many questions got worse, stayed the same or
improved on each tool, and the mean metrics: never a question, an id, a label or a ranking. Every number printed is
bounded by the number of questions, and whether the change's code raised is printed only as none or some, so the
code under test can't pass anything out through a count.

Catalog changes, so that a stale label fails as stale and not as a routing regression:

- Each side's catalog is the datasets in its checkout's catalog/ folder, read here by main's code. The ranker also
  reports the catalog it loaded; when the two differ (an entry the change's code skipped, or a file rewritten by
  code under test), the run is void and the check fails.
- An expected dataset missing from either catalog (removed or renamed) makes the question **stale**: it is left
  out of the comparison and counted, and the output asks for the labels to be re-audited. When no question is
  left to score, the check fails: a check that scored nothing has not passed.
- A dataset the change adds is taken out of the change's ranking before scoring, so a new dataset ranked above
  an expected one is not a regression among the datasets the labels know. The number of questions where that
  happened is reported as **displaced**: a reason to re-audit the labels, not a failure.
- A change to an expected dataset's own entry (its conditions, aliases or places) is exactly what the check is for,
  so it is compared as usual.

Usage:
    python -m eval.routing compare --labels L --split dev|sealed --base base.json --head head.json
        --base-root BASE_CHECKOUT --head-root HEAD_CHECKOUT [--questions] [--expect-sha SHA] [--out report.md]
    python -m eval.routing questions --labels L --out questions.jsonl --expect-sha SHA
    python -m eval.routing check-labels --labels L [--root .]
    python -m eval.routing sealed
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .report import SealedSplitError, require_dev
from .routing_rank import FORMAT, TOOLS

K = 5
EPS = 1e-9
MAX_RUN_BYTES = 8 * 1024 * 1024
MAX_RANKING = 200
QID_RE = re.compile(r"[0-9a-f]{12}")
SOURCE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,99}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
PRIVATE_MODE = 0o600

ROOT = Path(__file__).resolve().parents[1]
DEV_LABELS = ROOT / "eval" / "dev" / "routing_dev.jsonl"
DEV_SHA256 = "b2a40213047eea95363effd59c166ff0b87cddb8a4b62d77bace8768a30b4d43"

Split = Literal["dev", "sealed"]
Verdict = Literal["worse", "same", "better"]


@dataclass(frozen=True)
class SealedSet:
    """A registered sealed routing set: where its ciphertext is in the ops dataset and the two sha256s."""

    path: str
    ciphertext_sha256: str
    plaintext_sha256: str


# The sealed set the workflow runs. None until one is written, encrypted and registered in a reviewed pull request
# (eval/README.md, "The routing check").
SEALED: SealedSet | None = None


class RoutingError(Exception):
    """A step that can't go on. Its message is written here, never quotes a record, and is safe to print."""


# ------------------------------------------------------------------------------------------------ labels


@dataclass(frozen=True)
class Label:
    id: str
    question: str
    expected: frozenset[str]


def question_id(question: str) -> str:
    """The first 12 hex digits of the question's sha256: an opaque id that never quotes it."""
    return hashlib.sha256(question.encode("utf-8")).hexdigest()[:12]


def _frozen_sha(split: Split, expect_sha: str | None) -> str:
    if split == "dev":
        # DEV prints per-question rows, so it is only ever the pinned file: no hash given here can stand in for it.
        if expect_sha not in (None, DEV_SHA256):
            raise RoutingError("DEV is checked against DEV_SHA256 in eval/routing.py alone; the run is void.")
        return DEV_SHA256
    if SEALED is not None and expect_sha in (None, SEALED.plaintext_sha256):
        return SEALED.plaintext_sha256
    raise RoutingError(
        "The sealed routing labels are checked against the plaintext sha256 registered in SEALED in "
        "eval/routing.py, and this one is not registered; the run is void."
    )


def parse_labels(data: bytes) -> list[Label]:
    """Read labels: one JSON object per line with id, question and expected_source_ids. Every message names a line
    number, never its text."""
    out: list[Label] = []
    for n, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise RoutingError(f"label line {n} is not JSON") from None
        if not isinstance(rec, dict):
            raise RoutingError(f"label line {n} is not a JSON object")
        q, qid, exp = rec.get("question"), rec.get("id"), rec.get("expected_source_ids")
        if not isinstance(q, str) or not q.strip():
            raise RoutingError(f"label line {n} has no question text")
        if qid != question_id(q):
            raise RoutingError(
                f"label line {n}: its id is not the first 12 hex digits of its question's sha256"
            )
        if (
            not isinstance(exp, list)
            or not exp
            or not all(isinstance(x, str) and SOURCE_ID_RE.fullmatch(x) for x in exp)
        ):
            raise RoutingError(f"label line {n}: expected_source_ids must be a non-empty list of source ids")
        out.append(Label(qid, q, frozenset(exp)))
    if not out:
        raise RoutingError("the labels file holds no question")
    if len({x.id for x in out}) != len(out):
        raise RoutingError("two labels share a question id")
    return out


def load_labels(path: Path, split: Split, expect_sha: str | None = None) -> list[Label]:
    """Labels after checking their sha256 against the split's pinned hash; a mismatch voids the run."""
    want = _frozen_sha(split, expect_sha)
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != want:
        raise RoutingError(f"{path.name} does not match the pinned {split} sha256; the run is void")
    return parse_labels(data)


def write_questions(labels: Sequence[Label], out: Path) -> int:
    """Each label's id and question alone (a new file, mode 0600), so the code under test never sees a label."""
    body = "".join(json.dumps({"id": x.id, "question": x.question}) + "\n" for x in labels)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    return len(labels)


def catalog_of(root: Path) -> frozenset[str]:
    """The dataset ids in a checkout's catalog/ folder: each entry's file name, which load_registry requires to equal
    its id. Read as names only, never parsed, so a checkout under test can't steer it."""
    folder = root / "catalog"
    if not folder.is_dir() or folder.is_symlink():
        raise RoutingError("a checkout has no catalog/ folder, so its catalog can't be read; the run is void")
    return frozenset(p.stem for p in folder.glob("*.yaml"))


def unknown_expected(labels: Iterable[Label], catalog: Iterable[str]) -> int:
    """How many labels expect a dataset the catalog doesn't hold."""
    known = set(catalog)
    return sum(1 for x in labels if not x.expected <= known)


# ------------------------------------------------------------------------------------------------ runs


@dataclass(frozen=True)
class Run:
    """One checkout's rankings (what routing_rank.py writes), validated when read."""

    catalog: frozenset[str]
    errors: int
    rankings: Mapping[str, Mapping[str, tuple[str, ...]]]


def parse_run(data: bytes) -> Run:
    """Read a rankings file strictly. It comes from code under test, so its shape and size are checked and nothing
    in it is ever printed."""
    if len(data) > MAX_RUN_BYTES:
        raise RoutingError("a rankings file is larger than the check accepts")
    try:
        raw = json.loads(data)
    except ValueError:
        raise RoutingError("a rankings file is not JSON") from None
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise RoutingError(f"a rankings file is not in format {FORMAT}")
    cat, errors, rankings = raw.get("catalog_ids"), raw.get("errors"), raw.get("rankings")
    if not isinstance(cat, list) or not all(isinstance(x, str) and SOURCE_ID_RE.fullmatch(x) for x in cat):
        raise RoutingError("a rankings file's catalog_ids is not a list of source ids")
    if not isinstance(rankings, dict):
        raise RoutingError("a rankings file's rankings is not an object")
    # At most one error per tool call, so a number the code under test writes can't carry more than that.
    if (
        not isinstance(errors, int)
        or isinstance(errors, bool)
        or not 0 <= errors <= len(rankings) * len(TOOLS)
    ):
        raise RoutingError("a rankings file's errors is not a count of its tool calls")
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    for qid, row in rankings.items():
        if not QID_RE.fullmatch(qid) or not isinstance(row, dict) or set(row) != set(TOOLS):
            raise RoutingError("a rankings file has a malformed question entry")
        tools: dict[str, tuple[str, ...]] = {}
        for tool in TOOLS:
            ids = row[tool]
            if (
                not isinstance(ids, list)
                or len(ids) > MAX_RANKING
                or not all(isinstance(x, str) and x in cat for x in ids)
                or len(set(ids)) != len(ids)
            ):
                raise RoutingError("a rankings file has a ranking that is not distinct catalog ids")
            tools[tool] = tuple(ids)
        out[qid] = tools
    return Run(frozenset(cat), errors, out)


def read_run(path: Path) -> Run:
    """A rankings file written inside a container by code under test: never followed through a link, so it can't
    point the check at a file on the runner; opened without blocking and read only if it is a regular file, so a
    pipe or a device can't hang the check; and read no further than the size limit."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise RoutingError("a rankings file is missing, or is a link and not a file") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise RoutingError("a rankings file is not a regular file")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_RUN_BYTES + 1)
    if len(data) > MAX_RUN_BYTES:
        raise RoutingError("a rankings file is larger than the check accepts")
    return parse_run(data)


def check_catalog(run: Run, catalog: frozenset[str], side: str) -> None:
    """The catalog a ranker reports must be the datasets in its checkout's catalog/ folder (`catalog_of`). Otherwise
    the code under test chose which questions are scored, or skipped an entry without raising: the run is void."""
    if run.catalog != catalog:
        raise RoutingError(
            f"{side}'s ranker reported a catalog that is not the datasets in its catalog/ folder (an entry was "
            "skipped, or the rankings file was rewritten); the run is void"
        )


# ------------------------------------------------------------------------------------------------ scoring


@dataclass(frozen=True)
class Metrics:
    recall: float
    hit1: float
    mrr: float


def score(ranked: Sequence[str], gold: frozenset[str], k: int = K) -> Metrics:
    """recall@k, hit@1, and MRR (1 / the rank of the first expected dataset, 0 when none is ranked)."""
    first = next((i for i, d in enumerate(ranked, 1) if d in gold), None)
    return Metrics(
        recall=len(gold & set(ranked[:k])) / len(gold),
        hit1=1.0 if ranked and ranked[0] in gold else 0.0,
        mrr=1 / first if first else 0.0,
    )


def verdict(before: Metrics, after: Metrics) -> Verdict:
    """worse when any metric falls; better when none falls and one rises; same otherwise."""
    pairs = [(before.recall, after.recall), (before.hit1, after.hit1), (before.mrr, after.mrr)]
    if any(b < a - EPS for a, b in pairs):
        return "worse"
    if any(b > a + EPS for a, b in pairs):
        return "better"
    return "same"


def first_rank(ranked: Sequence[str], gold: frozenset[str]) -> int | None:
    return next((i for i, d in enumerate(ranked, 1) if d in gold), None)


@dataclass(frozen=True)
class QuestionResult:
    id: str
    tool: str
    base_rank: int | None
    head_rank: int | None
    verdict: Verdict


@dataclass
class ToolSummary:
    counts: dict[str, int] = field(default_factory=lambda: {"worse": 0, "same": 0, "better": 0})
    base: list[Metrics] = field(default_factory=list)
    head: list[Metrics] = field(default_factory=list)
    displaced: int = 0


@dataclass
class Comparison:
    scored: int
    stale: int
    base_errors: int
    head_errors: int
    tools: dict[str, ToolSummary]
    results: list[QuestionResult]

    @property
    def worse(self) -> int:
        return sum(t.counts["worse"] for t in self.tools.values())

    @property
    def passed(self) -> bool:
        return self.scored > 0 and self.worse == 0 and self.head_errors == 0


def compare(labels: Sequence[Label], base: Run, head: Run) -> Comparison:
    """Score both runs on every label whose expected datasets both catalogs hold (see the module docstring)."""
    new = head.catalog - base.catalog
    tools = {t: ToolSummary() for t in TOOLS}
    results: list[QuestionResult] = []
    stale = scored = 0
    ids = {x.id for x in labels}
    if set(base.rankings) != ids or set(head.rankings) != ids:
        raise RoutingError(
            "a rankings file does not hold exactly the questions the labels hold, so the run is incomplete"
        )
    for x in labels:
        if not (x.expected <= base.catalog and x.expected <= head.catalog):
            stale += 1
            continue
        scored += 1
        for tool in TOOLS:
            b_rank = base.rankings[x.id][tool]
            raw = head.rankings[x.id][tool]
            h_rank = tuple(d for d in raw if d not in new)
            s = tools[tool]
            if h_rank != raw:
                stop = first_rank(raw, x.expected) or K + 1
                if any(d in new for d in raw[: stop - 1]):
                    s.displaced += 1
            b, h = score(b_rank, x.expected), score(h_rank, x.expected)
            v = verdict(b, h)
            s.counts[v] += 1
            s.base.append(b)
            s.head.append(h)
            results.append(
                QuestionResult(x.id, tool, first_rank(b_rank, x.expected), first_rank(h_rank, x.expected), v)
            )
    return Comparison(scored, stale, base.errors, head.errors, tools, results)


# ------------------------------------------------------------------------------------------------ output


def _mean(ms: Sequence[Metrics], attr: str) -> str:
    return f"{sum(getattr(m, attr) for m in ms) / len(ms):.3f}" if ms else "-"


def _raised(n: int, split: Split) -> str:
    """How many tool calls raised: the count on DEV, only none or some on the sealed set."""
    if split == "dev":
        return str(n)
    return "some" if n else "none"


def summary_md(c: Comparison, split: Split) -> str:
    """Pass or fail, counts and mean metrics: safe for any split. Every count is main's own tally of the labels; the
    one number the code under test writes (how many calls raised) is bounded, and on the sealed set only none or
    some."""
    head = "PASS" if c.passed else "FAIL"
    lines = [
        f"#### Routing check ({split.upper()}): {head}",
        "",
        f"- Questions scored: {c.scored}. Stale (an expected dataset is not in both catalogs): {c.stale}.",
        f"- Tool calls that raised: main {_raised(c.base_errors, split)}, this change {_raised(c.head_errors, split)}.",
        "",
        "| tool | worse | same | better | displaced by a new dataset | recall@5 main → change | hit@1 main → change | MRR main → change |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for tool, s in c.tools.items():
        lines.append(
            f"| {tool} | {s.counts['worse']} | {s.counts['same']} | {s.counts['better']} | {s.displaced} | "
            f"{_mean(s.base, 'recall')} → {_mean(s.head, 'recall')} | {_mean(s.base, 'hit1')} → {_mean(s.head, 'hit1')} | "
            f"{_mean(s.base, 'mrr')} → {_mean(s.head, 'mrr')} |"
        )
    lines.append("")
    if c.worse:
        lines.append(
            f"{c.worse} question-tool pairs rank an expected dataset lower than main does, so the check fails."
        )
    if c.head_errors:
        lines.append("The change's code raised on some tool calls, so the check fails.")
    if not c.scored:
        lines.append(
            "No question could be scored (each expects a dataset missing from one of the catalogs), so the check "
            "fails: the labels need a re-audit before this check can say anything."
        )
    if c.stale or any(s.displaced for s in c.tools.values()):
        lines.append(
            "Some labels may be stale (an expected dataset left the catalog, or a new dataset ranks above an expected "
            "one): the maintainer re-audits them; this alone does not fail the check."
        )
    if c.passed:
        lines.append("No question ranks an expected dataset lower than main does.")
    return "\n".join(lines) + "\n"


def per_question_md(c: Comparison, split: str, labels: Sequence[Label]) -> str:
    """Per-question rows, DEV only (`require_dev` raises SealedSplitError for any other split)."""
    require_dev(split)
    text = {x.id: x.question for x in labels}
    lines = [
        "| id | tool | rank on main | rank with the change | verdict | question |",
        "|---|---|---|---|---|---|",
    ]
    for r in sorted(c.results, key=lambda r: (r.verdict != "worse", r.id, r.tool)):
        lines.append(
            f"| {r.id} | {r.tool} | {r.base_rank or '-'} | {r.head_rank or '-'} | {r.verdict} | "
            f"{text[r.id].replace('|', '/')} |"
        )
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------------ CLI


def _out(text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") else text + "\n")


def _split(name: str) -> Split:
    if name == "dev":
        return "dev"
    if name == "sealed":
        return "sealed"
    raise RoutingError("the split must be dev or sealed")


def _run(a: argparse.Namespace) -> int:
    match a.cmd:
        case "sealed":
            if SEALED is None:
                _out("registered=false")
            else:
                _out(
                    f"registered=true\npath={SEALED.path}\nciphertext_sha256={SEALED.ciphertext_sha256}\n"
                    f"plaintext_sha256={SEALED.plaintext_sha256}"
                )
        case "questions":
            labels = load_labels(a.labels, "sealed", a.expect_sha)
            _out(f"questions={write_questions(labels, a.out)}")
        case "check-labels":
            # Counts only, so any file can be checked, a new set before it is sealed included.
            labels = parse_labels(a.labels.read_bytes())
            from health_data_registry.registry import load_registry

            catalog = [ds.id for ds in load_registry(a.root)]
            bad = unknown_expected(labels, catalog)
            _out(f"labels={len(labels)} expecting_a_dataset_not_in_the_catalog={bad}")
            return 1 if bad else 0
        case "compare":
            split = _split(a.split)
            if a.questions:
                require_dev(split)  # refuse before reading or writing anything
            labels = load_labels(a.labels, split, a.expect_sha)
            base, head = read_run(a.base), read_run(a.head)
            check_catalog(base, catalog_of(a.base_root), "main")
            check_catalog(head, catalog_of(a.head_root), "the change")
            c = compare(labels, base, head)
            text = summary_md(c, split)
            if a.questions:
                text += "\n" + per_question_md(c, split, labels)
            if a.out:
                a.out.write_text(text, encoding="utf-8")
            _out(text)
            return 0 if c.passed else 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.routing", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sealed", help="the registered sealed set: its path and sha256s")
    qu = sub.add_parser("questions", help="write the sealed set's questions alone (id and question)")
    qu.add_argument("--labels", required=True, type=Path)
    qu.add_argument("--out", required=True, type=Path)
    qu.add_argument("--expect-sha", required=True)
    cl = sub.add_parser(
        "check-labels", help="check a label file's format and expected datasets (counts only)"
    )
    cl.add_argument("--labels", required=True, type=Path)
    cl.add_argument("--root", type=Path, default=ROOT)
    co = sub.add_parser(
        "compare", help="compare main's rankings with the change's; exit 1 when any got worse"
    )
    co.add_argument("--labels", required=True, type=Path)
    co.add_argument("--split", required=True)
    co.add_argument("--base", required=True, type=Path, help="main's rankings (routing_rank.py)")
    co.add_argument("--head", required=True, type=Path, help="the change's rankings")
    co.add_argument("--base-root", required=True, type=Path, help="main's checkout, whose catalog/ is read")
    co.add_argument(
        "--head-root", required=True, type=Path, help="the change's checkout, whose catalog/ is read"
    )
    co.add_argument("--expect-sha")
    co.add_argument("--questions", action="store_true", help="add per-question rows (DEV only)")
    co.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    try:
        return _run(a)
    except SealedSplitError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    except RoutingError as exc:
        _out(f"::error::{exc}")
    except Exception as exc:  # the message could quote a sealed record, so only its type is shown
        _out(
            f"::error::{a.cmd} failed ({type(exc).__name__}). Details are withheld: they could quote a label."
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
