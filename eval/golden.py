"""Golden questions: a fixed public list, asked through the real MCP server and compared with the publisher's figure.

    python -m eval.golden --figures FILE [--release release-YYYY-MM-DD]
    python -m eval.golden --mode record --release release-YYYY-MM-DD --figures FILE

No model and no key, and it gates nothing (eval/README.md, "Golden questions"). The questions
(eval/golden/questions.jsonl, in git) hold no figure. The figures are kept apart, in a private dataset that the
workflow downloads to FILE and uploads again; this module only reads and appends to that local file.

The runner starts the stdio server as eval/drive.py does, on an empty lake and an empty cache, so every answer comes
from a public hub release. Each call is made with fmt="json", the one row `expect.match` picks is taken and its
`expect.column` read.

compare (the default) sets that figure against the stored one, for the newest release or a named one. record sets it
against the publisher's own file (eval/golden_publisher.py), at a named release, and appends to FILE only the
figures that are equal. The summary (markdown) goes to stdout and, in CI, to $GITHUB_STEP_SUMMARY.

Exit codes: 0 every figure is the same; 1 a figure differs; 2 none differs, but something could not be checked or
has no stored figure (or a file is missing or wrong, so nothing was checked).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit

import anyio

from health_data_registry.hub import DEFAULT_HUB, RELEASE_TAG
from health_data_registry.registry import Dataset, Registry, load_registry

from . import golden_publisher
from .drive import Limits, result_text, server_env, stdio_connect
from .golden_publisher import Publisher, number

QUESTIONS = Path(__file__).with_name("golden") / "questions.jsonl"
SERVER_DIR = Path(__file__).resolve().parents[1]
KEYS = frozenset({"id", "question", "source_id", "tool", "args", "expect", "year", "publisher_page", "check"})
EXPECT_KEYS = frozenset({"match", "column"})
OPTIONAL_EXPECT_KEYS = frozenset({"decimals"})
FIGURE_KEYS = frozenset(
    {
        "id",
        "value",
        "source_id",
        "year",
        "publisher_page",
        "release",
        "checked_by",
        "checked_at",
        "asked_sha256",
    }
)
CHECKED_BY = "the publisher's own data, read by eval/golden.py"
# The only HDR_ settings of the caller's that reach the server: how to get through a network. Every other one
# could point the server at other data than the public release.
NETWORK_SETTINGS = frozenset({"HDR_HTTPS_PROXY", "HDR_EXTRA_CA_FILE", "HDR_PROXY_ENFORCES_ALLOWLIST"})
# get_provenance's own words for where a source was read (query.Engine.provenance).
FROM_HUB = re.compile(r"the open data hub, release (release-\d{4}-\d{2}-\d{2}(?:\.\d+)?)")
REASON_CHARS = 300
# The catalog's tiers (registry.Tier) as the summary names them.
TIER_NAMES = {"public": "Public", "live": "Restricted", "private": "Private"}

Connect = Callable[[TextIO], AbstractAsyncContextManager[tuple[Any, str, str | None]]]


class GoldenError(Exception):
    """The questions file can't be used; the message says why."""


class Unchecked(Exception):
    """One question could not be checked; the message says why."""


@dataclass(frozen=True)
class Question:
    id: str
    question: str
    source_id: str
    tool: str
    args: Mapping[str, Any]
    match: Mapping[str, Any]
    column: str
    decimals: int | None
    year: int
    publisher_page: str
    check: Mapping[str, Any]

    @property
    def asked_sha256(self) -> str:
        """What decides the figure: a stored one counts only for a question that still asks the same."""
        asked = [
            self.source_id,
            self.year,
            self.tool,
            self.args,
            self.match,
            self.column,
            self.decimals,
            self.check,
        ]
        return hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Answer:
    """What the server said to one question: the cell's raw value, or why there is none."""

    question: Question
    raw: Any = None
    error: str = ""


