"""The go-live gate (hard rule 17, golive.py): nothing goes live without the review and three passing runs, the
datasets a maintainer kept live are carried forward unchanged, and every reader enforces it.

Every test here asks for `golive_enforced`, so the real gate runs (conftest's _golive_gate_passed stands it aside
for every other test). Synthetic data only (hard rule 5)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from health_data_registry import golive
from health_data_registry.hub import Hub, HubError
from health_data_registry.publish import export_public
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CONTRACT, RECORDS, raw_fetch
from tests.test_publish import write_hub_registry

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
    # A committed ci block names the real models, which runs recorded here don't use (Run.passes).
    doc.pop("ci", None)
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
    gf = cfg.grandfathered
    assert gf is not None and gf.release.endswith("@release-2026-11-25") and gf.decided == "2026-12-02"
    assert sorted(gf.datasets) == [
        "cdc_haicviz_cdi", "cdc_nhsn_ar_hai", "cdc_nndss_weekly", "cdc_respnet", "census_county_pop",
    ]  # fmt: skip
    assert {e.contract_version for e in gf.datasets.values()} == {"0.1.0"}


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
def test_nothing_goes_live_without_three_passing_runs_which_are_its_review(
    tmp_path: Path, passing: int
) -> None:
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
    assert got.served_hosted is got.ready  # not grandfathered: the hosted server serves only what passed
    # The passing runs are the review (hard rule 3): no maintainer's decision is needed, and a draft until then.
    assert ds.entry.status == ("reviewed" if got.ready else "draft")
    if not got.ready:
        assert got.summary().startswith("not yet live: ")
    at_release = golive.at_release(ds, root)
    assert not at_release.ready  # no dbt models in this registry: a release never takes it
    assert any("no mart model" in m for m in at_release.missing)


def test_an_unreadable_config_makes_nothing_live(tmp_path: Path) -> None:
    root = toy_root(tmp_path)
    (root / golive.CONFIG_PATH).write_text("question_sets: {required_passing_sets: 0}\n")
    reg = load_registry(root)
    assert reg.golive_problems and not any(ds.golive.ready or ds.golive.served_hosted for ds in reg)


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


def test_a_scheduled_release_keeps_the_grandfathered_and_adds_only_what_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The weekly refresh on a schedule: whatever reaches publish, the release carries the dataset a maintainer kept
    live forward unchanged (its old contract version, snapshot and bytes), adds the one that passed the gate, and
    leaves the one that didn't out, saying why. The Space's old code still reads the kept one, and so does main's."""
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
        "live", "grandfathered", "not_live",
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
    assert sorted(rel.hosted) == ["toy_cases", "toy_old"] and rel.carried == ["toy_old"]
    assert list(rel.not_live) == ["toy_new"] and rel.not_live["toy_new"]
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
    # The one that didn't: listed, no data, and the card says why.
    assert not m["sources"]["toy_new"]["hosted"] and not (out / "toy_new" / "data").exists()
    assert "not live yet" in (out / "toy_new" / "README.md").read_text()

    # The live Space's old code (contract 0.1.0 installed) reads the kept dataset, unchanged.
    assert old_space_reads(out, "toy_old", "0.1.0") == old_space_reads(previous, "toy_old", "0.1.0") > 0
    # Main's code reads it too, though its contract is now 0.2.0, with a note; and reads the one that passed.
    hub = Hub(url=str(out), cache=tmp_path / "cache")
    _, man = hub.snapshot(reg.get("toy_old"))
    assert man.release_contract_version == "0.1.0" and any(
        "hasn't passed the go-live checks yet" in n for n in man.notes
    )
    hub.snapshot(reg.get("toy_cases"))
    with pytest.raises(HubError) as e:
        hub.snapshot(reg.get("toy_new"))
    assert e.value.code == "not_on_hub"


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


def test_the_hub_refuses_a_source_released_before_it_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    with pytest.raises(HubError) as e:
        Hub(url=str(out), cache=tmp_path / "c").snapshot(reg.get("toy_cases"))
    assert e.value.code == "not_live" and "not yet live on this server" in str(e.value)
    assert "Next step" in str(e.value)


