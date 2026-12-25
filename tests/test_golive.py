"""The go-live checks (hard rule 17, golive.py; a qualification since ADR 0024): nothing passes without three
passing runs, every licence-allowed dataset is published and served either way, an answer from one that hasn't
passed carries one short note, and the datasets a maintainer kept are carried forward unchanged.

Every test here asks for `golive_enforced`, so the real gate runs (conftest's _golive_gate_passed stands it aside
for every other test). Synthetic data only (hard rule 5)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from eval import golive_ci
from health_data_registry import golive, hosted
from health_data_registry.hub import Hub
from health_data_registry.publish import export_public
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry, standing_notes
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CONTRACT, RECORDS, raw_fetch
from tests.publish_helpers import write_hub_registry

pytestmark = pytest.mark.usefixtures("golive_enforced")

REPO = Path(__file__).resolve().parents[1]
RUN = "2026-12-08"
OLD_RUN = "2026-11-25"
HUB_URL = "hf://datasets/org/hub@release-2026-11-25"
COMMIT = "a" * 40


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def config_text(grandfathered: dict[str, Any] | None = None) -> str:
    doc: dict[str, Any] = yaml.safe_load((REPO / golive.CONFIG_PATH).read_text())
    doc.pop("grandfathered", None)
    # A committed ci block and accepted versions name the real models and versions, which runs recorded here don't
    # use (Run.passes); tests of those set their own.
    for k in ("ci", "accepted_versions"):
        doc.pop(k, None)
    doc["question_sets"].pop("max_not_scored_share", None)
    if grandfathered:
        doc["grandfathered"] = {
            "decided": "2026-12-02",
            "decision": "Kept live until they pass (test).",
            "release": HUB_URL,
            "built_from_commit": COMMIT,
            "datasets": grandfathered,
        }
    return yaml.safe_dump(doc, sort_keys=False)


def write_models(root: Path, ds_id: str) -> None:
    cfg = golive.Config.model_validate(yaml.safe_load(config_text()))
    for path in cfg.model_paths(ds_id).values():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("select 1\n")


def run_doc(
    ds_id: str, contract_sha: str, n: int, *, correct: float = 13, answered: int = 15
) -> dict[str, Any]:
    q = 15
    return {
        "dataset_id": ds_id, "contract_version": "0.1.0", "contract_sha256": contract_sha,
        "set_sha256": sha(f"set {ds_id} {n}"), "questions": q, "not_scored": 0, "answer_questions": 12, "correct": correct,
        "answered": answered, "score": golive.rate(correct, q), "answered_rate": golive.rate(answered, q),
        "writer_model": "writer", "answerer_model": "answerer", "evaluator_model": "evaluator",
        "prompts_sha256": sha("prompts"), "rubric_sha256": sha("rubric"), "server_commit": COMMIT,
        "checks": ",".join(golive.REQUIRED_CHECKS), "scorer_version": "1", "precheck_disagreements": 0, "fix_items": 0, "fix_items_sha256": sha("[]"), "input_tokens": 100, "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 50,
        "run_at": "2026-12-03T10:00:00+00:00",
    }  # fmt: skip


def add_runs(root: Path, docs: list[dict[str, Any]]) -> None:
    ops = root / "ops"
    for d in docs:
        golive.record(ops, d)
    golive.write_export(root / golive.EXPORT_DIR, golive.read_log(ops), "0.1.0")


def toy_root(tmp: Path) -> Path:
    root = write_hub_registry(tmp / "reg")
    (root / golive.CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / golive.CONFIG_PATH).write_text(config_text())
    return root


# ---------------------------------------------------------------------------------------------- config and log


def test_the_committed_config_says_what_hard_rule_17_says() -> None:
    cfg = golive.load_config(REPO)
    q = cfg.question_sets
    assert (q.required_passing_sets, q.min_correct_rate, q.min_answered_rate) == (3, 0.8, 1.0)
    # Which datasets are kept from an earlier release, if any, is the config's to say (hard rule 16); each one it
    # names is a hosted dataset, so a renamed or removed one can't stay on the list unnoticed.
    if (kept := cfg.grandfathered) is not None:
        hosted = {ds.id for ds in load_registry(REPO) if ds.entry.hosted}
        assert set(kept.datasets) <= hosted


def test_the_export_contract_names_exactly_the_run_fields() -> None:
    doc = yaml.safe_load((REPO / golive.EXPORT_CONTRACT).read_text())
    assert [p["name"] for p in doc["schema"][0]["properties"]] == list(golive.FIELDS)


def test_a_config_that_names_a_path_outside_transform_or_a_moving_release_is_refused(tmp_path: Path) -> None:
    doc = yaml.safe_load(config_text())
    with pytest.raises(ValueError, match="under transform"):
        golive.Config.model_validate({**doc, "models": {"mart": "../x/{id}.sql"}})
    gf = yaml.safe_load(config_text({}))  # no grandfathered block
    bad = {"decided": "2026-12-02", "decision": "x", "release": "hf://datasets/org/hub", "built_from_commit": COMMIT,
           "datasets": {}}  # fmt: skip
    with pytest.raises(ValueError, match="tagged hub release"):
        golive.Config.model_validate({**gf, "grandfathered": bad})


def test_a_set_is_used_once_and_counts_must_agree(tmp_path: Path) -> None:
    ops = tmp_path / "ops"
    golive.record(ops, run_doc("toy_cases", sha("c"), 1))
    with pytest.raises(golive.GoLiveError, match="used once"):
        golive.record(ops, run_doc("toy_cases", sha("c"), 1))
    bad = run_doc("toy_cases", sha("c"), 2) | {"score": 0.99}
    with pytest.raises(golive.GoLiveError, match="doesn't match its counts"):
        golive.record(ops, bad)
    skipped = run_doc("toy_cases", sha("c"), 3) | {"checks": "validate,models"}
    with pytest.raises(golive.GoLiveError, match="every check passed"):
        golive.record(ops, skipped)
    assert len(golive.read_log(ops)) == 1


def test_the_export_only_grows(tmp_path: Path) -> None:
    ops, out = tmp_path / "ops", tmp_path / "export"
    golive.record(ops, run_doc("toy_cases", sha("c"), 1))
    golive.write_export(out, golive.read_log(ops), "0.1.0")
    with pytest.raises(golive.GoLiveError, match="doesn't match"):
        golive.write_export(out, (), "0.1.0")
    text, manifest = golive.read_export(out) or ("", {})
    (out / golive.EVENTS_FILE).write_text(text.replace('"correct":13', '"correct":15'))
    with pytest.raises(golive.GoLiveError, match="fingerprint"):
        golive.read_export(out)


# ---------------------------------------------------------------------------------------------- readiness


@pytest.mark.parametrize("passing", [0, 1, 2, 3, 4])
def test_nothing_passes_without_three_passing_runs_which_are_its_review(tmp_path: Path, passing: int) -> None:
    root = toy_root(tmp_path)
    reg = load_registry(root)
    contract_sha = reg.get("toy_cases").contract_sha256
    docs = [run_doc("toy_cases", contract_sha, n) for n in range(passing)]
    # Runs that don't count: under 80% correct, under 80% answered, another contract text.
    docs += [
        run_doc("toy_cases", contract_sha, 90, correct=11),
        run_doc("toy_cases", contract_sha, 91, answered=14),
    ]
    docs += [run_doc("toy_cases", sha("another text"), 92)]
    add_runs(root, docs)
    ds = load_registry(root).get("toy_cases")
    got = ds.golive
    assert got.ready is (passing >= 3)
    assert got.status == ("live" if got.ready else "pending")  # served either way (ADR 0024)
    # The passing runs are the review (hard rule 3): no maintainer's decision is needed, and a draft until then.
    assert ds.entry.status == ("reviewed" if got.ready else "draft")
    if not got.ready:
        assert got.summary() == "not passed yet" and got.missing  # the details stay for maintainers
    at_release = golive.at_release(ds, root)
    assert not at_release.ready  # no dbt models in this registry: a release never takes it
    assert any("no mart model" in m for m in at_release.missing)


def test_passes_that_stop_counting_leave_the_dataset_unpassed_and_planned_again(tmp_path: Path) -> None:
    """#406: once the config accepts only a newer rubric, three earlier passing runs no longer count."""
    root = toy_root(tmp_path)
    write_models(root, "toy_cases")
    add_runs(
        root,
        [run_doc("toy_cases", load_registry(root).get("toy_cases").contract_sha256, n) for n in range(3)],
    )
    doc = yaml.safe_load(config_text())
    doc["ci"] = yaml.safe_load((REPO / golive.CONFIG_PATH).read_text())["ci"]
    doc["ci"] |= {"writer_model": "writer", "answerer_model": "answerer", "judge_model": "evaluator"}
    accepted = {"rubric_sha256": [sha("rubric")], "prompts_sha256": [sha("prompts")], "scorer_version": ["1"]}
    for rubric, ready, planned in (("rubric", True, []), ("a newer rubric", False, ["toy_cases"])):
        doc["accepted_versions"] = {**accepted, "rubric_sha256": [sha(rubric)]}
        (root / golive.CONFIG_PATH).write_text(yaml.safe_dump(doc, sort_keys=False))
        reg = load_registry(root)
        ds = reg.get("toy_cases")
        assert ds.golive.ready is ready and ds.golive.status == ("live" if ready else "pending")
        assert (golive.CHECKS_PENDING in standing_notes(ds)) is not ready
        assert golive_ci.plan(reg, [])[0] == planned


