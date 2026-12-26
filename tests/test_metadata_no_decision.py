"""Metadata-only contract changes need no owner decision (the maintainer's decision of 20 Dec 2026, #999).

A release or lake snapshot built with an earlier contract text is read by the installed one when every path that
changed between the two is metadata (contracts/_change_classes.yaml), checked from the earlier text kept in
contracts/_history, never from a label. Rules, terms and schema changes, an unclassified path, a missing or
damaged earlier text: all still refused, exactly as before. Synthetic releases only (hard rule 5).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from health_data_registry import contract_check, contract_history
from health_data_registry import hub as hub_module
from health_data_registry.contract_changes import classify, load_config
from health_data_registry.hub import Hub, HubError
from health_data_registry.publish import CONTRACT_FILE
from health_data_registry.registry import load_registry
from tests.contract_compatibility_helpers import (
    HOSTED,
    _bump,
    _commit,
    _contract,
    _git,
    _release,
    _repo,
    _reword,
)

DS = HOSTED[0]
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_release_text_read_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "_RELEASE_TEXTS", {})  # kept for the process, by the text's sha256
    monkeypatch.setattr(
        hub_module, "_METADATA_READS_LOGGED", set()
    )  # each such read is logged once a process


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


def _ship_text(release: Path, text: bytes, listed: str | None = None) -> None:
    """Put a contract text in the release beside DS's data, as export-public does, listed with `listed`."""
    (release / DS / CONTRACT_FILE).write_bytes(text)
    manifest = json.loads((release / "manifest.json").read_text())
    manifest["files"][f"{DS}/{CONTRACT_FILE}"] = {"sha256": listed or hashlib.sha256(text).hexdigest()}
    (release / "manifest.json").write_text(json.dumps(manifest))


def test_the_releases_own_contract_text_is_read_when_none_is_kept(tmp_path: Path) -> None:
    root, old, before = _reworded_with_no_kept_text(tmp_path)
    ds = load_registry(root).get(DS)
    assert ds.metadata_from == frozenset()  # nothing kept in contracts/_history
    hub = Hub(url=str(_shipped(tmp_path / "release", old, before)), cache=tmp_path / "cache")
    assert hub.why_unreadable(ds) is None
    _, m = hub.snapshot(ds)
    assert m.release_contract_version == old