def test_the_hosted_engine_refuses_a_dataset_that_is_not_live(tmp_path: Path) -> None:
    reg = load_registry(toy_root(tmp_path))
    engine = Engine(
        registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=False, require_live=True
    )
    with pytest.raises(QueryRefused) as e:
        engine._obtain(reg.get("toy_cases"))
    assert e.value.code == "not_live" and "not yet live on this server" in str(e.value)
    # The stdio server reads it, and says it isn't live.
    from health_data_registry import tools

    out = tools.list_sources(reg, fmt="json")
    assert "not yet live" in json.dumps(out)


def test_the_real_registry_serves_only_the_grandfathered_five_hosted_today() -> None:
    reg = load_registry(REPO)
    gf = golive.load_config(REPO).grandfathered
    assert gf is not None
    assert sorted(ds.id for ds in reg if ds.golive.served_hosted) == sorted(gf.datasets)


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
    assert "Errno" not in golive.not_live_message(ds.entry.title, "; ".join(ds.golive.missing))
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


def test_the_hosted_engine_answers_from_a_live_source_beside_one_not_live(tmp_path: Path) -> None:
    """#713: on the hosted server (require_live) get_rate picked cdc_nndss_annual_tables, which isn't live, and
    refused, though cdc_nndss_weekly (live) answers. A source not live is left out with a note naming it (hard rule
    2) and the live one answers; with no live source the answer is the not_live refusal, never an empty answer."""
    from health_data_registry import analysis
    from tests.smoke.fixtures import build_journey

    j = build_journey(tmp_path)
    reg = _served(
        j.registry, {"cdc_nndss_weekly": True, "cdc_nndss_annual_tables": False, "census_county_pop": True}
    )
    eng = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False, require_live=True)
    out = analysis.get_rate(
        reg, eng, condition="Candida auris", year=2024, locations=["Michigan"], fmt="json"
    )
    assert isinstance(out, dict) and "refused" not in out, out
    assert {r[11] for r in out["rows"]} == {"cdc_nndss_weekly"}
    said = [n for n in out["notes"] if "cdc_nndss_annual_tables" in n]
    assert said and "also matches this condition, but isn't yet live on this server" in said[0]
    assert "just now" not in said[0] and "holds this" not in said[0]
    two = analysis.compare_rates(reg, eng, condition="C. auris (clinical cases)", location="Michigan", year=2024,
                                 other_year=2023, fmt="json")  # fmt: skip
    # The fixture has no 2023 count, so compare_rates returns what each side holds and says why there is no ratio
    # (ADR 0018), never not_live. Unread's own wording: beside a refusal, the source not live is named without "left
    # out of this answer" (there is no answer).
    assert isinstance(two, dict) and two.get("refused") is None, two
    assert any(
        n.startswith("No rate ratio or difference is worked out: Michigan in 2023") for n in two["notes"]
    )
    unread = analysis.Unread()
    unread.add(reg.get("cdc_nndss_annual_tables"), QueryRefused("not_live", "n"))
    assert (
        "also matches this condition, but isn't yet live on this server, so it wasn't read"
        in unread.sentences()
    )
    assert "this answer" not in unread.sentences() and "left out of this answer" in unread.notes()[0]
    only = analysis.get_rate(reg, eng, condition="Candida auris", year=2024, locations=["Michigan"],
                             source_id="cdc_nndss_annual_tables", fmt="json")  # fmt: skip
    assert isinstance(only, dict) and only.get("refused") == "not_live", only  # no live source: still refused


