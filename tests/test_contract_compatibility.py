"""Contract compatibility and review as owner decisions (the maintainer's, recorded with `decide`): the change-class
config, the decision log, its export, every reader of it (registry, hub, dbt), and the contract-version check,
generated from what is in the repo.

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

import duckdb
import pytest
import yaml

from health_data_registry import cli, contract_changes, contract_check, decisions, hub, registry
from health_data_registry.contract_changes import ChangeConfigError, classify, load_config, problems
from health_data_registry.decisions import KINDS, DecisionError, DecisionLog, Event
from health_data_registry.hub import Hub, HubError
from health_data_registry.publish import data_path
from health_data_registry.registry import load_registry, parse_contract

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


def test_only_metadata_may_be_decided_compatible() -> None:
    """The maintainer's ruling on #311: rules (checks run at build time) and terms (what may be served, hard rule 10)
    are never compatible; licence, redistribution and tier are terms."""
    assert [c for c, ok in CLASSES.items() if ok] == ["metadata"]
    for prop in ("licence", "redistribution", "tier"):
        assert not CLASSES[CONFIG.classify_path(f"customProperties[{prop}].value.id")]


def test_an_empty_list_is_no_list() -> None:
    """Adding the first quality rule to a column whose list was empty changes only that rule's paths (a rules change),
    never a path no rule names (which would fall to the default class)."""
    old = {"schema": [{"name": "t", "quality": []}]}
    new = {"schema": [{"name": "t", "quality": [{"id": "q", "mustBe": 0}]}]}
    assert classify(old, new, CONFIG).classes == {"rules"}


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
        return problems(
            classify(doc, {**new, "version": version}, CONFIG), CONFIG, **{"decided_to_new": False, **kw}
        )

    assert f"bump it to {_next(old, 'patch')}" in found(meta, old)[0]  # changed, same version
    assert not found(meta, _next(old, "patch"))
    assert "needs a patch bump" in found(meta, _next(old, "minor"))[0]
    assert f"set version to {_next(old, 'minor')}" in found(schema, _next(old, "patch"))[0]
    assert not found(schema, _next(old, "minor")) and not found(schema, _next(old, "major"))
    # No compatibility decision across a schema change, whatever the bump.
    assert "hard rules 2, 10 and 15" in found(schema, _next(old, "minor"), decided_to_new=True)[0]
    # A hub-served contract: a compatible change with no decision is a note for the maintainer, never a failure
    # (the decision lands in a pull request of its own, after the change).
    new = _next(old, "patch")
    change = classify(doc, {**meta, "version": new}, CONFIG)
    note = contract_changes.notices(change, CONFIG, hub_served=True, reads_old=False)
    assert len(note) == 1 and f"decide compatibility {doc['id']} --from {old} --to {new}" in note[0]
    assert not contract_changes.notices(change, CONFIG, hub_served=True, reads_old=True)
    assert not contract_changes.notices(change, CONFIG, hub_served=False, reads_old=False)
    repull = classify(doc, {**schema, "version": _next(old, "minor")}, CONFIG)
    assert (
        "passes the release gate"
        in contract_changes.notices(repull, CONFIG, hub_served=True, reads_old=False)[0]
    )


@pytest.mark.parametrize("path", CONTRACT_FILES, ids=str)
def test_every_contract_parses_and_is_a_draft_until_the_maintainer_decides(path: Path) -> None:
    doc = _doc(path)
    contract = parse_contract(doc, expected_id=str(doc["id"]))
    log = REAL.decisions
    assert contract.version == str(doc["version"])
    sha = hashlib.sha256((REPO / path).read_bytes()).hexdigest()
    state = log.review_state(contract.id, contract.version, sha)
    if contract.id in REAL.datasets:
        assert REAL.get(contract.id).entry.status == state
        assert REAL.get(contract.id).contract_sha256 == sha
    assert state in KINDS["contract_review"].states


def test_the_repo_has_no_decision_problem() -> None:
    """The real export reads cleanly and no catalog review lacks its decision (what validate and the CI check fail
    on; the server would load, with a caveat)."""
    assert REAL.decision_problems == ()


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


def test_the_code_lists_are_the_kinds_states_and_classes() -> None:
    """The closed value sets declared in both control-plane contracts are exactly decisions.KINDS, their states and
    the config's classes, so dbt's accepted-values tests check what every reader checks."""
    want = {
        "kind": set(KINDS),
        "state": {s for k in KINDS.values() for s in k.states},
        "change_class": set(CLASSES),
    }
    for path, cid in (
        (decisions.EXPORT_CONTRACT, decisions.EXPORT_ID),
        (Path("contracts/models/owner_decisions_current.odcs.yaml"), "owner_decisions_current"),
    ):
        contract = parse_contract(_doc(path), expected_id=cid)
        for name, values in want.items():
            assert {code for code, _ in contract.column(name).code_list} == values, (cid, name)


def test_hub_has_no_compatibility_list_in_code() -> None:
    assert not hasattr(hub, "COMPATIBLE_CONTRACTS")
    source = (REPO / "src" / "health_data_registry" / "hub.py").read_text(encoding="utf-8")
    assert "COMPATIBLE_CONTRACTS" not in source


# ----------------------------------------------------------------------------------------- decision kinds


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _event(of: str, seq: int = 1, **kw: Any) -> Event:
    k = KINDS[of]
    version = kw.get("contract_version", "0.1.1")
    older = kw.get("from_version", "0.1.0")
    fields: dict[str, Any] = {
        "seq": seq,
        "kind": of,
        "contract_id": "toy_cases",
        "contract_version": version,
        "contract_sha256": _sha(version),
        "from_version": older if k.needs_from else None,
        "from_contract_sha256": _sha(older) if k.needs_from and older else None,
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
        "contract_sha256": _sha("0.1.1"),
        "reason": "synthetic",
        "actor": "test",
        "from_version": "0.1.0" if k.needs_from else None,
        "from_contract_sha256": _sha("0.1.0") if k.needs_from else None,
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
        assert log.compatible_from("toy_cases", "0.1.1", _sha("0.1.1")) == {("0.1.0", _sha("0.1.0"))}
        assert log.compatible_from("toy_cases", "0.1.1", _sha("another text")) == frozenset()
        assert after_undo.compatible_from("toy_cases", "0.1.1", _sha("0.1.1")) == frozenset()
    else:
        assert log.review_state("toy_cases", "0.1.1", _sha("0.1.1")) == "reviewed"
        assert log.review_state("toy_cases", "0.1.1", _sha("another text")) == "draft"  # per exact text
        assert after_undo.review_state("toy_cases", "0.1.1") == "draft"
        assert (
            log.review_state("toy_cases", "0.1.2") == "draft"
        )  # per version: a new version is a draft again


def _load(directory: Path) -> DecisionLog:
    found = decisions.read_export(directory)
    assert found is not None
    return decisions.validate_export(found[0], found[1], CLASSES)


@pytest.mark.parametrize("kind", sorted(KINDS))
@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"reason": " "}, "--reason"),
        ({"actor": ""}, "--by"),
        ({"state": "maybe"}, "state"),
        ({"contract_version": "1.0"}, "MAJOR.MINOR.PATCH"),
        ({"contract_id": "Toy Cases"}, "identifier"),
        ({"decided_at": "yesterday"}, "ISO 8601"),
        ({"decided_at": "2026-12-01T12:00:00+02:00"}, "in UTC"),
        ({"decided_at": "2026-12-01T12:00:00"}, "in UTC"),
        ({"idempotency_key": "x"}, "sha256"),
        ({"contract_sha256": "x"}, "sha256"),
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
        ({"from_contract_sha256": None}, "earlier contract text"),
        ({"change_class": "nonsense"}, "not declared"),
        *[({"change_class": c}, "never compatible") for c, ok in CLASSES.items() if not ok],
    ],
)
def test_a_compatibility_decision_fails_closed(change: dict[str, Any], why: str) -> None:
    found = decisions.check_event(_event("contract_compatibility", **change), CLASSES)
    assert any(why in f for f in found), found


def test_a_review_names_no_earlier_version() -> None:
    assert decisions.check_event(_event("contract_review", from_version="0.1.0"), CLASSES)
    assert decisions.check_event(_event("contract_review", from_contract_sha256="b" * 64), CLASSES)


def test_compatibility_follows_a_chain_of_exact_texts() -> None:
    log = DecisionLog(
        (
            _event("contract_compatibility", 1, from_version="0.1.0", contract_version="0.1.1"),
            _event("contract_compatibility", 2, from_version="0.1.1", contract_version="0.1.2"),
            _event(
                "contract_compatibility", 3, from_version="0.1.2", contract_version="0.1.3", state="withdrawn"
            ),
        )
    )
    assert log.compatible_from("toy_cases", "0.1.2", _sha("0.1.2")) == {
        ("0.1.0", _sha("0.1.0")),
        ("0.1.1", _sha("0.1.1")),
    }
    assert log.compatible_from("toy_cases", "0.1.3", _sha("0.1.3")) == frozenset()  # the link was withdrawn
    assert log.compatible_from("other", "0.1.2", _sha("0.1.2")) == frozenset()
    assert log.decided_to("toy_cases", "0.1.2") and not log.decided_to("toy_cases", "0.1.3")


def test_a_damaged_export_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    with pytest.raises(DecisionError, match="damaged.*decide export"):
        decisions.load_export(tmp_path)
    assert (
        decisions.load_export(tmp_path / "none") == DecisionLog()
    )  # no export: nothing decided (fail closed)
    # A folder named on purpose that holds no export is never read as 'nothing decided'.
    monkeypatch.setenv("HDR_CONTROL_PLANE", str(tmp_path / "mistyped"))
    with pytest.raises(DecisionError, match="check the path"):
        decisions.load_export(tmp_path)
    monkeypatch.setenv("HDR_CONTROL_PLANE", "relative/path")
    with pytest.raises(DecisionError, match="absolute path"):
        decisions.export_dir(tmp_path)


def test_the_log_is_append_only(tmp_path: Path) -> None:
    a, b = _event("contract_review"), _event("contract_review", 2, state="draft")
    assert not decisions.append_only((a,), (a, b))
    assert decisions.append_only((a, b), (a,))
    assert decisions.append_only((a,), (_event("contract_review", reason="edited"),))
    with pytest.raises(DecisionError, match="ops log"):
        decisions.require_prefix((a, b), (a,), tmp_path)
    decisions.require_prefix((a,), (a, b), tmp_path)
    ops = tmp_path / "ops"
    decisions.append(ops, kind="contract_review", contract_id="toy_cases", contract_version="0.1.0",
                     contract_sha256=_sha("0.1.0"), state="reviewed", reason="r", actor="a",
                     now=lambda: NOW)  # fmt: skip
    (ops / decisions.LOG_DIR / "00000003.json").write_text("{}")  # a gap
    with pytest.raises(DecisionError, match="never renumber"):
        decisions.read_log(ops)


def test_a_second_writer_of_the_same_event_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = tmp_path / "ops"
    (ops / decisions.LOG_DIR).mkdir(parents=True)
    real = decisions.read_log
    monkeypatch.setattr(decisions, "read_log", lambda o: ())  # both writers saw an empty log
    sha = _sha("0.1.0")
    decisions.append(ops, kind="contract_review", contract_id="a_b", contract_version="0.1.0", contract_sha256=sha,
                     state="reviewed", reason="r", actor="a", now=lambda: NOW)  # fmt: skip
    with pytest.raises(DecisionError, match="same moment"):
        decisions.append(ops, kind="contract_review", contract_id="c_d", contract_version="0.1.0",
                         contract_sha256=sha, state="reviewed", reason="r", actor="a", now=lambda: NOW)  # fmt: skip
    monkeypatch.setattr(decisions, "read_log", real)
    assert len(decisions.read_log(ops)) == 1


def _toy_sha(root: Path) -> str:
    return hashlib.sha256((root / "contracts" / "toy_cases.odcs.yaml").read_bytes()).hexdigest()


def test_a_catalog_review_without_a_decision_shows_a_draft_and_the_registry_loads(tmp_path: Path) -> None:
    from tests.test_publish import write_hub_registry

    root = write_hub_registry(tmp_path / "reg")
    cat = root / "catalog" / "toy_cases.yaml"
    cat.write_text(cat.read_text().replace("status: draft", "status: reviewed"))
    reg = load_registry(root)  # one entry never stops the server
    ds = reg.get("toy_cases")
    assert ds.entry.status == "draft" and "shown as a draft" in ds.entry.caveats[0]
    assert len(reg.decision_problems) == 1 and "decide review toy_cases" in reg.decision_problems[0]
    assert reg.get("toy_listed").entry.caveats == load_registry(root).get("toy_listed").entry.caveats
    reviewed = _event("contract_review", contract_version="0.1.0", contract_sha256=_toy_sha(root))
    decisions.write_export(root / decisions.EXPORT_DIR, (reviewed,), "0.1.0")
    reg = load_registry(root)
    assert reg.get("toy_cases").entry.status == "reviewed" and reg.decision_problems == ()
    # A review of another text of the same version doesn't count.
    other = _event("contract_review", contract_version="0.1.0", contract_sha256="e" * 64)
    decisions.write_export(root / decisions.EXPORT_DIR, (other,), "0.1.0")
    assert load_registry(root).get("toy_cases").entry.status == "draft"


def test_a_broken_export_reads_as_no_decisions_with_a_caveat(tmp_path: Path) -> None:
    """The server still starts on a damaged or rule-breaking export: no decision is used (no compatibility, every
    contract a draft), every answer says so, and validate fails."""
    from tests.test_publish import write_hub_registry

    root = write_hub_registry(tmp_path / "reg")
    shutil.copy(REPO / contract_changes.CONFIG, root / contract_changes.CONFIG)
    schema = next(c for c, ok in CLASSES.items() if not ok)
    sneaked = _event(
        "contract_compatibility", change_class=schema, contract_version="0.1.0", from_version="0.0.9"
    )
    decisions.write_export(root / decisions.EXPORT_DIR, (sneaked,), "0.1.0")
    reg = load_registry(root)
    assert reg.decisions == DecisionLog() and "never compatible" in reg.decision_problems[0]
    assert all(registry.DECISIONS_UNREADABLE in ds.entry.caveats for ds in reg)
    assert all(not ds.compatible_from and ds.entry.status == "draft" for ds in reg)
    assert cli.validate(reg, tmp_path / "lake") == 1


# ----------------------------------------------------------------------------------------- dbt reads what the server reads


def _model_rows(events: tuple[Event, ...], tmp_path: Path) -> list[dict[str, Any]]:
    """The control_plane source as dbt_raw builds it, under the model's own SQL (owner_decisions_current.sql)."""
    from health_data_registry import dbt_raw

    root = tmp_path / "root"
    for rel in (decisions.EXPORT_CONTRACT, contract_changes.CONFIG):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)
    decisions.write_export(root / decisions.EXPORT_DIR, events, "0.1.0")
    source = dbt_raw.control_plane_sql(root, decisions.EXPORT_ID)
    model = (REPO / "transform/models/reference/owner_decisions_current.sql").read_text(encoding="utf-8")
    model = re.sub(r"\{\{\s*source\('control_plane', 'owner_decisions'\)\s*\}\}", f"({source})", model)
    model = "\n".join(line for line in model.splitlines() if not line.startswith("--"))
    con = duckdb.connect()
    cur = con.execute(model + " ORDER BY seq")
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def test_dbt_reads_the_export_and_builds_the_subject_python_builds(tmp_path: Path) -> None:
    """Every kind, through dbt_raw.control_plane_sql and the model SQL: one row per subject, the latest by seq, each
    subject exactly decisions.Event.subject, and the export's sha256 on every row."""
    events = []
    for kind in sorted(KINDS):
        k = KINDS[kind]
        events.append(_event(kind, len(events) + 1))
        events.append(_event(kind, len(events) + 1, state=k.states[1]))  # the latest on the same subject wins
    events.append(_event("contract_compatibility", len(events) + 1, from_version="0.0.9"))  # another subject
    rows = _model_rows(tuple(events), tmp_path)
    log = DecisionLog(tuple(events))
    want = {e.subject: e for e in log.in_force()}
    assert {r["subject"]: r["seq"] for r in rows} == {s: e.seq for s, e in want.items()}
    sha = decisions.sha256_text(decisions.export_text(events))
    assert all(r["export_sha256"] == sha for r in rows)
    assert {r["state"] for r in rows} == {e.state for e in want.values()}
    assert _model_rows((), tmp_path / "empty") == []


