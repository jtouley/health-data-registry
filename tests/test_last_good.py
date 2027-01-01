"""scripts/last_good.py: which earlier pull stands in for a source this refresh didn't pull, and how one made under
an earlier contract is rebuilt from its own raw bytes."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

import health_data_registry.registry as registry_module
from health_data_registry import naming
from health_data_registry.adapters import row_guard
from health_data_registry.crawl import CantRebuild, rebuild_dataset, refresh_dataset
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import RawFetch, latest_snapshot
from tests.conftest import CATALOG, CONTRACT, RECORDS, raw_fetch, write_registry
from tests.handoff_helpers import FakeBuckets
from tests.refresh_helpers import FakeDatasets

ROOT = Path(__file__).resolve().parents[1]
REFRESH = ".github/workflows/refresh.yml"


@pytest.fixture
def lg(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("last_good", ROOT / "scripts" / "last_good.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def keep(tmp_path: Path, bucket: FakeBuckets, source: str, pulled: str) -> None:
    note = tmp_path / "note.json"
    note.write_text(json.dumps({"retrieved_at": pulled}))
    raw = tmp_path / "raw"
    raw.write_text(source)
    bucket.put(f"good/{source}/pulled.json", note)
    bucket.put(f"good/{source}/raw/{source}", raw)


def find(
    lg: ModuleType,
    capsys: pytest.CaptureFixture[str],
    bucket: FakeBuckets,
    lake: Path,
    *sources: str,
    hub: Any = None,
) -> Any:
    args = ["find", "--lake", str(lake), "--run-id", "50", "--sources", json.dumps(sources)]
    args += ["--left-out", str(lake.parent / "left_out.json")]
    code = lg.main(args, bucket, hub)
    out = capsys.readouterr()
    return code, out.out.strip(), out.err


@pytest.fixture
def bucket(tmp_path: Path) -> FakeBuckets:
    """A hand-off bucket holding source one's last published pull."""
    held = FakeBuckets(tmp_path / "hub")
    keep(tmp_path, held, "one", "2026-12-15T07:00:00+00:00")
    return held


def test_a_published_pull_stands_in_for_a_source_this_run_didnt_pull(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path, bucket: FakeBuckets
) -> None:
    keep(tmp_path, bucket, "two", "2026-12-15T07:00:00+00:00")
    bucket.put("runs/50/pull/two/raw/two", tmp_path / "raw")
    code, out, _ = find(lg, capsys, bucket, tmp_path / "kept", "one", "two")
    assert (code, out) == (0, "one 2026-12-15T07:00:00+00:00")
    assert [p.name for p in (tmp_path / "kept" / "raw").iterdir()] == ["one"]  # two was pulled by this run


def published(tmp_path: Path, *older: str, **hosted: bool) -> FakeDatasets:
    """An open data hub whose newest release lists the `hosted` sources, with data (True) or without; an older one
    holds data for the `older` sources."""
    before = dict.fromkeys(older, True)
    for tag, listed in (("release-2026-12-08", before), ("release-2026-12-15", hosted)):
        folder = tmp_path / "data" / "tags" / tag
        folder.mkdir(parents=True)
        sources = {name: {"hosted": held} for name, held in listed.items()}
        (folder / "manifest.json").write_text(json.dumps({"sources": sources}))
    return FakeDatasets(tmp_path / "data")