def test_an_unreadable_config_makes_nothing_pass(tmp_path: Path) -> None:
    root = toy_root(tmp_path)
    (root / golive.CONFIG_PATH).write_text("question_sets: {required_passing_sets: 0}\n")
    reg = load_registry(root)
    assert reg.golive_problems and not any(ds.golive.ready for ds in reg)
    assert {ds.golive.status for ds in reg} == {"pending"}  # still served, each answer with the note


# ---------------------------------------------------------------------------------------------- a scheduled run


def snapshot(
    lake: Path, reg: Registry, ds_id: str, tmp: Path, records: list[dict[str, Any]] = RECORDS
) -> None:
    f = tmp / f"{ds_id}.ndjson"
    write_ndjson(f, records)
    build_snapshot(
        lake, reg.get(ds_id), [raw_fetch(f"https://data.cdc.gov/resource/{ds_id}.json", records)], [f]
    )


def add_dataset(root: Path, new_id: str, contract: str = CONTRACT) -> None:
    cat = (root / "catalog" / "toy_cases.yaml").read_text()
    (root / "catalog" / f"{new_id}.yaml").write_text(cat.replace("toy_cases", new_id))
    (root / "contracts" / f"{new_id}.odcs.yaml").write_text(contract.replace("toy_cases", new_id))
    sem = (root / "semantic" / "toy_cases.yaml").read_text()
    (root / "semantic" / f"{new_id}.yaml").write_text(sem.replace("toy_cases", new_id))


def old_space_reads(release_dir: Path, ds_id: str, installed_version: str) -> int:
    """What the live Space's pinned code (3c44800, hub.Hub.snapshot) accepts, ported line for line: a hosted source
    with a snapshot, built with exactly the installed contract version, whose data file matches the release
    manifest's sha256. Returns the rows it would read."""
    rel = json.loads((release_dir / "manifest.json").read_text())
    sm = (rel.get("sources") or {}).get(ds_id)
    assert sm and sm.get("hosted") and sm.get("snapshot"), "not_on_hub"
    assert str((sm.get("contract") or {}).get("version", "")) == installed_version, "contract_mismatch"
    path = f"{ds_id}/data/{ds_id}.parquet"
    meta = (rel.get("files") or {}).get(path)
    assert meta, "hub_bad_manifest"
    local = release_dir / path
    assert hashlib.sha256(local.read_bytes()).hexdigest() == meta["sha256"], "hub_hash_mismatch"
    row = duckdb.connect().execute("SELECT count(*) FROM read_parquet(?)", [str(local)]).fetchone()
    return int(row[0]) if row else 0


