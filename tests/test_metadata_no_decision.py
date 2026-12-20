"""Metadata-only contract changes need no owner decision (the maintainer's decision of 20 Dec 2026, #999).

A release or lake snapshot built with an earlier contract text is read by the installed one when every path that
changed between the two is metadata (contracts/_change_classes.yaml), checked from the earlier text kept in
contracts/_history, never from a label. Rules, terms and schema changes, an unclassified path, a missing or
damaged earlier text: all still refused, exactly as before. Synthetic releases only (hard rule 5).
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from health_data_registry import contract_check, contract_history
from health_data_registry.contract_changes import classify, load_config
from health_data_registry.hub import Hub, HubError
from health_data_registry.registry import load_registry
from tests.test_contract_compatibility import (
    HOSTED,
    _bump,
    _commit,
    _contract,
    _release,
    _repo,
    _reword,
)

DS = HOSTED[0]
ROOT = Path(__file__).resolve().parents[1]


def _keep(root: Path, ds_id: str, text: bytes) -> Path:
    """Keep an earlier contract text where contract_history reads it, as contract_check asks."""
    doc = yaml.safe_load(text)
    path = root / contract_history.history_path(ds_id, str(doc["version"]), hashlib.sha256(text).hexdigest())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text)
    return path


def _changed(
    tmp_path: Path, edit: Callable[[str], str], level: str = "patch", keep: bool = True
) -> tuple[Path, str, str, str]:
    root, _ = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    old, new = _bump(root, DS, edit, level)
    if keep:
        _keep(root, DS, before)
    return root, old, new, hashlib.sha256(before).hexdigest()


def test_a_metadata_only_bump_reads_the_earlier_release_with_no_decision(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root, old, new, old_sha = _changed(tmp_path, _reword)
    ds = load_registry(root).get(DS)
    assert ds.contract.version == new and ds.compatible_from == frozenset()  # no decision recorded
    assert ds.metadata_from == {(old, old_sha)}
    released = _release(tmp_path / "release", DS, old, old_sha)
    with caplog.at_level(logging.INFO, logger="health_data_registry.hub"):
        _, m = Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)
    # Provenance still names the version the release was built with.
    assert m.release_contract_version == old
    said = [r.getMessage() for r in caplog.records if "without a decision" in r.getMessage()]
    assert said and f"contract {old}" in said[0] and new in said[0]


@pytest.mark.parametrize(
    ("label", "edit", "level"),
    [
        (
            "rules",
            lambda t: t.replace(
                "{property: refresh, value: annual}", "{property: refresh, value: weekly}", 1
            ),
            "minor",
        ),
        (
            "terms",
            lambda t: t.replace(
                "{property: licence, value: public-domain-us-federal}",
                "{property: licence, value: cc-by-4.0}",
                1,
            ),
            "minor",
        ),
        ("schema", lambda t: t.replace("required: true", "required: false", 1), "minor"),
        ("unclassified", lambda t: t + "notAnOdcsKey: anything\n", "minor"),
    ],
)
def test_a_change_that_is_not_only_metadata_is_still_refused(
    tmp_path: Path, label: str, edit: Callable[[str], str], level: str
) -> None:
    root, old, _new, old_sha = _changed(tmp_path, edit, level)
    assert (
        _contract(root, DS).read_bytes()
        != (root / contract_history.history_path(DS, old, old_sha)).read_bytes()
    )
    earlier = yaml.safe_load((root / contract_history.history_path(DS, old, old_sha)).read_bytes())
    now = yaml.safe_load(_contract(root, DS).read_bytes())
    classes = classify(earlier, now, load_config(root)).classes
    assert classes and classes != {"metadata"}, (
        label,
        classes,
    )  # the edit really changed a non-metadata path
    assert (label if label != "unclassified" else "schema") in classes
    ds = load_registry(root).get(DS)
    assert ds.metadata_from == frozenset(), label
    released = _release(tmp_path / "release", DS, old, old_sha)
    with pytest.raises(HubError) as refused:
        Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)
    assert refused.value.code == "contract_mismatch", label


def test_a_missing_damaged_or_mislabelled_earlier_text_fails_closed(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    old, _new = _bump(root, DS, _reword, "patch")
    old_sha = hashlib.sha256(before).hexdigest()
    assert load_registry(root).get(DS).metadata_from == frozenset()  # missing
    kept = _keep(root, DS, before)
    kept.write_bytes(before + b"# tampered\n")  # the sha256 in its name no longer matches
    assert load_registry(root).get(DS).metadata_from == frozenset()
    kept.rename(kept.with_name(f"{old}-{'0' * 64}.yaml"))  # a name that doesn't match the bytes
    assert load_registry(root).get(DS).metadata_from == frozenset()
    released = _release(tmp_path / "release", DS, old, None)  # a release that records no sha256
    _keep(root, DS, before)
    ds = load_registry(root).get(DS)
    assert ds.metadata_from == {(old, old_sha)}
    with pytest.raises(HubError):
        Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)


def test_contract_check_asks_for_the_earlier_text_and_prints_no_decide_command(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    old, _new = _bump(root, DS, _reword, "patch")
    found, notes = contract_check.check(root, base)
    assert len(found) == 1 and "needs no decision" in found[0] and f"{DS}/{old}-" in found[0]
    assert not any("decide compatibility" in n for n in notes)
    _keep(root, DS, before)
    assert contract_check.check(root, base) == ([], [])
    merged = _commit(root, "bump with its earlier text")
    kept = root / contract_history.history_path(DS, old, hashlib.sha256(before).hexdigest())
    kept.write_bytes(before + b"# edited\n")
    found, _ = contract_check.check(root, merged)
    assert any("only ever added" in f for f in found)


# #913's three bumps (gbdScope, metadata since #950), each read against the text the current hub release was built with.
THIRTEEN = {
    "cdc_nndss_weekly": (
        "0.6.0",
        "0.6.1",
        "d4573e59a2b60c9b067abdb3c0c44810913a97e898a1449c47cc82f73320b5d2",
    ),
    "cdc_nndss_annual_tables": (
        "0.1.0",
        "0.1.1",
        "82ec0d4b625c0e71a3398b579a4c1381158e8a51b7fd4022d97ba8ec7777d7de",
    ),
    "cdc_arln_cauris": ("0.1.0", "0.1.1", "5bfb1613fe4ad23d61f489a5203f4057127631f553a7fccbed6f3d68d0f4580b"),
}


@pytest.mark.parametrize("ds_id", sorted(THIRTEEN))
def test_913s_metadata_bumps_are_served_from_the_earlier_release_with_no_decision(
    ds_id: str, tmp_path: Path
) -> None:
    old, new, old_sha = THIRTEEN[ds_id]
    ds = load_registry(ROOT).get(ds_id)
    assert ds.contract.version == new
    assert (old, old_sha) in ds.metadata_from and (old, old_sha) not in ds.compatible_from
    released = _release(tmp_path / "release", ds_id, old, old_sha)
    _, m = Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)
    assert m.release_contract_version == old
