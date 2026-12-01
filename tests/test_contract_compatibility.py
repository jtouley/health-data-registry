"""Contract compatibility and review as owner decisions: the change-class config, the decision log, its export, the
hub read path and the contract-version check, generated from what is in the repo.

Nothing here lists a contract, a change class or a decision kind by hand: the tests are parametrised over every
contract in contracts/ (models and control-plane exports included), every class and rule in
contracts/_change_classes.yaml, and every kind in decisions.KINDS. A new contract, rule or kind is covered with no
test edits. Data is synthetic: synthetic decision logs, and synthetic hub releases holding a few bytes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import cli, contract_changes, contract_check, decisions, hub
from health_data_registry.contract_changes import ChangeConfigError, classify, load_config, problems
from health_data_registry.decisions import KINDS, DecisionError, DecisionLog, Event
from health_data_registry.hub import Hub, HubError
from health_data_registry.publish import data_path
from health_data_registry.registry import RegistryError, load_registry, parse_contract

REPO = Path(__file__).resolve().parents[1]
CONFIG = load_config(REPO)
CONTRACT_FILES = sorted(p.relative_to(REPO) for p in (REPO / "contracts").rglob("*.odcs.yaml"))
REAL = load_registry(REPO)
HOSTED = sorted(ds.id for ds in REAL if ds.entry.hosting == "public")
CLASSES = {c.name: c.compatible for c in CONFIG.classes}
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _doc(path: Path) -> dict[str, Any]:
    return dict(yaml.safe_load((REPO / path).read_text(encoding="utf-8")))


def _next(version: str, level: str) -> str:
    major, minor, patch = contract_changes.semver(version)
    return {
        "patch": f"{major}.{minor}.{patch + 1}",
        "minor": f"{major}.{minor + 1}.0",
        "major": f"{major + 1}.0.0",
    }[level]


def _earlier(version: str) -> str:
    """A version below `version` for a synthetic older release (0.1.0 -> 0.0.9)."""
    major, minor, patch = contract_changes.semver(version)
    if patch:
        return f"{major}.{minor}.{patch - 1}"
    if minor:
        return f"{major}.{minor - 1}.9"
    return f"{major - 1}.9.9"


# ----------------------------------------------------------------------------------------- the config


def _concrete(pattern: str) -> str:
    """One path a pattern matches, made concrete: [*] -> [x], ** -> nothing (or one step after a dot), * -> x."""
    p = pattern.replace("**.", "").replace("[*]", "[x]").replace(".**", ".leaf").replace("**", "")
    return p.replace("*", "x")


def _skeleton(path: str, leaf: object) -> dict[str, Any]:
    """The smallest ODCS-shaped document whose only leaf is at `path` (list items named by their name key)."""
    steps = re.findall(r"([^.\[\]]+)|\[([^\]]*)\]", path)
    root: dict[str, Any] = {}
    node: Any = root
    for i, (key, item) in enumerate(steps):
        last = i == len(steps) - 1
        if key:
            nxt = steps[i + 1] if not last else None
            if last:
                node[key] = leaf
            elif nxt is not None and nxt[1]:
                node[key] = []
                node = node[key]
            else:
                node[key] = {}
                node = node[key]
        else:
            entry: dict[str, Any] = {"name": item}
            node.append(entry)
            node = entry
            if last:
                entry["value"] = leaf
    return root


RULES = [(r.change_class, r.pattern) for r in CONFIG.rules]


def test_the_config_is_strict_and_fails_safe() -> None:
    assert not CONFIG.get(CONFIG.default).compatible
    assert [c.name for c in CONFIG.classes]  # least severe first
    good = yaml.safe_load((REPO / contract_changes.CONFIG).read_text(encoding="utf-8"))
    for broken in (
        {**good, "version": 2},
        {**good, "default": "metadata"},  # a default that is compatible would let an unknown path through
        {**good, "rules": [{"class": "nonsense", "paths": ["x"]}]},
        {**good, "rules": [{"class": "metadata", "paths": []}]},
        {**good, "classes": [{**good["classes"][0], "bumps": ["tiny"]}, *good["classes"][1:]]},
        {**good, "classes": [{**good["classes"][0], "description": ""}, *good["classes"][1:]]},
    ):
        with pytest.raises(ChangeConfigError):
            contract_changes.parse_config(broken)
    with pytest.raises(ChangeConfigError):
        load_config(REPO / "no-such-root")


@pytest.mark.parametrize(("change_class", "pattern"), RULES)
def test_every_rule_classifies_a_synthetic_change_as_declared(change_class: str, pattern: str) -> None:
    """For each rule, a synthetic contract diff at a path it matches is classified as its class: no rule is dead
    (shadowed by an earlier rule of another class) and flatten reads the path the config means."""
    path = _concrete(pattern)
    change = classify(_skeleton(path, "old"), _skeleton(path, "new"), CONFIG)
    assert list(change.paths) == [path], change.paths
    assert change.paths[path] == change_class, f"{pattern} is shadowed: {path} is {change.paths[path]}"


@pytest.mark.parametrize("change_class", [c.name for c in CONFIG.classes])
def test_every_class_has_a_synthetic_change(change_class: str) -> None:
    """Every class the config declares is reachable: a rule, or for the default class an unlisted path."""
    paths = [_concrete(p) for c, p in RULES if c == change_class]
    if change_class == CONFIG.default:
        paths.append("schema[x].properties[y].physicalTypeNotListedAnywhere")
    assert paths and all(CONFIG.classify_path(p) == change_class for p in paths)


def test_flatten_names_list_items_so_reordering_is_no_change() -> None:
    doc = _doc(Path("contracts/cdc_nndss_weekly.odcs.yaml"))
    turned = json.loads(json.dumps(doc))
    turned["schema"][0]["properties"].reverse()
    assert not classify(doc, turned, CONFIG).paths
    assert "schema[cdc_nndss_weekly].properties[states].customProperties[sourceField].value" in (
        contract_changes.flatten(doc)
    )


# ----------------------------------------------------------------------------------------- every contract


def _metadata_change(doc: dict[str, Any]) -> dict[str, Any]:
    new = json.loads(json.dumps(doc))
    new["description"]["purpose"] = str(new["description"]["purpose"]) + " (reworded)"
    return new


def _schema_change(doc: dict[str, Any]) -> dict[str, Any]:
    new = json.loads(json.dumps(doc))
    prop = new["schema"][0]["properties"][0]
    prop["required"] = not prop.get("required", False)
    return new


@pytest.mark.parametrize("path", CONTRACT_FILES, ids=str)
def test_every_contract_change_needs_a_bump_of_its_class(path: Path) -> None:
    doc = _doc(path)
    old = str(doc["version"])
    meta = _metadata_change(doc)
    schema = _schema_change(doc)
    assert classify(doc, meta, CONFIG).classes == {"metadata"}
    assert classify(doc, schema, CONFIG).classes == {CONFIG.default}

    def found(new: dict[str, Any], version: str, **kw: Any) -> list[str]:
        args = {"hub_served": False, "compatible_from": frozenset(), "decided_to_new": False, **kw}
        return problems(classify(doc, {**new, "version": version}, CONFIG), CONFIG, **args)

    assert "bump it" in found(meta, old)[0]  # changed, same version
    assert not found(meta, _next(old, "patch"))
    assert "needs a patch bump" in found(meta, _next(old, "minor"))[0]
    assert "needs a minor or major bump" in found(schema, _next(old, "patch"))[0]
    assert not found(schema, _next(old, "minor")) and not found(schema, _next(old, "major"))
    # Hard rule 15: no compatibility decision across a schema change, whatever the bump.
    assert "hard rule 15" in found(schema, _next(old, "minor"), decided_to_new=True)[0]
    # A hub-served contract: a compatible change needs a decision from the version it replaces.
    new = _next(old, "patch")
    missing = found(meta, new, hub_served=True)
    assert len(missing) == 1 and f"decide compatibility {doc['id']} --from {old} --to {new}" in missing[0]
    assert not found(meta, new, hub_served=True, compatible_from=frozenset({old}))
    assert not found(schema, _next(old, "minor"), hub_served=True)  # a re-pull, never a decision


@pytest.mark.parametrize("path", CONTRACT_FILES, ids=str)
def test_every_contract_parses_and_is_a_draft_until_an_owner_decides(path: Path) -> None:
    doc = _doc(path)
    contract = parse_contract(doc, expected_id=str(doc["id"]))
    log = REAL.decisions
    assert contract.version == str(doc["version"])
    state = log.review_state(contract.id, contract.version)
    if contract.id in REAL.datasets:
        assert REAL.get(contract.id).entry.status == state
    assert state in KINDS["contract_review"].states


def test_the_export_is_contracted_and_matches_its_manifest() -> None:
    contract = parse_contract(_doc(decisions.EXPORT_CONTRACT), expected_id=decisions.EXPORT_ID)
    assert [c.name for c in contract.columns] == list(decisions.FIELDS)
    text, manifest = decisions.read_export(REPO / decisions.EXPORT_DIR) or ("", {})
    assert manifest["contract_version"] == contract.version and manifest["contract"] == str(
        decisions.EXPORT_CONTRACT
    )
    assert manifest["sha256"] == decisions.sha256_text(text) and manifest["events"] == len(
        REAL.decisions.events
    )
    current = parse_contract(
        _doc(Path("contracts/models/owner_decisions_current.odcs.yaml")),
        expected_id="owner_decisions_current",
    )
    assert {c.name for c in contract.columns} <= {c.name for c in current.columns}


def test_hub_has_no_compatibility_list_in_code() -> None:
    assert not hasattr(hub, "COMPATIBLE_CONTRACTS")
    source = (REPO / "src" / "health_data_registry" / "hub.py").read_text(encoding="utf-8")
    assert "COMPATIBLE_CONTRACTS" not in source


# ----------------------------------------------------------------------------------------- decision kinds


def _event(of: str, seq: int = 1, **kw: Any) -> Event:
    k = KINDS[of]
    fields: dict[str, Any] = {
        "seq": seq,
        "kind": of,
        "contract_id": "toy_cases",
        "contract_version": "0.1.1",
        "from_version": "0.1.0" if k.needs_from else None,
        "change_class": "metadata" if k.needs_from else None,
        "state": k.states[0],
        "reason": "synthetic",
        "actor": "test",
        "decided_at": NOW.isoformat(),
        "idempotency_key": "a" * 64,
    }
    return Event(**{**fields, **kw})


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_kind_round_trips_through_log_and_export(kind: str, tmp_path: Path) -> None:
    k = KINDS[kind]
    ops = tmp_path / "ops"
    base = {
        "kind": kind,
        "contract_id": "toy_cases",
        "contract_version": "0.1.1",
        "reason": "synthetic",
        "actor": "test",
        "from_version": "0.1.0" if k.needs_from else None,
        "change_class": "metadata" if k.needs_from else None,
        "classes": CLASSES,
        "now": lambda: NOW,
    }
    first, wrote = decisions.append(ops, state=k.states[0], **base)
    assert wrote and first.seq == 1
    again, wrote_again = decisions.append(ops, state=k.states[0], **base)  # a retry adds nothing
    assert not wrote_again and again == first
    undo, _ = decisions.append(ops, state=k.states[1], **base)  # an undo is a new event, never a removal
    redo, wrote_redo = decisions.append(ops, state=k.states[0], **base)  # deciding again after an undo is new
    assert (undo.seq, redo.seq, wrote_redo) == (2, 3, True)
    files = sorted(p.name for p in (ops / decisions.LOG_DIR).iterdir())
    assert files == ["00000001.json", "00000002.json", "00000003.json"]
    assert all(not os.access(ops / decisions.LOG_DIR / f, os.W_OK) or os.geteuid() == 0 for f in files)
    out = tmp_path / "export"
    decisions.write_export(out, decisions.read_log(ops), "0.1.0")
    log = _load(out)
    assert log.events == decisions.read_log(ops)
    assert log.latest(first.subject) == redo  # latest wins
    after_undo = DecisionLog(log.events[:2])
    if k.needs_from:
        assert log.compatible_from("toy_cases", "0.1.1") == {"0.1.0"}
        assert after_undo.compatible_from("toy_cases", "0.1.1") == frozenset()
    else:
        assert log.review_state("toy_cases", "0.1.1") == "reviewed"
        assert after_undo.review_state("toy_cases", "0.1.1") == "draft"
        assert (
            log.review_state("toy_cases", "0.1.2") == "draft"
        )  # per version: a new version is a draft again


def _load(directory: Path) -> DecisionLog:
    found = decisions.read_export(directory)
    assert found is not None
    return DecisionLog(decisions.parse_events(found[0]))


@pytest.mark.parametrize("kind", sorted(KINDS))
@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"reason": " "}, "reason"),
        ({"actor": ""}, "who made it"),
        ({"state": "maybe"}, "state"),
        ({"contract_version": "1.0"}, "MAJOR.MINOR.PATCH"),
        ({"contract_id": "Toy Cases"}, "identifier"),
        ({"decided_at": "yesterday"}, "ISO 8601"),
        ({"idempotency_key": "x"}, "sha256"),
        ({"kind": "nonsense"}, "unknown kind"),
    ],
)
def test_every_kind_refuses_a_broken_decision(kind: str, change: dict[str, Any], why: str) -> None:
    assert not decisions.check_event(_event(kind), CLASSES)
    found = decisions.check_event(_event(kind, **change), CLASSES)
    assert found and any(why in f for f in found), found


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"from_version": "0.1.1"}, "not earlier"),
        ({"from_version": "0.2.0"}, "not earlier"),
        ({"from_version": None}, "earlier version"),
        ({"change_class": "nonsense"}, "not declared"),
        *[({"change_class": c}, "hard rule 15") for c, ok in CLASSES.items() if not ok],
    ],
)
def test_a_compatibility_decision_fails_closed(change: dict[str, Any], why: str) -> None:
    found = decisions.check_event(_event("contract_compatibility", **change), CLASSES)
    assert any(why in f for f in found), found


def test_a_review_names_no_earlier_version() -> None:
    assert decisions.check_event(_event("contract_review", from_version="0.1.0"), CLASSES)


def test_compatibility_follows_a_chain_of_decisions() -> None:
    log = DecisionLog(
        (
            _event("contract_compatibility", 1, from_version="0.1.0", contract_version="0.1.1"),
            _event("contract_compatibility", 2, from_version="0.1.1", contract_version="0.1.2"),
            _event(
                "contract_compatibility", 3, from_version="0.1.2", contract_version="0.1.3", state="withdrawn"
            ),
        )
    )
    assert log.compatible_from("toy_cases", "0.1.2") == {"0.1.0", "0.1.1"}
    assert log.compatible_from("toy_cases", "0.1.3") == frozenset()  # the link was withdrawn
    assert log.compatible_from("other", "0.1.2") == frozenset()
    assert log.decided_to("toy_cases", "0.1.2") and not log.decided_to("toy_cases", "0.1.3")


def test_a_damaged_export_is_refused(tmp_path: Path) -> None:
    out = tmp_path / decisions.EXPORT_DIR
    decisions.write_export(out, (_event("contract_review"),), "0.1.0")
    assert decisions.load_export(tmp_path).review_state("toy_cases", "0.1.1") == "reviewed"
    (out / decisions.EVENTS_FILE).write_text(decisions.export_text((_event("contract_review", seq=2),)))
    with pytest.raises(DecisionError, match="fingerprint"):
        decisions.load_export(tmp_path)
    decisions.write_export(out, (_event("contract_review", seq=2),), "0.1.0")
    with pytest.raises(DecisionError, match="numbered"):
        decisions.load_export(tmp_path)
    decisions.write_export(out, (_event("contract_review", reason=""),), "0.1.0")
    with pytest.raises(DecisionError, match="breaks a rule"):
        decisions.load_export(tmp_path)
    (out / decisions.MANIFEST_FILE).write_text("{}")
    with pytest.raises(DecisionError, match="damaged"):
        decisions.load_export(tmp_path)
    assert (
        decisions.load_export(tmp_path / "none") == DecisionLog()
    )  # no export: nothing decided (fail closed)


def test_the_log_is_append_only(tmp_path: Path) -> None:
    a, b = _event("contract_review"), _event("contract_review", 2, state="draft")
    assert not decisions.append_only((a,), (a, b))
    assert decisions.append_only((a, b), (a,))
    assert decisions.append_only((a,), (_event("contract_review", reason="edited"),))
    ops = tmp_path / "ops"
    decisions.append(ops, kind="contract_review", contract_id="toy_cases", contract_version="0.1.0",
                     state="reviewed", reason="r", actor="a", now=lambda: NOW)  # fmt: skip
    (ops / decisions.LOG_DIR / "00000003.json").write_text("{}")  # a gap: the log was changed by hand
    with pytest.raises(DecisionError, match="changed by hand"):
        decisions.read_log(ops)


def test_a_second_writer_of_the_same_event_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = tmp_path / "ops"
    (ops / decisions.LOG_DIR).mkdir(parents=True)
    real = decisions.read_log
    monkeypatch.setattr(decisions, "read_log", lambda o: ())  # both writers saw an empty log
    decisions.append(ops, kind="contract_review", contract_id="a_b", contract_version="0.1.0", state="reviewed",
                     reason="r", actor="a", now=lambda: NOW)  # fmt: skip
    with pytest.raises(DecisionError, match="same moment"):
        decisions.append(ops, kind="contract_review", contract_id="c_d", contract_version="0.1.0",
                         state="reviewed", reason="r", actor="a", now=lambda: NOW)  # fmt: skip
    monkeypatch.setattr(decisions, "read_log", real)
    assert len(decisions.read_log(ops)) == 1


def test_a_catalog_review_without_a_decision_is_refused(tmp_path: Path) -> None:
    from tests.test_publish import write_hub_registry

    root = write_hub_registry(tmp_path / "reg")
    cat = root / "catalog" / "toy_cases.yaml"
    cat.write_text(cat.read_text().replace("status: draft", "status: reviewed"))
    with pytest.raises(RegistryError, match="decide review toy_cases"):
        load_registry(root)
    decisions.write_export(
        root / decisions.EXPORT_DIR, (_event("contract_review", contract_version="0.1.0"),), "0.1.0"
    )
    assert load_registry(root).get("toy_cases").entry.status == "reviewed"


def test_a_registry_with_a_broken_decision_is_refused(tmp_path: Path) -> None:
    from tests.test_publish import write_hub_registry

    root = write_hub_registry(tmp_path / "reg")
    shutil.copy(REPO / contract_changes.CONFIG, root / contract_changes.CONFIG)
    schema = next(c for c, ok in CLASSES.items() if not ok)
    decisions.write_export(
        root / decisions.EXPORT_DIR, (_event("contract_compatibility", change_class=schema),), "0.1.0"
    )
    with pytest.raises(RegistryError, match="hard rule 15"):
        load_registry(root)


# ----------------------------------------------------------------------------------------- the hub read path


def _release(at: Path, ds_id: str, version: str) -> Path:
    """A synthetic hub release holding a few bytes for one source, built with contract `version`."""
    data = b"synthetic parquet stand-in"
    (at / data_path(ds_id)).parent.mkdir(parents=True, exist_ok=True)
    (at / data_path(ds_id)).write_bytes(data)
    snapshot = {
        "dataset": ds_id, "snapshot_id": "s1", "contract_version": version, "semantic_version": "0.1.0",
        "catalog_status": "draft", "retrieved_at": "2026-11-24T12:00:00+00:00", "source_urls": [],
        "raw_sha256": [], "row_count": 1, "licence": "public-domain-us-federal", "redistribution": True,
        "partial": False,
    }  # fmt: skip
    manifest = {
        "tag": "release-2026-11-30",
        "release_id": "2026-11-30-synthetic",
        "run_date": "2026-11-30",
        "sources": {ds_id: {"hosted": True, "snapshot": snapshot, "contract": {"version": version}}},
        "files": {data_path(ds_id): {"sha256": hashlib.sha256(data).hexdigest()}},
    }
    (at / "manifest.json").write_text(json.dumps(manifest))
    return at


def _registry_copy(root: Path, only: str) -> Path:
    """A registry of one real dataset (its catalog entry, contract and semantic model), with the change-class
    config, the control-plane contracts and the export: enough for decide, the registry and the check."""
    for d in ("control_plane", "contracts/control_plane"):
        shutil.copytree(REPO / d, root / d)
    for rel in (
        f"catalog/{only}.yaml",
        f"contracts/{only}.odcs.yaml",
        f"semantic/{only}.yaml",
        str(contract_changes.CONFIG),
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)
    return root


def _git(root: Path, *args: str) -> str:
    """git with fixed arguments, through the Trusted gate's reader (no GIT_* variables from a hook)."""
    from health_data_registry.ratchet import _git as git

    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
    return git(root, *who, *args).decode().strip()