def test_a_scheduled_release_keeps_the_grandfathered_and_publishes_every_other_public_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The weekly refresh on a schedule: whatever reaches publish, the release carries the dataset a maintainer kept
    forward unchanged (its old contract version, snapshot and bytes), and publishes the one that passed and the one
    that hasn't from the lake (ADR 0024), stamping what the second still needs. The Space's old code still reads the
    kept one, and so does main's."""
    # The earlier release, built when toy_old's contract was 0.1.0 (before the gate existed).
    old_root = toy_root(tmp_path / "old")
    add_dataset(old_root, "toy_old")
    old_reg = load_registry(old_root)
    old_lake = tmp_path / "old-lake"
    snapshot(old_lake, old_reg, "toy_cases", tmp_path)
    snapshot(old_lake, old_reg, "toy_old", tmp_path)
    previous = tmp_path / "previous"
    with monkeypatch.context() as m:
        m.setattr(golive, "at_release", lambda ds, root: golive.GoLive(True))
        export_public(old_reg, old_lake, str(previous), run_date=OLD_RUN)
    old_rel = json.loads((previous / "manifest.json").read_text())
    old_data = (previous / "toy_old" / "data" / "toy_old.parquet").read_bytes()

    # Now: toy_old's contract moved on to 0.2.0; toy_cases passed the gate; toy_new is public but hasn't.
    root = toy_root(tmp_path / "now")
    add_dataset(root, "toy_old", CONTRACT.replace("version: 0.1.0", "version: 0.2.0"))
    add_dataset(root, "toy_new")
    old_sm = old_rel["sources"]["toy_old"]
    entry = {
        "contract_version": "0.1.0",
        "contract_sha256": old_reg.get("toy_old").contract_sha256,
        "snapshot_id": old_sm["snapshot"]["snapshot_id"],
        "data_sha256": old_rel["files"]["toy_old/data/toy_old.parquet"]["sha256"],
    }
    (root / golive.CONFIG_PATH).write_text(config_text({"toy_old": entry}))
    reg = load_registry(root)
    add_runs(root, [run_doc("toy_cases", reg.get("toy_cases").contract_sha256, n) for n in range(3)])
    write_models(root, "toy_cases")
    reg = load_registry(root)
    assert [reg.get(k).golive.status for k in ("toy_cases", "toy_old", "toy_new")] == [
        "live", "grandfathered", "pending",
    ]  # fmt: skip
    lake = tmp_path / "lake"
    newer = [{**r, "m1": "999"} for r in RECORDS]  # the refresh fetched newer numbers for every source
    for ds_id in ("toy_cases", "toy_old", "toy_new"):
        snapshot(lake, reg, ds_id, tmp_path, newer)

    out = tmp_path / "release"
    rel = export_public(
        reg,
        lake,
        str(out),
        run_date=RUN,
        hub_factory=lambda url: Hub(url=str(previous), cache=tmp_path / "c"),
    )
    assert sorted(rel.hosted) == ["toy_cases", "toy_new", "toy_old"] and rel.carried == ["toy_old"]
    # The kept one is named once, as carried, never again as pending (#837's review).
    assert list(rel.pending) == ["toy_new"] and rel.pending["toy_new"]
    m = json.loads((out / "manifest.json").read_text())
    # The kept dataset: byte for byte, its old contract version and snapshot, stamped as kept, not passed.
    assert (out / "toy_old" / "data" / "toy_old.parquet").read_bytes() == old_data
    kept = m["sources"]["toy_old"]
    assert kept["contract"]["version"] == "0.1.0" and kept["snapshot"] == old_sm["snapshot"]
    assert kept["golive"]["status"] == "grandfathered" and kept["golive"]["ready"] is False
    assert kept["golive"]["contract_sha256"] == entry["contract_sha256"]
    assert kept["build"] is None  # this release's build never read the carried snapshot
    # The one that passed: from this run's lake, under the current contract, stamped ready.
    assert m["sources"]["toy_cases"]["golive"] == {
        "ready": True, "status": "live", "contract_sha256": reg.get("toy_cases").contract_sha256,
        "question_sets": [sha(f"set toy_cases {n}") for n in range(3)], "missing": [],
    }  # fmt: skip
    # The one that hasn't passed: published from this run's lake all the same, stamped with what it still needs,
    # and its card carries the one short note.
    new = m["sources"]["toy_new"]
    assert new["hosted"] and (out / "toy_new" / "data" / "toy_new.parquet").is_file()
    assert (
        new["golive"]["status"] == "pending" and new["golive"]["ready"] is False and new["golive"]["missing"]
    )
    assert golive.CHECKS_PENDING in (out / "toy_new" / "README.md").read_text()
    assert golive.CHECKS_PENDING not in (out / "toy_cases" / "README.md").read_text()

    # The live Space's old code (contract 0.1.0 installed) reads the kept dataset, unchanged.
    assert old_space_reads(out, "toy_old", "0.1.0") == old_space_reads(previous, "toy_old", "0.1.0") > 0
    # Main's code reads it too, though its contract is now 0.2.0, with a note; and reads the one that passed.
    hub = Hub(url=str(out), cache=tmp_path / "cache")
    _, man = hub.snapshot(reg.get("toy_old"))
    assert man.release_contract_version == "0.1.0" and any(
        "served from the copy published on 25 Nov 2026" in n for n in man.notes
    )
    hub.snapshot(reg.get("toy_cases"))
    _, new_man = hub.snapshot(reg.get("toy_new"))  # served, never refused (ADR 0024)
    assert new_man.origin == "hub"