@pytest.mark.parametrize("case", ["no file", "another text", "listed as another sha256", "schema change"])
def test_the_releases_own_contract_text_fails_closed(tmp_path: Path, case: str) -> None:
    root, _ = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    if case == "schema change":
        old, _new = _bump(root, DS, lambda t: t.replace("required: true", "required: false", 1), "minor")
    else:
        old, _new = _bump(root, DS, _reword, "patch")
    sha = hashlib.sha256(before).hexdigest()
    released = _release(tmp_path / "release", DS, old, sha)
    if case == "another text":  # listed with the sha256 the manifest records, but holding other bytes
        _ship_text(released, before + b"# tampered\n", listed=sha)
    elif case == "listed as another sha256":
        _ship_text(released, before + b"# tampered\n")
    elif case == "schema change":
        _ship_text(released, before)
    with pytest.raises(HubError) as refused:
        Hub(url=str(released), cache=tmp_path / "cache").snapshot(load_registry(root).get(DS))
    assert refused.value.code == "contract_mismatch"


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every file a Hub is asked to fetch."""
    seen: list[str] = []
    fetch = Hub.fetch

    def counting(self: Hub, path: str) -> Path:
        seen.append(path)
        return fetch(self, path)

    monkeypatch.setattr(Hub, "fetch", counting)
    return seen


def _reworded_with_no_kept_text(tmp_path: Path) -> tuple[Path, str, bytes]:
    """A registry after a rewording that kept no earlier text, with that text and its version."""
    root, _ = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    old, _new = _bump(root, DS, _reword, "patch")
    return root, old, before


def _shipped(at: Path, version: str, text: bytes) -> Path:
    released = _release(at, DS, version, hashlib.sha256(text).hexdigest())
    _ship_text(released, text)
    return released


def test_one_download_of_a_release_text_answers_for_every_release_that_holds_it(
    tmp_path: Path, fetched: list[str]
) -> None:
    root, old, before = _reworded_with_no_kept_text(tmp_path)
    ds = load_registry(root).get(DS)
    for name in ("first", "second"):
        hub = Hub(url=str(_shipped(tmp_path / name, old, before)), cache=tmp_path / "cache")
        assert hub.why_unreadable(ds) is None
    assert fetched.count(f"{DS}/{CONTRACT_FILE}") == 1


def test_a_release_text_that_cant_be_fetched_is_refused_as_without_it(tmp_path: Path) -> None:
    root, old, before = _reworded_with_no_kept_text(tmp_path)
    released = _shipped(tmp_path / "release", old, before)
    (released / DS / CONTRACT_FILE).unlink()  # listed, but the hub doesn't give it
    refused = Hub(url=str(released), cache=tmp_path / "cache").why_unreadable(load_registry(root).get(DS))
    assert refused is not None and refused.code == "contract_mismatch"


def test_a_hub_that_cant_be_reached_is_not_a_contract_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, old, before = _reworded_with_no_kept_text(tmp_path)
    hub = Hub(url=str(_shipped(tmp_path / "release", old, before)), cache=tmp_path / "cache")
    ds, fetch = load_registry(root).get(DS), hub.fetch

    def down(path: str) -> Path:
        if path.endswith(CONTRACT_FILE):
            raise HubError("hub_unreachable", "The open data hub could not be reached.")
        return fetch(path)

    monkeypatch.setattr(hub, "fetch", down)
    with pytest.raises(HubError) as refused:
        hub.why_unreadable(ds)
    assert refused.value.code == "hub_unreachable"
    monkeypatch.setattr(hub, "fetch", fetch)
    assert hub.why_unreadable(ds) is None  # nothing was settled: the next question reads it


def test_the_release_text_is_fetched_only_when_nothing_else_allows_the_read(
    tmp_path: Path, fetched: list[str]
) -> None:
    root, old, _new, old_sha = _changed(tmp_path, _reword)  # the earlier text is kept
    kept = (root / contract_history.history_path(DS, old, old_sha)).read_bytes()
    Hub(url=str(_shipped(tmp_path / "release", old, kept)), cache=tmp_path / "cache").snapshot(
        load_registry(root).get(DS)
    )
    assert f"{DS}/{CONTRACT_FILE}" not in fetched


def test_contract_check_asks_for_the_earlier_text_and_prints_no_decide_command(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    old, _new = _bump(root, DS, _reword, "patch")
    found, notes = contract_check.check(root, base)
    assert len(found) == 1 and "needs no decision" in found[0] and f"{DS}/{old}-" in found[0]
    assert any(
        "no longer reads data built with" in n for n in notes
    )  # until the text is kept, reads would stop
    _keep(root, DS, before)
    assert contract_check.check(root, base) == ([], [])
    merged = _commit(root, "bump with its earlier text")
    kept = root / contract_history.history_path(DS, old, hashlib.sha256(before).hexdigest())
    kept.write_bytes(before + b"# edited\n")
    found, _ = contract_check.check(root, merged)
    assert any("only ever added" in f for f in found)


# #913's three bumps (gbdScope, metadata since #950), each read against the text the current hub release was built with.
# The NNDSS bumps were followed by #471's countsDeaths (a schema-class change, 0.7.0 and 0.2.0), so their earlier
# releases are no longer served without a rebuild: REBUILD below checks that instead.
# #1019 names the mortality conditions in the NNDSS count columns' descriptions, metadata too, but moving the flag
# codes to enum (#1152) is a schema-class change, so no NNDSS release built before it is read any more. The county
# code list's server type (#301) and context (#1152) are metadata, so a release built before them is.
METADATA = {
    "census_ansi_county": (
        "0.1.0",
        "0.1.3",
        "547d70ca068fae63c2f7f279f56d3c9ebfc6445bcb436c0a34b99e098e1e5137",
    ),
}
# Release texts no longer read without a rebuilt release: #471's countsDeaths, and #1116's place declarations (both
# schema-class changes; arln, nssp ed trajectories and the annual tables were read with no decision until #1116).
REBUILD = {
    # #162: the raw layer is the file as laid out, pivoted in staging.
    "census_county_pop": (
        "0.3.0",
        "0.4.1",
        "d2d1e2430c053f2b0df8fd2868d342ae964b1592406bee9c2235c4890cfd6f51",
    ),
    "cdc_nndss_weekly": (
        "0.7.0",
        "0.9.1",
        "8f7215ff30a6a27bd60de1e23fc30f8c797b1ce5ee6da431a934e9c92face087",
    ),
    "cdc_nndss_annual_tables": (
        "0.2.0",
        "0.4.1",
        "2792dfee45f952f5c6be721b55d10a1e92d0e91ff4b9f29ace6f25321836feba",
    ),
    "cdc_arln_cauris": ("0.1.0", "0.2.1", "5bfb1613fe4ad23d61f489a5203f4057127631f553a7fccbed6f3d68d0f4580b"),
    "cdc_nssp_ed_trajectories": (
        "0.1.1",
        "0.2.2",
        "f9a56f4d03cc756a2189442432c1cadf807ec5589eac5ccd611626ecef3c2d92",
    ),
}


@pytest.mark.parametrize("ds_id", sorted(METADATA))
def test_a_committed_metadata_bump_is_served_from_the_earlier_release_with_no_decision(
    ds_id: str, tmp_path: Path
) -> None:
    old, new, old_sha = METADATA[ds_id]
    ds = load_registry(ROOT).get(ds_id)
    assert ds.contract.version == new
    assert (old, old_sha) in ds.metadata_from and (old, old_sha) not in ds.compatible_from
    released = _release(tmp_path / "release", ds_id, old, old_sha)
    _, m = Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)
    assert m.release_contract_version == old


@pytest.mark.parametrize("ds_id", sorted(REBUILD))
def test_a_schema_change_stops_serving_the_earlier_release(ds_id: str, tmp_path: Path) -> None:
    """A change that isn't metadata means the text a release was built with no longer reads without a rebuilt
    release, though it stays kept: the hosted server refuses it rather than, say, serve deaths as cases."""
    old, new, old_sha = REBUILD[ds_id]
    ds = load_registry(ROOT).get(ds_id)
    assert ds.contract.version == new
    assert (old, old_sha) not in ds.metadata_from and (old, old_sha) not in ds.compatible_from
    released = _release(tmp_path / "release", ds_id, old, old_sha)
    with pytest.raises(HubError) as refused:
        Hub(url=str(released), cache=tmp_path / "cache").snapshot(ds)
    assert refused.value.code == "contract_mismatch"


def test_the_release_must_record_the_kept_texts_own_sha256(tmp_path: Path) -> None:
    """Matched by hash, never by version: a release of the same earlier version whose recorded sha256 is not the kept
    text's is refused, though a kept text of that version reads."""
    root, old, _new, old_sha = _changed(tmp_path, _reword)
    ds = load_registry(root).get(DS)
    assert ds.metadata_from == {(old, old_sha)}
    other = _release(tmp_path / "release", DS, old, "e" * 64)
    with pytest.raises(HubError) as refused:
        Hub(url=str(other), cache=tmp_path / "cache").snapshot(ds)
    assert refused.value.code == "contract_mismatch"