def _repo(tmp_path: Path, only: str = HOSTED[0]) -> tuple[Path, str]:
    """A git repository holding a one-dataset copy of the registry, committed as the base."""
    root = _registry_copy(tmp_path / "repo", only)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root, _git(root, "rev-parse", "HEAD")


def _bump(root: Path, ds_id: str, edit: Callable[[str], str], level: str) -> tuple[str, str]:
    path = root / "contracts" / f"{ds_id}.odcs.yaml"
    text = path.read_text(encoding="utf-8")
    old = str(yaml.safe_load(text)["version"])
    new = _next(old, level)
    text = edit(text).replace(f"\nversion: {old}\n", f"\nversion: {new}\n", 1)
    path.write_text(text, encoding="utf-8")
    return old, new


def _reword(text: str) -> str:
    return re.sub(r"(\n  purpose: \"?)", r"\1Reworded. ", text, count=1)


def _decide(root: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(root / "lake"))
    return cli.main(["decide", *args])


@pytest.mark.parametrize("ds_id", HOSTED)
def test_a_hub_release_at_a_decided_older_version_reads_and_any_other_fails_closed(
    ds_id: str, tmp_path: Path
) -> None:
    """Every hub-served dataset: a synthetic decision log lets the installed contract read a synthetic release built
    with the earlier version it names, and only that one; with no decision, the release is refused."""
    ds = REAL.get(ds_id)
    installed = ds.contract.version
    older = _earlier(installed)
    released = _release(tmp_path / "release", ds_id, older)
    with pytest.raises(HubError) as refused:  # no decision: fail closed
        Hub(url=str(released), cache=tmp_path / "c0").snapshot(ds)
    assert refused.value.code == "contract_mismatch"
    ops = tmp_path / "ops"
    decisions.append(ops, kind="contract_compatibility", contract_id=ds_id, contract_version=installed,
                     from_version=older, change_class="metadata", state="compatible", reason="synthetic",
                     actor="test", classes=CLASSES, now=lambda: NOW)  # fmt: skip
    decisions.write_export(tmp_path / "export", decisions.read_log(ops), "0.1.0")
    log = _load(tmp_path / "export")
    decided = replace(ds, compatible_from=log.compatible_from(ds_id, installed))
    _, m = Hub(url=str(released), cache=tmp_path / "c1").snapshot(decided)
    assert m.release_contract_version == older
    undeclared = _release(tmp_path / "older", ds_id, _earlier(older))
    with pytest.raises(HubError) as still:
        Hub(url=str(undeclared), cache=tmp_path / "c2").snapshot(decided)
    assert still.value.code == "contract_mismatch"