def test_a_release_whose_carried_source_was_changed_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_root = toy_root(tmp_path / "old")
    old_reg = load_registry(old_root)
    old_lake = tmp_path / "old-lake"
    snapshot(old_lake, old_reg, "toy_cases", tmp_path)
    previous = tmp_path / "previous"
    with monkeypatch.context() as m:
        m.setattr(golive, "at_release", lambda ds, root: golive.GoLive(True))
        export_public(old_reg, old_lake, str(previous), run_date=OLD_RUN)
    old_rel = json.loads((previous / "manifest.json").read_text())
    root = toy_root(tmp_path / "now")
    entry = {
        "contract_version": "0.1.0", "contract_sha256": old_reg.get("toy_cases").contract_sha256,
        "snapshot_id": old_rel["sources"]["toy_cases"]["snapshot"]["snapshot_id"], "data_sha256": "0" * 64,
    }  # fmt: skip
    (root / golive.CONFIG_PATH).write_text(config_text({"toy_cases": entry}))
    reg = load_registry(root)
    lake = tmp_path / "lake"
    snapshot(lake, reg, "toy_cases", tmp_path)
    from health_data_registry.publish import PublishCheckFailed

    with pytest.raises(PublishCheckFailed, match="doesn't hold"):
        export_public(
            reg, lake, str(tmp_path / "out"), run_date=RUN,
            hub_factory=lambda url: Hub(url=str(previous), cache=tmp_path / "c"),
        )  # fmt: skip


# ---------------------------------------------------------------------------------------------- readers


def test_the_hub_reads_a_source_released_before_it_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0024: a release whose source carries no go-live stamp, or one that hasn't passed, is read all the same."""
    root = toy_root(tmp_path)
    reg = load_registry(root)
    lake = tmp_path / "lake"
    snapshot(lake, reg, "toy_cases", tmp_path)
    out = tmp_path / "release"
    with monkeypatch.context() as m:
        m.setattr(golive, "at_release", lambda ds, root: golive.GoLive(True))
        export_public(reg, lake, str(out), run_date=RUN)
    rel = json.loads((out / "manifest.json").read_text())
    del rel["sources"]["toy_cases"]["golive"]
    (out / "manifest.json").write_text(json.dumps(rel))
    _, man = Hub(url=str(out), cache=tmp_path / "c").snapshot(reg.get("toy_cases"))
    assert man.origin == "hub" and man.release_id == rel["release_id"]


def test_an_answer_from_a_dataset_that_hasnt_passed_carries_one_short_note(tmp_path: Path) -> None:
    """The answer is given, with the one note beside the review note, said once and nothing more (ADR 0022)."""
    from health_data_registry import tools
    from health_data_registry.registry import DRAFT_NOTE, standing_notes

    root = toy_root(tmp_path)
    reg = load_registry(root)
    ds = reg.get("toy_cases")
    assert not ds.golive.ready and standing_notes(ds) == [DRAFT_NOTE, golive.CHECKS_PENDING]
    lake = tmp_path / "lake"
    snapshot(lake, reg, "toy_cases", tmp_path)
    engine = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    out = engine.query_metric("toy_cases", "case_count", filters={"condition": "Legionellosis"})
    assert out["rows"] and out["caveats"].count(golive.CHECKS_PENDING) == 1
    caveats = tools.list_caveats(reg, source_id="toy_cases", fmt="json")
    assert isinstance(caveats, dict)
    assert ["toy_cases", "automated checks", golive.CHECKS_PENDING] in caveats["rows"]
    listed = tools.list_sources(reg, fmt="json")
    assert isinstance(listed, dict) and "not yet live" not in json.dumps(listed)
    col = listed["columns"].index("automated_checks")
    assert listed["rows"][0][col] == "not passed yet"
    # Once it passes, the note goes.
    import dataclasses

    passed = dataclasses.replace(ds, golive=golive.GoLive(True))
    assert golive.CHECKS_PENDING not in standing_notes(passed)


def test_the_real_registry_publishes_every_licence_allowed_dataset() -> None:
    """Every `hosting: public` dataset (which needs a licence that allows redistribution) is in the release plan;
    no restricted licence is (hard rule 10)."""
    from health_data_registry.publish import golive_plan

    reg = load_registry(REPO)
    planned = set(golive_plan(reg))
    assert planned == {ds.id for ds in reg if ds.entry.hosted}
    assert all(reg.get(i).entry.licence.redistribution for i in planned)
    assert not any(ds.entry.hosted for ds in reg if not ds.entry.licence.redistribution)


# ---------------------------------------------------------------------------------------------- the fix round (#398)


def test_the_committed_config_pins_every_threshold_and_weight() -> None:
    """A config change that loosens the gate (partly correct as full credit, a wide number tolerance, a set of
    declines) must show up here, not only as a number in a reviewed diff."""
    cfg = golive.load_config(REPO)
    q, s = cfg.question_sets, cfg.scoring
    assert (q.min_questions, q.min_answer_share) == (12, 0.6)
    assert (s.correct, s.partly_correct, s.number_tolerance) == (1.0, 0.5, 0.005)
    doc = yaml.safe_load(config_text())
    with pytest.raises(ValueError, match="less than scoring.correct"):
        golive.Config.model_validate({**doc, "scoring": {**doc["scoring"], "partly_correct": 1.0}})


def test_credit_and_answers_count_only_scored_questions(tmp_path: Path) -> None:
    doc = run_doc("toy_cases", sha("c"), 1) | {"not_scored": 8, "correct": 12, "answered": 7}
    doc |= {"score": golive.rate(12, 7), "answered_rate": golive.rate(7, 7)}
    bad = golive.check_run(golive.Run(seq=1, **doc))
    assert any("correct (12) is not between 0 and the 7 scored questions" in b for b in bad)
    with pytest.raises(golive.GoLiveError, match="scored questions"):
        golive.record(tmp_path / "ops", doc)