def test_the_hosted_discovery_tools_name_a_matching_source_not_live_without_figures(tmp_path: Path) -> None:
    """A physician asked the hosted server about West Nile virus in Michigan and was told there was no data; the
    answer was then filled from news reports. CDC ArboNET is catalogued but not live: search_datasets,
    suggest_datasets and list_sources name it, marked not live here yet, with its publisher and the publisher's own
    page, and give no figure from it."""
    from health_data_registry import tools

    reg = load_registry(REPO)
    wnv = reg.get("cdc_arbonet_wnv")
    assert not wnv.golive.served_hosted  # if it goes live, pick another catalogued source that isn't
    page = wnv.entry.source.landing_url
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=False, require_live=True)

    found = tools.search_datasets(reg, topic="West Nile virus", engine=eng, fmt="json")
    assert isinstance(found, dict) and "refused" not in found, found
    found_row = next(r for r in found["rows"] if r[0] == "cdc_arbonet_wnv")
    why = found_row[5]
    assert why.startswith(tools.NOT_LIVE_HERE) and why.endswith(page) and f"({wnv.entry.agency})" in why
    assert tools.NOT_LIVE_HERE_NOTE in found["notes"] and "primary source" not in tools.NOT_LIVE_HERE_NOTE

    asked = tools.suggest_datasets(reg, "West Nile virus cases in Michigan by year", engine=eng, fmt="json")
    assert isinstance(asked, dict)
    row = next(r for r in asked["rows"] if r[0] == "cdc_arbonet_wnv")
    # Never "no", which read as "no data here"; its unknown coverage of Michigan stays said, with its next step.
    assert row[1] == f"{tools.NOT_LIVE_HERE}; unknown" and row[2].endswith(page) and "Michigan" in row[2]
    assert tools.NOT_LIVE_HERE_NOTE in asked["notes"]
    assert any(n.startswith("Next step: no source is marked as fitting") for n in asked["notes"])
    # Deaths: the note naming what this registry holds never names a source get_series would refuse.
    deaths = tools.suggest_datasets(reg, "West Nile virus deaths in Michigan", engine=eng, fmt="json")
    assert isinstance(deaths, dict)
    held = next(n for n in deaths["notes"] if n.startswith("This registry holds observed figures only"))
    assert "cdc_arbonet_wnv" not in held

    listed = tools.list_sources(reg, eng, condition="West Nile virus", fmt="json")
    assert isinstance(listed, dict)
    live = listed["columns"].index("live")
    row = next(r for r in listed["rows"] if r[0] == "cdc_arbonet_wnv")
    assert row[live].startswith(tools.NOT_LIVE_HERE) and row[live].endswith(page)
    assert row[live].count("not yet live") == 1  # one term, said once
    # No figures: nothing was read for it, so it carries no fetch time, no raw hash and no snapshot.
    for out, r in ((found, found_row), (listed, row)):
        cols = out["columns"]
        assert r[cols.index("retrieved_at")] == "not fetched yet"
        assert r[cols.index("audit_raw_sha256")] == "not fetched yet"

    # The stdio server and the CLI (no require_live) are unchanged: no 'not live here yet' marker.
    local = tools.search_datasets(reg, topic="West Nile virus", fmt="json")
    assert isinstance(local, dict) and not any(tools.NOT_LIVE_HERE in r[5] for r in local["rows"])


def test_the_gate_still_refuses_figures_from_a_source_not_live_and_names_its_page(tmp_path: Path) -> None:
    """Discovery names a source not live; the gate itself is unchanged: get_series and get_rate give no figure
    from it, and the refusal's next step is the publisher's own page."""
    from health_data_registry import analysis, tools
    from tests.smoke.fixtures import build_journey

    j = build_journey(tmp_path)
    reg = _served(
        j.registry, {"cdc_nndss_weekly": True, "cdc_nndss_annual_tables": False, "census_county_pop": True}
    )
    page = reg.get("cdc_nndss_annual_tables").entry.source.landing_url
    eng = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False, require_live=True)
    with pytest.raises(QueryRefused) as e:
        eng._obtain(reg.get("cdc_nndss_annual_tables"))
    assert (
        e.value.code == "not_live"
        and "To get the figures now: the figures are on the publisher's page" in str(e.value)
    )
    assert str(e.value).endswith(page) and "use list_sources" in str(e.value)  # beside the existing next step

    rate = analysis.get_rate(reg, eng, condition="Candida auris", year=2024, locations=["Michigan"],
                             source_id="cdc_nndss_annual_tables", fmt="json")  # fmt: skip
    assert isinstance(rate, dict) and rate.get("refused") == "not_live" and not rate.get("rows"), rate
    assert page in json.dumps(rate)
    series = tools.get_series(reg, eng, condition="Candida auris", locations=["Michigan"],
                              source_id="cdc_nndss_annual_tables", fmt="json")  # fmt: skip
    assert isinstance(series, dict) and not series.get("rows"), series
    assert "refused" in series and page in json.dumps(series)


