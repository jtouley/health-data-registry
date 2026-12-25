"""The hosted read path: hub releases (a local directory stands in for the Hub), run-time fetches, the lake layout."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import crawl, hub, quality, query
from health_data_registry.adapters.errors import LiveReadTooLarge, PageScopeRefused
from health_data_registry.hub import Hub, HubError
from health_data_registry.live import LiveProvenance
from health_data_registry.publish import export_public
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from health_data_registry.sql_guard import SqlRefused
from health_data_registry.store import (
    FetchLog,
    build_snapshot,
    latest_snapshot,
    read_fetch_log,
    run_date_of,
    snapshot_dir,
    write_ndjson,
)
from tests.conftest import RECORDS, raw_fetch
from tests.hub_helpers import engine
from tests.publish_helpers import LISTED_TERMS, RUN, make_lake, write_hub_registry


@pytest.fixture
def reg(tmp_path: Path) -> Registry:
    return load_registry(write_hub_registry(tmp_path / "reg"))


@pytest.fixture
def released(tmp_path: Path, reg: Registry) -> Path:
    """A published release in a local directory, standing in for hf://datasets/<org>/<name>."""
    lake = make_lake(tmp_path / "maint-lake", reg, tmp_path)
    out = tmp_path / "hub-release"
    export_public(reg, lake, str(out), run_date=RUN)
    return out


COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


class Refs:
    """A stand-in for huggingface_hub.HfApi's list_repo_refs: each tag with the commit it names now."""

    def __init__(self, tags: dict[str, str | None]) -> None:
        self.tags = tags
        self.calls = 0

    def list_repo_refs(self, repo: str, **kw: Any) -> Any:
        from types import SimpleNamespace

        assert kw == {"repo_type": "dataset"}
        self.calls += 1
        return SimpleNamespace(tags=[SimpleNamespace(name=t, target_commit=c) for t, c in self.tags.items()])


class _DownApi:
    def list_repo_refs(self, *a: Any, **kw: Any) -> Any:
        raise OSError("offline")


def test_engine_reads_a_hub_release(tmp_path: Path, reg: Registry, released: Path) -> None:
    eng = engine(reg, tmp_path, released)
    assert "toy_cases" not in eng.manifests  # nothing downloaded until a question needs it
    assert eng.provenance("toy_cases")["data_from"].startswith("not loaded yet: the open data hub")
    out = eng.query_metric(
        "toy_cases", "case_count", filters={"condition": "Legionellosis"}, group_by=["year"]
    )
    assert dict((r[0], r[1]) for r in out["rows"]) == {2022: 300, 2023: 710, 2024: None}
    m = eng.manifest("toy_cases")
    assert m.origin == "hub" and m.release_id and m.release_id.startswith(RUN) and m.run_date == RUN
    rel = json.loads((released / "manifest.json").read_text())
    assert (
        m.release_files["toy_cases/data/toy_cases.parquet"]
        == rel["files"]["toy_cases/data/toy_cases.parquet"]["sha256"]
    )
    assert out["source"]["data_from"] == "hub" and out["source"]["release_id"] == m.release_id
    assert out["source"]["release_contract_version"] == "0.1.0"
    p = eng.provenance("toy_cases")
    assert p["data_from"] == f"the open data hub, release release-{RUN} ({m.release_id})"
    assert m.release_ref == f"release-{RUN}" and p["release_ref"] == f"release-{RUN}"
    assert out["source"]["release_ref"] == f"release-{RUN}"
    assert p["data_product"] == "toy-hub" and p["output_port"] == "toy_cases"
    assert p["contract_version"] == "0.1.0" and p["release_contract_version"] == "0.1.0"
    assert p["run_date"] == RUN and p["release_files"] == m.release_files
    # Only the Parquet the question needed is in the cache.
    cached = sorted(x.name for x in (tmp_path / "cache").rglob("*.parquet"))
    assert cached == ["toy_cases.parquet"]


def test_hub_read_stays_hardened(tmp_path: Path, reg: Registry, released: Path) -> None:
    eng = engine(reg, tmp_path, released)
    eng.manifest("toy_cases")
    con = eng.connect()
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    for sql in (
        f"SELECT * FROM read_csv('{secret}')",
        "SELECT * FROM read_text('/etc/passwd')",
        "SELECT * FROM read_parquet('https://example.org/x.parquet')",
        f"SELECT * FROM read_parquet('{released / 'toy_cases' / 'data' / 'toy_cases.parquet'}')",
    ):
        with pytest.raises(duckdb.Error):
            con.execute(sql).fetchall()
    with pytest.raises(duckdb.Error):
        con.execute("SET enable_external_access = true")
    with pytest.raises(SqlRefused):
        eng.query_sql(f"SELECT * FROM read_csv('{secret}')")


def test_query_sql_downloads_on_first_use(tmp_path: Path, reg: Registry, released: Path) -> None:
    eng = engine(reg, tmp_path, released)
    out = eng.query_sql("SELECT count(*) AS n FROM toy_cases")
    # Beside the count, the same count without the toy's one total row (#298).
    assert out["rows"] == [[len(RECORDS), len(RECORDS) - 1]] and out["source"]["data_from"] == "hub"


def test_hash_mismatch_is_refused(tmp_path: Path, reg: Registry, released: Path) -> None:
    rel = json.loads((released / "manifest.json").read_text())
    rel["files"]["toy_cases/data/toy_cases.parquet"]["sha256"] = "0" * 64
    (released / "manifest.json").write_text(json.dumps(rel))
    eng = engine(reg, tmp_path, released)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_cases")
    assert e.value.code == "hub_hash_mismatch" and "fingerprint" in str(e.value)
    assert not list((tmp_path / "cache").rglob("*.parquet"))  # the bad copy is not kept


def test_contract_version_mismatch_fails_closed(tmp_path: Path, reg: Registry, released: Path) -> None:
    rel = json.loads((released / "manifest.json").read_text())
    rel["sources"]["toy_cases"]["contract"]["version"] = "9.9.9"
    (released / "manifest.json").write_text(json.dumps(rel))
    eng = engine(reg, tmp_path, released)
    with pytest.raises(QueryRefused) as e:
        eng.query_metric("toy_cases", "case_count", filters={"condition": "Syphilis"})
    assert e.value.code == "contract_mismatch"
    # A release built for a newer contract than the tool knows: updating the tool is the way out.
    assert "newer version" in str(e.value) and "Update the tool" in str(e.value)
    assert "No numbers were read" in str(e.value)
    assert not list((tmp_path / "cache").rglob("*.parquet"))  # nothing was even downloaded
    # Only a maintainer's compatibility decision in force lets a different (earlier) text through: there is no
    # table in code any more (decisions.py; tests/test_contract_compatibility.py covers every contract and kind).
    ds = reg.get("toy_cases")
    old_sha = "b" * 64
    assert not hub.contract_compatible(ds, "0.0.9", old_sha) and hub.contract_compatible(ds, "0.1.0", None)
    rel["sources"]["toy_cases"]["contract"] |= {"version": "0.0.9", "sha256": old_sha}
    (released / "manifest.json").write_text(json.dumps(rel))
    with pytest.raises(QueryRefused) as older:  # an earlier release with no decision: wait for the rebuild
        engine(reg, tmp_path / "older", released).manifest("toy_cases")
    assert "earlier version" in str(older.value) and "Update the tool" not in str(older.value)
    decided = Registry(
        root=reg.root,
        datasets={**reg.datasets, "toy_cases": replace(ds, compatible_from=frozenset({("0.0.9", old_sha)}))},
    )
    assert (
        engine(decided, tmp_path / "decided", released).manifest("toy_cases").release_contract_version
        == "0.0.9"
    )
    # The same version string with another text (sha256) is never read on that decision.
    rel["sources"]["toy_cases"]["contract"]["sha256"] = "c" * 64
    (released / "manifest.json").write_text(json.dumps(rel))
    with pytest.raises(QueryRefused):
        engine(decided, tmp_path / "other", released).manifest("toy_cases")
    assert not hasattr(hub, "COMPATIBLE_CONTRACTS")