@dataclass(frozen=True)
class Outcome:
    question: Question
    status: str  # "same", "changed", "unchecked" or "unrecorded"
    expected: str = ""  # the stored or the publisher's figure
    got: str = ""  # the server's
    why: str = ""  # why it could not be checked


# ------------------------------------------------------------------------------------------------ the file


def _keys(found: Iterable[str], wanted: frozenset[str], optional: frozenset[str], where: str) -> None:
    names = set(found)
    if unknown := sorted(names - wanted - optional):
        raise GoldenError(f"{where}: unknown key {', '.join(unknown)}.")
    if missing := sorted(wanted - names):
        raise GoldenError(f"{where}: missing key {', '.join(missing)}.")


def _text(rec: Mapping[str, Any], key: str) -> str:
    value = rec[key]
    if not (isinstance(value, str) and value.strip()):
        raise GoldenError(f"{key} must be text.")
    return value


def _https(rec: Mapping[str, Any], key: str) -> str:
    url = _text(rec, key)
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or any(c.isspace() for c in url):
        raise GoldenError(f"{key} must be an https address.")
    return url


def _closed_year(year: Any, today_year: int) -> int:
    if not isinstance(year, int) or isinstance(year, bool):
        raise GoldenError("year must be a whole number.")
    if year >= today_year:
        raise GoldenError(f"year {year} is not closed: use a year before {today_year}.")
    return year


def _source(registry: Registry, source_id: str) -> Dataset:
    ds = next((d for d in registry if d.id == source_id), None)
    if ds is None:
        raise GoldenError(f"source_id {source_id} is not in the catalog.")
    if not ds.entry.licence.redistribution:
        raise GoldenError(
            f"{source_id} has a restricted licence, so its figures may not be published (hard rule 10)."
        )
    return ds


def _args(args: Any, source_id: str) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise GoldenError("args must be an object.")
    if "page" in args or "pin" in args:
        raise GoldenError("args must not hold page or pin: the newest release is read from page 1.")
    if args.get("source_id", source_id) != source_id:
        raise GoldenError("args.source_id differs from source_id.")
    return args


def _expect(expect: Any) -> tuple[dict[str, Any], str, int | None]:
    if not isinstance(expect, dict):
        raise GoldenError("expect must be an object.")
    _keys(expect, EXPECT_KEYS, OPTIONAL_EXPECT_KEYS, "expect")
    match, decimals = expect["match"], expect.get("decimals")
    if not (isinstance(match, dict) and match):
        raise GoldenError("expect.match must name at least one column.")
    if "decimals" in expect and not (type(decimals) is int and 0 <= decimals <= 10):
        raise GoldenError("expect.decimals must be a whole number from 0 to 10.")
    return match, _text(expect, "column"), decimals


def _check_spec(spec: Any, ds: Dataset, registry: Registry, decimals: int | None) -> Mapping[str, Any]:
    try:
        computed = golden_publisher.validate(spec, ds, registry)
    except golden_publisher.BadCheck as e:
        raise GoldenError(f"check: {e}") from None
    if computed and decimals is None:
        raise GoldenError("a rate or ratio check needs expect.decimals.")
    checked: Mapping[str, Any] = spec
    return checked


def parse_question(line: str, registry: Registry, today_year: int) -> Question:
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        raise GoldenError("not JSON.") from None
    if not isinstance(rec, dict):
        raise GoldenError("not a JSON object.")
    _keys(rec, KEYS, frozenset(), "the question")
    ds = _source(registry, _text(rec, "source_id"))
    match, column, decimals = _expect(rec["expect"])
    return Question(
        id=_text(rec, "id"),
        question=_text(rec, "question"),
        source_id=ds.id,
        tool=_text(rec, "tool"),
        args=_args(rec["args"], ds.id),
        match=match,
        column=column,
        decimals=decimals,
        year=_closed_year(rec["year"], today_year),
        publisher_page=_https(rec, "publisher_page"),
        check=_check_spec(rec["check"], ds, registry, decimals),
    )