# ----------------------------------------------------------------------------------------- the fix round of #999


def test_a_kept_text_that_was_never_in_git_or_isnt_readable_is_refused(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    _bump(root, DS, _reword, "patch")
    _keep(root, DS, before)
    old = str(yaml.safe_load(before)["version"])
    invented = before.replace(f"\nversion: {old}\n".encode(), b"\nversion: 0.0.9\n", 1)
    _keep(root, DS, invented)  # name and sha256 agree, but no commit ever held this text
    found, _ = contract_check.check(root, base)
    assert any("not a text its contract ever had in git" in f for f in found)


def test_a_text_only_a_merge_commit_holds_was_in_git(tmp_path: Path) -> None:
    """Two branches each change the contract, so the merged text is in the merge commit alone, on neither branch."""
    root, _ = _repo(tmp_path)
    _git(root, "checkout", "-q", "-b", "side")
    path = _contract(root, DS)
    path.write_text(path.read_text() + "\n# the side branch's line\n")
    _commit(root, "side")
    _git(root, "checkout", "-q", "main")
    path.write_text(_reword(path.read_text()))
    _commit(root, "main")
    _git(root, "merge", "-q", "--no-edit", "side")
    base, merged = _git(root, "rev-parse", "HEAD"), path.read_bytes()
    assert b"Reworded" in merged and b"side branch" in merged
    _bump(root, DS, _reword, "patch")
    _keep(root, DS, merged)
    assert contract_check.check(root, base)[0] == []
    # Only texts a commit really holds: one no commit has is still refused, merges or not.
    _keep(root, DS, merged + b"# in no commit\n")
    assert any("not a text its contract ever had in git" in f for f in contract_check.check(root, base)[0])


def test_a_kept_text_of_a_change_that_isnt_only_metadata_is_refused(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    _bump(root, DS, lambda t: t.replace("required: true", "required: false", 1), "minor")
    _keep(root, DS, before)
    found, _ = contract_check.check(root, base)
    assert any("doesn't read this text without a decision" in f for f in found)


def test_a_config_change_may_not_widen_what_is_read_without_a_decision(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    _bump(
        root,
        DS,
        lambda t: t.replace("{property: refresh, value: annual}", "{property: refresh, value: weekly}", 1),
        "minor",
    )
    old = str(yaml.safe_load(before)["version"])
    _keep_unchecked = root / contract_history.history_path(DS, old, hashlib.sha256(before).hexdigest())
    _keep_unchecked.parent.mkdir(parents=True, exist_ok=True)
    _keep_unchecked.write_bytes(before)
    base = _commit(root, "a rules bump, its earlier text kept (not read: refresh is rules)")
    assert load_registry(root).get(DS).metadata_from == frozenset()
    config = root / "contracts" / "_change_classes.yaml"
    config.write_text(
        config.read_text(encoding="utf-8")
        .replace('      - "customProperties[refresh].**"\n', "")
        .replace(
            '      - "customProperties[citation].**"\n',
            '      - "customProperties[citation].**"\n      - "customProperties[refresh].**"\n',
        ),
        encoding="utf-8",
    )
    found, _ = contract_check.check(root, base)
    assert any("may never widen what is served without a decision" in f for f in found)


def test_a_config_change_that_stops_an_earlier_text_being_read_is_noted_not_failed(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    before = _contract(root, DS).read_bytes()
    old, _new = _bump(root, DS, _reword, "patch")
    _keep(root, DS, before)
    # The same pair as a model contract: kept and no longer read, but no server data hangs on it.
    model = root / "contracts" / "models" / "fct_toy.odcs.yaml"
    model.parent.mkdir(parents=True)
    model.write_text(_contract(root, DS).read_text(encoding="utf-8").replace(DS, "fct_toy"), encoding="utf-8")
    _keep(root, "fct_toy", before.replace(DS.encode(), b"fct_toy"))
    base = _commit(root, "a metadata bump, its earlier text kept")
    assert load_registry(root).get(DS).metadata_from
    config = root / "contracts" / "_change_classes.yaml"
    # The reworded purpose's rule leaves metadata, so main's config reads the kept text and this change's doesn't.
    text = config.read_text(encoding="utf-8")
    assert '      - "description.**"\n' in text
    config.write_text(text.replace('      - "description.**"\n', ""), encoding="utf-8")
    found, notes = contract_check.check(root, base)
    said = f"will stop reading data built with {old} "
    assert any(n.startswith(f"{DS}: ") and said in n for n in notes)
    assert not any(said in f for f in found)
    assert not any("fct_toy" in n for n in notes)
    assert contract_history.readable_without_decision(  # main's config does read the model's kept text
        root, "fct_toy", _new, yaml.safe_load(model.read_bytes()), load_config(ROOT)
    )


def test_the_check_notes_an_earlier_text_the_new_version_no_longer_reads(tmp_path: Path) -> None:
    """The release was built with 0.1.0, which 0.1.1 reads from its kept text; 0.1.2 keeps only 0.1.1's text, and
    the change from 0.1.0 is still metadata, so it reads both: no note. Without 0.1.0's text it is noted."""
    root, _ = _repo(tmp_path)
    t0 = _contract(root, DS).read_bytes()
    _bump(root, DS, _reword, "patch")
    _keep(root, DS, t0)
    base = _commit(root, "0.1.1")
    t1 = _contract(root, DS).read_bytes()
    _bump(root, DS, lambda t: t.replace("Reworded. ", "Reworded twice. ", 1), "patch")
    _keep(root, DS, t1)
    found, notes = contract_check.check(root, base)
    assert found == [] and notes == []
    t0_ver = str(yaml.safe_load(t0)["version"])
    (root / contract_history.history_path(DS, t0_ver, hashlib.sha256(t0).hexdigest())).unlink()
    found, notes = contract_check.check(root, base)
    assert any(f"no longer reads data built with {t0_ver}" in n for n in notes)


def test_a_bump_that_changes_no_path_reads_the_earlier_text(tmp_path: Path) -> None:
    root, old, _new, old_sha = _changed(tmp_path, lambda t: t + "# a comment only\n")
    assert load_registry(root).get(DS).metadata_from == {(old, old_sha)}


def test_a_kept_text_with_two_schema_objects_is_refused(tmp_path: Path) -> None:
    """The classifier ignores the order of keyed list items; that is safe only while a text holds one schema object,
    so a kept text with two is never read, whatever its diff."""
    root, old, _new, _sha = _changed(tmp_path, _reword, keep=False)
    doc = yaml.safe_load(_contract(root, DS).read_text(encoding="utf-8"))
    doc["version"] = old
    doc["schema"] = [doc["schema"][0], {**doc["schema"][0], "name": "second"}]
    text = yaml.safe_dump(doc, sort_keys=False).encode()
    _keep(root, DS, text)
    assert load_registry(root).get(DS).metadata_from == frozenset()