@pytest.mark.parametrize(
    "broken",
    [
        lambda es: (es[0], replace(es[1], seq=1)),  # a repeated seq
        lambda es: (es[0], replace(es[1], reason="")),  # a rule broken
        lambda es: (es[0], replace(es[1], change_class="schema")),  # a schema-class compatibility decision
    ],
)
def test_dbt_refuses_what_the_server_refuses(
    broken: Callable[[tuple[Event, ...]], tuple[Event, ...]], tmp_path: Path
) -> None:
    events = broken((_event("contract_review"), _event("contract_compatibility", 2)))
    with pytest.raises(DecisionError):
        _model_rows(events, tmp_path)
    decisions.write_export(tmp_path / "x" / decisions.EXPORT_DIR, events, "0.1.0")
    with pytest.raises(DecisionError):
        decisions.load_export(tmp_path / "x", CLASSES)


# ----------------------------------------------------------------------------------------- the hub read path


def _release(at: Path, ds_id: str, version: str, sha256: str | None) -> Path:
    """A synthetic hub release holding a few bytes for one source, built with contract `version` (text `sha256`)."""
    data = b"synthetic parquet stand-in"
    (at / data_path(ds_id)).parent.mkdir(parents=True, exist_ok=True)
    (at / data_path(ds_id)).write_bytes(data)
    snapshot = {
        "dataset": ds_id, "snapshot_id": "s1", "contract_version": version, "semantic_version": "0.1.0",
        "catalog_status": "draft", "retrieved_at": "2026-11-24T12:00:00+00:00", "source_urls": [],
        "raw_sha256": [], "row_count": 1, "licence": "public-domain-us-federal", "redistribution": True,
        "partial": False, "contract_sha256": sha256,
    }  # fmt: skip
    manifest = {
        "tag": "release-2026-11-30",
        "release_id": "2026-11-30-synthetic",
        "run_date": "2026-11-30",
        "sources": {
            ds_id: {"hosted": True, "snapshot": snapshot, "contract": {"version": version, "sha256": sha256}}
        },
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
    (root / ".gitignore").write_text("lake/\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root, _git(root, "rev-parse", "HEAD")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _contract(root: Path, ds_id: str) -> Path:
    return root / "contracts" / f"{ds_id}.odcs.yaml"


def _bump(root: Path, ds_id: str, edit: Callable[[str], str], level: str) -> tuple[str, str]:
    path = _contract(root, ds_id)
    text = path.read_text(encoding="utf-8")
    old = str(yaml.safe_load(text)["version"])
    new = _next(old, level)
    text = edit(text).replace(f"\nversion: {old}\n", f"\nversion: {new}\n", 1)
    path.write_text(text, encoding="utf-8")
    return old, new


def _reword(text: str) -> str:
    return re.sub(r"(\n  purpose: \"?)", r"\1Reworded. ", text, count=1)


def _required_off(text: str) -> str:
    return text.replace("required: true", "required: false", 1)


def _decide(root: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(root / "lake"))
    monkeypatch.delenv("HDR_CONTROL_PLANE", raising=False)
    for name in cli.AGENT_VARIABLES:  # the maintainer's terminal, not an agent's session
        monkeypatch.delenv(name, raising=False)
    return cli.main(["decide", *args])


@pytest.mark.parametrize("ds_id", HOSTED)
def test_a_hub_release_at_a_decided_older_text_reads_and_any_other_fails_closed(
    ds_id: str, tmp_path: Path
) -> None:
    """Every hub-served dataset: a synthetic decision log lets the installed contract read a synthetic release built
    with the exact earlier text it names, and only that one; with no decision, the release is refused."""
    ds = REAL.get(ds_id)
    installed = ds.contract.version
    older, older_sha = _earlier(installed), "f" * 64
    released = _release(tmp_path / "release", ds_id, older, older_sha)
    with pytest.raises(HubError) as refused:  # no decision: fail closed
        Hub(url=str(released), cache=tmp_path / "c0").snapshot(ds)
    assert refused.value.code == "contract_mismatch" and "earlier version" in str(refused.value)
    ops = tmp_path / "ops"
    decisions.append(ops, kind="contract_compatibility", contract_id=ds_id, contract_version=installed,
                     contract_sha256=ds.contract_sha256, from_version=older, from_contract_sha256=older_sha,
                     change_class="metadata", state="compatible", reason="synthetic", actor="test",
                     classes=CLASSES, now=lambda: NOW)  # fmt: skip
    decisions.write_export(tmp_path / "export", decisions.read_log(ops), "0.1.0")
    log = _load(tmp_path / "export")
    decided = replace(ds, compatible_from=log.compatible_from(ds_id, installed, ds.contract_sha256))
    _, m = Hub(url=str(released), cache=tmp_path / "c1").snapshot(decided)
    assert m.release_contract_version == older
    for other, sha in ((_earlier(older), older_sha), (older, "0" * 64), (older, None)):
        undeclared = _release(tmp_path / f"other-{other}-{sha}", ds_id, other, sha)
        with pytest.raises(HubError) as still:
            Hub(url=str(undeclared), cache=tmp_path / f"c-{other}-{sha}").snapshot(decided)
        assert still.value.code == "contract_mismatch"


def test_decide_end_to_end_through_the_registry_and_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A metadata change and its bump, committed; then the maintainer's `decide`, the export, the registry and
    Hub.snapshot on a release built with the earlier text."""
    ds_id = HOSTED[0]
    root, _ = _repo(tmp_path)
    old_sha = hashlib.sha256(_contract(root, ds_id).read_bytes()).hexdigest()
    old, _new = _bump(root, ds_id, _reword, "patch")
    _commit(root, "bump")
    released = _release(tmp_path / "release", ds_id, old, old_sha)
    reason = "only descriptions changed"
    args = ["compatibility", ds_id, "--from", old, "--class", "metadata", "--by", "test", "--reason", reason]
    assert _decide(root, monkeypatch, *args) == 0
    reg = load_registry(root)
    assert reg.get(ds_id).compatible_from == {(old, old_sha)}
    _, m = Hub(url=str(released), cache=tmp_path / "cache").snapshot(reg.get(ds_id))
    assert m.release_contract_version == old
    event = reg.decisions.events[-1]
    assert (event.actor, event.reason, event.change_class) == ("test", reason, "metadata")
    assert event.from_contract_sha256 == old_sha and event.contract_sha256 == reg.get(ds_id).contract_sha256
    audit = (root / "lake" / "ops" / decisions.AUDIT_FILE).read_text().splitlines()
    assert json.loads(audit[-1])["outcome"] == "ok"


def test_every_decision_in_the_repo_reads_its_older_release(tmp_path: Path) -> None:
    """The decisions in force in the real export, each read through Hub.snapshot from a synthetic release."""
    for e in REAL.decisions.in_force("contract_compatibility"):
        if e.state != "compatible" or e.contract_id not in REAL.datasets or e.from_version is None:
            continue
        ds = REAL.get(e.contract_id)
        if (ds.contract.version, ds.contract_sha256) != (e.contract_version, e.contract_sha256):
            continue
        released = _release(
            tmp_path / e.subject.replace(":", "_"), e.contract_id, e.from_version, e.from_contract_sha256
        )
        _, m = Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)
        assert m.release_contract_version == e.from_version


# ----------------------------------------------------------------------------------------- decide


def test_decide_refuses_compatibility_across_a_schema_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    old, _ = _bump(root, ds_id, _required_off, "minor")
    args = ["compatibility", ds_id, "--from", old, "--class", "metadata", "--by", "t", "--reason", "r"]
    assert _decide(root, monkeypatch, *args) == 1  # not committed yet: refused
    audit = (root / "lake" / "ops" / decisions.AUDIT_FILE).read_text().splitlines()
    assert "aren't committed" in json.loads(audit[-1])["detail"]
    _commit(root, "bump")
    assert _decide(root, monkeypatch, *args) == 1
    assert not (root / "lake" / "ops" / decisions.LOG_DIR).exists()  # nothing written
    audit = (root / "lake" / "ops" / decisions.AUDIT_FILE).read_text().splitlines()
    assert (
        json.loads(audit[-1])["outcome"] == "refused"
        and "never compatible" in json.loads(audit[-1])["detail"]
    )
    assert decisions.load_export(root) == load_registry(root).decisions


def test_decide_refuses_a_class_that_does_not_match_the_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    old, _ = _bump(root, ds_id, _reword, "patch")
    _commit(root, "bump")
    other = next(c for c in CLASSES if c != "metadata")
    args = ["compatibility", ds_id, "--from", old, "--class", other, "--by", "t", "--reason", "r"]
    assert _decide(root, monkeypatch, *args) == 1
    args = ["compatibility", ds_id, "--from", "0.0.1", "--class", "metadata", "--by", "t", "--reason", "r"]
    assert _decide(root, monkeypatch, *args) == 1  # not in history: can't be classified


def test_decide_asks_which_text_when_a_version_named_several(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version that changed without a bump names two texts: the maintainer gives the one the release was built
    with (--from-sha256), and the change is classified from that one."""
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    first = hashlib.sha256(_contract(root, ds_id).read_bytes()).hexdigest()
    path = _contract(root, ds_id)
    path.write_text(
        _required_off(path.read_text(encoding="utf-8")), encoding="utf-8"
    )  # no bump: a second text
    _commit(root, "changed without a bump")
    old, _ = _bump(root, ds_id, _reword, "patch")
    _commit(root, "bump")
    base = ["compatibility", ds_id, "--from", old, "--class", "metadata", "--by", "t", "--reason", "r"]
    assert _decide(root, monkeypatch, *base) == 1
    audit = (root / "lake" / "ops" / decisions.AUDIT_FILE).read_text().splitlines()
    assert "--from-sha256" in json.loads(audit[-1])["detail"]
    # From the first text, the change includes the schema edit: refused, whatever the newest 0.1.0 said.
    assert _decide(root, monkeypatch, *base, "--from-sha256", first) == 1
    assert (
        "never compatible"
        in json.loads((root / "lake" / "ops" / decisions.AUDIT_FILE).read_text().splitlines()[-1])["detail"]
    )


def test_decide_review_export_check_and_append_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    args = ["review", ds_id, "--state", "reviewed", "--by", "t", "--reason", "read every column"]
    assert _decide(root, monkeypatch, *args) == 0
    assert _decide(root, monkeypatch, *args) == 0  # a retry: unchanged
    reg = load_registry(root)
    assert reg.get(ds_id).entry.status == "reviewed" and len(reg.decisions.events) == 1
    assert _decide(root, monkeypatch, "export", "--check") == 0
    # Another machine's empty ops log never replaces the committed decisions.
    elsewhere = ["--ops", str(tmp_path / "fresh-ops")]
    assert _decide(root, monkeypatch, "export", *elsewhere) == 1
    assert _decide(root, monkeypatch, *args[:1], *elsewhere, *args[1:-2], "--reason", "again") == 1
    assert len(load_registry(root).decisions.events) == 1
    (root / decisions.EXPORT_DIR / decisions.EVENTS_FILE).write_text("")
    assert _decide(root, monkeypatch, "export", "--check") == 1


def test_decide_is_refused_in_an_agents_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _repo(tmp_path)
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(root / "lake"))
    monkeypatch.setenv(cli.AGENT_VARIABLES[0], "1")
    args = ["review", HOSTED[0], "--state", "reviewed", "--by", "t", "--reason", "r"]
    assert cli.main(["decide", *args]) == 1
    assert not (root / "lake" / "ops" / decisions.LOG_DIR).exists()


# ----------------------------------------------------------------------------------------- the check


def test_the_check_on_an_unchanged_tree_passes(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    assert contract_check.check(root, base) == ([], [])
    assert contract_check.main(["--base", base, "--root", str(root)]) == 0
    assert (
        contract_check.main(["--base", "", "--root", str(root)]) == 1
    )  # no merge base: refused, never a pass
    assert contract_check.main(["--base", "", "--allow-no-base", "--root", str(root)]) == 0
    assert contract_check.main(["--base", "no-such-ref", "--root", str(root)]) == 1


def test_decided_texts_are_also_looked_for_in_the_history_being_merged_in(tmp_path: Path) -> None:
    # While a merge is being committed HEAD is the branch's old tip: a text only main's history holds is found
    # through --also-history (the commit hook passes each MERGE_HEAD), and a ref that names no commit is refused.
    root, base = _repo(tmp_path)
    path = _contract(root, HOSTED[0])
    original = path.read_bytes()
    _git(root, "checkout", "-q", "-b", "side")
    path.write_text(_reword(original.decode("utf-8")), encoding="utf-8")
    side = _commit(root, "a text only the side branch holds")
    side_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    _git(root, "checkout", "-q", "main")
    rel = path.relative_to(root).as_posix()
    assert contract_check.text_by_sha(root, rel, side_sha) is None
    found = contract_check.text_by_sha(root, rel, side_sha, revs=("HEAD", side))
    assert found is not None and hashlib.sha256(found).hexdigest() == side_sha
    args = ["--base", base, "--root", str(root)]
    assert contract_check.main([*args, f"--also-history={side}"]) == 0
    assert contract_check.main([*args, "--also-history=no-such-ref"]) == 1


def test_the_check_fails_a_change_without_a_bump(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    path = _contract(root, HOSTED[0])
    path.write_text(_reword(path.read_text(encoding="utf-8")), encoding="utf-8")
    found, _ = contract_check.check(root, base)
    assert len(found) == 1 and "bump it to" in found[0]
    assert contract_check.main(["--base", base, "--root", str(root)]) == 1


def test_a_metadata_bump_needs_its_earlier_text_and_no_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Since the maintainer's decision of 20 Dec 2026 a metadata-only bump needs no decision (#986): the check asks
    for the earlier text in contracts/_history instead, and prints no decide command. A decision is still accepted,
    alone, as before."""
    from health_data_registry import contract_history

    root, base = _repo(tmp_path)
    ds_id = HOSTED[0]
    before = _contract(root, ds_id).read_bytes()
    old, _new = _bump(root, ds_id, _reword, "patch")
    found, notes = contract_check.check(root, base)
    assert len(found) == 1 and "needs no decision" in found[0]
    kept = root / contract_history.history_path(ds_id, old, hashlib.sha256(before).hexdigest())
    kept.parent.mkdir(parents=True)
    kept.write_bytes(before)
    assert contract_check.check(root, base) == ([], [])
    merged = _commit(root, "bump")  # the contract change merges first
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
    assert contract_check.check(root, merged) == ([], [])  # the decision alone: checked against history
    found, _ = contract_check.check(root, base)  # the decision with the contract change: not alone
    assert (
        len(found) == 1 and "the owner-decision export" in found[0] and "pull request of its own" in found[0]
    )


def test_the_check_reclassifies_every_new_decision(tmp_path: Path) -> None:
    """A decision written around `decide` (which refuses it) is caught on the pull request: a change of a class that
    is never compatible, or a text git history doesn't hold; a schema class named outright is refused by every
    reader."""
    root, _ = _repo(tmp_path)
    ds_id = HOSTED[0]
    old_sha = hashlib.sha256(_contract(root, ds_id).read_bytes()).hexdigest()
    old, new = _bump(root, ds_id, _required_off, "minor")
    merged = _commit(root, "schema change, re-pulled")
    new_sha = hashlib.sha256(_contract(root, ds_id).read_bytes()).hexdigest()
    for event, why in (
        (_event("contract_compatibility", contract_id=ds_id, from_version=old, contract_version=new,
                from_contract_sha256=old_sha, contract_sha256=new_sha), "never compatible"),
        (_event("contract_compatibility", contract_id=ds_id, from_version=old, contract_version=new,
                from_contract_sha256="0" * 64, contract_sha256=new_sha), "can't be checked"),
        (_event("contract_review", contract_id=ds_id, contract_version=new, contract_sha256="0" * 64),
         "commit the contract"),
    ):  # fmt: skip
        decisions.write_export(root / decisions.EXPORT_DIR, (event,), "0.1.0")
        found, _ = contract_check.check(root, merged)
        assert any(why in f for f in found), (why, found)
    sneaked = _event("contract_compatibility", contract_id=ds_id, from_version=old, contract_version=new,
                     from_contract_sha256=old_sha, contract_sha256=new_sha, change_class="schema")  # fmt: skip
    decisions.write_export(root / decisions.EXPORT_DIR, (sneaked,), "0.1.0")
    with pytest.raises(DecisionError, match="never compatible"):
        decisions.load_export(root, CLASSES)


def test_the_check_fails_a_rewritten_export(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    decisions.write_export(
        root / decisions.EXPORT_DIR, (_event("contract_review", contract_id="x_y"),), "0.1.0"
    )
    base = _commit(root, "a decision")
    edited = _event("contract_review", contract_id="x_y", reason="edited afterwards")
    decisions.write_export(root / decisions.EXPORT_DIR, (edited,), "0.1.0")
    found, _ = contract_check.check(root, base)
    assert any("never edited" in f for f in found)


def test_the_check_uses_the_stricter_config_and_the_config_lands_alone(tmp_path: Path) -> None:
    """A pull request that relaxes contracts/_change_classes.yaml is judged by main's copy too, and must change
    nothing else."""
    root, base = _repo(tmp_path)
    ds_id = HOSTED[0]
    config = root / contract_changes.CONFIG
    config.write_text(
        config.read_text().replace('      - "name"\n', '      - "name"\n      - "schema**"\n', 1)
    )
    _bump(root, ds_id, _required_off, "patch")  # a schema change, called metadata by the relaxed copy
    found, _ = contract_check.check(root, base)
    assert any("needs a minor or major bump" in f for f in found)
    assert any("change-class config" in f and "pull request of its own" in f for f in found)


def test_the_limits_config_lands_alone(tmp_path: Path) -> None:
    """Hard rule 16: control_plane/limits.yaml changes only in a pull request that changes nothing else."""
    root, base = _repo(tmp_path)
    path = root / contract_check.LIMITS_CONFIG
    # Its own copy, never the repository's: no runtime code reads the file since #862, and the isolation check still
    # guards it until it goes in a PR of its own (#863).
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("version: 1\nrate_limits:\n  overall: 300\n")
    base = _commit(root, "the limits config")
    path.write_text(path.read_text().replace("overall: 300", "overall: 600"))
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert not any("limits config" in f for f in found)  # alone: fine
    (root / "README.md").write_text("another file\n")
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert any("the limits config" in f and "pull request of its own" in f for f in found)
    # Deleting it in a pull request that changes nothing else is fine too (#863).
    _git(root, "reset", "-q", "--hard", base)
    path.unlink()
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert not any("limits config" in f for f in found)
    # Deleting it beside another change is held to the same rule: a deletion counts as a change to it.
    (root / "README.md").write_text("another file\n")
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert any("the limits config" in f and "pull request of its own" in f for f in found)


def test_the_tag_rules_config_lands_alone(tmp_path: Path) -> None:
    """Hard rule 16 (#723): control_plane/research_tags.yaml changes only in a pull request that changes nothing
    else."""
    from health_data_registry import research_tags

    root, base = _repo(tmp_path)
    path = root / research_tags.CONFIG_PATH
    if not path.exists():  # the registry copy may leave control_plane/ out
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((REPO / research_tags.CONFIG_PATH).read_text())
        base = _commit(root, "the tag rules config")
    text, old = path.read_text(), "syphilis: ['syphilis']"
    assert old in text  # the edit below must happen, or the first check would test nothing
    path.write_text(text.replace(old, "syphilis: ['syphilis', 'treponema']"))
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert not any("tag rules" in f for f in found)  # alone: fine
    (root / "README.md").write_text("another file\n")
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert any("the research index's tag rules" in f and "pull request of its own" in f for f in found)


def test_the_discovery_config_lands_alone(tmp_path: Path) -> None:
    """Hard rule 16 (#911): control_plane/discovery.yaml changes only in a pull request that changes nothing
    else."""
    root, base = _repo(tmp_path)
    path = root / contract_check.DISCOVERY_CONFIG
    # Its own copy, never the repository's, so a config-only PR that changes the real file still passes this test.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("version: 1\ncurrency:\n  recent_days: 90\n")
    base = _commit(root, "the discovery config")
    path.write_text("version: 1\ncurrency:\n  recent_days: 60\n")
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert not any("discovery config" in f for f in found)  # alone: fine
    (root / "README.md").write_text("another file\n")
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert any("the discovery config" in f and "pull request of its own" in f for f in found)


def test_the_live_checks_config_lands_alone(tmp_path: Path) -> None:
    """Hard rule 16 (#526): control_plane/live_checks.yaml changes only in a pull request that changes nothing
    else."""
    root, base = _repo(tmp_path)
    path = root / contract_check.LIVE_CHECKS_CONFIG
    # Its own copy, never the repository's, so a config-only PR that changes the real file still passes this test.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("retry_wait_s: 60\n")
    base = _commit(root, "the live checks' config")
    path.write_text("retry_wait_s: 90\n")
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert not any("live checks' config" in f for f in found)  # alone: fine
    (root / "README.md").write_text("another file\n")
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert any("the live checks' config" in f and "pull request of its own" in f for f in found)


def test_the_check_follows_a_renamed_contract_and_a_deleted_hosted_one(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    ds_id = HOSTED[0]
    path = _contract(root, ds_id)
    moved = root / "contracts" / "moved" / path.name
    moved.parent.mkdir()
    moved.write_text(_reword(path.read_text(encoding="utf-8")), encoding="utf-8")
    path.unlink()
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert any("bump it to" in f for f in found)  # renamed and changed: still needs its bump
    moved.unlink()
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert any("was deleted" in f for f in found)
