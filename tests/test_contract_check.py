"""contract_check: what lands alone, the go-live runs only growing, and which contracts and decisions a change is
judged against. Outcomes only: how many problems and notices, and which file or text they are about."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path, PurePath
from typing import Any

import pytest

from health_data_registry import contract_changes, contract_check, decisions, golive, research_tags
from tests.contract_compatibility_helpers import (
    HOSTED,
    REAL,
    _bump,
    _commit,
    _contract,
    _decide,
    _git,
    _repo,
    _reword,
)

DS = HOSTED[0]
NOT_HOSTED = sorted(ds.id for ds in REAL if ds.entry.hosting != "public")[0]

# Each protected path: a file that changes it.
ALONE: dict[PurePath, PurePath] = {
    contract_changes.CONFIG: contract_changes.CONFIG,
    decisions.EXPORT_DIR: decisions.EXPORT_DIR / "note.txt",
    golive.EXPORT_DIR: golive.EXPORT_DIR / "note.txt",
    golive.CONFIG_PATH: golive.CONFIG_PATH,
    research_tags.CONFIG_PATH: research_tags.CONFIG_PATH,
    contract_check.LIVE_CHECKS_CONFIG: contract_check.LIVE_CHECKS_CONFIG,
    contract_check.MUTATION_CONFIG: contract_check.MUTATION_CONFIG,
    contract_check.INGESTION_CONFIG: contract_check.INGESTION_CONFIG,
    contract_check.MATCH_CONFIG: contract_check.MATCH_CONFIG,
}


@pytest.mark.parametrize(("key", "member"), ALONE.items(), ids=[k.name for k in ALONE])
def test_each_protected_file_may_change_only_on_its_own(key: PurePath, member: PurePath) -> None:
    mine = ("M", member.as_posix())
    other = ("M", "src/x.py")
    there = {key.as_posix(): True}
    (found,) = contract_check.isolation([mine, other], there)
    assert key.as_posix() in found and other[1] in found  # the protected file, and what to move
    assert contract_check.isolation([mine], there) == []
    assert contract_check.isolation([other, ("M", "README.md")], there) == []
    # New in this pull request: nothing at the merge base to protect yet.
    assert contract_check.isolation([mine, other], {key.as_posix(): False}) == []
    assert contract_check.isolation([mine, other], {}) == []


def test_the_check_protects_every_file_the_merge_base_has(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    for member in ALONE.values():
        path = root / member
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("# synthetic\n")
    base = _commit(root, "every protected file")
    for member in ALONE.values():
        with (root / member).open("a") as fh:
            fh.write("\n# changed\n")
    found, _ = contract_check.check(root, base)
    assert sorted(k.as_posix() for k in ALONE if any(f"({k.as_posix()})" in f for f in found)) == sorted(
        k.as_posix() for k in ALONE
    )


def _golive_run(seq: int, **change: Any) -> golive.Run:
    """A synthetic run that passes the log's own rules."""
    sha = hashlib.sha256(f"run {seq}".encode()).hexdigest()
    doc: dict[str, Any] = dict.fromkeys(golive.FIELDS, 0)
    doc |= {"seq": seq, "dataset_id": "toy_cases", "contract_version": "0.1.0", "server_commit": "a" * 40}
    doc |= {k: sha for k in golive.FIELDS if k.endswith("sha256")}
    doc |= {k: "m" for k in ("writer_model", "answerer_model", "evaluator_model", "scorer_version")}
    doc |= {"questions": 1, "correct": 1.0, "answered": 1, "score": 1.0, "answered_rate": 1.0}
    doc |= {"checks": ",".join(golive.REQUIRED_CHECKS), "run_at": "2026-12-03T10:00:00+00:00"}
    return golive.Run(**{**doc, **change})


def _write_runs(root: Path, *runs: golive.Run) -> None:
    shutil.rmtree(root / golive.EXPORT_DIR, ignore_errors=True)
    golive.write_export(root / golive.EXPORT_DIR, runs, "0.1.0")