def test_a_log_behind_the_export_records_nothing_and_keeps_the_set_unused(tmp_path: Path) -> None:
    exported = [golive.record(tmp_path / "elsewhere", run_doc("toy_cases", sha("c"), n)) for n in range(2)]
    ops = tmp_path / "ops"
    with pytest.raises(golive.GoLiveError, match="don't match the 2 runs already exported"):
        golive.record(ops, run_doc("toy_cases", sha("c"), 5), exported=exported)
    assert golive.read_log(ops) == ()
    # A log that holds the export records the next run after it.
    for d in (run_doc("toy_cases", sha("c"), n) for n in range(2)):
        golive.record(ops, d)
    assert golive.record(ops, run_doc("toy_cases", sha("c"), 5), exported=exported).seq == 3


def test_a_clinician_never_sees_why_the_records_broke(tmp_path: Path) -> None:
    """Hard rule 12: one plain sentence in every answer; the technical reason goes to validate."""
    root = toy_root(tmp_path)
    (root / golive.CONFIG_PATH).unlink()
    reg = load_registry(root)
    ds = reg.get("toy_cases")
    assert ds.golive.missing == (golive.UNREADABLE,)
    from health_data_registry.registry import standing_notes

    assert golive.CHECKS_PENDING in standing_notes(ds) and not any("Errno" in n for n in standing_notes(ds))
    assert any("Errno" in p or "No such file" in p for p in reg.golive_problems)  # validate still says why
    assert golive.at_release(ds, root).missing == (golive.UNREADABLE,)


def _with(ds: Any, ready: golive.GoLive) -> Any:
    from dataclasses import replace

    return replace(ds, golive=ready)


def test_a_kept_dataset_stays_kept_after_it_passes_until_its_entry_is_removed(tmp_path: Path) -> None:
    root = toy_root(tmp_path)
    reg = load_registry(root)
    entry = {"contract_version": "0.1.0", "contract_sha256": sha("old text"), "snapshot_id": "s1",
             "data_sha256": sha("data")}  # fmt: skip
    (root / golive.CONFIG_PATH).write_text(config_text({"toy_cases": entry}))
    add_runs(root, [run_doc("toy_cases", reg.get("toy_cases").contract_sha256, n) for n in range(3)])
    ds = load_registry(root).get("toy_cases")
    assert ds.golive.ready and ds.golive.status == "live" and ds.golive.grandfathered is not None
    sm = {"contract": {"version": "0.1.0"}, "snapshot": {"snapshot_id": "s1"}}
    files = {"toy_cases/data/toy_cases.parquet": {"sha256": sha("data")}}
    # A release made before it passed still carries the kept copy: still read, with a note saying it passed.
    assert golive.grandfathered_match(ds, sm, files)
    note = golive.kept_note(ds)
    assert (
        note.startswith("This source has passed the go-live checks")
        and "copy published on 25 Nov 2026" in note
    )
    assert golive.copy_words("hf://x@release-2026-02-30") == "an earlier published copy"  # no such day
    assert golive.copy_words("hf://x@release-2026-11-25.2") == "the copy published on 25 Nov 2026"
    assert golive.copy_words(None) == "an earlier published copy"
    # Hard rule 17: a physician's reply never names a release tag or a contract version.
    assert "release" not in note and "version" not in note and "contract" not in note
    # A release that names another contract text for it is not the kept copy.
    other = {**sm, "contract": {"version": "0.1.0", "sha256": sha("another text")}}
    assert not golive.grandfathered_match(ds, other, files)
    assert golive.grandfathered_match(
        ds, {**sm, "contract": {"version": "0.1.0", "sha256": sha("old text")}}, files
    )
    # A release that can't publish it from the lake (a model is missing) carries the kept copy forward instead.
    at = golive.at_release(ds, root)
    assert at.status == "grandfathered" and at.grandfathered_from == HUB_URL


def test_a_carried_file_name_stays_inside_its_folder() -> None:
    from health_data_registry.publish import _carried_name_ok

    for good in ("README.md", "data/toy_cases.parquet", "LICENCE.txt"):
        assert _carried_name_ok(good)
    for bad in ("", "/etc/x", "../x", "data/../../x", "./x", "a//b", "manifest.json", "a\\b", 3):
        assert not _carried_name_ok(bad)


def test_a_carried_source_keeps_its_earlier_build_as_a_record_only(tmp_path: Path) -> None:
    from health_data_registry.publish import Carried, _carry

    reg = load_registry(toy_root(tmp_path))
    ds = reg.get("toy_cases")
    src = tmp_path / "card.md"
    src.write_text("card")
    old_build = {"build_id": "b-1", "manifest": "build.json", "sha256": sha("build")}
    sm = {"release_id": "old", "run_date": OLD_RUN, "build": old_build, "files": {"README.md": {}}}
    folder = tmp_path / "out" / ds.id
    folder.mkdir(parents=True)
    ready = golive.GoLive(False, ("not yet",))
    got = _carry(Carried(sm, {"README.md": src}), ds, ready, folder, release="new", run_date=RUN)
    assert got["build"] is None and got["carried_build"] == old_build
    assert (got["release_id"], got["run_date"]) == ("new", RUN) and (
        folder / "README.md"
    ).read_text() == "card"


def _served(reg: Registry, live: dict[str, bool]) -> Registry:
    """The registry with these datasets' go-live state set, so a test never depends on the readiness export."""
    import dataclasses

    gone = {i: dataclasses.replace(reg.get(i), golive=golive.GoLive(ok, () if ok else ("a test says so",)))
            for i, ok in live.items()}  # fmt: skip
    return dataclasses.replace(reg, datasets={**reg.datasets, **gone})