def test_only_immutable_releases_are_read(tmp_path: Path) -> None:
    for rev in ("main", "latest", "refs/pr/1", "release-2026-11", "abc123"):
        with pytest.raises(HubError) as e:
            Hub(url=f"hf://datasets/org/hub@{rev}", cache=tmp_path).revision()
        assert e.value.code == "not_reproducible" and "could not be reproduced" in str(e.value)
    api = Refs({f"release-{RUN}": COMMIT_A, f"release-{RUN}.2": COMMIT_B})
    for rev, commit in ((f"release-{RUN}", COMMIT_A), (f"release-{RUN}.2", COMMIT_B), ("c" * 40, "c" * 40)):
        h = Hub(url=f"hf://datasets/org/hub@{rev}", cache=tmp_path, api=api)
        assert (h.revision(), h.commit()) == (rev, commit)
    assert api.calls == 2  # a pinned full commit needs no lookup: it has no tag
    assert hub.is_immutable_ref(f"release-{RUN}.3") and not hub.is_immutable_ref("main")


def test_unpinned_hub_resolves_newest_release(tmp_path: Path) -> None:
    from types import SimpleNamespace

    class Api:
        def __init__(self, tags: list[str]) -> None:
            self.tags = tags

        def list_repo_refs(self, repo: str, **kw: Any) -> Any:
            assert repo == "org/hub" and kw == {"repo_type": "dataset"}
            return SimpleNamespace(tags=[SimpleNamespace(name=t, target_commit=COMMIT_A) for t in self.tags])

    tags = ["release-2026-11-17", f"release-{RUN}", f"release-{RUN}.2", "release-2026-11-10.5", "v1", "main"]
    h = Hub(url="hf://datasets/org/hub", cache=tmp_path, api=Api(tags))
    assert h.revision() == f"release-{RUN}.2" and h.commit() == COMMIT_A
    assert h._cache_dir() == tmp_path / "hub" / "org--hub" / COMMIT_A  # keyed by the commit, not the tag
    with pytest.raises(HubError) as e:
        Hub(url="hf://datasets/org/hub", cache=tmp_path, api=Api(["main", "v1"])).revision()
    assert e.value.code == "no_release"
    assert str(e.value).startswith("The open data hub (hf://datasets/org/hub) has no published release yet")
    assert "Nothing was guessed" in str(e.value)

    with pytest.raises(HubError) as e:
        Hub(url="hf://datasets/org/hub", cache=tmp_path, api=_DownApi()).revision()
    assert e.value.code == "hub_unreachable"
    assert hub.newest_release([f"release-{RUN}.10", f"release-{RUN}.9"]) == f"release-{RUN}.10"
    assert hub.newest_release([]) is None


def test_hosted_answers_carry_the_snapshot_notes(tmp_path: Path, reg: Registry, released: Path) -> None:
    """A flag code the contract doesn't list shows on a hosted answer as it does on a lake answer."""
    rel = json.loads((released / "manifest.json").read_text())
    snap = rel["sources"]["toy_cases"]["snapshot"]
    snap["notes"] = ["A note the maintainer's lake wrote."]
    snap["silver"] = {"layout_version": "1", "row_count": 4, "unlisted_codes": {"n_flag": ["Z"]}}
    (released / "manifest.json").write_text(json.dumps(rel))
    _, m = Hub(url=str(released), cache=tmp_path / "c").snapshot(reg.get("toy_cases"))
    unlisted = (
        "The publisher's file shows 'Z' in its n_flag column for some rows; see the "
        "publisher's own codebook for what it means."
    )
    assert m.notes == ["A note the maintainer's lake wrote.", unlisted]
    # Notes the snapshot already carries are not repeated, and an older release with no silver section reads.
    assert hub.hub_notes({"notes": [unlisted], "silver": snap["silver"]}) == [unlisted]
    assert hub.hub_notes({}) == []
    assert hub.hub_notes({"notes": None, "silver": {"unlisted_codes": {"a": ["X", "Y"]}}}) == [
        "The publisher's file shows 'X', 'Y' in its a column for some rows; see the "
        "publisher's own codebook for what they mean."
    ]


def test_local_hub_copy_must_be_a_tagged_release(tmp_path: Path, reg: Registry, released: Path) -> None:
    rel = json.loads((released / "manifest.json").read_text())
    (released / "manifest.json").write_text(json.dumps(rel | {"tag": "main"}))
    with pytest.raises(HubError) as e:
        Hub(url=str(released), cache=tmp_path / "c").snapshot(reg.get("toy_cases"))
    assert e.value.code == "not_a_release"


def test_cache_is_bounded(tmp_path: Path, reg: Registry, released: Path) -> None:
    cache = tmp_path / "c"
    stale = cache / "hub" / "old" / "big.parquet"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"x" * 10_000)
    import os

    os.utime(stale, (1, 1))
    h = Hub(url=str(released), cache=cache, max_bytes=8_000)
    local, _ = h.snapshot(reg.get("toy_cases"))
    assert local.is_file() and not stale.exists()
    assert local.stat().st_mode & 0o222 == 0  # verified copies are read-only: no query child can truncate one
    again, _ = Hub(url=str(released), cache=cache, max_bytes=8_000).snapshot(reg.get("toy_cases"))
    assert again == local and again.is_file()  # a fresh copy replaces a read-only one
    total = sum(p.stat().st_size for p in (cache / "hub").rglob("*") if p.is_file())
    assert total <= 8_000 or [p for p in (cache / "hub").rglob("*") if p.is_file()] == [local]
    assert hub.evict(tmp_path / "missing", 0, set()) == []
    keep = tmp_path / "k"
    keep.write_bytes(b"y" * 100)
    assert hub.evict(tmp_path, 0, {keep.resolve()}) and keep.exists()


def test_cache_limit_from_env(monkeypatch: Any) -> None:
    monkeypatch.delenv("HDR_CACHE_MAX_GB", raising=False)
    assert hub.cache_max_bytes() == 5 * 1024**3
    monkeypatch.setenv("HDR_CACHE_MAX_GB", "0.5")
    assert hub.cache_max_bytes() == 512 * 1024**2


def test_hub_errors_in_plain_words(tmp_path: Path, reg: Registry, released: Path) -> None:
    h = Hub(url=str(released), cache=tmp_path / "c")
    with pytest.raises(HubError) as e:
        h.snapshot(reg.get("toy_listed"))
    assert e.value.code == "not_on_hub"
    with pytest.raises(HubError) as e:
        h.fetch("nope.json")
    assert e.value.code == "hub_missing_file"
    rel = json.loads((released / "manifest.json").read_text())
    del rel["files"]["toy_cases/data/toy_cases.parquet"]
    (released / "manifest.json").write_text(json.dumps(rel))
    with pytest.raises(HubError) as e:
        Hub(url=str(released), cache=tmp_path / "c2").snapshot(reg.get("toy_cases"))
    assert e.value.code == "hub_bad_manifest"
    (released / "manifest.json").write_text("{not json")
    with pytest.raises(HubError) as e:
        Hub(url=str(released), cache=tmp_path / "c3").release()
    assert e.value.code == "hub_bad_manifest"