def test_the_go_live_runs_only_grow(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    one, two = _golive_run(1), _golive_run(2)
    _write_runs(root, one, two)
    base = _commit(root, "two runs")
    _write_runs(root, one, two, _golive_run(3))
    assert contract_check.check(root, base)[0] == []
    for runs in ((one,), (one, _golive_run(2, input_tokens=5))):  # a run lost, a run edited
        _write_runs(root, *runs)
        assert len(contract_check.check(root, base)[0]) == 1


def test_a_merge_base_with_no_exports_is_nothing_lost(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    for folder in (decisions.EXPORT_DIR, golive.EXPORT_DIR):
        shutil.rmtree(root / folder, ignore_errors=True)
    base = _commit(root, "no exports")
    assert contract_check.check(root, base) == ([], [])


def _schema_change(root: Path, level: str = "minor", ds_id: str = DS) -> None:
    _bump(root, ds_id, lambda t: t.replace("required: true", "required: false", 1), level)


def _decided(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, bytes]:
    """A metadata bump and the maintainer's decision that it reads the text before: (root, first base, that text)."""
    root, base = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    old, _ = _bump(root, DS, _reword, "patch")
    _commit(root, "bump")
    args = ["compatibility", DS, "--from", old, "--class", "metadata", "--by", "t", "--reason", "words"]
    assert _decide(root, monkeypatch, *args) == 0
    _commit(root, "decision")
    return root, base, before


def test_a_decision_stops_the_notice_and_its_reads_are_not_to_be_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, first, before = _decided(tmp_path, monkeypatch)
    assert contract_check.check(root, first)[1] == []  # decided: the new text still reads the old release
    decided = _git(root, "rev-parse", "HEAD")
    _schema_change(root)
    _, notes = contract_check.check(root, decided)
    earlier = hashlib.sha256(before).hexdigest()[:12]
    assert any(earlier in n for n in notes)  # what the replaced text read by decision stops being read too


def test_a_decision_naming_a_version_that_is_not_compatible_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, before = _decided(tmp_path / "decided", monkeypatch)
    _contract(root, DS).write_bytes(before)
    base = _commit(root, "the bump taken back, the decision kept")
    plain, plain_base = _repo(tmp_path / "plain")
    for tree in (root, plain):  # a schema change under the version the decision names, too small a bump
        _schema_change(tree, "patch")
    without = contract_check.check(plain, plain_base)[0]
    assert len(contract_check.check(root, base)[0]) == len(without) + 1


@pytest.mark.parametrize(("only", "notices"), [(DS, 2), (NOT_HOSTED, 0)], ids=["hosted", "not hosted"])
def test_a_schema_change_is_noticed_only_for_a_hosted_dataset(
    tmp_path: Path, only: str, notices: int
) -> None:
    root, base = _repo(tmp_path, only)
    _schema_change(root, ds_id=only)
    found, notes = contract_check.check(root, base)
    assert found == [] and len(notes) == notices


@pytest.mark.parametrize(("only", "problems"), [(DS, 1), (NOT_HOSTED, 0)], ids=["hosted", "not hosted"])
def test_a_contract_leaves_the_hub_before_it_is_deleted(tmp_path: Path, only: str, problems: int) -> None:
    """Hosted at the merge base counts, though the same change drops the catalog entry."""
    root, base = _repo(tmp_path, only)
    _contract(root, only).unlink()
    for folder in ("catalog", "semantic"):
        (root / folder / f"{only}.yaml").unlink()
    _git(root, "add", "-A")
    found, _ = contract_check.check(root, base)
    assert len([f for f in found if f.startswith(f"{only}:")]) == problems


def test_a_decision_may_name_a_text_only_the_history_being_merged_in_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base = _repo(tmp_path)
    _git(root, "checkout", "-q", "-b", "side")
    path = _contract(root, DS)
    path.write_text(_reword(path.read_text(encoding="utf-8")), encoding="utf-8")
    side = _commit(root, "a text only the side branch holds")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    args = ["review", DS, "--state", "reviewed", "--by", "t", "--reason", "r", "--sha256", sha]
    assert _decide(root, monkeypatch, *args) == 0
    _git(root, "checkout", "-q", "main")  # the export comes along, the text does not
    assert len(contract_check.check(root, base)[0]) == 1
    assert contract_check.check(root, base, [side])[0] == []


def test_a_catalog_review_that_no_decision_records_fails_the_check(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    entry = root / "catalog" / f"{DS}.yaml"
    text = entry.read_text(encoding="utf-8")
    entry.write_text(text.replace("\nstatus: draft", "\nstatus: reviewed", 1), encoding="utf-8")
    assert entry.read_text(encoding="utf-8") != text
    assert len(contract_check.check(root, base)[0]) == 1
