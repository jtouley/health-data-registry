"""eval/routing.py and eval/routing_rank.py: the routing check, on synthetic questions and rankings only.

No question, label or number from the sealed routing set appears here (hard rule 14).
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from eval import routing as r
from eval import routing_rank as rr
from eval.report import SealedSplitError

ROOT = Path(__file__).resolve().parents[1]
S, G = rr.SEARCH, rr.SUGGEST


def label(question: str, *expected: str) -> dict[str, Any]:
    return {"id": r.question_id(question), "question": question, "expected_source_ids": list(expected)}


def labels_file(tmp_path: Path, *recs: dict[str, Any]) -> Path:
    p = tmp_path / "labels.jsonl"
    p.write_text("".join(json.dumps(x) + "\n" for x in recs), encoding="utf-8")
    return p


def run_json(
    rankings: dict[str, dict[str, list[str]]], catalog: list[str], errors: int = 0
) -> dict[str, Any]:
    return {"format": rr.FORMAT, "catalog_ids": catalog, "errors": errors, "rankings": rankings}


def write(tmp_path: Path, name: str, data: dict[str, Any]) -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


CAT = ["alpha", "beta", "gamma", "delta"]
Q1, Q2 = "Synthetic question one about alpha", "Synthetic question two about beta"
L1, L2 = label(Q1, "alpha"), label(Q2, "beta", "gamma")


def both(ranking: list[str]) -> dict[str, list[str]]:
    return {S: list(ranking), G: list(ranking)}


def checkout(tmp_path: Path, name: str, ids: list[str]) -> Path:
    """A synthetic checkout whose catalog/ holds one empty entry per id."""
    root = tmp_path / name
    (root / "catalog").mkdir(parents=True)
    for i in ids:
        (root / "catalog" / f"{i}.yaml").write_text("", encoding="utf-8")
    return root


# --------------------------------------------------------------------------------------------- routing_rank


def test_ranked_ids_keeps_catalog_ids_in_order_once() -> None:
    out = {
        "columns": ["source_id", "title"],
        "rows": [["beta", "x"], ["zzz", "x"], ["alpha", "x"], ["beta", "x"]],
    }
    assert rr.ranked_ids(out, S, CAT) == ["beta", "alpha"]


def test_ranked_ids_for_suggest_drops_the_no_rows() -> None:
    out = {
        "columns": ["source_id", "can_answer"],
        "rows": [["alpha", "yes"], ["beta", "unknown"], ["gamma", "no"], ["delta", "maybe"]],
    }
    assert rr.ranked_ids(out, G, CAT) == ["alpha", "beta"]
    # The same rows read as search_datasets keep every row: only suggest has a verdict column.
    assert rr.ranked_ids(out, S, CAT) == ["alpha", "beta", "gamma", "delta"]


@pytest.mark.parametrize(
    "out",
    [
        "a csv string",
        {"message": "No dataset matched", "refused": "no_dataset_matched"},
        {"columns": ["title"], "rows": [["alpha"]]},
        {"columns": ["source_id"], "rows": "alpha"},
        {"columns": ["source_id", "can_answer"], "rows": [["alpha"], "beta", ["gamma", "yes"]]},
    ],
)
def test_a_refusal_or_a_malformed_reply_is_an_empty_or_partial_ranking(out: object) -> None:
    assert rr.ranked_ids(out, G, CAT) in ([], ["gamma"])


def test_suggest_without_a_verdict_column_counts_nothing() -> None:
    assert rr.ranked_ids({"columns": ["source_id"], "rows": [["alpha"]]}, G, CAT) == []


def test_read_questions_reads_id_and_question_only(tmp_path: Path) -> None:
    p = labels_file(tmp_path, L1, L2)
    assert rr.read_questions(p) == [(L1["id"], Q1), (L2["id"], Q2)]


@pytest.mark.parametrize(
    "body, message",
    [
        ("not json\n", "line 1 of the questions file is not JSON"),
        ('{"id": "a"}\n', "has no id or no question text"),
        ("[1]\n", "has no id or no question text"),
        ("\n", "holds no question"),
        ('{"id": "a", "question": "x"}\n{"id": "a", "question": "y"}\n', "share an id"),
        (json.dumps({"id": "a", "question": "x" * 2001}) + "\n", "longer than"),
    ],
)
def test_read_questions_refuses_without_quoting(tmp_path: Path, body: str, message: str) -> None:
    p = tmp_path / "q.jsonl"
    p.write_text(body, encoding="utf-8")
    with pytest.raises(rr.RankError, match=message) as e:
        rr.read_questions(p)
    assert "x" * 50 not in str(e.value)


def test_read_questions_caps_the_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "MAX_QUESTIONS", 1)
    with pytest.raises(rr.RankError, match="more than 1"):
        rr.read_questions(labels_file(tmp_path, L1, L2))


def test_rank_calls_both_tools_and_counts_errors() -> None:
    def search(q: str) -> object:
        return {"columns": ["source_id"], "rows": [["beta"], ["alpha"]]}

    def suggest(q: str) -> object:
        if "two" in q:
            raise RuntimeError(q)  # the code under test failed; its message must never be kept
        return {"columns": ["source_id", "can_answer"], "rows": [["alpha", "yes"]]}

    got = rr.rank([("a" * 12, Q1), ("b" * 12, Q2)], {S: search, G: suggest}, CAT)
    assert got["errors"] == 1
    assert got["rankings"]["a" * 12] == {S: ["beta", "alpha"], G: ["alpha"]}
    assert got["rankings"]["b" * 12] == {S: ["beta", "alpha"], G: []}
    assert got["catalog_ids"] == sorted(CAT) and got["format"] == rr.FORMAT
    assert Q2 not in json.dumps(got)


def test_rank_main_writes_counts_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def load(root: Path) -> tuple[dict[str, rr.Caller], list[str]]:
        reply = {"columns": ["source_id", "can_answer"], "rows": [["alpha", "yes"]]}
        return {S: lambda q: reply, G: lambda q: reply}, CAT

    out = tmp_path / "rankings.json"
    rc = rr.main(["--root", ".", "--questions", str(labels_file(tmp_path, L1)), "--out", str(out)], load=load)
    assert rc == 0
    assert json.loads(out.read_text())["rankings"][L1["id"]] == {S: ["alpha"], G: ["alpha"]}
    printed = capsys.readouterr().out
    assert printed == "ranked=1 errors=0 catalog=4\n" and Q1 not in printed


def test_rank_main_withholds_an_unexpected_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def load(root: Path) -> tuple[dict[str, rr.Caller], list[str]]:
        raise ValueError(Q1)

    rc = rr.main(
        ["--root", ".", "--questions", str(labels_file(tmp_path, L1)), "--out", str(tmp_path / "o")],
        load=load,
    )
    printed = capsys.readouterr().out
    assert rc == 1 and "ValueError" in printed and Q1 not in printed


def test_rank_main_reports_its_own_refusal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = tmp_path / "q.jsonl"
    p.write_text("nope\n", encoding="utf-8")
    assert rr.main(["--root", ".", "--questions", str(p), "--out", str(tmp_path / "o")]) == 1
    assert "::error::line 1 of the questions file is not JSON" in capsys.readouterr().out


def test_the_real_tools_rank_a_synthetic_question(tmp_path: Path) -> None:
    # The registry's own catalog, a question written for this test: the ranking is a list of catalog ids.
    calls, catalog = rr._calls(ROOT)
    got = rr.rank([("c" * 12, "legionella in Michigan")], calls, catalog)
    assert got["errors"] == 0
    for tool in rr.TOOLS:
        assert set(got["rankings"]["c" * 12][tool]) <= set(catalog)
    assert got["rankings"]["c" * 12][S], "search_datasets finds a dataset for legionella"


# --------------------------------------------------------------------------------------------- labels


def test_question_ids_are_the_sha256_prefix() -> None:
    assert r.question_id("x") == hashlib.sha256(b"x").hexdigest()[:12]


def test_parse_labels_reads_valid_records() -> None:
    got = r.parse_labels(("".join(json.dumps(x) + "\n" for x in (L1, L2))).encode())
    assert [x.expected for x in got] == [frozenset({"alpha"}), frozenset({"beta", "gamma"})]


@pytest.mark.parametrize(
    "rec, message",
    [
        ("nope", "not JSON"),
        ("[1]", "not a JSON object"),
        (json.dumps({"id": "x", "question": " ", "expected_source_ids": ["alpha"]}), "no question text"),
        (json.dumps({"id": "0" * 12, "question": Q1, "expected_source_ids": ["alpha"]}), "its id is not"),
        (json.dumps({"id": r.question_id(Q1), "question": Q1, "expected_source_ids": []}), "non-empty list"),
        (
            json.dumps({"id": r.question_id(Q1), "question": Q1, "expected_source_ids": ["Bad Id"]}),
            "non-empty",
        ),
        (json.dumps({"id": r.question_id(Q1), "question": Q1, "expected_source_ids": "alpha"}), "non-empty"),
    ],
)
def test_parse_labels_refuses_without_quoting(rec: str, message: str) -> None:
    with pytest.raises(r.RoutingError, match=message) as e:
        r.parse_labels((rec + "\n").encode())
    assert Q1 not in str(e.value)


def test_parse_labels_refuses_empty_and_repeated() -> None:
    with pytest.raises(r.RoutingError, match="no question"):
        r.parse_labels(b"\n")
    with pytest.raises(r.RoutingError, match="share a question id"):
        r.parse_labels((json.dumps(L1) + "\n" + json.dumps(L1) + "\n").encode())


def test_load_labels_checks_the_pinned_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = labels_file(tmp_path, L1)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    with pytest.raises(r.RoutingError, match="does not match the pinned dev sha256"):
        r.load_labels(p, "dev")
    # No hash given on the command line stands in for DEV's pin, so a sealed file can't be printed as DEV.
    with pytest.raises(r.RoutingError, match="DEV_SHA256 in eval/routing.py alone"):
        r.load_labels(p, "dev", sha)
    monkeypatch.setattr(r, "DEV_SHA256", sha)
    assert [x.id for x in r.load_labels(p, "dev")] == [L1["id"]]
    assert [x.id for x in r.load_labels(p, "dev", sha)] == [L1["id"]]


def test_the_dev_set_matches_its_pin_and_the_catalog() -> None:
    labels = r.load_labels(r.DEV_LABELS, "dev")
    assert len(labels) == 60
    from health_data_registry.registry import load_registry

    assert r.unknown_expected(labels, [ds.id for ds in load_registry(ROOT)]) == 0


def test_a_sealed_split_needs_a_registered_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = labels_file(tmp_path, L1)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    monkeypatch.setattr(r, "SEALED", None)
    with pytest.raises(r.RoutingError, match="not registered"):
        r.load_labels(p, "sealed", sha)
    monkeypatch.setattr(r, "SEALED", r.SealedSet("routing/x.age", "c" * 64, sha))
    assert len(r.load_labels(p, "sealed")) == 1
    assert len(r.load_labels(p, "sealed", sha)) == 1
    with pytest.raises(r.RoutingError, match="not registered"):
        r.load_labels(p, "sealed", "d" * 64)  # a dispatch can't point the run at labels nobody registered


def test_write_questions_is_private_and_label_free(tmp_path: Path) -> None:
    out = tmp_path / "q.jsonl"
    assert r.write_questions(r.parse_labels((json.dumps(L2) + "\n").encode()), out) == 1
    assert json.loads(out.read_text()) == {"id": L2["id"], "question": Q2}
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        r.write_questions([], out)


def test_unknown_expected_counts_labels_outside_the_catalog() -> None:
    labels = r.parse_labels((json.dumps(L1) + "\n" + json.dumps(label(Q2, "omega")) + "\n").encode())
    assert r.unknown_expected(labels, CAT) == 1


# --------------------------------------------------------------------------------------------- runs


def test_parse_run_reads_a_valid_run() -> None:
    run = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT, 2)).encode())
    assert run.errors == 2 and run.catalog == frozenset(CAT) and run.rankings[L1["id"]][S] == ("alpha",)


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        json.dumps([1]).encode(),
        json.dumps({**run_json({}, CAT), "format": 99}).encode(),
        json.dumps({**run_json({}, CAT), "catalog_ids": ["Bad Id"]}).encode(),
        json.dumps({**run_json({}, CAT), "errors": -1}).encode(),
        json.dumps({**run_json({}, CAT), "errors": True}).encode(),
        json.dumps({**run_json({}, CAT), "rankings": []}).encode(),
        json.dumps(run_json({"not-an-id": both([])}, CAT)).encode(),
        json.dumps(run_json({"a" * 12: {S: []}}, CAT)).encode(),
        json.dumps(run_json({"a" * 12: both(["omega"])}, CAT)).encode(),
        json.dumps(run_json({"a" * 12: both(["alpha", "alpha"])}, CAT)).encode(),
        json.dumps(run_json({"a" * 12: {S: "alpha", G: []}}, CAT)).encode(),
    ],
)
def test_parse_run_refuses_a_malformed_run(data: bytes) -> None:
    with pytest.raises(r.RoutingError):
        r.parse_run(data)


def test_read_run_refuses_a_large_file_or_a_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = write(tmp_path, "run.json", run_json({}, CAT))
    assert r.read_run(p).catalog == frozenset(CAT)
    link = tmp_path / "link.json"
    link.symlink_to(p)
    with pytest.raises(r.RoutingError, match="link"):
        r.read_run(link)
    with pytest.raises(r.RoutingError, match="missing"):
        r.read_run(tmp_path / "absent.json")
    monkeypatch.setattr(r, "MAX_RUN_BYTES", 5)
    with pytest.raises(r.RoutingError, match="larger"):
        r.read_run(p)
    with pytest.raises(r.RoutingError, match="larger"):
        r.parse_run(b"x" * 6)


def test_read_run_refuses_a_pipe_without_waiting_for_it(tmp_path: Path) -> None:
    fifo = tmp_path / "rankings.json"
    os.mkfifo(fifo)  # code under test could leave this in place of the file; reading it would block forever
    with pytest.raises(r.RoutingError, match="not a regular file"):
        r.read_run(fifo)
    folder = tmp_path / "folder.json"
    folder.mkdir()
    with pytest.raises(r.RoutingError, match="not a regular file"):
        r.read_run(folder)


@pytest.mark.parametrize("errors", [3, 10**4000])
def test_parse_run_refuses_more_errors_than_tool_calls(errors: int) -> None:
    # One ranking is two tool calls: a larger count could only carry something the code under test chose.
    data = json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT, errors)).encode()
    with pytest.raises(r.RoutingError, match="count of its tool calls"):
        r.parse_run(data)


def test_catalog_of_reads_the_entry_file_names(tmp_path: Path) -> None:
    root = checkout(tmp_path, "c", CAT)
    (root / "catalog" / "notes.txt").write_text("", encoding="utf-8")
    assert r.catalog_of(root) == frozenset(CAT)
    with pytest.raises(r.RoutingError, match="no catalog"):
        r.catalog_of(tmp_path / "missing")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "catalog").symlink_to(root / "catalog")
    with pytest.raises(r.RoutingError, match="no catalog"):
        r.catalog_of(linked)


@pytest.mark.parametrize("ids", [[], CAT[:-1], [*CAT, "epsilon"]])
def test_check_catalog_voids_a_run_whose_reported_catalog_differs(ids: list[str]) -> None:
    run = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT)).encode())
    r.check_catalog(run, frozenset(CAT), "the change")
    with pytest.raises(r.RoutingError, match="the change's ranker reported a catalog"):
        r.check_catalog(run, frozenset(ids), "the change")


# --------------------------------------------------------------------------------------------- scoring


def test_score_recall_hit_and_mrr() -> None:
    gold = frozenset({"beta", "gamma"})
    assert r.score(["alpha", "beta", "x", "y", "z", "gamma"], gold) == r.Metrics(0.5, 0.0, 0.5)
    assert r.score(["gamma", "beta"], gold) == r.Metrics(1.0, 1.0, 1.0)
    assert r.score([], gold) == r.Metrics(0.0, 0.0, 0.0)
    assert r.score(["alpha", "beta"], gold, k=1) == r.Metrics(0.0, 0.0, 0.5)


@pytest.mark.parametrize(
    "before, after, want",
    [
        (r.Metrics(1, 1, 1), r.Metrics(1, 1, 1), "same"),
        (r.Metrics(1, 1, 1), r.Metrics(1, 1, 0.5), "worse"),
        (r.Metrics(0.5, 0, 0.5), r.Metrics(1, 0, 0.5), "better"),
        (r.Metrics(0.5, 0, 0.5), r.Metrics(1, 0, 0.25), "worse"),  # any fall is worse, whatever else rose
        (r.Metrics(0.5, 0, 0.5), r.Metrics(0.5 - 1e-12, 0, 0.5), "same"),  # within 1e-9
    ],
)
def test_verdict(before: r.Metrics, after: r.Metrics, want: str) -> None:
    assert r.verdict(before, after) == want


def labels_of(*recs: dict[str, Any]) -> list[r.Label]:
    return r.parse_labels(("".join(json.dumps(x) + "\n" for x in recs)).encode())


def test_compare_counts_worse_same_better_per_tool() -> None:
    base = r.parse_run(
        json.dumps(run_json({L1["id"]: both(["alpha"]), L2["id"]: both(["alpha", "beta"])}, CAT)).encode()
    )
    head = r.parse_run(
        json.dumps(
            run_json(
                {
                    L1["id"]: {S: ["beta", "alpha"], G: ["alpha"]},
                    L2["id"]: {S: ["beta"], G: ["alpha", "beta"]},
                },
                CAT,
            )
        ).encode()
    )
    c = r.compare(labels_of(L1, L2), base, head)
    assert c.tools[S].counts == {"worse": 1, "same": 0, "better": 1}
    assert c.tools[G].counts == {"worse": 0, "same": 2, "better": 0}
    assert c.worse == 1 and not c.passed and c.scored == 2 and c.stale == 0


def test_compare_passes_when_nothing_got_worse_and_nothing_raised() -> None:
    run = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT)).encode())
    assert r.compare(labels_of(L1), run, run).passed
    raised = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT, errors=1)).encode())
    assert not r.compare(labels_of(L1), run, raised).passed  # the change's code raised
    assert r.compare(labels_of(L1), raised, run).passed  # main's code raised: not the change's fault


def test_a_label_whose_dataset_left_the_catalog_is_stale_not_worse() -> None:
    base = r.parse_run(
        json.dumps(run_json({L1["id"]: both(["alpha"]), L2["id"]: both(["beta"])}, CAT)).encode()
    )
    head = r.parse_run(
        json.dumps(run_json({L1["id"]: both([]), L2["id"]: both(["beta"])}, ["beta", "gamma"])).encode()
    )
    c = r.compare(labels_of(L1, L2), base, head)
    assert c.stale == 1 and c.scored == 1 and c.passed


def test_a_run_that_scores_no_question_fails() -> None:
    # Every expected dataset gone from the change's catalog: nothing is compared, and nothing scored is no pass.
    base = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT)).encode())
    head = r.parse_run(json.dumps(run_json({L1["id"]: both([])}, [])).encode())
    c = r.compare(labels_of(L1), base, head)
    assert c.stale == 1 and c.scored == 0 and c.worse == 0 and not c.passed
    assert "No question could be scored" in r.summary_md(c, "sealed")


def test_a_new_dataset_ranked_above_the_expected_one_is_displaced_not_worse() -> None:
    base = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT)).encode())
    head = r.parse_run(
        json.dumps(run_json({L1["id"]: both(["epsilon", "alpha"])}, [*CAT, "epsilon"])).encode()
    )
    c = r.compare(labels_of(L1), base, head)
    assert c.passed and c.tools[S].displaced == 1 and c.tools[S].counts["same"] == 1
    # A new dataset ranked below the expected one displaces nothing.
    below = r.parse_run(
        json.dumps(run_json({L1["id"]: both(["alpha", "epsilon"])}, [*CAT, "epsilon"])).encode()
    )
    assert r.compare(labels_of(L1), base, below).tools[S].displaced == 0


def test_compare_refuses_an_incomplete_run() -> None:
    base = r.parse_run(json.dumps(run_json({}, CAT)).encode())
    with pytest.raises(r.RoutingError, match="incomplete"):
        r.compare(labels_of(L1), base, base)
    # A question the labels don't hold is refused too, so the rankings file can't grow past the labels.
    extra = r.parse_run(json.dumps(run_json({L1["id"]: both([]), "a" * 12: both([])}, CAT)).encode())
    one = r.parse_run(json.dumps(run_json({L1["id"]: both([])}, CAT)).encode())
    with pytest.raises(r.RoutingError, match="incomplete"):
        r.compare(labels_of(L1), one, extra)


# --------------------------------------------------------------------------------------------- output


def comparison(worse: bool) -> tuple[r.Comparison, list[r.Label]]:
    base = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT)).encode())
    head = r.parse_run(json.dumps(run_json({L1["id"]: both(["beta"] if worse else ["alpha"])}, CAT)).encode())
    labels = labels_of(L1)
    return r.compare(labels, base, head), labels


def test_the_summary_holds_counts_and_means_never_a_question_or_id() -> None:
    c, _ = comparison(worse=True)
    text = r.summary_md(c, "sealed")
    assert "FAIL" in text and "| search_datasets | 1 | 0 | 0 | 0 | 1.000 → 0.000" in text
    assert Q1 not in text and L1["id"] not in text and "alpha" not in text
    assert "Tool calls that raised: main none, this change none." in text
    assert "PASS" in r.summary_md(comparison(worse=False)[0], "sealed")


def test_per_question_rows_are_for_dev_only() -> None:
    c, labels = comparison(worse=True)
    rows = r.per_question_md(c, "dev", labels)
    assert Q1 in rows and L1["id"] in rows and "| worse |" in rows
    for split in ("sealed", "SEALED", "test", ""):
        with pytest.raises(SealedSplitError):
            r.per_question_md(c, split, labels)


def test_the_sealed_summary_says_only_none_or_some_for_errors() -> None:
    run = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT)).encode())
    raised = r.parse_run(json.dumps(run_json({L1["id"]: both(["alpha"])}, CAT, errors=2)).encode())
    c = r.compare(labels_of(L1), run, raised)
    assert "Tool calls that raised: main none, this change some." in r.summary_md(c, "sealed")
    assert "Tool calls that raised: main 0, this change 2." in r.summary_md(c, "dev")


# --------------------------------------------------------------------------------------------- CLI


def runs(tmp_path: Path, worse: bool) -> tuple[Path, Path]:
    base = write(tmp_path, "base.json", run_json({L1["id"]: both(["alpha"])}, CAT))
    head = write(tmp_path, "head.json", run_json({L1["id"]: both(["beta"] if worse else ["alpha"])}, CAT))
    return base, head


def roots(tmp_path: Path) -> list[str]:
    """The --base-root and --head-root arguments: two synthetic checkouts holding CAT."""
    return [
        "--base-root",
        str(checkout(tmp_path, "base-root", CAT)),
        "--head-root",
        str(checkout(tmp_path, "head-root", CAT)),
    ]


def test_cli_compare_dev_prints_rows_and_exits_by_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    p = labels_file(tmp_path, L1)
    monkeypatch.setattr(r, "DEV_SHA256", hashlib.sha256(p.read_bytes()).hexdigest())
    base, head = runs(tmp_path, worse=True)
    out = tmp_path / "report.md"
    args = ["compare", "--labels", str(p), "--split", "dev", "--base", str(base), "--head", str(head)]
    assert r.main([*args, *roots(tmp_path), "--questions", "--out", str(out)]) == 1
    assert Q1 in capsys.readouterr().out and Q1 in out.read_text()
    (tmp_path / "ok").mkdir()
    base, head = runs(tmp_path / "ok", worse=False)
    args = ["compare", "--labels", str(p), "--split", "dev", "--base", str(base), "--head", str(head)]
    assert r.main([*args, *roots(tmp_path / "ok")]) == 0


def test_cli_compare_fails_when_the_change_reports_a_catalog_its_checkout_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The change's ranker says its catalog is empty, so every question would be stale and nothing scored.
    p = labels_file(tmp_path, L1)
    monkeypatch.setattr(r, "DEV_SHA256", hashlib.sha256(p.read_bytes()).hexdigest())
    base = write(tmp_path, "base.json", run_json({L1["id"]: both(["alpha"])}, CAT))
    head = write(tmp_path, "head.json", run_json({L1["id"]: both([])}, []))
    args = ["compare", "--labels", str(p), "--split", "dev", "--base", str(base), "--head", str(head)]
    assert r.main([*args, *roots(tmp_path)]) == 2
    assert "the change's ranker reported a catalog" in capsys.readouterr().out


def test_cli_compare_sealed_refuses_rows_before_reading(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nothing-here"
    args = [
        "compare",
        "--labels",
        str(missing),
        "--split",
        "sealed",
        "--base",
        str(missing),
        "--head",
        str(missing),
        "--base-root",
        str(missing),
        "--head-root",
        str(missing),
    ]
    assert r.main([*args, "--questions"]) == 2
    assert "DEV split only" in capsys.readouterr().err


def test_cli_compare_sealed_prints_aggregates_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    p = labels_file(tmp_path, L1)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    monkeypatch.setattr(r, "SEALED", r.SealedSet("routing/x.age", "c" * 64, sha))
    base, head = runs(tmp_path, worse=True)
    args = ["compare", "--labels", str(p), "--split", "sealed", "--base", str(base), "--head", str(head)]
    rc = r.main([*args, *roots(tmp_path)])
    printed = capsys.readouterr().out
    assert rc == 1 and "FAIL" in printed and Q1 not in printed and L1["id"] not in printed


@pytest.mark.parametrize("split", ["test", "Dev ", ""])
def test_cli_refuses_an_unknown_split(tmp_path: Path, split: str, capsys: pytest.CaptureFixture[str]) -> None:
    p = labels_file(tmp_path, L1)
    args = ["compare", "--labels", str(p), "--split", split, "--base", str(p), "--head", str(p)]
    rc = r.main([*args, *roots(tmp_path)])
    assert rc == 2 and "the split must be dev or sealed" in capsys.readouterr().out


def test_cli_withholds_an_unexpected_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise ValueError(Q1)

    monkeypatch.setattr(r, "load_labels", boom)
    p = labels_file(tmp_path, L1)
    args = ["compare", "--labels", str(p), "--split", "dev", "--base", str(p), "--head", str(p)]
    assert r.main([*args, *roots(tmp_path)]) == 2
    printed = capsys.readouterr().out
    assert "ValueError" in printed and Q1 not in printed


def test_cli_sealed_reports_registration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(r, "SEALED", None)
    assert r.main(["sealed"]) == 0
    assert capsys.readouterr().out == "registered=false\n"
    monkeypatch.setattr(r, "SEALED", r.SealedSet("routing/x.age", "c" * 64, "d" * 64))
    assert r.main(["sealed"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "registered=true",
        "path=routing/x.age",
        f"ciphertext_sha256={'c' * 64}",
        f"plaintext_sha256={'d' * 64}",
    ]


def test_cli_questions_and_check_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    p = labels_file(tmp_path, L1, label(Q2, "omega_not_catalogued"))
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    monkeypatch.setattr(r, "SEALED", r.SealedSet("routing/x.age", "c" * 64, sha))
    out = tmp_path / "q.jsonl"
    assert r.main(["questions", "--labels", str(p), "--out", str(out), "--expect-sha", sha]) == 0
    assert capsys.readouterr().out == "questions=2\n"
    assert len(out.read_text().splitlines()) == 2
    assert r.main(["check-labels", "--labels", str(r.DEV_LABELS)]) == 0
    assert capsys.readouterr().out == "labels=60 expecting_a_dataset_not_in_the_catalog=0\n"
    assert r.main(["check-labels", "--labels", str(p)]) == 1
    assert capsys.readouterr().out == "labels=2 expecting_a_dataset_not_in_the_catalog=2\n"