def test_a_source_never_published_is_left_out_and_named(
    bucket: FakeBuckets, lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # A blocked load of this run's is no pull.
    bucket.put("runs/50/blocked/two/raw/two", tmp_path / "raw")
    hub = published(tmp_path, one=True, three=False)  # three is listed there without data
    code, out, err = find(lg, capsys, bucket, tmp_path / "kept", "one", "two", "three", hub=hub)
    assert (code, out) == (0, "one 2026-12-15T07:00:00+00:00")
    assert json.loads((tmp_path / "left_out.json").read_text()) == ["two", "three"]
    assert "::warning::two has never been published" in err and "::error::" not in err


def test_a_released_source_whose_good_copy_is_gone_stops_the_run(
    bucket: FakeBuckets, lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, _, err = find(
        lg, capsys, bucket, tmp_path / "kept", "one", "two", hub=published(tmp_path, one=True, two=True)
    )
    assert code == 1 and "no last good pull to fall back on: two." in err
    assert not (tmp_path / "left_out.json").exists()


def test_a_source_only_an_older_release_held_stops_the_run(
    bucket: FakeBuckets, lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    hub = published(tmp_path, "two", one=True, two=False)
    code, _, err = find(lg, capsys, bucket, tmp_path / "kept", "one", "two", hub=hub)
    assert code == 1 and "no last good pull to fall back on: two." in err


def test_one_release_manifest_that_cant_be_read_stops_the_run(
    bucket: FakeBuckets, lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    hub = published(tmp_path, one=True)
    (tmp_path / "data" / "tags" / "release-2026-12-08" / "manifest.json").write_text("{")
    code, _, err = find(lg, capsys, bucket, tmp_path / "kept", "one", "two", hub=hub)
    assert code == 1 and "::error::" in err
    assert not (tmp_path / "left_out.json").exists()


def test_no_pull_of_any_source_stops_the_run(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    empty = FakeBuckets(tmp_path / "hub")
    code, _, err = find(lg, capsys, empty, tmp_path / "kept", "one", "two", hub=published(tmp_path))
    assert code == 1 and "nothing is published" in err
    assert not (tmp_path / "left_out.json").exists()


class Down:
    """A bucket or hub that answers every call with an error."""

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def fail(*_args: object, **_kw: object) -> None:
            raise OSError(f"{name} failed")

        return fail


@pytest.mark.parametrize("broken", ["bucket", "hub"])
def test_a_bucket_or_release_that_cant_be_read_stops_the_run(
    bucket: FakeBuckets, lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path, broken: str
) -> None:
    read: Any = Down() if broken == "bucket" else bucket
    with pytest.raises((OSError, naming.NotPrivate), match="couldn't be checked|failed"):
        find(lg, capsys, read, tmp_path / "kept", "one", "two", hub=Down())
    assert not (tmp_path / "left_out.json").exists()


PULLED = datetime(2026, 12, 8, 6, 30, tzinfo=UTC)

# The toy source read with no $select, so its address doesn't change with the contract's fields.
ALL_FIELDS = CATALOG.replace("codebook_url:", "  socrata: {select: all}\ncodebook_url:")


def toy(tmp_path: Path, contract: str, name: str = "reg-all") -> Registry:
    return load_registry(write_registry(tmp_path / name, catalog=ALL_FIELDS, contract=contract))


@pytest.fixture
def kept(tmp_path: Path) -> Path:
    def get(url: str) -> RawFetch:
        return raw_fetch(url, RECORDS if "offset=0" in url else [], PULLED)

    refresh_dataset(toy(tmp_path, CONTRACT).get("toy_cases"), tmp_path / "kept", get)
    return tmp_path / "kept"


def test_a_rebuild_keeps_the_pull_date_urls_and_hashes(tmp_path: Path, kept: Path) -> None:
    before = latest_snapshot(kept, "toy_cases")
    assert before is not None
    reg = toy(tmp_path, CONTRACT.replace("version: 0.1.0", "version: 0.2.0"), "later")
    new = rebuild_dataset(reg.get("toy_cases"), kept, tmp_path / "again")
    old = before[1]
    assert new.contract_version == "0.2.0" and new.snapshot_id != old.snapshot_id
    assert (old.rebuilt_from, new.rebuilt_from) == (None, old.snapshot_id)
    assert new.retrieved_at == old.retrieved_at == PULLED.isoformat()
    assert (new.source_urls, new.raw_sha256) == (old.source_urls, old.raw_sha256)
    assert new.row_count == old.row_count == len(RECORDS)
    meta = tmp_path / "again" / "raw_records" / "toy_cases" / f"{new.snapshot_id}.meta.json"
    assert [f["retrieved_at"] for f in json.loads(meta.read_text())["fetches"]] == [PULLED.isoformat()]
    assert latest_snapshot(kept, "toy_cases") == before  # the kept pull is only read


def rebuild(lg: ModuleType, monkeypatch: pytest.MonkeyPatch, reg: Registry, kept: Path) -> int:
    monkeypatch.setattr(registry_module, "load_registry", lambda: reg)
    out = str(kept.parent / "again")
    return int(lg.main(["rebuild", "--lake", str(kept), "--out", out, "--sources", '["toy_cases"]']))


def test_the_command_hands_on_the_rebuilt_lake(
    lg: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kept: Path
) -> None:
    assert rebuild(lg, monkeypatch, toy(tmp_path, CONTRACT), kept) == 0
    assert latest_snapshot(tmp_path / "again", "toy_cases") is not None


@pytest.mark.parametrize(
    ("contract", "why"),
    [(CONTRACT.replace("sourceField, value: m2", "sourceField, value: m9"), "m9")],
)
def test_a_rebuild_that_lacks_a_field_is_left_to_a_fetch(
    lg: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kept: Path,
    contract: str,
    why: str,
) -> None:
    assert contract != CONTRACT
    assert rebuild(lg, monkeypatch, toy(tmp_path, contract, "later"), kept) == 1
    err = capsys.readouterr().err
    assert why in err and "saved fetches" not in err
    assert not (tmp_path / "again").exists()


def damaged_raw(kept: Path) -> None:
    next((kept / "raw").iterdir()).unlink()


def no_fetch_dates(kept: Path) -> None:
    next(kept.glob("raw_records/*/*.meta.json")).unlink()


def other_records(kept: Path) -> None:
    """The kept records hold something a new read of the same bytes would not (hard rule 15)."""
    path = next(kept.glob("raw_records/*/*.ndjson"))
    path.write_text(path.read_text().replace("OHIO", "Ohio"))


def one_more_saved_file(kept: Path) -> None:
    """The kept load saved a file that reading it again never asks for."""
    extra = raw_fetch("https://data.cdc.gov/resource/toy0-toy0.json?extra", [1])
    (kept / "raw" / extra.sha256).write_bytes(extra.content)
    meta = next(kept.glob("raw_records/*/*.meta.json"))
    doc = json.loads(meta.read_text())
    doc["fetches"].append({"url": extra.url, "sha256": extra.sha256, "retrieved_at": PULLED.isoformat()})
    meta.write_text(json.dumps(doc))
    manifest = next(kept.glob("datasets/*/*/*/manifest.json"))
    doc = json.loads(manifest.read_text())
    doc["raw_sha256"].append(extra.sha256)
    manifest.write_text(json.dumps(doc))


@pytest.mark.parametrize(
    ("damage", "why"),
    [
        (damaged_raw, "missing"),
        (no_fetch_dates, "doesn't record"),
        (other_records, "raw records come out differently"),
        (one_more_saved_file, "same saved files"),
    ],
)
def test_a_pull_that_cant_be_read_again_as_it_was_is_not_rebuilt(
    lg: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kept: Path,
    damage: Callable[[Path], None],
    why: str,
) -> None:
    damage(kept)
    assert rebuild(lg, monkeypatch, toy(tmp_path, CONTRACT), kept) == 1
    assert why in capsys.readouterr().err
    assert not (tmp_path / "again").exists()


def test_a_listing_is_never_rebuilt(tmp_path: Path, kept: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ds = toy(tmp_path, CONTRACT).get("toy_cases")
    monkeypatch.setattr(type(ds.entry.source), "config", lambda _self: SimpleNamespace(listing=object()))
    with pytest.raises(CantRebuild, match="listing"):
        rebuild_dataset(ds, kept, tmp_path / "again")


def test_a_person_level_pull_is_kept_flagged_and_never_stops_the_run(
    lg: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kept: Path,
) -> None:
    before = sorted(p.relative_to(kept) for p in kept.rglob("*") if p.is_file())

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise row_guard.RowLevelRefused("one row per person")

    reg = toy(tmp_path, CONTRACT)
    monkeypatch.setattr(row_guard, "check_grain", refuse)
    assert rebuild(lg, monkeypatch, reg, kept) == 3
    said = capsys.readouterr().err
    assert "::warning::toy_cases" in said and "saved and flagged" in said and "::error::" not in said
    assert sorted(p.relative_to(kept) for p in kept.rglob("*") if p.is_file()) == before
    assert not (tmp_path / "again").exists()  # not rebuilt into what this release publishes


# A stand-in for uv: it logs each call, names one stale source, and ends the rebuild and the fetch as asked.
STUB_UV = """#!/bin/sh
echo "$*" >> calls
case "$*" in
  *"last_good.py stale"*) echo one ;;
  *"last_good.py rebuild"*) exit "$REBUILD" ;;
  *"health-data-registry fetch"*) echo "$HDR_LAKE" > fetched_into; exit "$FETCH" ;;
esac
"""


@pytest.mark.parametrize(
    ("rebuilt", "fetched", "code", "asked"),
    [(0, 1, 0, False), (1, 0, 0, True), (1, 1, 1, True), (3, 0, 0, False)],
)
def test_the_step_asks_the_publisher_only_when_a_rebuild_fails(
    tmp_path: Path, rebuilt: int, fetched: int, code: int, asked: bool
) -> None:
    steps = yaml.safe_load((ROOT / REFRESH).read_text(encoding="utf-8"))["jobs"]["last-good"]["steps"]
    step = next(s for s in steps if s.get("name", "").startswith("Rebuild a kept pull"))
    assert "env" not in step  # it reads publishers, so it holds no token
    (tmp_path / "kept.txt").write_text("one 2026-12-15T07:00:00+00:00\n")
    (tmp_path / "kept").mkdir()
    stub = tmp_path / "bin" / "uv"
    stub.parent.mkdir()
    stub.write_text(STUB_UV)
    stub.chmod(0o755)
    env = {"PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}", "REBUILD": str(rebuilt),
           "FETCH": str(fetched)}  # fmt: skip
    (tmp_path / "step.sh").write_text(step["run"])
    ran = subprocess.run(["/bin/bash", "-eo", "pipefail", "step.sh"], cwd=tmp_path, env=env, check=False)
    calls = (tmp_path / "calls").read_text()
    assert ran.returncode == code
    assert ("health-data-registry fetch one" in calls) is asked
    # Both write to the folder the next step hands to the build.
    handed = next(s["run"] for s in steps if s.get("name", "").startswith("Hand them to the build"))
    assert "--lake again" in handed and "--out again " in calls
    if asked:
        assert (tmp_path / "fetched_into").read_text().strip() == str(tmp_path / "again")


@pytest.mark.parametrize(
    "change",
    [
        lambda e: {"licence": e.licence.model_copy(update={"redistribution": False})},  # read live
        lambda _e: {"private_store": "rows"},  # its terms allow copies, but not in this lake
    ],
)
def test_a_source_no_copy_is_stored_of_is_never_rebuilt(
    tmp_path: Path, kept: Path, change: Callable[[Any], dict[str, Any]]
) -> None:
    """Either reason is enough on its own: the licence guard must not need both."""
    ds = toy(tmp_path, CONTRACT).get("toy_cases")
    ds = dataclasses.replace(ds, entry=ds.entry.model_copy(update=change(ds.entry)))
    with pytest.raises(CantRebuild, match="no load in the public lake to read again"):
        rebuild_dataset(ds, kept, tmp_path / "again")
    assert not (tmp_path / "again").exists()
