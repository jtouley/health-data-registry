"""The go-live gate (hard rule 17, golive.py): nothing goes live without the review and three passing runs, the
datasets a maintainer kept live are carried forward unchanged, and every reader enforces it.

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
    assert man.release_contract_version == "0.1.0" and any("not yet passed" in n for n in man.notes)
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
    assert e.value.code == "not_live" and "not live on this server yet" in str(e.value)
    assert "Next step" in str(e.value)


def test_the_hosted_engine_refuses_a_dataset_that_is_not_live(tmp_path: Path) -> None:
    reg = load_registry(toy_root(tmp_path))
    engine = Engine(
        registry=reg, lake=tmp_path / "none", hub=None, fetch_at_run_time=False, require_live=True
    )
    with pytest.raises(QueryRefused) as e:
        engine._obtain(reg.get("toy_cases"))
    assert e.value.code == "not_live" and "not live on this server yet" in str(e.value)
    # The stdio server reads it, and says it isn't live.
    from health_data_registry import tools

    out = tools.list_sources(reg, fmt="json")
    assert "not yet live" in json.dumps(out)


def test_the_real_registry_serves_only_the_grandfathered_five_hosted_today() -> None:
    reg = load_registry(REPO)
    gf = golive.load_config(REPO).grandfathered
    assert gf is not None
    assert sorted(ds.id for ds in reg if ds.golive.served_hosted) == sorted(gf.datasets)