def test_the_hosted_engine_answers_from_a_source_that_hasnt_passed(tmp_path: Path) -> None:
    """#713, under ADR 0024: a source that hasn't passed the go-live checks was refused on the hosted server. Now it
    is read like any other, and its answer carries the one note; a source that passed carries none."""
    from health_data_registry import analysis, tools
    from tests.smoke.fixtures import build_journey

    j = build_journey(tmp_path)
    reg = _served(j.registry, {"cdc_nndss_weekly": False, "census_county_pop": True})
    eng = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    out = analysis.get_rate(
        reg, eng, condition="Candida auris", year=2024, locations=["Michigan"], fmt="json"
    )
    assert isinstance(out, dict) and "refused" not in out and out["rows"], out
    assert f"cdc_nndss_weekly: {golive.CHECKS_PENDING}" in out["notes"]
    assert f"census_county_pop: {golive.CHECKS_PENDING}" not in out["notes"]
    assert "not yet live" not in json.dumps(out) and "isn't yet live" not in json.dumps(out)
    series = tools.get_series(reg, eng, condition="Candida auris", locations=["Michigan"], fmt="json")
    assert isinstance(series, dict) and series.get("rows"), series
    assert f"cdc_nndss_weekly: {golive.CHECKS_PENDING}" in series["notes"]


def test_the_discovery_tools_name_a_source_that_hasnt_passed_as_any_other(tmp_path: Path) -> None:
    """A source that hasn't passed is found and judged as any other, on the hosted engine and off it: no 'not
    yet live' marker, no publisher's page in place of figures."""
    from health_data_registry import tools

    reg = load_registry(REPO)
    wnv = reg.get("cdc_arbonet_wnv")
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=False)
    for engine in (eng, None):
        found = tools.search_datasets(reg, topic="West Nile virus", engine=engine, fmt="json")
        assert isinstance(found, dict) and any(r[0] == "cdc_arbonet_wnv" for r in found["rows"]), found
        asked = tools.suggest_datasets(
            reg, "West Nile virus cases in Michigan by year", engine=engine, fmt="json"
        )
        assert isinstance(asked, dict)
        row = next(r for r in asked["rows"] if r[0] == "cdc_arbonet_wnv")
        assert row[1] in ("yes", "unknown", "no")
        for out in (found, asked):
            assert "not yet live" not in json.dumps(out)
    listed = tools.list_sources(reg, eng, condition="West Nile virus", fmt="json")
    assert isinstance(listed, dict)
    row = next(r for r in listed["rows"] if r[0] == "cdc_arbonet_wnv")
    assert row[listed["columns"].index("automated_checks")] == wnv.golive.summary()


def test_a_covariate_is_judged_the_same_on_the_hosted_engine(tmp_path: Path) -> None:
    """Review of #800, under ADR 0024: a covariate beside a disease source that hasn't passed is judged as it is off
    the hosted path (hard rule 11 still holds: it never answers on its own)."""
    from health_data_registry import tools

    reg = _served(load_registry(REPO), {"cdc_svi_county": True, "mdhhs_measles_county": False})
    q = "measles by county and social vulnerability"
    plain = tools.suggest_datasets(reg, q, fmt="json")
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=False)
    hosted = tools.suggest_datasets(reg, q, engine=eng, fmt="json")
    assert isinstance(plain, dict) and isinstance(hosted, dict)
    local, rows = ({r[0]: r[1] for r in o["rows"]} for o in (plain, hosted))
    assert local["cdc_svi_county"] == "unknown" and rows["mdhhs_measles_county"] != "not yet live"
    assert rows["cdc_svi_county"] != "yes"  # never the one source that fits on its own


def test_a_refusal_with_no_source_says_not_to_fill_from_news_or_memory() -> None:
    """When the registry has nothing, the answer says so and never presents news or memory as surveillance data."""
    from health_data_registry import server, tools

    out = tools.search_datasets(load_registry(REPO), topic="zzqxw", fmt="json")
    assert isinstance(out, dict) and out.get("refused") == "no_dataset_matched"
    assert tools.NO_DATA_HERE in out["next_step"]
    assert "news reports or memory as surveillance data" in tools.NO_DATA_HERE
    assert "news reports or memory as surveillance data" in " ".join(server.INSTRUCTIONS.split())
    assert "not yet live" not in server.INSTRUCTIONS
    assert "hasn't yet passed the registry's automated test questions is still an answer" in " ".join(
        server.INSTRUCTIONS.split()
    )


def test_what_a_physician_reads_about_going_live_never_says_contract(tmp_path: Path) -> None:
    """#728: the go-live reason sits beside DRAFT_NOTE in list_caveats and list_sources, which no longer say
    "contract" (hard rule 17); this reason doesn't either."""
    ds = load_registry(toy_root(tmp_path)).get("toy_cases")
    assert ds.golive.missing and all("contract" not in m for m in ds.golive.missing)
    assert any(
        "runs of new physicians' questions have passed for how this source's figures are read now" in m
        for m in ds.golive.missing
    )


def test_the_release_log_names_what_each_pending_source_still_needs(tmp_path: Path) -> None:
    """The release gate's log keeps, for maintainers, what each source served without passing still needs."""
    from health_data_registry.release_gate import _golive_lines, golive_summary

    reg = load_registry(toy_root(tmp_path))
    summary = golive_summary(reg)
    assert summary["passed"] == [] and summary["kept_until_passed"] == []
    assert list(summary["pending"]) == ["toy_cases"] and summary["pending"]["toy_cases"]
    lines = _golive_lines(summary)
    assert "Served, checks not passed yet: toy_cases: " in lines and "left out" not in lines