def test_a_covariate_is_never_fitting_beside_only_a_disease_source_not_live(tmp_path: Path) -> None:
    """Review of #800: covariates were paired with disease sources before those were marked not yet live, so a
    live covariate could stand as the one source that may fit, beside a disease source that gives no figures here
    (hard rule 11: a covariate never answers on its own)."""
    from health_data_registry import tools

    reg = _served(load_registry(REPO), {"cdc_svi_county": True, "mdhhs_measles_county": False})
    q = "measles by county and social vulnerability"
    plain = tools.suggest_datasets(reg, q, fmt="json")
    assert isinstance(plain, dict)
    local = {r[0]: r for r in plain["rows"]}
    assert local["cdc_svi_county"][1] == "unknown"  # beside the measles source, off the hosted path
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=False, require_live=True)
    out = tools.suggest_datasets(reg, q, engine=eng, fmt="json")
    assert isinstance(out, dict)
    rows = {r[0]: r for r in out["rows"]}
    assert rows["mdhhs_measles_county"][1] == f"{tools.NOT_LIVE_HERE}; unknown"
    assert rows["cdc_svi_county"][1] == "no" and "never answers on its own" in rows["cdc_svi_county"][2]


def test_a_refusal_with_no_source_says_not_to_fill_from_news_or_memory() -> None:
    """When the registry has nothing, the answer says so and never presents news or memory as surveillance data."""
    from health_data_registry import server, tools

    out = tools.search_datasets(load_registry(REPO), topic="zzqxw", fmt="json")
    assert isinstance(out, dict) and out.get("refused") == "no_dataset_matched"
    assert tools.NO_DATA_HERE in out["next_step"]
    assert "news reports or memory as surveillance data" in tools.NO_DATA_HERE
    assert "news reports or memory as surveillance data" in " ".join(server.INSTRUCTIONS.split())
    assert 'a source marked "not yet live on this server"' in server.INSTRUCTIONS


def test_a_reason_that_may_clear_comes_before_not_live() -> None:
    """Review of #726: a live source unreachable just now is never hidden behind "not live yet"."""
    from health_data_registry.analysis import first_reason
    from health_data_registry.published import _Run

    not_live, busy = QueryRefused("not_live", "n"), QueryRefused("hub_unreachable", "h")
    assert first_reason(first_reason(None, not_live), busy) is busy
    assert first_reason(first_reason(None, busy), not_live) is busy
    run = _Run()
    run.first, run.saw_not_live = not_live, True
    with pytest.raises(QueryRefused) as e:
        run.refuse_if_none([])  # a published-figures answer with no row is the refusal, never empty
    assert e.value is not_live
    run.refuse_if_none([["a row"]])


def test_what_a_physician_reads_about_going_live_never_says_contract(tmp_path: Path) -> None:
    """#728: the go-live reason sits beside DRAFT_NOTE in list_caveats and list_sources, which no longer say
    "contract" (hard rule 17); this reason doesn't either."""
    ds = load_registry(toy_root(tmp_path)).get("toy_cases")
    assert ds.golive.missing and all("contract" not in m for m in ds.golive.missing)
    assert any(
        "runs of new physicians' questions have passed for how this source's figures are read now" in m
        for m in ds.golive.missing
    )


def test_hosted_discovery_applies_the_hub_releases_own_go_live_check(tmp_path: Path) -> None:
    """#814: a source the go-live state lets the hosted server serve, whose hub release fails the release's own
    go-live check (here: published before it passed), was shown as fitting by search_datasets and suggest_datasets,
    then refused as not live by get_series. Discovery now applies the same check, from the release manifest alone,
    and marks it not yet live with its publisher's page; get_series still refuses it. A release stamped ready for
    the current contract text is unchanged: shown as fitting."""
    from health_data_registry import tools
    from tests.test_contract_compatibility import _release

    ds_id = "cdc_arbonet_wnv"
    reg = _served(load_registry(REPO), {ds_id: True})
    ds = reg.get(ds_id)
    page = ds.entry.source.landing_url
    release = _release(tmp_path / "release", ds_id, ds.contract.version, ds.contract_sha256)

    def engine(at: Path, cache: str) -> Engine:
        hub = Hub(url=str(at), cache=tmp_path / cache)
        return Engine(
            registry=reg, lake=tmp_path / "none", hub=hub, fetch_at_run_time=False, require_live=True
        )

    eng = engine(release, "c1")
    why = eng.not_live_reason(ds)
    assert why == "the release it is in was published before it passed the go-live checks", why
    found = tools.search_datasets(reg, topic="West Nile virus", engine=eng, fmt="json")
    assert isinstance(found, dict)
    reason = next(r for r in found["rows"] if r[0] == ds_id)[5]
    assert reason.startswith(tools.NOT_LIVE_HERE) and reason.endswith(page), reason
    asked = tools.suggest_datasets(reg, "West Nile virus cases in Michigan by year", engine=eng, fmt="json")
    assert isinstance(asked, dict)
    row = next(r for r in asked["rows"] if r[0] == ds_id)
    assert row[1].startswith(tools.NOT_LIVE_HERE) and row[2].endswith(page), row
    listed = tools.list_sources(reg, eng, condition="West Nile virus", fmt="json")
    assert isinstance(listed, dict)
    live = next(r for r in listed["rows"] if r[0] == ds_id)[listed["columns"].index("live")]
    assert live.startswith(tools.NOT_LIVE_HERE) and live.endswith(page), live
    series = tools.get_series(reg, eng, condition="West Nile virus", locations=["Michigan"], fmt="json")
    assert isinstance(series, dict) and not series.get("rows") and "not yet live" in json.dumps(series), (
        series
    )

    # Stamped ready for this exact contract text: the release check passes, so discovery doesn't mark it.
    manifest = json.loads((release / "manifest.json").read_text())
    manifest["sources"][ds_id][golive.STAMP_KEY] = {"ready": True, "contract_sha256": ds.contract_sha256}
    stamped = tmp_path / "stamped"
    shutil.copytree(release, stamped)
    (stamped / "manifest.json").write_text(json.dumps(manifest))
    ok = engine(stamped, "c2")
    assert ok.not_live_reason(ds) is None
    found = tools.search_datasets(reg, topic="West Nile virus", engine=ok, fmt="json")
    assert isinstance(found, dict)
    assert not next(r for r in found["rows"] if r[0] == ds_id)[5].startswith(tools.NOT_LIVE_HERE)