def test_decide_end_to_end_through_the_registry_and_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A metadata change and its bump, the owner's `decide`, the export, the registry, Hub.snapshot."""
    ds_id = HOSTED[0]
    root, _ = _repo(tmp_path)
    old, _new = _bump(root, ds_id, _reword, "patch")
    released = _release(tmp_path / "release", ds_id, old)
    reason = "only descriptions changed"
    args = ["compatibility", ds_id, "--from", old, "--class", "metadata", "--by", "test", "--reason", reason]
    assert _decide(root, monkeypatch, *args) == 0
    reg = load_registry(root)
    assert reg.get(ds_id).compatible_from == {old}
    _, m = Hub(url=str(released), cache=tmp_path / "cache").snapshot(reg.get(ds_id))
    assert m.release_contract_version == old
    event = reg.decisions.events[-1]
    assert (event.actor, event.reason, event.change_class) == ("test", reason, "metadata")
    audit = (root / "lake" / "ops" / decisions.AUDIT_FILE).read_text().splitlines()
    assert json.loads(audit[-1])["outcome"] == "ok"


def test_every_decision_in_the_repo_reads_its_older_release(tmp_path: Path) -> None:
    """The decisions in force in the real export, each read through Hub.snapshot from a synthetic release."""
    for e in REAL.decisions.in_force("contract_compatibility"):
        if e.state != "compatible" or e.contract_id not in REAL.datasets or e.from_version is None:
            continue
        ds = REAL.get(e.contract_id)
        if ds.contract.version != e.contract_version:
            continue
        released = _release(tmp_path / e.subject.replace(":", "_"), e.contract_id, e.from_version)
        _, m = Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)
        assert m.release_contract_version == e.from_version