def test_the_note_is_short_and_never_says_more_than_that(tmp_path: Path) -> None:
    """ADR 0022 and 0023: one short sentence, in a physician's words, with no contract, version, run count or
    threshold; a kept copy's note doesn't say it a second time."""
    note = golive.CHECKS_PENDING
    assert note.count(". ") == 0 and note.endswith(".") and len(note) < 160
    assert not any(w in note.lower() for w in ("contract", "eval", "version", "%", "live", "gate"))
    assert not any(c.isdigit() for c in note)
    root = toy_root(tmp_path)
    (root / golive.CONFIG_PATH).write_text(config_text({"toy_cases": {
        "contract_version": "0.1.0", "contract_sha256": "0" * 64, "snapshot_id": "s", "data_sha256": "0" * 64,
    }}))  # fmt: skip
    ds = load_registry(root).get("toy_cases")
    assert ds.golive.status == "grandfathered"
    assert "check" not in golive.kept_note(ds) and "25 Nov 2026" in golive.kept_note(ds)


# ---------------------------------------------------------------------------------------------- the fix round (#837)


def test_an_export_whose_go_live_config_cant_be_read_publishes_nothing(tmp_path: Path) -> None:
    """sharp-edges and /code-review on #837: an unreadable config would drop the grandfathered entries, and the kept
    sources would be rebuilt from the lake under their current contracts. The export refuses instead."""
    from health_data_registry.publish import PublishCheckFailed

    root = toy_root(tmp_path)
    (root / golive.CONFIG_PATH).write_text("question_sets: [not, a, mapping]\n")
    reg = load_registry(root)
    lake = tmp_path / "lake"
    snapshot(lake, reg, "toy_cases", tmp_path)
    with pytest.raises(PublishCheckFailed, match="go-live records can't be read"):
        export_public(reg, lake, str(tmp_path / "out"), run_date=RUN)
    assert not (tmp_path / "out" / "manifest.json").exists()


def test_a_pending_source_with_no_lake_copy_is_listed_and_never_stops_the_export(tmp_path: Path) -> None:
    """/code-review on #837: one newly hosted source with no usable copy this week is listed, with why, and every
    other source is still published."""
    root = toy_root(tmp_path)
    add_dataset(root, "toy_new")
    reg = load_registry(root)
    lake = tmp_path / "lake"
    snapshot(lake, reg, "toy_cases", tmp_path)  # toy_new has no snapshot
    out = tmp_path / "out"
    rel = export_public(reg, lake, str(out), run_date=RUN)
    assert rel.hosted == ["toy_cases"] and list(rel.not_published) == ["toy_new"]
    m = json.loads((out / "manifest.json").read_text())
    assert not m["sources"]["toy_new"]["hosted"] and "no snapshot" in m["sources"]["toy_new"]["not_published"]
    assert "no checked copy of it to publish" in (out / "toy_new" / "README.md").read_text()


def test_a_passed_source_with_no_lake_copy_still_stops_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source that passed is published from the lake or the export stops, as before ADR 0024."""
    from health_data_registry.publish import PublishCheckFailed

    reg = load_registry(toy_root(tmp_path))
    monkeypatch.setattr(golive, "at_release", lambda ds, root: golive.GoLive(True))
    with pytest.raises(PublishCheckFailed, match="no snapshot"):
        export_public(reg, tmp_path / "empty-lake", str(tmp_path / "out"), run_date=RUN)


def test_the_hosted_engine_reads_a_restricted_source_that_hasnt_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0027: no question set holds a source back on the hosted server, restricted ones included."""
    reg = load_registry(REPO)
    ds = next(d for d in reg if not d.entry.hosted and not d.golive.ready and d.entry.tier == "live")
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=True, hosted=True)
    read: list[str] = []
    monkeypatch.setattr(eng, "_fetch_live", lambda d, fallback=None: read.append(d.id))
    monkeypatch.setattr(eng, "_reconnect", lambda: None)
    eng._obtain(ds)
    assert read == [ds.id]


def test_a_source_is_switched_off_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = toy_root(tmp_path)
    add_dataset(root, "toy_new")
    reg = load_registry(root)
    monkeypatch.delenv("HDR_SOURCES_OFF", raising=False)
    assert reg.switched() is reg
    monkeypatch.setenv("HDR_SOURCES_OFF", "toy_new")
    # What is off is readable in the hosted log, whose filter withholds every other logger's words.
    served = hosted._served(reg)
    assert set(reg.datasets) - set(served.datasets) == {"toy_new"}
    said = next(r for r in caplog.records if "switched off" in r.getMessage())
    assert hosted.PrivacyFilter().filter(said) and "HDR_SOURCES_OFF: toy_new" in said.getMessage()
    # A mistyped id never leaves a source on unnoticed: the server doesn't start, and says which.
    monkeypatch.setenv("HDR_SOURCES_OFF", "toy_new; [no_such_source]")
    with pytest.raises(hosted.StartRefused, match="no_such_source"):
        hosted._served(reg)
    assert "toy_new" in reg.datasets  # validate, refresh and publishing see every source


def test_a_release_built_from_another_contract_text_carries_the_note(tmp_path: Path) -> None:
    """/code-review and sharp-edges on #837: the checks passed for how a source's figures are read now; a release
    built from another contract text carries the note, so it is never said to have passed for that copy."""
    import dataclasses

    from health_data_registry.hub import release_checks_note

    ds = dataclasses.replace(load_registry(toy_root(tmp_path)).get("toy_cases"), golive=golive.GoLive(True))
    same = {"contract": {"version": "0.1.0", "sha256": ds.contract_sha256}}
    other = {"contract": {"version": "0.1.0", "sha256": "0" * 64}}
    assert (
        release_checks_note(ds, same) == []
        and release_checks_note(ds, {"contract": {"version": "0.1.0"}}) == []
    )
    assert release_checks_note(ds, other) == [golive.CHECKS_PENDING]
    pending = dataclasses.replace(ds, golive=golive.GoLive(False, ("x",)))
    assert release_checks_note(pending, other) == []  # standing_notes says it already; never twice


