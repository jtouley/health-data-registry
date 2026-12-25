"""eval/golden.py and golden.yml. Every question and figure here is synthetic (the toy hub registry), but the last
test loads the repository's own question file."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO

import pytest
import yaml
from mcp.client._memory import InMemoryTransport

from eval import drive, golden, golden_publisher
from health_data_registry.hub import Hub
from health_data_registry.publish import export_public
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.server import build_server
from tests.publish_helpers import RUN, make_lake, write_hub_registry

ROOT = Path(__file__).resolve().parents[1]
RELEASE = f"release-{RUN}"
PAGE = "https://www.cdc.gov/toy"
CHECK_URL = "https://data.cdc.gov/resource/toy0-toy0.json"
YEAR = 2026


@pytest.fixture
def golden_toy(tmp_path: Path) -> Registry:
    return load_registry(write_hub_registry(tmp_path / "reg"))


def cell(**change: Any) -> dict[str, Any]:
    base = {"url": CHECK_URL, "format": "json", "match": {"year": "2023"}, "column": "m1"}
    return base | change


def record(**change: Any) -> dict[str, Any]:
    base = {
        "id": "g-leg-mi-2023",
        "question": "How many legionellosis cases did Michigan report in 2023?",
        "source_id": "toy_cases",
        "tool": "get_series",
        "args": {"condition": "legionellosis", "locations": ["Michigan"], "year_start": 2023,
                 "year_end": 2023, "source_id": "toy_cases"},
        "expect": {"match": {"year": 2023, "measure": "cases"}, "column": "value"},
        "year": 2023,
        "publisher_page": PAGE,
        "check": cell(),
    }  # fmt: skip
    return base | change


def expecting(**change: Any) -> dict[str, Any]:
    return record(expect=record()["expect"] | change)


def figure(**change: Any) -> dict[str, Any]:
    base = {"id": "g-leg-mi-2023", "value": 310, "source_id": "toy_cases", "year": 2023,
            "publisher_page": PAGE, "release": RELEASE, "checked_by": "a test",
            "checked_at": "2026-11-25T00:00:00+00:00", "asked_sha256": "0" * 64}  # fmt: skip
    return base | change


def figure_of(golden_toy: Registry, rec: Mapping[str, Any], **change: Any) -> dict[str, Any]:
    """The stored figure of the question `rec` as it is asked now."""
    asked = golden.parse_question(json.dumps(rec), golden_toy, YEAR).asked_sha256
    return figure(id=rec["id"], asked_sha256=asked) | change


def write(tmp_path: Path, *records: Mapping[str, Any]) -> Path:
    path = tmp_path / "questions.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def question(golden_toy: Registry, **change: Any) -> golden.Question:
    return golden.parse_question(json.dumps(record(**change)), golden_toy, YEAR)


# ------------------------------------------------------------------------------------------------ the file


def test_a_good_file_loads_and_skips_blank_lines(tmp_path: Path, golden_toy: Registry) -> None:
    path = write(tmp_path, record())
    path.write_text(path.read_text() + "\n")
    [q] = golden.load_questions(path, golden_toy, YEAR)
    assert (q.id, q.column, q.check, q.decimals) == ("g-leg-mi-2023", "value", cell(), None)


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        (record(extra=1), "unknown key extra"),
        ({k: v for k, v in record().items() if k != "year"}, "missing key year"),
        (record(question=" "), "question must be text"),
        (record(source_id="nope", args={}), "not in the catalog"),
        (record(source_id="toy_listed", args={}), "restricted licence"),
        (record(publisher_page="http://www.cdc.gov/toy"), "publisher_page must be an https"),
        (record(check=cell(url="https://example.org/x")), "check: the host of"),
        (record(check={"ratio": [cell(), cell()]}), "needs expect.decimals"),
        (record(year=YEAR), "not closed"),
        (record(year="2023"), "whole number"),
        (record(args=[]), "args must be an object"),
        (record(args={"pin": "x"}), "page or pin"),
        (record(args={"source_id": "toy_listed"}), "differs from source_id"),
        (record(expect=[]), "expect must be an object"),
        (expecting(tolerance=1), "expect: unknown key tolerance"),
        (expecting(match={}), "at least one column"),
        (expecting(value=310), "expect: unknown key value"),
        (expecting(decimals=-1), "from 0 to 10"),
        ([record()], "not a JSON object"),
    ],
)
def test_a_wrong_question_is_refused(tmp_path: Path, golden_toy: Registry, bad: Any, why: str) -> None:
    with pytest.raises(golden.GoldenError, match=why):
        golden.load_questions(write(tmp_path, bad), golden_toy, YEAR)


@pytest.mark.parametrize(
    ("text", "why"),
    [("", "holds no questions"), ("{\n", "Line 1 of questions.jsonl: not JSON")],
)
def test_an_empty_or_broken_file_is_refused(
    tmp_path: Path, golden_toy: Registry, text: str, why: str
) -> None:
    (tmp_path / "questions.jsonl").write_text(text)
    with pytest.raises(golden.GoldenError, match=why):
        golden.load_questions(tmp_path / "questions.jsonl", golden_toy, YEAR)


def test_a_repeated_id_is_refused(tmp_path: Path, golden_toy: Registry) -> None:
    with pytest.raises(golden.GoldenError, match="is repeated"):
        golden.load_questions(write(tmp_path, record(), record()), golden_toy, YEAR)


def test_the_latest_stored_figure_of_an_id_wins(tmp_path: Path) -> None:
    path = tmp_path / "figures.ndjson"
    path.write_text(json.dumps(figure(value=1)) + "\n\n" + json.dumps(figure()))
    assert golden.load_figures(path)["g-leg-mi-2023"]["value"] == 310
    golden.append_figures(path, [figure(value=2)])
    golden.append_figures(path, [])
    assert golden.load_figures(path)["g-leg-mi-2023"]["value"] == 2
    assert len(path.read_text().splitlines()) == 4


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("{", "not JSON"),
        ("[1]", "not a JSON object"),
        (json.dumps({"id": "x"}), "missing key"),
        (json.dumps(figure(value="n/a")), "value must be a number"),
    ],
)
def test_a_damaged_figures_file_checks_nothing(tmp_path: Path, line: str, why: str) -> None:
    (tmp_path / "figures.ndjson").write_text(line)
    with pytest.raises(golden.GoldenError, match=f"Line 1 of the figures file: .*{why}"):
        golden.load_figures(tmp_path / "figures.ndjson")


@pytest.mark.parametrize(
    ("options", "why"),
    [
        ({"release": "main"}, "must be written release-"),
        ({"mode": "record"}, "record needs --release"),
        ({"figures": None}, "No figures file was given"),
        ({}, "No figures are stored yet"),
    ],
)
def test_a_wrong_start_checks_nothing(
    tmp_path: Path,
    golden_toy: Registry,
    capsys: pytest.CaptureFixture[str],
    options: dict[str, Any],
    why: str,
) -> None:
    given = {"questions": write(tmp_path, record()), "figures": tmp_path / "figures.ndjson"} | options
    assert golden.run(golden.Options(**given), registry=golden_toy, env={}) == 2
    out = capsys.readouterr().out
    assert "Nothing was checked." in out and why in out


def test_a_missing_file_says_so_and_checks_nothing(
    tmp_path: Path, golden_toy: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    step = tmp_path / "step.md"
    options = golden.Options(questions=tmp_path / "none.jsonl", figures=tmp_path / "figures.ndjson")
    code = golden.run(options, registry=golden_toy, env={"GITHUB_STEP_SUMMARY": str(step)})
    out = capsys.readouterr().out
    assert code == 2 and "Nothing was checked. There is no golden question file" in out
    assert step.read_text() == out


# ------------------------------------------------------------------------------------------------ comparing

COLUMNS = ["source_id", "year", "value"]


def rows(*values: Any, source: str = "toy_cases") -> list[dict[str, Any]]:
    return [{"source_id": source, "year": 2023, "value": v} for v in values]


@pytest.mark.parametrize(
    ("got", "expected", "decimals", "status", "shown"),
    [
        (310, "310", None, "same", "310"),
        (310.0, "310", None, "same", "310.0"),
        ("310", "310", None, "same", "310"),
        (311, "310", None, "changed", "311"),
        (310.0001, "310", None, "changed", "310.0001"),
        (3.0449, "3.04", 2, "same", "3.04"),
        (3.045, "3.04", 2, "changed", "3.05"),
        (None, "310", None, "changed", "no number"),
        ("Suppressed", "310", None, "changed", "no number (Suppressed)"),
    ],
)
def test_figures_are_compared_exactly_or_at_the_stated_places(
    golden_toy: Registry, got: Any, expected: str, decimals: int | None, status: str, shown: str
) -> None:
    expect = {"match": {"year": 2023}, "column": "value"} | (
        {} if decimals is None else {"decimals": decimals}
    )
    outcome = golden.judge(question(golden_toy, expect=expect), got, Decimal(expected))
    assert (outcome.status, outcome.got) == (status, shown)


@pytest.mark.parametrize(
    ("columns", "found", "why"),
    [
        (COLUMNS, [], "0 rows match"),
        (COLUMNS, rows(310, 310), "2 rows match"),
        (COLUMNS, rows(310, source="toy_listed"), "0 rows match"),
        (["year"], [], "no column value"),
    ],
)
def test_no_row_or_several_is_not_a_changed_figure(
    golden_toy: Registry, columns: list[str], found: list[dict[str, Any]], why: str
) -> None:
    q = question(golden_toy, expect={"match": {"year": "2023"}, "column": "value"})
    with pytest.raises(golden.Unchecked, match=why):
        golden.cell(q, columns, found)


# ------------------------------------------------------------------------------------------------ asking

FROM_HUB = f"Data from: the open data hub, release {RELEASE} (x)."


def answer(doc: Any, *, is_error: bool = False) -> SimpleNamespace:
    text = doc if isinstance(doc, str) else json.dumps(doc)
    return SimpleNamespace(content=[SimpleNamespace(text=text)], is_error=is_error)


def table(*values: Any, **more: Any) -> dict[str, Any]:
    return {"columns": COLUMNS, "rows": [["toy_cases", 2023, v] for v in values], "notes": [], **more}


class Session:
    """A stand-in for the client session: `reply` answers each call, and every call is kept."""

    def __init__(self, reply: Callable[[str, dict[str, Any]], Any], note: str = FROM_HUB) -> None:
        self.reply, self.note = reply, note
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> SimpleNamespace:
        self.calls.append((name, arguments))
        if name == "get_provenance":
            return answer({"columns": [], "rows": [], "notes": [self.note]})
        got = self.reply(name, arguments)
        return got if isinstance(got, SimpleNamespace) else answer(got)


def standing_in(session: Session) -> golden.Connect:
    @asynccontextmanager
    async def connect(errlog: TextIO) -> AsyncIterator[tuple[Any, str, str | None]]:
        yield session, "stand-in", None

    return connect


Ran = Callable[..., tuple[int, str]]


@pytest.fixture
def ran(tmp_path: Path, golden_toy: Registry, capsys: pytest.CaptureFixture[str]) -> Ran:
    """Run the runner over `records` with a stand-in connection; each id has a stored figure unless `stored`."""

    def call(
        connect: golden.Connect,
        *records: Mapping[str, Any],
        stored: list[dict[str, Any]] | None = None,
        **options: Any,
    ) -> tuple[int, str]:
        asked = records or (record(),)
        figures = tmp_path / "figures.ndjson"
        golden.append_figures(
            figures, [figure_of(golden_toy, r) for r in asked] if stored is None else stored
        )
        given = golden.Options(questions=write(tmp_path, *asked), figures=figures, **options)
        code = golden.run(given, registry=golden_toy, env={}, connect=connect,
                          publisher=publisher(golden_toy))  # fmt: skip
        return code, capsys.readouterr().out

    return call


def publisher(golden_toy: Registry, body: bytes = b'[{"year": "2023", "m1": "310"}]') -> Any:
    return golden_publisher.Publisher(golden_toy, lambda url, hosts, seconds: body, sleep=lambda s: None)


def simple(**change: Any) -> dict[str, Any]:
    return record(expect={"match": {"year": 2023}, "column": "value"}, **change)


def test_all_the_same_exits_0_and_names_the_release_and_the_uncovered_sources(ran: Ran) -> None:
    session = Session(lambda name, args: table(310))
    code, out = ran(standing_in(session), simple(), simple(id="again"))
    assert code == 0 and "2 questions: 2 same, 0 changed, 0 could not be checked, 0 not recorded yet." in out
    assert f"Public hub release read: {RELEASE}." in out
    assert "- Public (0): none\n- Restricted (1): `toy_listed`\n- Private (0): none" in out
    assert session.calls[0][1]["fmt"] == "json"
    assert [c[0] for c in session.calls].count("get_provenance") == 1


def test_a_changed_figure_exits_1_with_both_figures_and_the_publishers_page(ran: Ran) -> None:
    def reply(name: str, args: dict[str, Any]) -> Any:
        return table(311) if args["year_start"] == 2023 else table()

    second = simple(id="no-row", args=record()["args"] | {"year_start": 2022})
    code, out = ran(standing_in(Session(reply)), simple(), second)
    assert code == 1 and "0 same, 1 changed, 1 could not be checked" in out
    assert "Source `toy_cases`. Was 310, now 311." in out and f"[Publisher's page](<{PAGE}>)" in out
    assert "- **no-row**" in out and "0 rows match" in out


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (answer("No such argument.", is_error=True), "the tool gave an error: No such argument."),
        (answer("plain words"), "the answer is not a table"),
        ({"message": "No loaded source reports it.", "refused": "x"}, "no table came back: No loaded"),
        ([1], "no table came back"),
        ({"columns": COLUMNS, "rows": [["short"]]}, "the call failed (ValueError)"),
    ],
)
def test_a_question_that_errors_is_reported_and_exits_2(reply: Any, why: str, ran: Ran) -> None:
    def replies(name: str, args: dict[str, Any]) -> Any:
        return reply if args["year_start"] == 2023 else table(310)

    fine = simple(id="fine", args=record()["args"] | {"year_start": 2022})
    code, out = ran(standing_in(Session(replies)), simple(), fine)
    assert code == 2 and "1 same, 0 changed, 1 could not be checked" in out and why in out


def test_a_tool_that_times_out_is_that_questions_alone(ran: Ran) -> None:
    def reply(name: str, args: dict[str, Any]) -> Any:
        raise TimeoutError

    code, out = ran(standing_in(Session(reply)), simple())
    assert code == 2 and "did not answer in time" in out


def test_an_answer_not_read_from_the_hub_is_not_counted_as_checked(ran: Ran) -> None:
    session = Session(lambda name, args: table(310), note="Data from: a copy on this computer.")
    code, out = ran(standing_in(session), simple())
    assert code == 2 and "does not say this source was read from a public hub release" in out
    assert "Public hub release read: none." in out


def test_a_server_that_does_not_start_leaves_every_question_unchecked(ran: Ran) -> None:
    def broken(errlog: TextIO) -> Any:
        raise OSError("no server")

    code, out = ran(broken, simple(), simple(id="b"))
    assert code == 2 and "2 could not be checked" in out and "did not start or stopped (OSError)" in out


def test_a_paged_answer_is_read_to_its_last_page(ran: Ran) -> None:
    def reply(name: str, args: dict[str, Any]) -> Any:
        page = args.get("page", 1)
        info = {"page": page, "pages": 2, "pin": "p"}
        return table(*([] if page == 1 else [310]), page=info)

    session = Session(reply)
    code, _ = ran(standing_in(session), simple())
    assert code == 0 and session.calls[1][1]["page"] == 2 and session.calls[1][1]["pin"] == "p"


def test_a_question_with_no_stored_figure_is_not_counted_as_right(ran: Ran, golden_toy: Registry) -> None:
    session = Session(lambda name, args: table(310))
    asked = [simple(), simple(id="reworded", question="The same, in other words?"), simple(id="new")]
    # Recorded before the call, the match or the check changed: another figure, never a "changed" one.
    changes: list[dict[str, Any]] = [
        {"args": record()["args"] | {"locations": ["Ohio"]}},
        {"expect": simple()["expect"] | {"decimals": 2}},
        {"check": cell(column="m2")},
    ]
    earlier = [simple(id=f"was-{n}") for n in range(3)]
    asked += [rec | change for rec, change in zip(earlier, changes, strict=True)]
    reworded = figure_of(golden_toy, simple(id="reworded"))
    stored = [
        figure_of(golden_toy, asked[0]),
        reworded,
        *(figure_of(golden_toy, r, value=1) for r in earlier),
    ]
    code, out = ran(standing_in(session), *asked, stored=stored)
    assert code == 2 and "2 same, 0 changed, 0 could not be checked, 4 not recorded yet" in out
    assert "## Not recorded yet" in out and "- **new**" in out and "- **was-0**" in out


def test_record_stores_only_the_figures_equal_to_the_publishers(tmp_path: Path, ran: Ran) -> None:
    def reply(name: str, args: dict[str, Any]) -> Any:
        return table(310 if args["year_start"] == 2023 else 999) if args["year_start"] != 2021 else table()

    asked = [
        simple(id=i, args=record()["args"] | {"year_start": y})
        for i, y in (("equal", 2023), ("differs", 2022), ("no-row", 2021))
    ]
    unread = simple(id="unread", check=cell(match={"year": "1999"}))
    code, out = ran(standing_in(Session(reply)), *asked, unread,
                    stored=[], mode="record", release=RELEASE)  # fmt: skip
    assert code == 1
    assert "4 questions: 1 equal to the publisher's and recorded, 1 differ" in out
    assert "2 could not be checked" in out and "The publisher's 310, the registry's 999." in out
    assert "0 rows match, not 1. The publisher's: 310." in out
    assert "0 rows of the publisher's file match, not 1. The registry's: 310." in out
    [row] = golden.load_figures(tmp_path / "figures.ndjson").values()
    assert set(row) == golden.FIGURE_KEYS
    assert (row["id"], row["value"], row["release"], row["checked_by"]) == (
        "equal", 310, RELEASE, golden.CHECKED_BY,
    )  # fmt: skip


def test_a_record_run_that_is_cut_short_keeps_what_it_had_checked(
    tmp_path: Path, golden_toy: Registry
) -> None:
    class Cut:
        def __init__(self) -> None:
            self.reads = 0

        def read(self, spec: Any, own: Any) -> Decimal:
            self.reads += 1
            if self.reads == 2:
                raise KeyboardInterrupt
            return Decimal(310)

    answers = [golden.Answer(question(golden_toy, id=i), 310) for i in ("first", "second")]
    options = golden.Options(figures=tmp_path / "figures.ndjson", mode="record", release=RELEASE)
    cut: Any = Cut()
    with pytest.raises(KeyboardInterrupt):
        golden.record(options, answers, golden_toy, cut, datetime.now(UTC))
    assert list(golden.load_figures(tmp_path / "figures.ndjson")) == ["first"]


def test_record_reading_another_release_than_named_stores_nothing(tmp_path: Path, ran: Ran) -> None:
    session = Session(lambda name, args: table(310))
    code, out = ran(standing_in(session), simple(), stored=[],
                    mode="record", release="release-2020-01-01")  # fmt: skip
    assert code == 2 and f"the server read {RELEASE}, not release-2020-01-01." in out
    assert not (tmp_path / "figures.ndjson").exists()


def test_a_fraction_is_stored_as_a_number(golden_toy: Registry) -> None:
    outcome = golden.Outcome(question(golden_toy), "same", expected="12.34")
    assert golden.figure_row(outcome, RELEASE, datetime.now(UTC))["value"] == 12.34


def test_the_server_gets_an_empty_lake_and_nothing_that_changes_what_is_read(tmp_path: Path) -> None:
    env = {"HDR_LAKE": "/mine", "HDR_HUB": "off", "HDR_REGISTRY": "/x", "HDR_SOURCES_OFF": "a",
           "HDR_HTTPS_PROXY": "http://proxy", "HTTPS_PROXY": "http://proxy", "HF_TOKEN": "secret"}  # fmt: skip
    newest = golden.server_environment(env, tmp_path)
    assert newest == {
        "HDR_LAKE": str(tmp_path / "lake"),
        "HDR_CACHE": str(tmp_path / "cache"),
        "HDR_HTTPS_PROXY": "http://proxy",
        "HTTPS_PROXY": "http://proxy",
    }
    named = golden.server_environment(env, tmp_path, RELEASE)
    assert named == newest | {"HDR_HUB": f"hf://datasets/jtouley/health-data-registry@{RELEASE}"}


def test_the_real_server_answers_from_a_hub_release(tmp_path: Path, golden_toy: Registry, ran: Ran) -> None:
    released = tmp_path / "hub-release"
    lake = make_lake(tmp_path / "maint-lake", golden_toy, tmp_path)
    export_public(golden_toy, lake, str(released), run_date=RUN)
    cache = tmp_path / "cache"
    hub = Hub(url=str(released), cache=cache)
    engine = Engine(registry=golden_toy, lake=tmp_path / "empty", hub=hub, cache=cache)

    @asynccontextmanager
    async def transport(params: Any, errlog: TextIO) -> AsyncIterator[tuple[Any, Any]]:
        async with InMemoryTransport(build_server(golden_toy, engine)) as streams:
            yield streams

    def connect(errlog: TextIO) -> Any:
        return drive.stdio_connect(tmp_path, {}, errlog, transport=transport)

    code, out = ran(connect, record())
    assert code == 0, out
    assert f"Public hub release read: {RELEASE}." in out


def test_main_reads_the_questions_it_is_given(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert golden.main(["--questions", str(tmp_path / "none.jsonl"), "--figures", str(tmp_path / "f")]) == 2
    assert "Nothing was checked" in capsys.readouterr().out


def test_the_repositorys_questions_load() -> None:
    asked = golden.load_questions(golden.QUESTIONS, load_registry(), datetime.now(UTC).year)
    assert len(asked) > 40 and len({q.source_id for q in asked}) > 40


# ------------------------------------------------------------------------------------------------ golden.yml

WORKFLOWS = ROOT / ".github" / "workflows"


def load(name: str) -> dict[Any, Any]:
    doc: dict[Any, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return doc


def test_golden_runs_only_after_a_real_release_or_by_hand() -> None:
    wf = load("golden.yml")
    on = wf[True]  # PyYAML reads `on:` as True
    assert set(on) == {"workflow_dispatch", "workflow_run"}
    assert on["workflow_dispatch"]["inputs"]["mode"]["options"] == ["compare", "record"]
    names = [load(f)["name"] for f in ("release.yml", "refresh.yml")]
    assert on["workflow_run"] == {"workflows": names, "types": ["completed"]}
    condition = " ".join(wf["jobs"]["check-ref"]["if"].split())
    for part in (
        "github.event_name == 'workflow_dispatch'",
        "github.event.workflow_run.conclusion == 'success'",
        "startsWith(github.event.workflow_run.head_branch, 'v')",
        "github.event.workflow_run.head_branch == 'main'",
        "github.event.workflow_run.head_repository.full_name == github.repository",
        *(f"github.event.workflow_run.name == '{name}'" for name in names),
    ):
        assert part in condition
    check = wf["jobs"]["check-ref"]["steps"][0]["run"]
    assert '"$GITHUB_REF" != "refs/heads/main"' in check and "record needs a release tag" in check


PUBLISH_STEP = "Publish the release and tag it on the open data hub"


@pytest.mark.parametrize(
    ("pages", "go"),
    [
        ([[("success", PUBLISH_STEP)]], "true"),
        ([[("success", "Check out")], [("success", PUBLISH_STEP)]], "true"),  # past the first 100 jobs
        ([[("skipped", PUBLISH_STEP)]], "false"),
        ([[("failure", PUBLISH_STEP)]], "false"),
        ([[("success", "Check out")]], "false"),
    ],
)
def test_a_refresh_is_compared_only_when_its_publish_step_succeeded(
    tmp_path: Path, pages: list[list[tuple[str, str]]], go: str
) -> None:
    assert PUBLISH_STEP in [s.get("name") for s in load("refresh.yml")["jobs"]["publish"]["steps"]]
    for n in (1, 2, 3):
        steps = [{"name": name, "conclusion": c} for c, name in (pages[n - 1] if n <= len(pages) else [])]
        (tmp_path / f"{n}.json").write_text(json.dumps({"jobs": [{"steps": steps}] if steps else []}))
    gh = tmp_path / "gh"
    gh.write_text(f'#!/bin/sh\ncat "{tmp_path}/${{2##*page=}}.json"\n')
    gh.chmod(0o755)
    [step] = [s for s in load("golden.yml")["jobs"]["check-ref"]["steps"] if s.get("id") == "published"]
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_REPOSITORY": "o/r",
        "RUN_ID": "1",
    }
    (tmp_path / "step.sh").write_text(step["run"], encoding="utf-8")
    subprocess.run(["/bin/bash", "-eo", "pipefail", "step.sh"], cwd=tmp_path, env=env, check=True)
    assert (tmp_path / "out").read_text() == f"go={go}\n"


def test_golden_runs_mains_code_and_gives_the_token_only_to_the_storage_steps() -> None:
    wf = load("golden.yml")
    ref, job = wf["jobs"]["check-ref"], wf["jobs"]["golden"]
    assert wf["permissions"] == {"contents": "read"} and "permissions" not in job
    assert ref["permissions"] == {"actions": "read"} and "environment" not in ref
    assert (job["needs"], job["if"]) == ("check-ref", "needs.check-ref.outputs.go == 'true'")
    assert job["environment"] == "crawl"
    assert job["timeout-minutes"] * 60 >= golden_publisher.BUDGET_S + 600  # the budget ends the reads first
    # On the job, with a group per mode: a compare never replaces a record that waits.
    assert "concurrency" not in wf
    assert job["concurrency"] == {
        "group": "golden-${{ inputs.mode || 'compare' }}",
        "cancel-in-progress": False,
    }
    uses = [s["uses"] for s in job["steps"] if "uses" in s]
    assert all(len(u.split("@")[1]) == 40 for u in uses)
    checkout, uv = (s for s in job["steps"] if "uses" in s)
    assert checkout["with"] == {
        "ref": "${{ github.event.repository.default_branch }}",
        "persist-credentials": False,
    }
    assert uv["with"]["enable-cache"] is False and not any("cache" in u for u in uses)
    assert all("${{" not in s.get("run", "") for s in ref["steps"] + job["steps"])
    holding = [s["name"] for s in job["steps"] if "secrets." in str(s)]
    assert holding == ["Read the stored figures", "Store the recorded figures"]
    for name in holding:
        [step] = [s for s in job["steps"] if s.get("name") == name]
        assert step["run"].index("assert-private") < step["run"].index("uv run --no-sync hf ")
    assert "secrets." not in str(ref) and "secrets." not in str(job["env"])


def test_no_workflow_waits_for_golden() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        if path.name != "golden.yml":
            text = path.read_text(encoding="utf-8")
            assert "golden.yml" not in text and load("golden.yml")["name"] not in text, path.name
