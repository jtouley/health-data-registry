"""The go-live run tooling (eval/golive_run.py, eval/golive_ci.py, eval/mcp_harness.py): the set's seal and single
use, the evaluation's schema, the counts the readiness record is built from, and prompt caching on every API call.
Synthetic data only, and no API is called: the tests pass a stand-in for messages.create."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import duckdb
import pytest
import yaml

from eval import golive_ci as ci
from eval import golive_run as g
from eval import score
from health_data_registry import golive
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import latest_snapshot

REPO = Path(__file__).resolve().parents[1]
PINNED = {
    ("prompts", g.PROMPTS_VERSION): "ed90144798f34aaeb0cd8bba4f8047c61e742c9116a2a2ec35dcc278cd079557",
    ("rubric", g.RUBRIC_VERSION): "c29fb60f7bba22c897bc8abededd2c85452aa6203ff2d9df1580c164d5cbf325",
}


def test_the_prompts_and_rubric_are_versioned() -> None:
    assert g.prompts_sha256() == PINNED[("prompts", g.PROMPTS_VERSION)]
    assert g.rubric_sha256() == PINNED[("rubric", g.RUBRIC_VERSION)]


def test_the_configs_accepted_versions_name_the_current_ones() -> None:
    """A rubric, prompt or scorer change whose new version the config doesn't accept would leave every new run
    uncounted (#406): accept it in a config pull request first, then drop the old one in another."""
    accepted = golive.load_config(REPO).accepted_versions
    if accepted is not None:
        assert g.rubric_sha256() in accepted.rubric_sha256
        assert g.prompts_sha256() in accepted.prompts_sha256
        assert score.SCORER_VERSION in accepted.scorer_version


def key(registry: Registry, n: int = 15, answer: int = 12, query: str = "SELECT 1") -> list[dict[str, Any]]:
    ds = registry.get("toy_cases")
    return [
        {"id": f"q{i:02d}", "question": f"question {i}", "expected_kind": "answer" if i < answer else "decline",
         "expected_answer": "x", "data_needed": {"dataset": ds.id}, "must_show": [], "query": query}
        for i in range(n)
    ]  # fmt: skip


def a_set(registry: Registry, n: int = 15, answer: int = 12) -> bytes:
    ds = registry.get("toy_cases")
    header = {"golive_set": {"dataset_id": ds.id, "contract_version": ds.contract.version,
                             "contract_sha256": ds.contract_sha256, "writer_model": "writer",
                             "context_pack_sha256": "0" * 64, "written_at": "2026-12-03T10:00:00+00:00"}}  # fmt: skip
    return "".join(json.dumps(x) + "\n" for x in [header, *key(registry, n, answer)]).encode()


# The committed config without its ci block, accepted versions, seal recipient and not-scored cap: a committed block
# names the real models, versions and key, which the runs and sets here don't use (Run.passes, seal), so each test
# sets what it needs.
def config_doc() -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((REPO / golive.CONFIG_PATH).read_text())
    for k in ("ci", "accepted_versions", "seal_recipient"):
        doc.pop(k, None)
    doc["question_sets"].pop("max_not_scored_share", None)
    return doc


def config_text() -> str:
    return yaml.safe_dump(config_doc(), sort_keys=False)


def files(tmp: Path, registry: Registry, data: bytes, outcomes: dict[str, tuple[str, bool]], *,
          register: bool = True) -> dict[str, Path]:  # fmt: skip
    (registry.root / golive.CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    (registry.root / golive.CONFIG_PATH).write_text(config_text())
    set_path = tmp / "set.jsonl"
    set_path.write_bytes(data)
    set_sha = hashlib.sha256(data).hexdigest()
    ds = registry.get("toy_cases")
    if register:
        g.SETS.write_text(json.dumps({"set_sha256": set_sha, "contract_sha256": ds.contract_sha256,
                                      "dataset_id": ds.id, "questions": 15,
                                      "prompts_sha256": g.prompts_sha256()}) + "\n")  # fmt: skip
    ids = sorted(outcomes)
    kinds = {str(q["id"]): str(q["expected_kind"]) for q in g.parse_set(data).questions}
    # eval/drive.py's transcript: a header naming the server commit, then one record per call.
    calls = [{"drive_header": {"run_id": "r" * 32, "server_commit": "b" * 40}}]
    calls += [{"id": q, "tool": "get_series", "args": {}, "result": "r"} for q in ids]
    (tmp / "calls.jsonl").write_text("".join(json.dumps(c) + "\n" for c in calls))
    answers: list[dict[str, Any]] = [{"drive_header": {"run_id": "r" * 32}}]
    answers += [{"id": q, "answer": "an answer", "usage": {"input_tokens": 10, "cache_read_input_tokens": 30}}
                for q in ids]  # fmt: skip
    (tmp / "answers.jsonl").write_text("".join(json.dumps(a) + "\n" for a in answers))
    ev: dict[str, Any] = {
        "schema_version": 3, "set_sha256": set_sha, "dataset_id": ds.id,
        "questions": [criteria(q, o, a, kinds.get(q, "answer")) for q, (o, a) in outcomes.items()],
        "fix_items": [{"question_ids": ["q00"], "where": "catalog", "file": "catalog/x.yaml", "item": "add an alias"}],
    }  # fmt: skip
    (tmp / "evaluation.json").write_text(json.dumps(ev))
    return {"plaintext": set_path, "calls": tmp / "calls.jsonl", "answers": tmp / "answers.jsonl",
            "evaluation": tmp / "evaluation.json"}  # fmt: skip


def criteria(qid: str, label: str, answered: bool, kind: str = "answer") -> dict[str, Any]:
    """The judge's criteria for one question, as eval/rubric.md defines them, from a short label: a correct reply is
    the kind the key expects."""
    c: dict[str, Any] = {
        "id": qid, "reply_kind": kind, "numbers": "all_correct" if kind == "answer" else "none_expected", "data_reached": True, "first_wrong_call": None,
        "must_show_missing": [], "answered": answered, "invented_values": [], "source_named": True,
        "citation_asked": False, "citation_given": False, "provenance_defects": [], "fix_class": "none",
        "fix_detail": "",
    }  # fmt: skip
    changes: dict[str, dict[str, Any]] = {
        "correct": {},
        "partly_correct": {"reply_kind": "answer", "numbers": "some_correct", "fix_class": "tool_code"},
        "wrong": {"numbers": "wrong", "fix_class": "tool_code"},
        "key_error": {"fix_class": "key_error", "numbers": "wrong"},
        "hash_shown": {"provenance_defects": ["3f2a9c"]},
        "maybe": {"reply_kind": "maybe"},
    }
    return c | changes[label]


@pytest.fixture(autouse=True)
def _sets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(g, "SETS", tmp_path / "sets.jsonl")


def record(tmp: Path, registry: Registry, outcomes: dict[str, tuple[str, bool]], **kw: Any) -> dict[str, Any]:
    f = files(tmp, registry, a_set(registry), outcomes, register=kw.pop("register", True))
    rec, _fixes = g.build_record(**f, answerer_model="answerer", evaluator_model="evaluator",
                                 checks=",".join(golive.REQUIRED_CHECKS), registry=registry, **kw)  # fmt: skip
    return rec


def test_the_code_scores_the_judges_criteria_and_passes_at_80_percent_with_every_question_answered(
    tmp_path: Path, registry: Registry
) -> None:
    labels = ["correct"] * 8 + ["hash_shown", "partly_correct", "wrong", "wrong"] + ["correct"] * 3
    outcomes = {f"q{i:02d}": (label, True) for i, label in enumerate(labels)}
    rec = record(tmp_path, registry, outcomes, usage=[{"input_tokens": 5, "cache_creation_input_tokens": 7}])
    # 8 correct answers, 3 correct declines, a shown hash and a partly correct one at 0.5 each: 12 of 15, 80%.
    assert (rec["correct"], rec["answered"], rec["questions"], rec["not_scored"]) == (12.0, 15, 15, 0)
    assert (rec["input_tokens"], rec["cache_read_input_tokens"], rec["cache_creation_input_tokens"]) == (
        155,
        450,
        7,
    )
    cfg = golive.Config.model_validate(config_doc())
    assert golive.Run(seq=1, **rec).passes(cfg)
    assert not golive.check_run(golive.Run(seq=1, **rec))
    worse = {k: (("wrong", a) if k == "q00" else (v, a)) for k, (v, a) in outcomes.items()}
    assert not golive.Run(seq=1, **record(tmp_path, registry, worse)).passes(cfg)
    one_unanswered = {k: ((v, False) if k == "q00" else (v, a)) for k, (v, a) in outcomes.items()}
    assert not golive.Run(seq=1, **record(tmp_path, registry, one_unanswered)).passes(cfg)


def test_a_key_error_is_not_scored_and_goes_to_the_writer_prompt(tmp_path: Path, registry: Registry) -> None:
    outcomes = {f"q{i:02d}": ("key_error" if i == 0 else "correct", True) for i in range(15)}
    f = files(tmp_path, registry, a_set(registry), outcomes)
    rec, fixes = g.build_record(**f, answerer_model="a", evaluator_model="e", checks="", registry=registry)
    assert (rec["not_scored"], rec["correct"], rec["score"]) == (1, 14.0, 1.0)
    assert any(x["where"] == "key_error" and x["file"].endswith("writer.md") for x in fixes)


def test_the_rule_based_precheck_never_disagrees_silently(tmp_path: Path, registry: Registry) -> None:
    outcomes = {f"q{i:02d}": ("correct", True) for i in range(15)}
    f = files(tmp_path, registry, a_set(registry), outcomes)
    lines = f["answers"].read_text().splitlines()
    lines[1] = json.dumps({"id": "q00", "answer": "There were 4242 cases in Michigan."})
    f["answers"].write_text("\n".join(lines) + "\n")
    rec, _ = g.build_record(**f, answerer_model="a", evaluator_model="e", checks="", registry=registry)
    assert rec["precheck_disagreements"] == 1 and rec["correct"] == 14.0


def test_an_unsealed_or_used_set_is_refused(tmp_path: Path, registry: Registry) -> None:
    outcomes = {f"q{i:02d}": ("correct", True) for i in range(15)}
    with pytest.raises(g.RunError, match="never sealed"):
        record(tmp_path, registry, outcomes, register=False)
    set_sha = hashlib.sha256(a_set(registry)).hexdigest()
    with pytest.raises(g.RunError, match="used once"):
        record(tmp_path, registry, outcomes, used=[set_sha])


def test_an_evaluation_that_skips_a_question_or_breaks_the_schema_is_refused(
    tmp_path: Path, registry: Registry
) -> None:
    with pytest.raises(g.RunError, match="every question"):
        record(tmp_path, registry, {f"q{i:02d}": ("correct", True) for i in range(14)})
    f = files(tmp_path, registry, a_set(registry), {f"q{i:02d}": ("maybe", True) for i in range(15)})
    with pytest.raises(g.RunError, match="evaluation.schema.json"):
        g.build_record(**f, answerer_model="a", evaluator_model="e", checks="", registry=registry)


def test_an_empty_reply_is_neither_answered_nor_correct(tmp_path: Path, registry: Registry) -> None:
    f = files(tmp_path, registry, a_set(registry), {f"q{i:02d}": ("correct", True) for i in range(15)})
    head = json.dumps({"drive_header": {"run_id": "r" * 32}})
    f["answers"].write_text(head + "\n" + json.dumps({"id": "q00", "answer": " "}) + "\n")
    rec, _ = g.build_record(**f, answerer_model="a", evaluator_model="e", checks="", registry=registry)
    assert rec["answered"] == 0 and rec["correct"] == 0


def test_a_set_too_small_or_all_declines_cannot_be_sealed(registry: Registry) -> None:
    cfg = golive.Config.model_validate(config_doc())
    with pytest.raises(g.RunError, match="at least 12"):
        g.check_set(g.parse_set(a_set(registry, n=5, answer=5)), registry, cfg)
    with pytest.raises(g.RunError, match="expect an answer"):
        g.check_set(g.parse_set(a_set(registry, n=15, answer=3)), registry, cfg)
    g.check_set(g.parse_set(a_set(registry)), registry, cfg)


# ---------------------------------------------------------------------------------------------- the CI steps


class FakeApi:
    """Stands in for messages.create: records every request and replies with `reply`."""

    def __init__(self, reply: str) -> None:
        self.requests: list[dict[str, Any]] = []
        self.reply = reply

    def __call__(self, **request: Any) -> Any:
        self.requests.append(request)
        usage = SimpleNamespace(
            input_tokens=11, output_tokens=5, cache_read_input_tokens=900, cache_creation_input_tokens=0
        )
        return SimpleNamespace(content=[SimpleNamespace(text=self.reply)], usage=usage)


def cached_blocks(request: dict[str, Any]) -> list[str]:
    blocks = [*request["system"], *(b for m in request["messages"] for b in m["content"])]
    return [b["text"] for b in blocks if b.get("cache_control") == {"type": "ephemeral"}]


# A ci block for the tests (the committed config gains its own in a config-only pull request, hard rule 16).
CI_BLOCK: dict[str, Any] = {
    "writer_model": "writer",
    "answerer_model": "answerer",
    "judge_model": "judge",
    "max_datasets_per_run": 4,
    "max_parallel": 2,
    "max_issues_per_run": 10,
    "writer_max_tokens": 16000,
    "judge_max_tokens": 16000,
    "query_timeout_s": 30,
    "query_rows": 50,
    "query_memory_mb": 512,
    "query_threads": 1,
    "focuses": ["Levels and trends.", "Places and coverage.", "Flags and limits."],
}


def ci_config_doc(**ci_changes: Any) -> dict[str, Any]:
    doc = config_doc()
    doc["ci"] = {**CI_BLOCK, **ci_changes}
    return doc


def ci_registry(registry: Registry, *, with_ci: bool = True) -> Registry:
    doc: dict[str, Any] = ci_config_doc() if with_ci else config_doc()
    (registry.root / golive.CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    (registry.root / golive.CONFIG_PATH).write_text(yaml.safe_dump(doc, sort_keys=False))
    return load_registry(registry.root)


def limits(**changes: Any) -> golive.Ci:
    return golive.Ci.model_validate({**CI_BLOCK, **changes})


def test_every_api_call_is_cached_and_the_writers_prefix_is_the_same_for_all_three_sets(
    tmp_path: Path, registry: Registry, lake: Path
) -> None:
    reg = ci_registry(registry)
    cfg = golive.load_config(reg.root)
    assert cfg.ci is not None and len(cfg.ci.focuses) >= cfg.question_sets.required_passing_sets
    api = FakeApi(json.dumps({"questions": key(reg, query="SELECT count(*) AS n FROM toy_cases")}))
    pack = '{"pack": "the same for every set"}'
    usage = tmp_path / "usage.jsonl"
    sets = [
        ci.write_set(
            reg,
            "toy_cases",
            lake,
            pack,
            focus,
            model="writer",
            create=api,
            usage_log=usage,
            set_index=i,
            written_at=f"2026-12-0{i + 3}T00:00:00+00:00",
        )  # fmt: skip
        for i, focus in enumerate(cfg.ci.focuses)
    ]
    assert len(api.requests) == len(cfg.ci.focuses)
    assert len({json.dumps(cached_blocks(r)) for r in api.requests}) == 1  # byte-identical stable prefix
    for r in api.requests:
        assert r["cache_control"] == {"type": "ephemeral"}
        assert cached_blocks(r) == [(g.PROMPTS / "writer.md").read_text(), "Context pack:\n\n" + pack]
        assert r["messages"][0]["content"][-1]["text"].startswith("This set's focus: ")
    # Every query ran on the lake, and its result is kept with the key.
    assert all(q["query_result"] == [{"n": "6"}] for q in g.parse_set(sets[0]).questions)

    judge = FakeApi(json.dumps({"questions": [], "fix_items": []}))
    (tmp_path / "t.jsonl").write_text("{}\n")
    (tmp_path / "a.jsonl").write_text("{}\n")
    for i, data in enumerate(sets):
        doc = ci.judge_set(data, tmp_path / "t.jsonl", tmp_path / "a.jsonl", model="judge", create=judge,
                           usage_log=usage, set_index=i, max_tokens=1000)  # fmt: skip
        assert doc["set_sha256"] == hashlib.sha256(data).hexdigest() and doc["schema_version"] == 3
    for r in judge.requests:
        assert r["cache_control"] == {"type": "ephemeral"}
        stable, key_block = cached_blocks(r)
        assert stable.startswith((g.PROMPTS / "evaluator.md").read_text()) and key_block.startswith(
            "The key:"
        )
        assert not any(
            "cache_control" in b for b in r["messages"][0]["content"][1:]
        )  # the run's files come after
    rows = [json.loads(x) for x in usage.read_text().splitlines()]
    assert len(rows) == 6 and all(r["cache_read_input_tokens"] == 900 for r in rows)


def test_a_key_query_runs_read_only_and_only_as_one_select(lake: Path) -> None:
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    db = found[0] / "data.duckdb"
    assert ci.run_query(db, "SELECT count(*) AS n FROM toy_cases", limits()) == [{"n": "6"}]
    for bad in ("DELETE FROM toy_cases", "SELECT 1; SELECT 2", "COPY toy_cases TO 'x.csv'"):
        with pytest.raises(ci.CiError):
            ci.run_query(db, bad, limits())
    with pytest.raises(duckdb.Error):
        ci.run_query(db, "SELECT * FROM read_csv('/etc/passwd')", limits())
    # The config's row cap, and memory and thread limits the query can't raise.
    assert len(ci.run_query(db, "SELECT * FROM range(10)", limits(query_rows=3))) == 3
    with pytest.raises(ci.CiError):
        ci.run_query(db, "SET memory_limit = '8GB'", limits())
    assert ci.run_query(db, "SELECT current_setting('threads') AS t", limits(query_threads=1)) == [{"t": "1"}]


def test_without_a_ci_block_every_step_refuses(registry: Registry) -> None:
    reg = ci_registry(registry, with_ci=False)
    assert golive.load_config(reg.root).ci is None
    with pytest.raises(ci.CiError, match="no ci block"):
        ci.plan(reg, [])
    with pytest.raises(ci.CiError, match="no ci block"):
        ci.plan_outputs(reg, [])


def test_the_plan_names_the_configs_models_and_one_set_per_required_run(registry: Registry) -> None:
    out = ci.plan_outputs(ci_registry(registry), [])
    assert (out["writer_model"], out["answerer_model"], out["judge_model"]) == ("writer", "answerer", "judge")
    assert (
        out["sets"] == [0, 1, 2] and out["max_parallel"] == 1
    )  # one dataset planned: nothing runs beside it


def test_a_ci_block_with_fewer_focuses_than_required_sets_or_a_model_with_spaces_is_refused() -> None:
    with pytest.raises(ValueError, match="needs at least"):
        golive.Config.model_validate(ci_config_doc(focuses=["only one", "and two"]))
    with pytest.raises(ValueError):
        golive.Config.model_validate(ci_config_doc(judge_model="opus\nname=x"))
    assert golive.Config.model_validate(ci_config_doc()).ci is not None


def test_with_a_ci_block_only_runs_by_its_models_count(tmp_path: Path, registry: Registry) -> None:
    rec = record(tmp_path, registry, {f"q{i:02d}": ("correct", True) for i in range(15)})
    run = golive.Run(seq=1, **rec)
    without = golive.Config.model_validate(config_doc())
    assert run.passes(without)
    configured = golive.Config.model_validate(
        ci_config_doc(writer_model=run.writer_model, answerer_model="answerer", judge_model="evaluator")
    )
    assert run.passes(configured)
    for change in (
        {"judge_model": "a-cheaper-judge"},
        {"answerer_model": "other"},
        {"writer_model": "other"},
    ):
        other = golive.Config.model_validate(
            ci_config_doc(
                **{
                    "writer_model": run.writer_model,
                    "answerer_model": "answerer",
                    "judge_model": "evaluator",
                    **change,
                }
            )  # fmt: skip
        )
        assert not run.passes(other)


def test_with_accepted_versions_only_runs_judged_under_them_count(tmp_path: Path, registry: Registry) -> None:
    """#406: the rubric, the prompts and the scorer must all be named; a list may name several."""
    run = golive.Run(seq=1, **record(tmp_path, registry, {f"q{i:02d}": ("correct", True) for i in range(15)}))
    named = {"rubric_sha256": [run.rubric_sha256], "prompts_sha256": [run.prompts_sha256],
             "scorer_version": [run.scorer_version]}  # fmt: skip
    doc = config_doc()
    both = {**named, "rubric_sha256": ["0" * 64, run.rubric_sha256]}
    for accepted in (named, both):
        assert run.passes(golive.Config.model_validate({**doc, "accepted_versions": accepted}))
    for field, other in (("rubric_sha256", "0" * 64), ("prompts_sha256", "0" * 64), ("scorer_version", "0")):
        cfg = golive.Config.model_validate({**doc, "accepted_versions": {**named, field: [other]}})
        assert not run.passes(cfg)
    for bad in (
        {**named, "judge": ["x"]},
        {**named, "rubric_sha256": []},
        {**named, "prompts_sha256": ["abc"]},
        {**named, "rubric_sha256": ["A" * 64]},
        {**named, "scorer_version": [""]},
        {k: v for k, v in named.items() if k != "scorer_version"},
    ):
        with pytest.raises(ValueError, match="accepted_versions"):
            golive.Config.model_validate({**doc, "accepted_versions": bad})


def test_a_run_with_too_many_unscored_questions_doesnt_count(tmp_path: Path, registry: Registry) -> None:
    """#407: the judge's key errors leave the denominator; with max_not_scored_share only so many may."""
    labels = ["key_error"] * 2 + ["correct"] * 13  # 2 of 15 unscored, 13 still scored
    outcomes = {f"q{i:02d}": (label, True) for i, label in enumerate(labels)}
    run = golive.Run(seq=1, **record(tmp_path, registry, outcomes))
    doc = config_doc()

    def passes(share: float | None) -> bool:
        sets = {**doc["question_sets"], "max_not_scored_share": share}
        return run.passes(golive.Config.model_validate({**doc, "question_sets": sets}))

    assert run.not_scored == 2 and passes(None) and passes(2 / 15) and passes(1.0)
    assert not passes(0.1) and not passes(0.0)
    # The cool-down ignores a run whose only failure is the cap, but not one that also scored too low.
    now = datetime.fromisoformat(run.run_at) + timedelta(days=1)
    cool = golive.Cooldown(failed_runs=2, days=7)
    capped = golive.Config.model_validate(
        {**doc, "question_sets": {**doc["question_sets"], "max_not_scored_share": 0.1}}
    )
    low = dataclasses.replace(run, correct=1.0)
    assert ci._cooling_down(cool, capped, [run, run], now) is None
    assert ci._cooling_down(cool, capped, [low, run], now) is None  # one failure held against it, not two
    assert "cooling down" in str(ci._cooling_down(cool, capped, [low, low], now))
    for bad in (-0.1, 1.1):
        with pytest.raises(ValueError, match="max_not_scored_share"):
            passes(bad)


def test_the_plan_runs_only_unready_public_datasets_with_complete_models(
    registry: Registry, golive_enforced: None
) -> None:
    reg = ci_registry(registry)
    run, skipped = ci.plan(reg, [])
    assert run == [] and "no mart model" in skipped["toy_cases"]
    cfg = golive.load_config(reg.root)
    for path in cfg.model_paths("toy_cases").values():
        (reg.root / path).parent.mkdir(parents=True, exist_ok=True)
        (reg.root / path).write_text("select 1\n")
    assert ci.plan(reg, [])[0] == ["toy_cases"]
    assert ci.plan(reg, ["nope"])[1] == {"nope": "not a catalogued dataset"}


class _PlanRegistry:
    """Just what plan reads from a registry: datasets in registry order, each ready, hosted, or neither."""

    def __init__(self, root: Path, datasets: dict[str, tuple[bool, bool]]) -> None:
        self.root = root
        self.datasets = {
            i: SimpleNamespace(
                id=i,
                golive=SimpleNamespace(ready=ready),
                entry=SimpleNamespace(hosted=hosted),
                contract_sha256="c" * 64,
            )
            for i, (ready, hosted) in datasets.items()
        }

    def served(self) -> _PlanRegistry:
        return self  # no place-code list among them

    def __iter__(self) -> Iterator[Any]:
        return iter(self.datasets.values())


class _PlanRegistryWithList(_PlanRegistry):
    """The same, with one catalogued place-code list (`d_ref`) that no tool serves."""

    def served(self) -> _PlanRegistry:
        kept = _PlanRegistry(self.root, {})
        kept.datasets = {k: v for k, v in self.datasets.items() if k != "d_ref"}
        return kept


def test_the_plan_says_why_a_named_place_code_list_is_not_run(tmp_path: Path) -> None:
    _write_config(tmp_path)
    reg = cast(Registry, _PlanRegistryWithList(tmp_path, {"d_ref": (False, True)}))
    assert ci.plan(reg, ["d_ref"]) == (
        [],
        {"d_ref": "a place-code reference list: no tool reads it, so it has no questions"},
    )


def _write_config(root: Path, **ci: Any) -> dict[str, Any]:
    """control_plane/golive.yaml under ``root`` with these ci settings; the document written."""
    doc = ci_config_doc(**ci)
    (root / golive.CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / golive.CONFIG_PATH).write_text(yaml.safe_dump(doc, sort_keys=False))
    return doc


def test_the_plan_runs_the_priority_list_first_then_the_rest_in_registry_order_under_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path, max_datasets_per_run=3, priority=["d_e", "gone", "d_live", "d_private", "d_c", "d_nomart"]
    )
    monkeypatch.setattr(
        golive, "missing_models", lambda ds, root, cfg: ["no mart model"] if ds.id == "d_nomart" else []
    )
    datasets = {i: (False, True) for i in ("d_a", "d_b", "d_c", "d_d", "d_e", "d_nomart")}
    reg = cast(
        Registry, _PlanRegistry(tmp_path, {**datasets, "d_live": (True, True), "d_private": (False, False)})
    )
    run, skipped = ci.plan(reg, [])
    assert run == ["d_e", "d_c", "d_a"]
    assert skipped == {
        "d_b": "over this run's cap of 3 datasets; name it in another run",
        "d_d": "over this run's cap of 3 datasets; name it in another run",
        "d_nomart": "in ci.priority, but no mart model",
        "d_live": "in ci.priority, but it has already passed the go-live gate",
        "d_private": "in ci.priority, but not `hosting: public`: its lake copy can't be built in CI",
        "gone": "in ci.priority, but not a catalogued dataset",
    }
    # Asked for by name, only the named datasets run, still priority first; priority ids not asked for are ignored.
    assert ci.plan(reg, ["d_a", "d_c"]) == (["d_c", "d_a"], {})
    # A live dataset named, in the list or asked for, is listed the same way either way; an unknown one once.
    assert ci.plan(reg, ["d_live", "gone"])[1] == {
        "d_live": "in ci.priority, but it has already passed the go-live gate",
        "gone": "in ci.priority, but not a catalogued dataset",
    }
    # Without a priority list the order is the registry's, as before, and a live dataset asked for is still listed.
    (tmp_path / golive.CONFIG_PATH).write_text(
        yaml.safe_dump(ci_config_doc(max_datasets_per_run=3), sort_keys=False)
    )
    assert ci.plan(reg, [])[0] == ["d_a", "d_b", "d_c"]
    assert ci.plan(reg, ["d_live"]) == ([], {"d_live": "it has already passed the go-live gate"})


def a_run(ds_id: str, n: int, *, passed: bool, at: str, contract: str = "c" * 64) -> golive.Run:
    """A go-live run for plan to read: only its dataset, contract text, set, outcome and time matter here."""
    fields = {f.name: 0 for f in dataclasses.fields(golive.Run)}
    strings = {f.name for f in dataclasses.fields(golive.Run) if f.type in ("str", str)}
    fields |= {k: "x" for k in strings}
    fields |= {"seq": n, "dataset_id": ds_id, "contract_sha256": contract, "set_sha256": f"{ds_id}-{n}",
               "score": 1.0 if passed else 0.0, "run_at": at}  # fmt: skip
    return golive.Run(**fields)


def test_the_plan_rotates_by_attempts_skips_pending_passes_and_cools_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#719: fewest attempts at the current contract text first, then the oldest; #830: a dataset whose passing runs
    wait in an open bot pull request is not run again; #459: ci.cooldown holds back one that keeps failing."""
    doc = _write_config(tmp_path, max_datasets_per_run=2)
    monkeypatch.setattr(golive, "missing_models", lambda ds, root, cfg: [])
    monkeypatch.setattr(golive.Run, "passes", lambda self, cfg: self.score >= 0.8)
    reg = cast(Registry, _PlanRegistry(tmp_path, {i: (False, True) for i in ("d_a", "d_b", "d_c", "d_d")}))
    now = datetime(2026, 12, 20, tzinfo=UTC)
    tried = [
        a_run("d_a", 1, passed=False, at="2026-12-19T00:00:00+00:00"),
        a_run("d_a", 2, passed=False, at="2026-12-19T01:00:00+00:00"),
        a_run("d_b", 3, passed=False, at="2026-12-10T00:00:00+00:00"),
        a_run("d_c", 4, passed=False, at="2026-12-18T00:00:00+00:00"),
        a_run("d_c", 5, passed=False, at="2026-12-01T00:00:00+00:00", contract="o" * 64),  # an older text
    ]
    # #719: d_d (never tried) first, then d_b and d_c (one try each at this text), the older last attempt first.
    run, skipped = ci.plan(reg, [], pending=tried, now=now)
    assert run == ["d_d", "d_b"] and skipped == {
        "d_c": "over this run's cap of 2 datasets; name it in another run",
        "d_a": "over this run's cap of 2 datasets; name it in another run",
    }
    # #830: three passing runs waiting to be merged: not run again.
    waiting = [a_run("d_d", 10 + i, passed=True, at="2026-12-19T00:00:00+00:00") for i in range(3)]
    assert ci.plan(reg, ["d_d"], pending=waiting, now=now)[1] == {
        "d_d": "its passing runs wait to be merged (an open bot pull request holds them)"
    }
    # #406: passing runs that wait under a superseded rubric don't count, so the dataset is run again, and with
    # ci.cooldown they aren't held against it as failures.
    doc["accepted_versions"] = {
        "rubric_sha256": ["0" * 64],
        "prompts_sha256": ["0" * 64],
        "scorer_version": ["x"],
    }
    doc["ci"]["cooldown"] = {"failed_runs": 2, "days": 7}
    (tmp_path / golive.CONFIG_PATH).write_text(yaml.safe_dump(doc, sort_keys=False))
    monkeypatch.undo()  # the real Run.passes
    monkeypatch.setattr(golive, "missing_models", lambda ds, root, cfg: [])
    assert ci.plan(reg, ["d_d"], pending=waiting, now=now) == (["d_d"], {})
    del doc["accepted_versions"], doc["ci"]["cooldown"]
    monkeypatch.setattr(golive.Run, "passes", lambda self, cfg: self.score >= 0.8)
    # #459: with ci.cooldown, d_a's last two runs failed a day ago: it waits; absent, it is planned as before.
    doc["ci"]["cooldown"] = {"failed_runs": 2, "days": 7}
    (tmp_path / golive.CONFIG_PATH).write_text(yaml.safe_dump(doc, sort_keys=False))
    run, skipped = ci.plan(reg, ["d_a", "d_c"], pending=tried, now=now)
    assert run == ["d_c"] and skipped["d_a"].startswith(
        "cooling down: its last 2 runs at this contract text failed"
    )
    assert "from 2026-12-26" in skipped["d_a"]
    assert ci.plan(reg, ["d_a"], pending=tried, now=datetime(2026, 12, 27, tzinfo=UTC))[0] == ["d_a"]


def test_a_priority_list_with_a_repeated_or_malformed_id_is_refused() -> None:
    ci_block = golive.Config.model_validate(ci_config_doc()).ci
    assert ci_block is not None and ci_block.priority == []
    with pytest.raises(ValueError, match="more than once"):
        golive.Config.model_validate(ci_config_doc(priority=["d_a", "d_a"]))
    with pytest.raises(ValueError, match="not dataset ids"):
        golive.Config.model_validate(ci_config_doc(priority=["D A"]))
    with pytest.raises(ValueError, match="not dataset ids"):
        golive.Config.model_validate(ci_config_doc(priority=["1abc"]))


def test_the_summary_and_issues_never_carry_the_judges_words(tmp_path: Path, registry: Registry) -> None:
    rec = record(tmp_path, registry, {f"q{i:02d}": ("correct", True) for i in range(15)})
    quoting = 'Add an alias so "How many legionellosis cases in Michigan in 2023?" @maintainer maps'
    (tmp_path / "catalog").mkdir(exist_ok=True)
    (tmp_path / "catalog" / "c.yaml").write_text("id: c\n")
    fixes = ci.redact(
        rec,
        [
            {
                "question_ids": ["q01", "q02", "q03"],
                "where": "catalog",
                "file": "catalog/c.yaml",
                "item": quoting,
            },
            {
                "question_ids": ["q04"],
                "where": "catalog",
                "file": "catalog/c.yaml",
                "item": " ".join(quoting.split()),
            },
            {
                "question_ids": ["q05"],
                "where": "not-a-place",
                "file": "../x\n@someone",
                "item": "other words",
            },
            {
                # A plain path the repository doesn't hold: the judge could spell a question with one.
                "question_ids": ["q06"],
                "where": "catalog",
                "file": "catalog/how_many_legionellosis_cases_in_michigan.yaml",
                "item": "more words",
            },
        ],
        kept=True,
        root=tmp_path,
    )
    keys = {"key", "where", "file", "questions", "dataset_id", "set_sha256", "kept"}
    assert all(set(f) == keys and f["kept"] is True for f in fixes)
    assert fixes[2]["where"] == "unknown" and fixes[2]["file"] == ""
    assert fixes[0]["file"] == "catalog/c.yaml" and fixes[3]["file"] == ""
    text = ci.summarize([rec], fixes, golive.Config.model_validate(config_doc()))
    out = ci.issues(fixes, limit=10)
    published = text + json.dumps(out)
    run_row = f"| toy_cases | {rec['set_sha256'][:12]} |"
    rows = [line for line in text.splitlines() if line.startswith(run_row)]
    assert len(rows) == 1 and "| pass |" in rows[0]
    assert "legionellosis" not in published and "@" not in published and "other words" not in published
    assert len(out) == 3 and "priority:high" in out[0]["labels"] and "golive-fix:" in out[0]["body"]
    assert ci.ops_path("toy_cases", rec["set_sha256"]) in out[0]["body"]
    assert ci.ops_path("toy_cases", rec["set_sha256"]).endswith(".json.age")
    assert len(ci.issues(fixes, limit=1)) == 1 and ci.issues(fixes, limit=0) == []


def test_fix_items_not_kept_point_nowhere(tmp_path: Path, registry: Registry) -> None:
    # Without an age recipient the full items are deleted with the run: the summary and issues say so, and name no
    # path in the ops dataset.
    rec = record(tmp_path, registry, {f"q{i:02d}": ("correct", True) for i in range(15)})
    fixes = ci.redact(
        rec, [{"question_ids": ["q01"], "where": "catalog", "file": "", "item": "x"}], kept=False
    )
    assert fixes[0]["kept"] is False
    text = ci.summarize([rec], fixes, golive.Config.model_validate(config_doc()))
    out = ci.issues(fixes, limit=10)
    for published in (text, out[0]["body"]):
        assert ci.NOT_KEPT in published and ci.ops_path("toy_cases", rec["set_sha256"]) not in published


def test_summarize_with_no_run_files_writes_an_empty_summary(tmp_path: Path, registry: Registry) -> None:
    assert ci.run_files(tmp_path / "missing", "record-*.json") == []
    (tmp_path / "golive-toy").mkdir()
    assert ci.run_files(tmp_path, "record-*.json") == []
    assert "## Go-live runs" in ci.summarize([], [], golive.Config.model_validate(config_doc()))


def test_the_harness_reads_a_calls_file_and_numbers_its_log(tmp_path: Path) -> None:
    from eval import mcp_harness as h

    assert h.parse_calls('[{"tool": "list_sources", "args": {}}]') == [("list_sources", {})]
    with pytest.raises(h.HarnessError):
        h.parse_calls('{"tool": "x"}')
    log = tmp_path / "log.jsonl"
    assert h.next_seq(log) == 1
    h.append(log, {"seq": 1})
    assert h.next_seq(log) == 2


def test_the_harness_logs_whether_a_real_call_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through a real server, so the MCP client's own field names are read (is_error, once isError)."""
    from eval import mcp_harness as h

    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    calls = tmp_path / "calls.json"
    answered = {"tool": "search_datasets", "args": {"topic": "legionella"}}
    calls.write_text(json.dumps([answered, {"tool": "no_such_tool", "args": {}}]))
    log = tmp_path / "log.jsonl"
    assert h.main(["--server-dir", str(REPO), "--log", str(log), "batch", str(calls)]) == 0
    assert [json.loads(x)["is_error"] for x in log.read_text().splitlines()] == [False, True]


def test_the_context_pack_is_built_from_the_declarations_and_the_lake(registry: Registry, lake: Path) -> None:
    from health_data_registry import context_pack

    ds = registry.get("toy_cases")
    pack = context_pack.build(registry, ds, lake)
    assert pack["contract_sha256"] == ds.contract_sha256
    assert pack["files"]["contract"]["text"] == (registry.root / ds.entry.contract).read_text()
    prof = pack["lake"]["profile"]
    assert prof["rows"] == pack["lake"]["row_count"] > 0
    assert any(c.get("values") for c in prof["columns"].values()) and prof["sample_rows"]
    assert "error" in pack["dbt_models"]  # this synthetic registry has no go-live config
    # Every catalogued source, so the writer never expects a decline for what another source serves.
    assert [c["id"] for c in pack["catalog_list"]] == [d.id for d in registry]
    assert pack["catalog_list"][0]["title"] == ds.entry.title
    assert "error" in context_pack.build(registry, ds, lake.parent / "empty-lake")["lake"]
    json.loads(context_pack.render(pack))


def test_a_run_against_uncommitted_server_changes_is_refused(tmp_path: Path, registry: Registry) -> None:
    f = files(tmp_path, registry, a_set(registry), {f"q{i:02d}": ("correct", True) for i in range(15)})
    lines = f["calls"].read_text().splitlines()
    header = {"run_id": "r" * 32, "server_commit": "b" * 40}
    # In the driver's header, or, for the harness's own records, on every call.
    for dirty_header, dirty_call in ((True, False), (False, True)):
        lines[0] = json.dumps(
            {"drive_header": {**header, **({"server_dirty": True} if dirty_header else {})}}
        )
        if dirty_call:
            lines[1] = json.dumps({**json.loads(lines[1]), "server_dirty": True})
        f["calls"].write_text("\n".join(lines) + "\n")
        with pytest.raises(g.RunError, match="uncommitted changes"):
            g.build_record(**f, answerer_model="a", evaluator_model="e", checks="", registry=registry)


def test_a_private_file_is_new_owner_only_and_never_through_a_link(tmp_path: Path) -> None:
    import os
    import stat

    p = tmp_path / "q.jsonl"
    g._write_private(p, b"x")
    assert stat.S_IMODE(p.stat().st_mode) == g.PLAINTEXT_MODE
    with pytest.raises(g.RunError, match="already exists"):
        g._write_private(p, b"y")
    link = tmp_path / "link"
    os.symlink(tmp_path / "target", link)
    with pytest.raises((g.RunError, OSError)):
        g._write_private(link, b"z")
    assert not (tmp_path / "target").exists()


def test_an_unsealed_set_is_never_written_inside_the_repository(tmp_path: Path) -> None:
    with pytest.raises(g.RunError, match="outside the repository"):
        g.unseal(tmp_path / "c.age", "0" * 64, REPO / "eval" / "x.jsonl", "AGE-SECRET-KEY-1")


def sealing_from(
    registry: Registry, monkeypatch: pytest.MonkeyPatch, doc: dict[str, Any] | None = None
) -> None:
    """Point `seal` at this registry, with `doc` (default: config_doc) as its go-live config."""
    (registry.root / golive.CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    (registry.root / golive.CONFIG_PATH).write_text(yaml.safe_dump(doc or config_doc(), sort_keys=False))
    monkeypatch.setattr(g, "load_registry", lambda: registry)


def stub_age(monkeypatch: pytest.MonkeyPatch) -> None:
    """age stood in: it "encrypts" by writing a fixed ciphertext to --output."""

    def fake_age(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        Path(argv[argv.index("--output") + 1]).write_bytes(b"sealed")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(g, "_run", fake_age)


def test_sealing_deletes_the_plaintext(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    plaintext = tmp_path / "set.jsonl"
    plaintext.write_bytes(a_set(registry))
    sealing_from(registry, monkeypatch)

    stub_age(monkeypatch)
    entry = g.seal(plaintext, "age1example", tmp_path / "set.age", tmp_path / "questions.jsonl")
    assert not plaintext.exists() and (tmp_path / "set.age").is_file()
    assert entry["questions"] == 15 and (tmp_path / "questions.jsonl").is_file()
    assert entry["recipient"] == "age1example"  # no seal_recipient in the config: any age key
    assert entry["ciphertext_sha256"] == g.sha256_bytes(b"sealed")


def test_sealing_without_a_recipient_keeps_only_the_sha256(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    plaintext = tmp_path / "set.jsonl"
    data = a_set(registry)
    plaintext.write_bytes(data)
    sealing_from(registry, monkeypatch)

    def no_age(argv: list[str], **kw: Any) -> Any:
        raise AssertionError("age must not run without a recipient")

    monkeypatch.setattr(g, "_run", no_age)
    with pytest.raises(g.RunError, match="both an age recipient and a ciphertext path, or neither"):
        g.seal(plaintext, "age1example", None, tmp_path / "q0.jsonl")
    with pytest.raises(g.RunError, match="or neither"):
        g.seal(plaintext, None, tmp_path / "set.age", tmp_path / "q0.jsonl")
    entry = g.seal(plaintext, None, None, tmp_path / "questions.jsonl", keep_plaintext=True)
    # CI keeps the file for the judge and record (its temporary directory is deleted after); no ciphertext exists.
    assert plaintext.read_bytes() == data and not list(tmp_path.glob("*.age"))
    assert entry["ciphertext_sha256"] is None and entry["set_sha256"] == g.sha256_bytes(data)
    assert entry["recipient"] is None
    assert g.registered()[entry["set_sha256"]]["ciphertext_sha256"] is None
    (tmp_path / "set.age").write_bytes(b"anything")
    with pytest.raises(g.RunError, match="without an age recipient"):
        g.unseal(tmp_path / "set.age", entry["set_sha256"], tmp_path / "open.jsonl", "AGE-SECRET-KEY-1")


def test_seal_refuses_any_recipient_but_the_configs(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#407: with seal_recipient, a set can't be sealed to a key whoever seals holds; the registration names it."""
    theirs, other = "age1" + "q" * 58, "age1" + "p" * 58
    doc = config_doc() | {"seal_recipient": theirs}
    sealing_from(registry, monkeypatch, doc)

    stub_age(monkeypatch)
    plaintext = tmp_path / "set.jsonl"
    plaintext.write_bytes(a_set(registry))
    with pytest.raises(g.RunError, match="seal_recipient"):
        g.seal(plaintext, other, tmp_path / "set.age", tmp_path / "questions.jsonl")
    assert plaintext.is_file() and not list(tmp_path.glob("*.age")) and not g.registered()
    entry = g.seal(plaintext, theirs, tmp_path / "set.age", tmp_path / "questions.jsonl")
    assert g.registered()[entry["set_sha256"]]["recipient"] == theirs
    with pytest.raises(ValueError, match="seal_recipient"):
        golive.Config.model_validate(doc | {"seal_recipient": "age1example"})


def test_a_recipient_is_checked_before_anything_is_spent(
    registry: Registry, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The workflow's step before the writer: the config's key passes, any other is refused and the reason printed."""
    theirs, other = "age1" + "q" * 58, "age1" + "p" * 58
    sealing_from(registry, monkeypatch, config_doc() | {"seal_recipient": theirs})
    assert g.main(["check-recipient", theirs]) == 0
    assert g.main(["check-recipient", other]) == 1
    assert "seal_recipient" in capsys.readouterr().err
    sealing_from(registry, monkeypatch, config_doc())
    assert g.main(["check-recipient", other]) == 0  # no seal_recipient in the config: any age key


def test_a_set_sealed_under_other_prompts_is_not_recorded(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#406: its questions came from another writer prompt, so it can't be stamped with the current one."""
    f = files(tmp_path, registry, a_set(registry), {f"q{i:02d}": ("correct", True) for i in range(15)})
    monkeypatch.setattr(g, "prompts_sha256", lambda: "0" * 64)
    with pytest.raises(g.RunError, match="prompts changed since the set was sealed"):
        g.build_record(**f, answerer_model="a", evaluator_model="e", checks="", registry=registry)


def test_a_bad_pending_export_is_left_out_and_never_stops_the_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = "a" * 64
    good = dataclasses.replace(
        a_run("d_a", 1, passed=True, at="2026-12-01T00:00:00+00:00"), contract_version="0.1.0", set_sha256=sha,
        prompts_sha256=sha, rubric_sha256=sha, fix_items_sha256=sha, server_commit="0" * 40, score=0.0,
        questions=1, checks=",".join(golive.REQUIRED_CHECKS),
    )  # fmt: skip
    files = {
        "good": good.to_json(),
        "not-json": "{",
        "old-fields": json.dumps({"seq": 1}),
        "no-zone": a_run("d_b", 2, passed=True, at="2026-12-01T00:00:00").to_json(),
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text + "\n", encoding="utf-8")
    got = ci.pending_runs([tmp_path / n for n in [*files, "absent"]])
    assert [r.dataset_id for r in got] == ["d_a"]
    warned = capsys.readouterr().err
    assert all(f"::warning::{n} is not a usable run export" in warned for n in files if n != "good")
    assert "::warning::absent " in warned


def test_datasets_with_no_recorded_attempt_take_turns_at_the_head_of_the_plan(tmp_path: Path) -> None:
    # A dataset that fails before a run is recorded counts no attempt: it must not head every plan.
    reg = _PlanRegistry(tmp_path, dict.fromkeys(("d_a", "d_b", "d_c"), (False, True)))
    order = [ci._order(reg, [], list(reg.datasets), {}, start)[0] for start in range(4)]  # type: ignore[arg-type]
    assert order == ["d_a", "d_b", "d_c", "d_a"]


@pytest.mark.parametrize("model", ["../models", ".hidden", "a?b", "a/b", "a#b", "{a,b}"])
def test_a_model_id_that_would_change_the_url_path_is_refused(model: str) -> None:
    with pytest.raises(ValueError):
        limits(judge_model=model)