def test_hosted_discovery_shows_a_release_published_before_it_passed_as_servable(tmp_path: Path) -> None:
    """#814, under ADR 0024: a hub release published before its source passed the go-live checks is read like any
    other, so discovery never marks it not yet live (#868 made discovery and reads agree by refusing both; now
    neither refuses)."""
    from health_data_registry import tools
    from tests.contract_compatibility_helpers import _release

    ds_id = "cdc_arbonet_wnv"
    reg = _served(load_registry(REPO), {ds_id: True})
    ds = reg.get(ds_id)
    release = _release(tmp_path / "release", ds_id, ds.contract.version, ds.contract_sha256)
    assert golive.STAMP_KEY not in json.loads((release / "manifest.json").read_text())["sources"][ds_id]
    hub = Hub(url=str(release), cache=tmp_path / "c")
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=hub, fetch_at_run_time=False, hosted=True)
    assert hub.why_unreadable(ds) is None and eng.not_served_reason(ds_id) is None
    found = tools.search_datasets(reg, topic="West Nile virus", engine=eng, fmt="json")
    asked = tools.suggest_datasets(reg, "West Nile virus cases in Michigan by year", engine=eng, fmt="json")
    listed = tools.list_sources(reg, eng, condition="West Nile virus", fmt="json")
    assert isinstance(found, dict) and isinstance(asked, dict) and isinstance(listed, dict)
    assert any(r[0] == ds_id for r in found["rows"])
    assert next(r for r in asked["rows"] if r[0] == ds_id)[1] in ("yes", "unknown", "no")
    row = next(r for r in listed["rows"] if r[0] == ds_id)
    assert row[listed["columns"].index("automated_checks")] == "passed"
    for out in (found, asked, listed):
        assert "not yet live" not in json.dumps(out)


def test_hosted_discovery_fails_closed_under_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#868's review, kept: running out of time while discovery asks the hub release about a source stops the call
    (deadline.DeadlineExceeded), never reads as servable."""
    from health_data_registry import deadline
    from tests.contract_compatibility_helpers import _release

    reg = _served(load_registry(REPO), {"cdc_arbonet_wnv": True})
    ds = reg.get("cdc_arbonet_wnv")
    release = _release(tmp_path / "release", ds.id, ds.contract.version, ds.contract_sha256)
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=Hub(url=str(release), cache=tmp_path / "c"),
                 fetch_at_run_time=False, hosted=True)  # fmt: skip

    def out_of_time(self: Hub, d: Any) -> None:
        raise deadline.DeadlineExceeded()

    monkeypatch.setattr(Hub, "why_unreadable", out_of_time)
    with deadline.call_deadline(60), pytest.raises(deadline.DeadlineExceeded):
        eng.not_served_reason(ds.id)


# ---------------------------------------------------------------------------------------------- #409


def dbt_record(target: Path, models: dict[str, str | None], tests: dict[str, tuple[str, str | None]]) -> None:
    """A dbt build's record: each model by name with its status (None: left out of the run), each test by name with
    the model it is attached to and its status."""
    target.mkdir(parents=True, exist_ok=True)
    nodes: dict[str, Any] = {f"model.p.{m}": {"resource_type": "model", "name": m} for m in models}
    nodes |= {f"test.p.{t}": {"resource_type": "test", "name": t, "depends_on": {"nodes": [f"model.p.{m}"]}}
              for t, (m, _) in tests.items()}  # fmt: skip
    results = [{"unique_id": f"model.p.{m}", "status": st} for m, st in models.items() if st is not None]
    results += [{"unique_id": f"test.p.{t}", "status": st} for t, (_, st) in tests.items() if st is not None]
    (target / "manifest.json").write_text(json.dumps({"nodes": nodes}))
    (target / "run_results.json").write_text(json.dumps({"results": results}))


def test_the_model_layers_are_judged_from_the_dbt_build_not_the_files(tmp_path: Path) -> None:
    """#409: a model file on disk counts only when the judged build built it and every test on it passed or warned."""
    root = toy_root(tmp_path)
    write_models(root, "toy_cases")
    ds = load_registry(root).get("toy_cases")
    cfg = golive.load_config(root)
    assert golive.missing_models(ds, root, cfg) == []  # no build record: the files alone
    target = root / golive.DBT_TARGET
    dbt_record(target, {"stg_toy_cases": "success", "int_toy_cases": "error", "fct_toy_cases": None},
               {"not_null_stg": ("stg_toy_cases", "warn")})  # fmt: skip
    got = golive.missing_models(ds, root, cfg)
    assert got == [
        "the intermediate model int_toy_cases did not build (error)",
        "the mart model fct_toy_cases was not in the judged dbt build",
    ]
    dbt_record(target, {"stg_toy_cases": "success", "int_toy_cases": "success", "fct_toy_cases": "success"},
               {"unique_fct": ("fct_toy_cases", "fail"), "rule_int": ("int_toy_cases", None)})  # fmt: skip
    got = golive.missing_models(ds, root, cfg)
    assert got == [
        "the intermediate model int_toy_cases has a test that was not run: rule_int",
        "the mart model fct_toy_cases has a test that did not pass (fail): unique_fct",
    ]
    (target / "manifest.json").write_text("not json")
    assert len(golive.missing_models(ds, root, cfg)) == 3  # an unreadable record builds nothing


def test_a_record_from_a_compile_or_test_run_judges_no_model(tmp_path: Path) -> None:
    root = toy_root(tmp_path)
    write_models(root, "toy_cases")
    ds = load_registry(root).get("toy_cases")
    cfg = golive.load_config(root)
    target = root / golive.DBT_TARGET
    target.mkdir(parents=True)
    (target / "manifest.json").write_text(json.dumps({"nodes": {}}))
    for which, judged in (("compile", False), ("test", False), ("build", True)):
        (target / "run_results.json").write_text(json.dumps({"args": {"which": which}, "results": []}))
        assert bool(golive.missing_models(ds, root, cfg)) is judged, which