# ----------------------------------------------------------------------------------------- decide and the check


def test_decide_refuses_compatibility_across_a_schema_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    old, _ = _bump(root, ds_id, lambda t: t.replace("required: true", "required: false", 1), "minor")
    args = ["compatibility", ds_id, "--from", old, "--class", "metadata", "--by", "t", "--reason", "r"]
    assert _decide(root, monkeypatch, *args) == 1
    assert not (root / "lake" / "ops" / decisions.LOG_DIR).exists()  # nothing written
    audit = (root / "lake" / "ops" / decisions.AUDIT_FILE).read_text().splitlines()
    assert json.loads(audit[-1])["outcome"] == "refused" and "hard rule 15" in json.loads(audit[-1])["detail"]
    assert decisions.load_export(root) == load_registry(root).decisions


def test_decide_refuses_a_class_that_does_not_match_the_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    old, _ = _bump(root, ds_id, _reword, "patch")
    other = next(c for c, ok in CLASSES.items() if ok and c != "metadata")
    args = ["compatibility", ds_id, "--from", old, "--class", other, "--by", "t", "--reason", "r"]
    assert _decide(root, monkeypatch, *args) == 1
    args = ["compatibility", ds_id, "--from", "0.0.1", "--class", "metadata", "--by", "t", "--reason", "r"]
    assert _decide(root, monkeypatch, *args) == 1  # not in history: can't be classified