def test_remote_hub_uses_hf_download(tmp_path: Path, reg: Registry, released: Path, monkeypatch: Any) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_download(repo: str, filename: str, **kw: Any) -> str:
        calls.append((repo, filename, kw))
        target = Path(kw["local_dir"]) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(
            target.name + ".incomplete"
        )  # as huggingface_hub does: a temp file, then a move
        shutil.copyfile(released / filename, part)
        part.replace(target)
        return str(target)

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", fake_download)
    api = Refs({f"release-{RUN}": COMMIT_A})
    h = Hub(url=f"hf://datasets/org/hub@release-{RUN}", cache=tmp_path / "c", api=api)
    eng = Engine(registry=reg, lake=tmp_path / "none", hub=h, cache=tmp_path / "c")
    assert eng.manifest("toy_cases").origin == "hub"
    assert [c[1] for c in calls] == ["manifest.json", "toy_cases/data/toy_cases.parquet"]
    # Every file is downloaded at the commit the tag named, into a folder named by that commit.
    assert calls[0][0] == "org/hub" and {c[2]["revision"] for c in calls} == {COMMIT_A}
    assert calls[0][2]["repo_type"] == "dataset" and calls[0][2]["token"] is False
    assert {Path(c[2]["local_dir"]) for c in calls} == {tmp_path / "c" / "hub" / "org--hub" / COMMIT_A}
    m = eng.manifest("toy_cases")
    assert (m.release_ref, m.release_commit) == (f"release-{RUN}", COMMIT_A)
    p = eng.provenance("toy_cases")
    assert (p["release_ref"], p["release_commit"]) == (f"release-{RUN}", COMMIT_A)
    assert api.calls == 1  # the tag is resolved once
    from health_data_registry import tools

    prov = tools.get_provenance(reg, eng, source_id="toy_cases", fmt="json")
    assert isinstance(prov, dict)
    assert f"(tag release-{RUN} at commit {COMMIT_A}, run {RUN}," in " ".join(prov["notes"])
    # The audit line names the commit; the line a reply may use (the source's name) never does.
    name, _, audit = tools.provenance_notes(reg.get("toy_cases"), m)
    assert f"hub release release-{RUN} ({m.release_id}), commit {COMMIT_A};" in audit
    assert COMMIT_A not in name and "audit record, never quote it in a reply" in audit

    # The tag moved to another commit: a new Hub reads the new commit's files into their own folder and never
    # reuses the files cached under the old commit.
    moved = Hub(
        url=f"hf://datasets/org/hub@release-{RUN}",
        cache=tmp_path / "c",
        api=Refs({f"release-{RUN}": COMMIT_B}),
    )
    calls.clear()
    local, m2 = moved.snapshot(reg.get("toy_cases"))
    assert m2.release_commit == COMMIT_B and {c[2]["revision"] for c in calls} == {COMMIT_B}
    assert local.parent.parent.parent == tmp_path / "c" / "hub" / "org--hub" / COMMIT_B
    assert [c[1] for c in calls] == ["manifest.json", "toy_cases/data/toy_cases.parquet"]  # nothing reused

    # A pin to a full commit reads that commit and records it, with no tag lookup.
    pinned = Hub(url=f"hf://datasets/org/hub@{COMMIT_A}", cache=tmp_path / "c", api=Refs({}))
    _, m3 = pinned.snapshot(reg.get("toy_cases"))
    assert (m3.release_ref, m3.release_commit) == (COMMIT_A, COMMIT_A) and pinned.api.calls == 0
    eng3 = Engine(registry=reg, lake=tmp_path / "none", hub=pinned, cache=tmp_path / "c")
    prov3 = tools.get_provenance(reg, eng3, source_id="toy_cases", fmt="json")
    assert isinstance(prov3, dict)
    assert f"(commit {COMMIT_A}, run {RUN}," in " ".join(prov3["notes"])

    def broken(*a: Any, **kw: Any) -> str:
        raise OSError("offline")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", broken)
    with pytest.raises(HubError) as e:
        Hub(url=f"hf://datasets/org/other@release-{RUN}", cache=tmp_path / "d", api=api).release()
    assert e.value.code == "hub_unreachable" and "could not be reached" in str(e.value)


def test_a_release_tag_that_does_not_resolve_fails_closed(tmp_path: Path, monkeypatch: Any) -> None:
    import huggingface_hub

    def never(*a: Any, **kw: Any) -> str:
        raise AssertionError("nothing is downloaded from a tag that doesn't resolve")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", never)
    for tags in (
        {f"release-{RUN}.2": COMMIT_A},  # the pinned tag is gone
        {f"release-{RUN}": None},  # a tag with no commit
        {f"release-{RUN}": "main"},  # nor one that names anything but a full commit id
    ):
        h = Hub(url=f"hf://datasets/org/hub@release-{RUN}", cache=tmp_path, api=Refs(tags))
        with pytest.raises(HubError) as e:
            h.release()
        assert e.value.code == "release_not_found" and h._rev is None and h._commit is None
        assert str(e.value).startswith(
            f"The open data hub (hf://datasets/org/hub@release-{RUN}) has no release "
        )
        assert "Something's wrong helper" in str(e.value) and "target_commit" not in str(e.value)
    newest = Hub(url="hf://datasets/org/hub", cache=tmp_path, api=Refs({f"release-{RUN}": ""}))
    with pytest.raises(HubError) as e:
        newest.revision()
    assert e.value.code == "release_not_found"

    with pytest.raises(HubError) as e:
        Hub(url=f"hf://datasets/org/hub@release-{RUN}", cache=tmp_path, api=_DownApi()).commit()
    assert e.value.code == "hub_unreachable" and f"to find release release-{RUN}" in str(e.value)


def test_no_hub_configured_keeps_the_old_refusal(tmp_path: Path, reg: Registry) -> None:
    eng = engine(reg, tmp_path, None)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_cases")
    assert e.value.code == "no_snapshot"
    assert (
        eng.provenance("toy_cases")["data_from"] == "not loaded yet: no open data hub is configured (HDR_HUB)"
    )
    assert (
        eng.provenance("toy_listed")["data_from"]
        == "not loaded yet: the registry's saved copy where there is one; reading this publisher live is turned off"
    )


def test_local_lake_wins_over_hub(tmp_path: Path, reg: Registry, released: Path) -> None:
    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    eng = Engine(
        registry=reg, lake=lake, hub=Hub(url=str(released), cache=tmp_path / "c"), cache=tmp_path / "c"
    )
    assert eng.manifest("toy_cases").origin == "lake"
    assert eng.provenance("toy_cases")["data_from"] == "the local lake (a maintainer's copy)"


def test_publisher_failure_is_a_plain_refusal(tmp_path: Path, reg: Registry) -> None:
    def down(url: str) -> Any:
        raise RuntimeError("HTTP 503")

    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=down)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_listed")
    assert e.value.code == "publisher_unreachable" and "503" not in str(e.value)


@pytest.mark.parametrize(
    "err",
    [
        LiveReadTooLarge(12, 4, 15.0),
        PageScopeRefused("This source has no page for '83'; the catalog lists every page it reads."),
    ],
)
def test_a_live_read_refused_before_any_request_keeps_its_own_words(
    tmp_path: Path, reg: Registry, monkeypatch: Any, err: LiveReadTooLarge | PageScopeRefused
) -> None:
    def refused(
        _ds: Any, _get: Any, scope: Any = None
    ) -> Any:  # the live read's own signature, scope included
        raise err

    monkeypatch.setattr("health_data_registry.live.fetch_live", refused)
    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=lambda _u: None)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_listed")
    assert e.value.code == err.code and str(e.value) == str(err)
    assert e.value.next_step == err.next_step and "could not be reached" not in str(e.value)


def test_a_live_read_whose_provenance_clashes_is_not_called_unreachable(
    tmp_path: Path, reg: Registry, monkeypatch: Any
) -> None:
    from health_data_registry.store import ProvenanceClash

    def clash(_ds: Any, _get: Any, scope: Any = None) -> Any:
        raise ProvenanceClash("toy_listed: a page's provenance names type")

    monkeypatch.setattr("health_data_registry.live.fetch_live", clash)
    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=lambda _u: None)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_listed")
    assert e.value.code == "method_provenance_clash" and "maintainer's fix" in str(e.value)
    assert "could not be reached" not in str(e.value) and "Try again" not in str(e.value)
    assert "toy_listed" not in str(e.value) and "won't help" in e.value.next_step


@pytest.mark.parametrize("kind", ["layout", "pdf", "person"])
def test_an_answer_that_cannot_be_used_is_not_called_unreachable(
    tmp_path: Path, reg: Registry, monkeypatch: Any, kind: str
) -> None:
    from health_data_registry.adapters.errors import LayoutError
    from health_data_registry.adapters.pdf_tables import PdfLayoutError
    from health_data_registry.adapters.row_guard import RowLevelRefused

    err = {"layout": LayoutError, "pdf": PdfLayoutError, "person": RowLevelRefused}[kind]

    def refused(_ds: Any, _get: Any, scope: Any = None) -> Any:
        raise err("toy_listed: area_code 82 names another place")

    monkeypatch.setattr("health_data_registry.live.fetch_live", refused)
    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=lambda _u: None)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_listed")
    said = f"{e.value} {e.value.next_step}"
    assert e.value.code == "publisher_layout_changed" and "answered, but" in said
    assert "could not be reached" not in said and "few minutes" not in said
    assert "toy_listed" not in said and "area_code" not in said
    assert ("one row per person" in said) is (kind == "person")