def load_questions(path: Path, registry: Registry, today_year: int) -> list[Question]:
    if not path.is_file():
        raise GoldenError(f"There is no golden question file at {path}.")
    out: list[Question] = []
    seen: set[str] = set()
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            q = parse_question(line, registry, today_year)
            if q.id in seen:
                raise GoldenError(f"the id {q.id} is repeated.")
        except GoldenError as e:
            raise GoldenError(f"Line {n} of {path.name}: {e}") from None
        seen.add(q.id)
        out.append(q)
    if not out:
        raise GoldenError(f"{path.name} holds no questions.")
    return out


# ------------------------------------------------------------------------------------------------ the figures


def parse_figure(line: str) -> dict[str, Any]:
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        raise GoldenError("not JSON.") from None
    if not isinstance(row, dict):
        raise GoldenError("not a JSON object.")
    _keys(row, FIGURE_KEYS, frozenset(), "a stored figure")
    if number(row["value"]) is None:
        raise GoldenError("value must be a number.")
    return row


def load_figures(path: Path) -> dict[str, dict[str, Any]]:
    """The stored figures by question id: the file is append-only, so the last row of an id wins."""
    out: dict[str, dict[str, Any]] = {}
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                row = parse_figure(line)
            except GoldenError as e:
                raise GoldenError(f"Line {n} of the figures file: {e}") from None
            out[str(row["id"])] = row
    return out