def test_hosted_discovery_fails_closed_under_time_and_asks_the_hub_once_per_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#868's reviews: running out of time inside discovery stops the call (DeadlineExceeded), never reads as live;
    an unreachable hub is asked once per source per call, not once per row; a source this engine reads from its
    lake is answered as read; and a not_live refusal with no words of its own still says it isn't live."""
    from health_data_registry import deadline, tools
    from health_data_registry.query import NOT_LIVE_FALLBACK
    from tests.smoke.fixtures import build_journey
    from tests.test_contract_compatibility import _release

    reg = _served(load_registry(REPO), {"cdc_arbonet_wnv": True})
    ds = reg.get("cdc_arbonet_wnv")
    release = _release(tmp_path / "release", ds.id, ds.contract.version, ds.contract_sha256)
    hub = Hub(url=str(release), cache=tmp_path / "c")
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=hub, fetch_at_run_time=False, require_live=True)
    with deadline.call_deadline(60), pytest.raises(deadline.DeadlineExceeded):
        monkeypatch.setattr(deadline, "current", lambda: 0.0)  # a distinct call key, no cached answer
        monkeypatch.setattr(
            Hub, "why_unreadable", lambda self, d: (_ for _ in ()).throw(deadline.DeadlineExceeded())
        )
        eng.not_live_reason(ds)
    monkeypatch.undo()

    asked: list[str] = []

    def unreachable(self: Hub, d: Any) -> None:
        asked.append(d.id)
        raise HubError("hub_unreachable", "down")

    monkeypatch.setattr(Hub, "why_unreadable", unreachable)
    with deadline.call_deadline(60):
        out = tools.list_sources(reg, eng, fmt="json")
    assert isinstance(out, dict) and asked and len(asked) == len(set(asked)), asked  # once per source

    # A not_live refusal without its own reason still reads as not live, never as live.
    monkeypatch.setattr(Hub, "why_unreadable", lambda self, d: HubError("not_live", "m"))
    assert eng.not_live_reason(ds) == NOT_LIVE_FALLBACK
    monkeypatch.undo()

    # A lake copy is what this engine reads, whatever its hub release says: never marked not live.
    (tmp_path / "j").mkdir()
    j = build_journey(tmp_path / "j")
    lake_reg = _served(j.registry, {"cdc_nndss_weekly": True})
    weekly = lake_reg.get("cdc_nndss_weekly")
    unstamped = _release(tmp_path / "r2", weekly.id, weekly.contract.version, weekly.contract_sha256)
    lake_eng = Engine(registry=lake_reg, lake=tmp_path / "j" / "lake", hub=Hub(url=str(unstamped), cache=tmp_path / "c2"),
                      fetch_at_run_time=False, require_live=True)  # fmt: skip
    assert lake_eng.not_live_reason(weekly) is None