def test_env_defaults(tmp_path: Path, monkeypatch: Any, reg: Registry) -> None:
    assert hub.hub_from_env() is None  # HDR_HUB=off
    monkeypatch.delenv("HDR_HUB")
    assert hub.hub_from_env() == hub.DEFAULT_HUB == "hf://datasets/jtouley/health-data-registry"
    monkeypatch.setenv("HDR_HUB", " ")
    assert hub.hub_from_env() == hub.DEFAULT_HUB
    monkeypatch.setenv("HDR_HUB", str(tmp_path / "h"))
    eng = Engine(registry=reg, lake=tmp_path / "l")
    assert eng.hub is not None and eng.hub.url == str(tmp_path / "h")
    assert eng.cache == tmp_path / "cache" and eng.fetch_at_run_time is False
    monkeypatch.setenv("HDR_FETCH_AT_RUN_TIME", "1")
    monkeypatch.delenv("HDR_CACHE")
    eng = Engine(registry=reg, lake=tmp_path / "l")
    assert eng.fetch_at_run_time is True
    assert eng.cache == Path.home() / ".cache" / "health-data-registry"


# ------------------------------------------------------------------------------------------- lake layout


def test_lake_is_partitioned_by_source_and_run_date(tmp_path: Path, reg: Registry) -> None:
    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    found = latest_snapshot(lake, "toy_cases")
    assert found is not None
    path, m = found
    assert path == lake / "datasets" / "toy_cases" / "run_date=2026-11-24" / m.snapshot_id
    assert run_date_of(m.snapshot_id) == "2026-11-24"


def test_snapshots_are_never_overwritten(tmp_path: Path, reg: Registry) -> None:
    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    path, m = latest_snapshot(lake, "toy_cases") or (tmp_path, None)
    assert m is not None
    marker = path / "data.parquet"
    before = marker.stat().st_mtime_ns
    m2 = make_lake(lake, reg, tmp_path) and latest_snapshot(lake, "toy_cases")
    assert m2 and m2[1].snapshot_id == m.snapshot_id and marker.stat().st_mtime_ns == before
    # A different contract version is a different snapshot, never a rewrite.
    reg2 = load_registry(write_hub_registry(tmp_path / "reg2"))
    ds = reg2.get("toy_cases")
    object.__setattr__(ds.contract, "version", "0.2.0")
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    m3 = build_snapshot(lake, ds, [raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json", RECORDS)], [f])
    assert m3.snapshot_id != m.snapshot_id and marker.stat().st_mtime_ns == before
    assert (lake / "datasets" / "toy_cases" / "LATEST").read_text().strip() == m3.snapshot_id


def test_old_unpartitioned_snapshots_still_read(tmp_path: Path, reg: Registry) -> None:
    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    path, m = latest_snapshot(lake, "toy_cases") or (tmp_path, None)
    assert m is not None
    old = lake / "datasets" / "toy_cases" / m.snapshot_id
    shutil.move(str(path), str(old))
    assert snapshot_dir(lake, "toy_cases", m.snapshot_id) == old
    eng = Engine(registry=reg, lake=lake, hub=None)
    assert eng.manifest("toy_cases").snapshot_id == m.snapshot_id


def test_fetch_log_has_one_row_per_attempt(tmp_path: Path, reg: Registry, monkeypatch: Any) -> None:
    from health_data_registry import fetch as fetch_mod

    body = json.dumps(RECORDS).encode()
    answers: list[Any] = [
        fetch_mod.FetchRefused("timeout", "the publisher took too long to answer"),
        fetch_mod.FetchResult(
            url="https://data.cdc.gov/x",
            final_url="https://data.cdc.gov/x",
            status=200,
            content=body,
            content_type="application/json",
            sha256=hashlib.sha256(body).hexdigest(),
            retrieved_at=datetime(2026, 11, 24, tzinfo=UTC),
        ),
        fetch_mod.FetchRefused("host_not_allowed", "that host is not a catalogued publisher"),
    ]

    def fake_fetch(url: str, **kw: Any) -> Any:
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(fetch_mod, "fetch", fake_fetch)
    lake = tmp_path / "lake"
    get = crawl.fetcher(reg, FetchLog(lake, "toy_cases"), sleep=lambda s: None, robots=False)
    got = get("https://data.cdc.gov/x")
    assert got.sha256 == hashlib.sha256(body).hexdigest()
    with pytest.raises(fetch_mod.FetchRefused):
        get("https://evil.example/x")
    rows = read_fetch_log(lake, "toy_cases")
    assert [r["status"] for r in rows] == ["error", "ok", "error"]
    assert rows[0]["error"] == "the publisher took too long to answer" and rows[0]["bytes"] is None
    assert rows[1]["bytes"] == len(body) and rows[1]["sha256"] == got.sha256 and rows[1]["http_status"] == 200
    assert rows[1]["error"] is None and rows[1]["url"] == "https://data.cdc.gov/x"
    assert rows[2]["url"] == "https://evil.example/x" and rows[2]["source"] == "toy_cases"
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    assert (lake / "fetch_log" / "source=toy_cases" / f"run_date={day}.jsonl").is_file()


def test_fetch_log_records_http_errors(tmp_path: Path, reg: Registry, monkeypatch: Any) -> None:
    from health_data_registry import fetch as fetch_mod

    class R:
        status = 503
        content = b"busy"
        sha256 = "x"

    monkeypatch.setattr(fetch_mod, "fetch", lambda url, **kw: R())
    get = crawl.fetcher(reg, FetchLog(tmp_path, "toy_cases"), sleep=lambda s: None, robots=False)
    with pytest.raises(RuntimeError, match="status 503"):
        get("https://data.cdc.gov/x")
    (row,) = read_fetch_log(tmp_path, "toy_cases")
    assert row["status"] == "error" and row["http_status"] == 503 and row["bytes"] == 4
    assert row["error"] == "the publisher answered with status 503 instead of the data"


def test_fetch_log_default_error_text(tmp_path: Path) -> None:
    row = FetchLog(tmp_path, "s").record("https://x", ok=False, when=datetime(2026, 1, 2, tzinfo=UTC))
    assert row["error"] == "the fetch failed for an unknown reason" and row["attempted_at"].startswith(
        "2026-01-02"
    )
    assert read_fetch_log(tmp_path, "other") == []


def test_tools_surface_release_and_contract(tmp_path: Path, reg: Registry, released: Path) -> None:
    from health_data_registry import tools

    eng = engine(reg, tmp_path, released)
    listed = tools.list_sources(reg, eng, fmt="json")
    assert isinstance(listed, dict)
    cols = listed["columns"]
    row = next(r for r in listed["rows"] if r[0] == "toy_cases")
    assert row[cols.index("audit_contract_version")] == "0.1.0"
    assert row[cols.index("data_from")].startswith("not loaded yet: the open data hub")
    prov = tools.get_provenance(reg, eng, source_id="toy_cases", fmt="json")
    assert isinstance(prov, dict)
    text = " ".join(prov["notes"])
    assert "Data from: the open data hub, release " in text
    assert "data product toy-hub, port toy_cases" in text
    # A local release directory has a tag and no commit.
    assert f"(tag release-{RUN}, run {RUN}, contract version 0.1.0)" in text
    assert "toy_cases/data/toy_cases.parquet " in text and "at commit" not in text
    desc = tools.describe_dataset(reg, "toy_cases", eng)
    assert isinstance(desc, str)
    assert "Contract: toy_cases version 0.1.0; data product toy-hub, port toy_cases" in desc
    assert "Data from: the open data hub, release " in desc and "(built with contract version 0.1.0)" in desc
    info = tools.describe_dataset(reg, "toy_cases", eng, fmt="json")
    assert isinstance(info, dict) and info["provenance"]["output_port"] == "toy_cases"
    assert tools.describe_dataset(reg, "toy_cases", fmt="json")["provenance"] is None  # type: ignore[index]


def test_fetcher_arguments_and_retries(tmp_path: Path, reg: Registry, monkeypatch: Any) -> None:
    from health_data_registry import fetch as fetch_mod

    seen: list[tuple[str, dict[str, Any]]] = []
    sleeps: list[float] = []

    def always_slow(url: str, **kw: Any) -> Any:
        seen.append((url, kw))
        raise fetch_mod.FetchRefused("connect_failed", "the publisher could not be reached")

    monkeypatch.setattr(fetch_mod, "fetch", always_slow)
    get = crawl.fetcher(reg, None, sleep=sleeps.append, robots=False)
    with pytest.raises(fetch_mod.FetchRefused):
        get("https://data.cdc.gov/x")
    # a plain open-data host keeps the short backoff; the 10 s pace is for the hosts the access policy targets
    assert len(seen) == crawl.RETRIES == 4 and sleeps == [2, 4, 8]
    url, kw = seen[0]
    assert url == "https://data.cdc.gov/x"
    assert kw == {
        "allowed_hosts": reg.hosts,
        "headers": {"Accept": "application/json"},
        "timeout": crawl.FETCH_TIMEOUT_S,
    }
    assert crawl.FETCH_TIMEOUT_S == 180.0


def test_provenance_carries_quality_and_claude_routes(tmp_path: Path, reg: Registry, released: Path) -> None:
    rel = json.loads((released / "manifest.json").read_text())
    qual = {"tool": "dbt", "results": [{"test": "t", "checks": "c", "status": "pass", "rows_affected": 0}]}
    rel["sources"]["toy_cases"]["quality"] = qual
    (released / "manifest.json").write_text(json.dumps(rel))
    eng = engine(reg, tmp_path, released)
    assert eng.provenance("toy_cases")["quality"] == {"tool": None, "results": []}
    eng.manifest("toy_cases")
    p = eng.provenance("toy_cases")
    assert p["quality"] == qual
    assert any(line.startswith("- MCP server: add health-data-registry") for line in p["add_to_claude"])
    from health_data_registry import tools

    desc = tools.describe_dataset(reg, "toy_cases", eng)
    assert isinstance(desc, str) and "Add it to a Claude project:\n- Plugin (coming)" in desc
    prov = tools.get_provenance(reg, eng, source_id="toy_cases", fmt="json")
    assert isinstance(prov, dict) and any(
        n.startswith("Add it to a Claude project: - Plugin") for n in prov["notes"]
    )


def _files(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if p.is_file()} if root.exists() else set()


def test_restricted_source_is_live_only_and_never_written(
    tmp_path: Path, reg: Registry, monkeypatch: Any
) -> None:
    from health_data_registry import live

    urls: list[str] = []

    def get(url: str) -> Any:
        urls.append(url)
        return raw_fetch(url, RECORDS)

    before = _files(tmp_path)
    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=get)
    assert eng.provenance("toy_listed")["data_from"] == (
        "not loaded yet: the registry's saved copy where there is one, otherwise "
        "Centers for Disease Control and Prevention, read live when asked (never published)"
    )
    out = eng.query_metric("toy_listed", "case_count", filters={"condition": "Syphilis"})
    assert out["rows"][0][0] == 1000
    attribution = out["caveats"][0]
    assert attribution.startswith(
        "Data from Centers for Disease Control and Prevention, used under CC BY-NC-SA 3.0 IGO"
    )
    assert (
        LISTED_TERMS in attribution
        and "not stored" in attribution
        and "Cite as: CDC. Toy table." in attribution
    )
    assert out["method"].startswith(attribution)
    assert out["source"]["data_from"] == "publisher" and out["source"]["snapshot_id"].startswith("live-")
    sql = eng.query_sql("SELECT count(*) AS n FROM toy_listed")
    assert sql["rows"] == [[len(RECORDS), len(RECORDS) - 1]] and sql["caveats"][0] == attribution
    assert len(urls) == 1  # one in-memory read serves the question's several lookups
    # Nothing derived from the restricted source is ever written: no lake, cache, Parquet or DuckDB file.
    assert _files(tmp_path) == before
    assert eng.provenance("toy_listed")["data_from"].endswith("UTC and not stored")
    # Past the in-memory limit, the publisher is read again.
    monkeypatch.setattr(live, "LIVE_TTL_S", -1.0)
    eng.manifest("toy_listed")
    assert len(urls) == 2 and _files(tmp_path) == before


def test_maintainer_lake_never_holds_restricted_data(tmp_path: Path, reg: Registry) -> None:
    from health_data_registry.crawl import LiveOnly, refresh_dataset

    with pytest.raises(LiveOnly, match="read live from"):
        refresh_dataset(reg.get("toy_listed"), tmp_path / "lake", lambda u: raw_fetch(u, RECORDS))
    assert not (tmp_path / "lake").exists()
    # A stray restricted snapshot in a lake is ignored by the server.
    lake = tmp_path / "lake2"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, RECORDS)
    build_snapshot(lake, reg.get("toy_listed"), [raw_fetch("https://data.cdc.gov/x", RECORDS)], [f])
    eng = Engine(registry=reg, lake=lake, hub=None, cache=tmp_path / "c", fetch_at_run_time=False)
    with pytest.raises(QueryRefused):
        eng.manifest("toy_listed")