def append_figures(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    if not rows:
        return
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    lead = "\n" if old and not old.endswith("\n") else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(lead + "".join(json.dumps(dict(r), sort_keys=True) + "\n" for r in rows))


def figure_row(o: Outcome, release: str, now: datetime) -> dict[str, Any]:
    q, value = o.question, Decimal(o.expected)
    return {
        "id": q.id,
        "value": int(value) if value == value.to_integral_value() else float(value),
        "source_id": q.source_id,
        "year": q.year,
        "publisher_page": q.publisher_page,
        "release": release,
        "checked_by": CHECKED_BY,
        "checked_at": now.isoformat(timespec="seconds"),
        "asked_sha256": q.asked_sha256,
    }


# ------------------------------------------------------------------------------------------------ asking


def _short(text: str) -> str:
    return " ".join(text.split())[:REASON_CHARS]


async def call(session: Any, tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """One tool call with fmt="json": its table, or Unchecked with what the server said instead."""
    with anyio.fail_after(Limits().tool_timeout_s):
        result = await session.call_tool(tool, {**args, "fmt": "json"})
    text = result_text(result)
    if result.is_error:
        raise Unchecked(f"the tool gave an error: {_short(text)}")
    try:
        doc = json.loads(text)
    except ValueError:
        raise Unchecked(f"the answer is not a table: {_short(text)}") from None
    if not isinstance(doc, dict) or "columns" not in doc:
        said = doc.get("message", text) if isinstance(doc, dict) else text
        raise Unchecked(f"no table came back: {_short(str(said))}")
    return doc


async def table(session: Any, tool: str, args: Mapping[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    """The whole answer: its columns and every row, following the server's own pages."""
    doc = await call(session, tool, args)
    columns = [str(c) for c in doc["columns"]]
    rows = list(doc["rows"])
    page = doc.get("page")
    while page and page["page"] < page["pages"]:
        doc = await call(session, tool, {**args, "page": page["page"] + 1, "pin": page["pin"]})
        rows += doc["rows"]
        page = doc.get("page")
    return columns, [dict(zip(columns, row, strict=True)) for row in rows]


async def release_of(session: Any, source_id: str, releases: dict[str, str]) -> str:
    """The hub release `source_id` was read from, as get_provenance states it (asked once per source)."""
    if source_id not in releases:
        doc = await call(session, "get_provenance", {"source_id": source_id})
        found = FROM_HUB.search("\n".join(str(n) for n in doc.get("notes", [])))
        if found is None:
            raise Unchecked("the server does not say this source was read from a public hub release.")
        releases[source_id] = found.group(1)
    return releases[source_id]


def _rounded(value: Decimal, decimals: int | None) -> Decimal:
    if decimals is None:
        return value
    return value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def cell(q: Question, columns: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> Any:
    """The answer's one matching cell."""
    if missing := [c for c in (*q.match, q.column) if c not in columns]:
        raise Unchecked(f"the answer has no column {', '.join(missing)}.")
    found = [r for r in rows if all(str(r[k]) == str(v) for k, v in q.match.items())]
    if "source_id" in columns:  # another source's row is never taken for this one's
        found = [r for r in found if r["source_id"] == q.source_id]
    if len(found) != 1:
        raise Unchecked(f"{len(found)} rows match, not 1.")
    return found[0][q.column]


def judge(q: Question, raw: Any, expected: Decimal) -> Outcome:
    """The server's cell against the figure it should be, exactly or at the question's stated places."""
    want = _rounded(expected, q.decimals)
    got = number(raw)
    if got is None:
        shown = "no number" if raw is None else f"no number ({_short(str(raw))})"
        return Outcome(q, "changed", str(want), shown)
    status = "same" if _rounded(got, q.decimals) == want else "changed"
    return Outcome(q, status, str(want), str(_rounded(got, q.decimals)))


async def ask(session: Any, q: Question, releases: dict[str, str], wanted: str | None) -> Answer:
    """One question. Whatever goes wrong is this question's alone."""
    try:
        columns, rows = await table(session, q.tool, q.args)
        raw = cell(q, columns, rows)
        release = await release_of(session, q.source_id, releases)
        if wanted is not None and release != wanted:
            raise Unchecked(f"the server read {release}, not {wanted}.")
        return Answer(q, raw)
    except Unchecked as e:
        return Answer(q, error=str(e))
    except TimeoutError:
        return Answer(q, error="the tool did not answer in time.")
    except Exception as e:  # a failed question never stops the others
        return Answer(q, error=f"the call failed ({type(e).__name__}).")


async def ask_all(
    questions: Sequence[Question], connect: Connect, errlog: TextIO, wanted: str | None
) -> tuple[list[Answer], str]:
    """Every question in one server session; the answers and the release or releases read."""
    answers: list[Answer] = []
    releases: dict[str, str] = {}
    try:
        async with connect(errlog) as (session, _, _):
            for q in questions:
                answers.append(await ask(session, q, releases, wanted))
    except Exception as e:  # the server did not start, or stopped
        why = f"the server did not start or stopped ({type(e).__name__})."
        answers += [Answer(q, error=why) for q in questions[len(answers) :]]
    return answers, ", ".join(sorted(set(releases.values()))) or "none"


def against_stored(a: Answer, figures: Mapping[str, Mapping[str, Any]]) -> Outcome:
    q = a.question
    row = figures.get(q.id)
    # A figure recorded before the question's call, match or check changed is not this question's figure.
    if row is None or row["asked_sha256"] != q.asked_sha256:
        return Outcome(q, "unrecorded")
    if a.error:
        return Outcome(q, "unchecked", why=a.error)
    return judge(q, a.raw, Decimal(str(row["value"])))


def against_publisher(a: Answer, registry: Registry, publisher: Publisher) -> Outcome:
    q = a.question
    ds = next(d for d in registry if d.id == q.source_id)
    ours = "" if a.error else _short(str(a.raw))
    try:
        theirs = publisher.read(q.check, ds)
    except golden_publisher.Unreadable as e:
        return Outcome(q, "unchecked", got=ours, why=a.error or str(e))
    if a.error:
        return Outcome(q, "unchecked", str(_rounded(theirs, q.decimals)), why=a.error)
    return judge(q, a.raw, theirs)


# ------------------------------------------------------------------------------------------------ the summary


HEADINGS = {
    "compare": {
        "same": "same",
        "changed": "changed",
        "unchecked": "could not be checked",
        "unrecorded": "not recorded yet",
    },
    "record": {
        "same": "equal to the publisher's and recorded",
        "changed": "differ from the publisher's",
        "unchecked": "could not be checked",
    },
}
CHANGED = {
    "compare": (
        "## Changed figures",
        "Open the publisher's page: it says whether the publisher revised the figure or we got it wrong.",
        "Was {expected}, now {got}.",
    ),
    "record": (
        "## Possible bugs: the registry and the publisher differ (nothing stored)",
        "Open the publisher's page to see which is right.",
        "The publisher's {expected}, the registry's {got}.",
    ),
}
LISTS = {
    "unchecked": "## Could not be checked",
    "unrecorded": "## Not recorded yet (not counted as right)",
}


def _title(o: Outcome) -> str:
    return f"- **{o.question.id}**: {o.question.question} Source `{o.question.source_id}`."


def _page(o: Outcome) -> str:
    return f"[Publisher's page](<{o.question.publisher_page}>)"


def _changed_lines(changed: Sequence[Outcome], mode: str) -> list[str]:
    if not changed:
        return []
    heading, advice, figures = CHANGED[mode]
    lines = ["", heading, "", advice, ""]
    lines += [f"{_title(o)} {figures.format(expected=o.expected, got=o.got)} {_page(o)}" for o in changed]
    return lines


def _why(o: Outcome) -> str:
    """Why it could not be checked, with whichever figure there is."""
    named = (("publisher", o.expected), ("registry", o.got))
    return "".join([f" {o.why}" if o.why else "", *(f" The {who}'s: {v}." for who, v in named if v)])


def _listed_lines(outcomes: Sequence[Outcome], status: str) -> list[str]:
    found = [o for o in outcomes if o.status == status]
    if not found:
        return []
    return ["", LISTS[status], "", *(f"{_title(o)}{_why(o)} {_page(o)}" for o in found)]


def _uncovered_lines(registry: Registry, questions: Sequence[Question]) -> list[str]:
    asked = {q.source_id for q in questions}
    lines = ["", "## Sources with no golden question", ""]
    for tier, name in TIER_NAMES.items():
        ids = sorted(d.id for d in registry if d.entry.tier == tier and d.id not in asked)
        lines.append(f"- {name} ({len(ids)}): {', '.join(f'`{i}`' for i in ids) or 'none'}")
    return lines


def summary(registry: Registry, outcomes: Sequence[Outcome], release: str, mode: str) -> str:
    counts = ", ".join(
        f"{sum(o.status == status for o in outcomes)} {words}" for status, words in HEADINGS[mode].items()
    )
    lines = [
        f"# Golden questions ({mode})",
        "",
        f"{len(outcomes)} questions: {counts}.",
        "",
        f"Public hub release read: {release}.",
        *_changed_lines([o for o in outcomes if o.status == "changed"], mode),
        *_listed_lines(outcomes, "unchecked"),
        *_listed_lines(outcomes, "unrecorded"),
        *_uncovered_lines(registry, [o.question for o in outcomes]),
    ]
    return "\n".join(lines) + "\n"


def exit_code(outcomes: Sequence[Outcome]) -> int:
    statuses = {o.status for o in outcomes}
    if "changed" in statuses:
        return 1
    return 2 if statuses & {"unchecked", "unrecorded"} else 0


# ------------------------------------------------------------------------------------------------ running


@dataclass(frozen=True)
class Options:
    questions: Path = QUESTIONS
    figures: Path | None = None
    mode: str = "compare"
    release: str | None = None


def server_environment(env: Mapping[str, str], work: Path, release: str | None = None) -> dict[str, str]:
    """The server's settings: an empty lake and cache under `work`, the named release if any, and nothing else that
    changes what is read."""
    kept = {k: v for k, v in server_env(env).items() if not k.startswith("HDR_") or k in NETWORK_SETTINGS}
    pinned = {"HDR_HUB": f"{DEFAULT_HUB}@{release}"} if release else {}
    return kept | pinned | {"HDR_LAKE": str(work / "lake"), "HDR_CACHE": str(work / "cache")}


def emit(text: str, env: Mapping[str, str]) -> None:
    sys.stdout.write(text)
    if target := env.get("GITHUB_STEP_SUMMARY"):
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(text)


def inputs(
    options: Options, registry: Registry, today_year: int
) -> tuple[list[Question], dict[str, dict[str, Any]]]:
    """The questions and the stored figures, or GoldenError before anything is asked."""
    if options.release is not None and not RELEASE_TAG.fullmatch(options.release):
        raise GoldenError("The release must be written release-YYYY-MM-DD, with .2 and up for a correction.")
    if options.mode == "record" and options.release is None:
        raise GoldenError("record needs --release: the release the figures are checked at.")
    if options.figures is None:
        raise GoldenError("No figures file was given (--figures, or make golden FIGURES=...).")
    questions = load_questions(options.questions, registry, today_year)
    if options.figures.is_file():
        return questions, load_figures(options.figures)
    if options.mode == "compare":
        raise GoldenError("No figures are stored yet: there is no figures file. Run record mode first.")
    return questions, {}


def server_answers(
    options: Options, questions: Sequence[Question], env: Mapping[str, str], connect: Connect | None
) -> tuple[list[Answer], str]:
    with tempfile.TemporaryDirectory(prefix="golden-") as tmp:
        work = Path(tmp)
        (work / "lake").mkdir()
        passed = server_environment(env, work, options.release)
        start = connect or (lambda errlog: stdio_connect(SERVER_DIR, passed, errlog))
        with (work / "server.log").open("w", encoding="utf-8") as errlog:
            return anyio.run(ask_all, questions, start, errlog, options.release)


def record(
    options: Options, answers: Sequence[Answer], registry: Registry, publisher: Publisher, now: datetime
) -> list[Outcome]:
    """Each answer against the publisher's file. An equal figure is written at once, so a run that is cut short
    keeps what it had checked."""
    outcomes = []
    for a in answers:
        outcome = against_publisher(a, registry, publisher)
        if outcome.status == "same":
            append_figures(Path(str(options.figures)), [figure_row(outcome, str(options.release), now)])
        outcomes.append(outcome)
    return outcomes


def run(
    options: Options,
    *,
    registry: Registry,
    env: Mapping[str, str],
    connect: Connect | None = None,
    publisher: Publisher | None = None,
) -> int:
    now = datetime.now(UTC)
    try:
        questions, figures = inputs(options, registry, now.year)
    except (GoldenError, OSError, UnicodeError) as e:
        emit(f"# Golden questions ({options.mode})\n\nNothing was checked. {e}\n", env)
        return 2
    answers, release = server_answers(options, questions, env, connect)
    if options.mode == "record":
        outcomes = record(options, answers, registry, publisher or Publisher(registry), now)
    else:
        outcomes = [against_stored(a, figures) for a in answers]
    emit(summary(registry, outcomes, release, options.mode), env)
    return exit_code(outcomes)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m eval.golden", description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--questions", type=Path, default=QUESTIONS, help="the JSONL question file")
    p.add_argument("--figures", type=Path, help="the local NDJSON file of stored figures")
    p.add_argument("--mode", choices=("compare", "record"), default="compare")
    p.add_argument("--release", help="a hub release tag; compare reads the newest without it")
    a = p.parse_args(argv)
    options = Options(a.questions, a.figures, a.mode, a.release)
    return run(options, registry=load_registry(), env=os.environ)


if __name__ == "__main__":
    raise SystemExit(main())