def test_decide_review_and_export_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    args = ["review", ds_id, "--state", "reviewed", "--by", "t", "--reason", "read every column"]
    assert _decide(root, monkeypatch, *args) == 0
    assert _decide(root, monkeypatch, *args) == 0  # a retry: unchanged
    reg = load_registry(root)
    assert reg.get(ds_id).entry.status == "reviewed" and len(reg.decisions.events) == 1
    assert _decide(root, monkeypatch, "export", "--check") == 0
    (root / decisions.EXPORT_DIR / decisions.EVENTS_FILE).write_text("")
    assert _decide(root, monkeypatch, "export", "--check") == 1
    assert _decide(root, monkeypatch, "export") == 0 and _decide(root, monkeypatch, "export", "--check") == 0


def test_the_check_on_an_unchanged_tree_passes(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    assert contract_check.check(root, base) == []
    assert contract_check.main(["--base", base, "--root", str(root)]) == 0
    assert contract_check.main(["--base", "", "--root", str(root)]) == 0  # no merge base: nothing to compare
    assert contract_check.main(["--base", "no-such-ref", "--root", str(root)]) == 1


def test_the_check_fails_a_change_without_a_bump(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    path = root / "contracts" / f"{HOSTED[0]}.odcs.yaml"
    path.write_text(_reword(path.read_text(encoding="utf-8")), encoding="utf-8")
    found = contract_check.check(root, base)
    assert len(found) == 1 and "bump it" in found[0]
    assert contract_check.main(["--base", base, "--root", str(root)]) == 1


def test_the_check_fails_a_metadata_bump_without_a_decision_until_the_owner_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base = _repo(tmp_path)
    ds_id = HOSTED[0]
    old, new = _bump(root, ds_id, _reword, "patch")
    found = contract_check.check(root, base)
    assert len(found) == 1 and f"decide compatibility {ds_id} --from {old} --to {new}" in found[0]
    args = [
        "compatibility",
        ds_id,
        "--from",
        old,
        "--class",
        "metadata",
        "--by",
        "t",
        "--reason",
        "words only",
    ]
    assert _decide(root, monkeypatch, *args) == 0
    assert contract_check.check(root, base) == []


def test_the_check_fails_a_schema_change_with_a_compatibility_decision(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    ds_id = HOSTED[0]
    old, new = _bump(root, ds_id, lambda t: t.replace("required: true", "required: false", 1), "minor")
    assert contract_check.check(root, base) == []  # a schema change with a minor bump: a re-pull, no decision
    # A decision written around `decide` (which refuses it) is still caught on the pull request.
    sneaked = _event("contract_compatibility", contract_id=ds_id, from_version=old, contract_version=new)
    decisions.write_export(root / decisions.EXPORT_DIR, (sneaked,), "0.1.0")
    found = contract_check.check(root, base)
    assert len(found) == 1 and "hard rule 15" in found[0]


def test_the_check_fails_a_rewritten_export(tmp_path: Path) -> None:
    from health_data_registry.contract_check import check

    root, _ = _repo(tmp_path)
    decisions.write_export(
        root / decisions.EXPORT_DIR, (_event("contract_review", contract_id="x_y"),), "0.1.0"
    )
    _git(root, "commit", "-qam", "a decision")
    base = _git(root, "rev-parse", "HEAD")
    edited = _event("contract_review", contract_id="x_y", reason="edited afterwards")
    decisions.write_export(root / decisions.EXPORT_DIR, (edited,), "0.1.0")
    found = check(root, base)
    assert len(found) == 1 and "never edited" in found[0]