def test_cli_refresh_skips_restricted(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    from health_data_registry import cli

    root = write_hub_registry(tmp_path / "reg")
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    monkeypatch.setattr(cli, "_fetcher", lambda reg, log=None: lambda url: raw_fetch(url, RECORDS))
    assert cli.main(["refresh", "--all"]) == 0
    out = capsys.readouterr().out
    assert "skip toy_listed: toy_listed is read live from" in out and "ok   toy_cases" in out
    assert not (tmp_path / "lake" / "datasets" / "toy_listed").exists()


def _staging_fails_on(monkeypatch: pytest.MonkeyPatch, year: str) -> None:
    """Make staging itself fail on a table holding ``year``: a bad value alone is flagged, never a failure."""
    from health_data_registry import live

    real = live.stage_compiled

    def staged(
        con: duckdb.DuckDBPyConnection, entry: Any, contract: Any, source: str, *args: Any, **kwargs: Any
    ) -> Any:
        if con.execute(f"SELECT count(*) FROM {source} WHERE year = ?", [year]).fetchone() != (0,):
            raise duckdb.ConversionException("made to fail")
        return real(con, entry, contract, source, *args, **kwargs)

    monkeypatch.setattr(live, "stage_compiled", staged)


@pytest.fixture
def one_bad_read(
    tmp_path: Path, reg: Registry, released: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[int], tuple[Engine, list[str]]]:
    """An engine whose n-th read of the publisher gives a table staging fails on; and the reads it made."""
    _staging_fails_on(monkeypatch, "not a year")

    def build(n: int) -> tuple[Engine, list[str]]:
        calls: list[str] = []

        def get(url: str) -> Any:
            calls.append(url)
            return raw_fetch(url, [{**RECORDS[0], "year": "not a year"}] if len(calls) == n else RECORDS)

        return engine(reg, tmp_path, released, fetch_at_run_time=True, getter=get), calls

    return build


def test_a_bad_live_table_is_refused_for_that_source_only(
    one_bad_read: Callable[[int], tuple[Engine, list[str]]],
) -> None:
    eng, calls = one_bad_read(1)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_listed")
    assert e.value.code == "publisher_bad_table" and "Other sources are not affected" in str(e.value)
    # The hub source still answers, and the next question reads the publisher afresh.
    assert eng.manifest("toy_cases").origin == "hub"
    assert eng.manifest("toy_listed").origin == "publisher" and len(calls) == 2


def _no_result(real: Any) -> Any:
    """The report with its first result gone, its expected list kept: that check never ran."""
    return replace(real, results=real.results[1:])


def _rule_error(real: Any) -> Any:
    """The report with its first result turned into a rule error: that check could not run."""
    return replace(
        real, results=real.results[1:], rule_errors=({"test": real.results[0]["test"], "error": "boom"},)
    )


@pytest.mark.parametrize(
    "spoil",
    [lambda real: quality.QualityReport((), ()), _no_result, _rule_error],
    ids=["no-result-at-all", "one-check-with-no-result", "a-check-that-could-not-run"],
)
def test_a_live_table_whose_checks_did_not_all_run_is_refused(
    tmp_path: Path, reg: Registry, released: Path, monkeypatch: pytest.MonkeyPatch, spoil: Any
) -> None:
    """Issue #222: a live table answers with a caveat when a check fails, but never when its checks did not all
    run, as the lake and publish paths judge the same record."""
    from health_data_registry import staging

    real = staging.run_rules
    runs: list[int] = []

    def flaky(con: Any, table: str, rules: Any) -> quality.QualityReport:
        runs.append(1)
        report = real(con, table, rules)
        return spoil(report) if len(runs) == 1 else report

    monkeypatch.setattr(staging, "run_rules", flaky)
    eng = engine(reg, tmp_path, released, fetch_at_run_time=True, getter=lambda url: raw_fetch(url, RECORDS))
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_listed")
    assert e.value.code == "quality_not_run"
    assert str(e.value) == (
        f"{reg.get('toy_listed').entry.publisher} sent a table for toy_listed, but not all of its data checks "
        "could run, so no numbers are shown for it. Other sources are not affected."
    )
    # One next step, said once: the code's own, not the generic one.
    assert e.value.next_step == "Try again later; if it keeps happening, run the Something's wrong helper."
    tables = {r[0] for r in eng.connect().execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    assert "toy_listed" not in tables and "toy_listed" not in eng.manifests  # dropped, not just unlisted
    # The hub source still answers, and the next question reads the publisher afresh.
    assert eng.manifest("toy_cases").origin == "hub"
    assert eng.manifest("toy_listed").origin == "publisher"


def test_a_clean_reload_clears_an_older_unchecked_refusal(
    one_bad_read: Callable[[int], tuple[Engine, list[str]]],
) -> None:
    """A refusal recorded for a table that later loads cleanly never answers a later, different failure."""
    eng, _calls = one_bad_read(2)
    eng._unchecked["toy_listed"] = "an older refusal"
    assert eng.manifest("toy_listed").origin == "publisher"
    assert "toy_listed" not in eng._unchecked
    eng._unchecked["toy_listed"] = "an older refusal"
    eng.manifests.pop("toy_listed")
    eng._live.pop("toy_listed")
    with pytest.raises(QueryRefused) as e:  # the table that could not be read is refused for that reason
        eng.manifest("toy_listed")
    assert e.value.code == "publisher_bad_table" and "toy_listed" not in eng._unchecked


def test_cache_never_evicts_a_file_a_view_reads(tmp_path: Path, reg: Registry, released: Path) -> None:
    eng = engine(reg, tmp_path, released)
    eng.manifest("toy_cases")
    file = eng._hub_files["toy_cases"][0]
    eng.hub.max_bytes = 1  # every later download tries to empty the cache
    eng.hub.fetch("toy_listed/README.md")
    assert file.is_file()
    eng._reconnect()
    assert eng.query_sql("SELECT count(*) AS n FROM toy_cases")["rows"] == [[len(RECORDS), len(RECORDS) - 1]]


def test_a_cached_file_removed_elsewhere_is_downloaded_again(
    tmp_path: Path, reg: Registry, released: Path
) -> None:
    eng = engine(reg, tmp_path, released)
    eng.manifest("toy_cases")
    eng._hub_files["toy_cases"][0].unlink()
    eng._reconnect()
    assert "toy_cases" not in eng._hub_files
    assert eng.query_sql("SELECT count(*) AS n FROM toy_cases")["rows"] == [[len(RECORDS), len(RECORDS) - 1]]


@pytest.mark.parametrize("value", ["5GB", "0", "-1", "0.4", "nan", "inf", "abc"])
def test_a_mistyped_cache_limit_falls_back_to_the_default(monkeypatch: Any, value: str, caplog: Any) -> None:
    monkeypatch.setenv("HDR_CACHE_MAX_GB", value)
    assert hub.cache_max_bytes() == hub.DEFAULT_CACHE_MAX_BYTES
    assert "HDR_CACHE_MAX_GB" in caplog.text


def test_live_tables_are_never_loaded_into_a_file(tmp_path: Path, reg: Registry) -> None:
    from health_data_registry.live import load_live

    con = duckdb.connect(str(tmp_path / "x.duckdb"))
    with pytest.raises(ValueError, match="never written to disk"):
        load_live(con, reg.get("toy_listed"), RECORDS)
    mem = duckdb.connect(":memory:")
    with pytest.raises(ValueError, match="text or NULL"):
        load_live(
            mem,
            reg.get("toy_listed"),
            [{**RECORDS[0], "year": object()}],
            provenance=LiveProvenance("live-x", ("0" * 64,)),
        )
    tables = mem.execute("SELECT table_name FROM duckdb_tables()").fetchall()
    assert tables == []  # nothing half-loaded is left behind


def test_every_engine_connection_is_locked_down(tmp_path: Path, reg: Registry, released: Path) -> None:
    def get(url: str) -> Any:
        return raw_fetch(url, RECORDS)

    eng = engine(reg, tmp_path, released, fetch_at_run_time=True, getter=get)

    def locked() -> bool:
        row = (
            eng.connect()
            .execute(
                "SELECT current_setting('enable_external_access') = false AND current_setting('lock_configuration')"
            )
            .fetchone()
        )
        return bool(row and row[0])

    assert locked()  # empty
    eng.manifest("toy_cases")  # hub view: a reconnect
    assert locked()
    eng.manifest("toy_listed")  # live table: another reconnect
    assert locked()


def test_eviction_orders_by_last_use_not_access_time(tmp_path: Path) -> None:
    import os

    old, new = tmp_path / "old.parquet", tmp_path / "new.parquet"
    old.write_bytes(b"x" * 10)
    new.write_bytes(b"y" * 10)
    os.utime(old, (2_000_000_000, 1))  # read recently on a noatime mount: only atime moved
    os.utime(new, (1, 1_000_000))
    assert hub.evict(tmp_path, 10, set()) == [old]


def test_query_sql_across_sources_keeps_every_source(tmp_path: Path, reg: Registry, released: Path) -> None:
    """Outside review (c): a query over two tables carries both sources' provenance, licences and reviews."""
    from health_data_registry import tools

    eng = engine(reg, tmp_path, released, fetch_at_run_time=True, getter=lambda u: raw_fetch(u, RECORDS))
    sql = "SELECT year FROM toy_cases UNION ALL SELECT year FROM toy_listed"
    undeclared = tools.query_sql(eng, sql, fmt="json")  # no join declared between them: refused (#74)
    assert isinstance(undeclared, dict) and undeclared.get("refused") == "undeclared_join", undeclared
    eng.declared_joins = frozenset({frozenset({"toy_cases", "toy_listed"})})  # as a reviewed join would be
    out = tools.query_sql(eng, sql, fmt="json")
    assert isinstance(out, dict) and "rows" in out, out
    prov = [n for n in out["notes"] if n.startswith("Provenance for ")]
    assert [p.split(":")[0] for p in prov] == ["Provenance for toy_cases", "Provenance for toy_listed"]
    assert all("raw file sha256 " in p for p in prov)  # live reads hash the bytes fetched, too
    assert all("licence: " in p and "contract_status" not in p for p in prov)
    cites = [n for n in out["notes"] if n.startswith("Citation, give only when asked")]
    assert cites and all(
        "[Data set]" in c and "sha256" not in c for c in cites
    )  # one line per distinct citation
    assert not any("Not yet reviewed" in n for n in out["notes"])


def test_latest_pointer_is_swapped_in_one_step(tmp_path: Path, reg: Registry, monkeypatch: Any) -> None:
    """MotherDuck review 3: LATEST is replaced atomically, so a failed write leaves the old pointer whole."""
    import os

    from health_data_registry import store

    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    latest = next((lake / "datasets").glob("*/LATEST"))
    before = latest.read_text()

    def boom(src: Any, dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        store._point_latest(lake, latest.parent.name, "20990101T000000Z-000000000000")
    assert latest.read_text() == before


# ------------------------------------------------------------------- fix round: shared cache and deadlines


def test_hubs_on_one_cache_never_evict_each_others_files(
    tmp_path: Path, reg: Registry, released: Path
) -> None:
    other = tmp_path / "other-release"
    shutil.copytree(released, other)
    first = Hub(url=str(released), cache=tmp_path / "cache")
    second = Hub(url=str(other), cache=tmp_path / "cache")
    held, _ = first.snapshot(reg.get("toy_cases"))
    first.snapshot(reg.get("toy_cases"))  # the same file twice is held once
    assert held.resolve() in second.in_use()  # one registry for the whole cache
    second.max_bytes = 1  # every download by the second hub tries to empty the cache
    second.fetch("toy_listed/README.md")
    assert held.is_file()  # the first hub's view still reads it
    first.release_files()
    assert held.resolve() not in second.in_use() and first._in_use == set()
    second.fetch("manifest.json")
    assert not held.exists()  # given back: evictable like any other file
    first.release_files()  # nothing held: a no-op


def test_a_closed_pinned_engine_gives_its_files_back(tmp_path: Path, reg: Registry, released: Path) -> None:
    eng = engine(reg, tmp_path, released)
    eng.manifest("toy_cases")
    file = eng._hub_files["toy_cases"][0].resolve()
    assert file in eng.hub.in_use()
    eng.close(release_hub=False)  # another engine shares this hub: its files stay held
    assert eng._con is None and file in eng.hub.in_use()
    eng.close()
    assert file not in eng.hub.in_use()
    engine(reg, tmp_path, None).close()  # no hub: nothing to give back


def test_a_hub_download_ends_by_the_call_deadline(tmp_path: Path, monkeypatch: Any) -> None:
    import time

    import huggingface_hub

    from health_data_registry import deadline

    seen: dict[str, Any] = {}

    def slow(repo: str, filename: str, **kw: Any) -> str:
        seen.update(kw)
        time.sleep(2)
        return "never"

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", slow)
    h = Hub(
        url=f"hf://datasets/org/hub@release-{RUN}", cache=tmp_path, api=Refs({f"release-{RUN}": COMMIT_A})
    )
    start = time.monotonic()
    with deadline.call_deadline(0.3), pytest.raises(deadline.DeadlineExceeded):
        h.fetch("manifest.json")
    assert time.monotonic() - start < 1.5  # not the 2 s the download would take
    assert 0 < seen["etag_timeout"] <= 0.3 and seen["token"] is False


def test_a_slow_release_lookup_ends_by_the_call_deadline(tmp_path: Path) -> None:
    import time

    from health_data_registry import deadline

    class Slow:
        def list_repo_refs(self, *a: Any, **kw: Any) -> Any:
            time.sleep(2)

    h = Hub(url="hf://datasets/org/hub", cache=tmp_path, api=Slow())
    start = time.monotonic()
    with deadline.call_deadline(0.2), pytest.raises(deadline.DeadlineExceeded):
        h.revision()
    assert time.monotonic() - start < 1.5 and h._rev is None


def test_a_helper_that_outlives_its_call_is_a_straggler_until_it_ends() -> None:
    """A late hub download may still write the cache: the hosted guard takes no question while one runs."""
    import threading
    import time

    from health_data_registry import deadline

    done = threading.Event()
    base = deadline.stragglers()
    with deadline.call_deadline(0.05), pytest.raises(deadline.DeadlineExceeded):
        deadline.bounded(lambda: done.wait(5))
    assert deadline.stragglers() == base + 1
    done.set()
    for _ in range(100):
        if deadline.stragglers() == base:
            break
        time.sleep(0.01)
    assert deadline.stragglers() == base


def test_past_the_cap_of_stragglers_a_bounded_call_refuses_busy_at_once(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """#46: abandoned helpers can't pile up. With MAX_STRAGGLERS still running, no new helper starts: the call
    gets HelpersBusy (BUSY) at once, through the hub's own failure handling, and a finished helper stops counting."""
    import threading
    import time

    from health_data_registry import deadline

    base = deadline.stragglers()
    monkeypatch.setattr(deadline, "MAX_STRAGGLERS", base + 2)
    done = threading.Event()
    for _ in range(2):
        with deadline.call_deadline(0.05), pytest.raises(deadline.DeadlineExceeded):
            deadline.bounded(lambda: done.wait(5))
    started: list[str] = []
    with deadline.call_deadline(5), pytest.raises(deadline.HelpersBusy) as busy:
        deadline.bounded(lambda: started.append("ran"))
    assert started == [] and busy.value.code == "busy" and str(busy.value) == deadline.BUSY

    class Api:
        def list_repo_refs(self, *a: Any, **k: Any) -> Any:
            started.append("looked up")

    with deadline.call_deadline(5), pytest.raises(deadline.HelpersBusy):  # not turned into hub_unreachable
        Hub(url="hf://datasets/org/hub", cache=tmp_path, api=Api()).revision()
    assert started == []
    done.set()
    for _ in range(200):
        if deadline.stragglers() == base:
            break
        time.sleep(0.01)
    with deadline.call_deadline(5):
        assert deadline.bounded(lambda: "ok") == "ok"  # the helpers ended: they no longer count


def test_bounded_and_check_outside_and_inside_a_deadline(monkeypatch: Any) -> None:
    import time

    from health_data_registry import deadline

    assert deadline.bounded(lambda: 7) == 7  # no deadline: just runs
    deadline.check()
    with deadline.call_deadline(5):
        assert deadline.bounded(lambda: "ok") == "ok"
        with pytest.raises(KeyError, match="boom"):
            deadline.bounded(lambda: {}["boom"])  # the helper's own error comes back as is
        deadline.check()
    with deadline.call_deadline(0.05):
        time.sleep(0.06)
        with pytest.raises(deadline.DeadlineExceeded):
            deadline.check()
        with pytest.raises(deadline.DeadlineExceeded):
            deadline.bounded(lambda: "too late")  # nothing left: never started
    with deadline.call_deadline(0.05):
        time.sleep(0.06)
        with pytest.raises(deadline.DeadlineExceeded):
            Engine(registry=Registry(root=Path("."), datasets={}), lake=Path("x"), hub=None).connect()


def test_why_unreadable_gives_the_reason_from_the_manifest_alone(
    tmp_path: Path, reg: Registry, released: Path
) -> None:
    """Hub.why_unreadable runs snapshot()'s checks without downloading the data, so describing a source and reading its
    numbers give the same reason, in plain words without a release tag or contract version (hard rule 17)."""
    ds = reg.get("toy_cases")
    assert Hub(url=str(released), cache=tmp_path / "c0").why_unreadable(ds) is None
    rel = json.loads((released / "manifest.json").read_text())
    rel["sources"]["toy_cases"]["contract"]["version"] = "9.9.9"
    (released / "manifest.json").write_text(json.dumps(rel))
    why = Hub(url=str(released), cache=tmp_path / "c1").why_unreadable(ds)
    assert why is not None and why.code == "contract_mismatch" and "No numbers were read" in str(why)
    assert not list((tmp_path / "c1").rglob("*.parquet"))  # only the manifest was read
    eng = engine(reg, tmp_path / "e1", released)
    # Built for a newer way of reading it than the tool knows: both tools say updating the tool is the way out.
    assert eng.not_served_reason("toy_cases") == hub.mismatch_phrase(ds, "9.9.9") == why.phrase
    assert "until the tool is updated" in str(why.phrase) and "Update the tool" in str(why)
    with pytest.raises(QueryRefused) as e:
        eng.manifest("toy_cases")
    assert e.value.code == "contract_mismatch"  # snapshot() refuses for the very same reason
    del rel["sources"]["toy_cases"]
    (released / "manifest.json").write_text(json.dumps(rel))
    gone = Hub(url=str(released), cache=tmp_path / "c2").why_unreadable(ds)
    assert gone is not None and gone.code == "not_on_hub"
    assert (
        str(gone)
        == f"{ds.entry.title} isn't in the open data release this server reads, so no numbers were read for it."
    )
    assert RUN not in str(gone) and "release-" not in str(gone)
    assert engine(reg, tmp_path / "e2", released).not_served_reason("toy_cases") == hub.NOT_ON_HUB_PHRASE


def test_each_reason_reads_the_same_in_both_tools(tmp_path: Path, reg: Registry, released: Path) -> None:
    """An earlier release says it waits for a rebuild in both tools; a reason with no phrase is still a "no"."""
    ds = reg.get("toy_cases")
    assert "hasn't been rebuilt yet" in hub.mismatch_phrase(ds, "0.0.1")
    assert "hasn't been rebuilt yet" in hub.mismatch_message(ds, "0.0.1")
    for phrase in (hub.NOT_ON_HUB_PHRASE, hub.mismatch_phrase(ds, "0.0.1"), hub.mismatch_phrase(ds, "9.9.9")):
        assert phrase.startswith(("isn't", "can't")) and "version" not in phrase and "release-" not in phrase

    class Unphrased:
        def why_unreadable(self, _: object) -> HubError:
            return HubError("some_new_check", "A new check refused it.")

    eng = Engine(registry=reg, lake=tmp_path / "no-lake", hub=Unphrased(), cache=tmp_path / "cache")
    assert eng.not_served_reason("toy_cases") == query.NOT_SERVED_OTHERWISE


@pytest.mark.parametrize(
    "damage",
    [
        lambda rel: rel.update(sources=["toy_cases"]),
        lambda rel: rel["sources"].update(toy_cases="hosted"),
        lambda rel: rel["sources"]["toy_cases"].update(contract="0.1.0"),
        lambda rel: rel.update(files=[]),
    ],
)
def test_a_damaged_manifest_is_one_plain_refusal(
    damage: Any, tmp_path: Path, reg: Registry, released: Path
) -> None:
    """sharp-edges: a manifest of the wrong shape is hub_bad_manifest, never an AttributeError that fails the call."""
    rel = json.loads((released / "manifest.json").read_text())
    damage(rel)
    (released / "manifest.json").write_text(json.dumps(rel))
    with pytest.raises(HubError) as e:
        Hub(url=str(released), cache=tmp_path / "c").why_unreadable(reg.get("toy_cases"))
    assert e.value.code == "hub_bad_manifest"
    eng = engine(reg, tmp_path, released)
    assert eng.not_served_reason("toy_cases") is None  # suggest_datasets carries on; the read refuses plainly
    with pytest.raises(QueryRefused) as read:
        eng.manifest("toy_cases")
    assert read.value.code == "hub_bad_manifest"


def test_aligned_with_gbd_declines_when_no_source_could_be_read(
    tmp_path: Path, reg: Registry, released: Path
) -> None:
    """As get_series does: every source failed, so a decline with each reason, never a bare empty table."""
    from health_data_registry import tools

    rel = json.loads((released / "manifest.json").read_text())
    rel["sources"]["toy_cases"]["contract"]["version"] = "9.9.9"
    (released / "manifest.json").write_text(json.dumps(rel))
    eng = engine(reg, tmp_path, released)
    for fn in (tools.get_aligned_with_gbd, tools.get_series):
        out = fn(reg, eng, condition="Legionellosis", fmt="json")
        assert isinstance(out, dict) and out["rows"] == [] and out["refused"] == ["source_unreadable"]
        assert any("couldn't be read" in n and "No numbers were read" in n for n in out["notes"])
        # What happened is a note of its own; the next step is a step (better-writing on #1018).
        (step,) = out["next_step"]
        assert step.startswith(
            "Follow the step in each source's note above, or read the publisher's own page"
        )
        assert tools.NOTHING_READ_NOTE in out["notes"] or "suggested_gbd_call" in out
        assert out["columns"]  # the table's shape is still shown
        assert not any(
            "beside these observed rows" in n for n in out["notes"]
        )  # there are none to read beside


def test_a_source_that_hasnt_passed_the_go_live_checks_is_served_from_the_release(
    tmp_path: Path, reg: Registry, released: Path
) -> None:
    """ADR 0024: no reader holds a source back for the go-live checks; and its answer doesn't say so."""
    from health_data_registry.golive import NOT_ASSESSED

    ds = reg.get("toy_cases")
    unassessed = Registry(
        root=reg.root, datasets={**reg.datasets, "toy_cases": replace(ds, golive=NOT_ASSESSED)}
    )
    eng = engine(unassessed, tmp_path, released)
    assert eng.not_served_reason("toy_cases") is None
    assert eng.manifest("toy_cases").origin == "hub"
    out = eng.query_metric("toy_cases", "case_count", filters={"condition": "Legionellosis"})
    assert out["rows"] and not any("passed" in c for c in out["caveats"])


def test_warm_cache_restart_serves_pinned_tag_when_tag_lookup_is_down(
    tmp_path: Path, reg: Registry, released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a warm cache, restarting while the Hub's tag lookup is down still serves the pinned tag."""
    from types import SimpleNamespace

    import huggingface_hub

    def fake_download(repo: str, filename: str, **kw: Any) -> str:
        target = Path(kw["local_dir"]) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((released / filename).read_bytes())
        return str(target)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", fake_download)
    tag = f"release-{RUN}"
    commit = "a" * 40

    class LiveRefs:
        def list_repo_refs(self, repo: str, *, repo_type: str) -> Any:
            return SimpleNamespace(tags=[SimpleNamespace(name=tag, target_commit=commit)])

    cache = tmp_path / "c"
    first = Hub(url=f"hf://datasets/org/hub@{tag}", cache=cache, api=LiveRefs())
    _, m1 = first.snapshot(reg.get("toy_cases"))
    assert m1.release_commit == commit

    # Now both the refs API and downloads fail (Hub is down): a fresh Hub on the same cache still answers.
    class DeadRefs:
        def list_repo_refs(self, repo: str, *, repo_type: str) -> Any:
            raise OSError("hub down")

    def offline_download(*a: Any, **kw: Any) -> str:
        raise OSError("hub down")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", offline_download)
    restarted = Hub(url=f"hf://datasets/org/hub@{tag}", cache=cache, api=DeadRefs())
    _, m2 = restarted.snapshot(reg.get("toy_cases"))
    assert (m2.release_ref, m2.release_commit) == (tag, commit)


def test_bad_build_warning_passes_through_privacy_filter(
    tmp_path: Path, reg: Registry, released: Path
) -> None:
    import io
    import logging

    from health_data_registry import hosted

    # Corrupt build.json in a local copy so checked_build logs its warning and refuses.
    rel_copy = tmp_path / "rel"
    shutil.copytree(released, rel_copy)
    manifest = json.loads((rel_copy / "manifest.json").read_text(encoding="utf-8"))
    (rel_copy / "build.json").write_text("{not json", encoding="utf-8")
    build_ref = {"build_id": "build-" + "a" * 64, "manifest": "build.json", "sha256": "0" * 64}
    manifest["build"] = build_ref
    manifest["files"]["build.json"] = {"sha256": "0" * 64}
    manifest["sources"]["toy_cases"]["build"] = build_ref
    (rel_copy / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    buf = io.StringIO()
    handler = hosted.configure_logging(buf)
    try:
        h = Hub(url=str(rel_copy), cache=tmp_path / "c")
        with pytest.raises(HubError) as exc:
            h.snapshot(reg.get("toy_cases"))
        assert exc.value.code == "hub_bad_build"
    finally:
        logging.getLogger().removeHandler(handler)
    logged = buf.getvalue()
    assert "hub release build.json refused" in logged and "details withheld" not in logged


def test_hub_notes_rebuild_every_kind_of_staging_note() -> None:
    silver = {"row_count": 2, "problems": [["cases", "why", 2]], "absent": ["m2"]}
    notes = " ".join(hub.hub_notes({"silver": silver}))
    assert (
        "2 row(s) have no usable value in cases (why)" in notes and "no longer have the field 'm2'" in notes
    )


def test_eviction_skips_a_file_another_reader_already_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone, held = tmp_path / "a", tmp_path / "b"
    gone.write_bytes(b"x" * 100)
    held.write_bytes(b"y" * 100)
    os.utime(gone, (1, 1))
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self == gone:
            real(self)  # another process got there first
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert hub.evict(tmp_path, 0, set()) == [gone, held]


def test_a_cached_tag_is_replaced_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Hub(url="unused", cache=tmp_path)
    h._save_cached_tag("org/repo", "release-1", "a" * 40)
    path = h._tag_cache_path("org/repo")

    def stopped(*_: Any) -> None:
        raise OSError("stopped before the swap")

    monkeypatch.setattr(os, "replace", stopped)
    h._save_cached_tag("org/repo", "release-2", "b" * 40)
    assert h._read_cached_tags("org/repo") == {"release-1": "a" * 40}
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_an_interrupted_write_of_the_dropped_sources_keeps_the_earlier_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Hub(url="unused", cache=tmp_path)
    h._tag_cache_path("org/repo").parent.mkdir(parents=True)
    h._dropped = frozenset({"a"})
    h._save_dropped("org/repo", "release-1")

    def stopped(*_: Any) -> None:
        raise OSError("stopped before the swap")

    monkeypatch.setattr(os, "replace", stopped)
    h._dropped = frozenset({"a", "b"})
    h._save_dropped("org/repo", "release-1")
    assert h._read_dropped("org/repo", "release-1") == {"a"}
