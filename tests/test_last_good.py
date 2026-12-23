"""scripts/last_good.py: which earlier pull stands in for a source this refresh didn't pull, and how one made under
an earlier contract is rebuilt from its own raw bytes."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

import health_data_registry.registry as registry_module
from health_data_registry.adapters import row_guard
from health_data_registry.crawl import CantRebuild, rebuild_dataset, refresh_dataset
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import RawFetch, latest_snapshot
from tests.conftest import CATALOG, CONTRACT, RECORDS, raw_fetch, write_registry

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


def art(number: int, day: int, *, run: int, **changed: Any) -> dict[str, Any]:
    made: dict[str, Any] = {"id": number, "expired": False, "created_at": f"2026-12-{day:02}T07:00:00Z"}
    made["workflow_run"] = {"id": run, "head_branch": "main"}
    return made | changed


def find(
    lg: ModuleType,
    capsys: pytest.CaptureFixture[str],
    *found: dict[str, Any],
    path: str = REFRESH,
    compared: str = "behind",
    unpublished: tuple[int, ...] = (),
) -> Any:
    def get(url: str) -> Any:
        if "/compare/main...sha" in url:
            return {"status": compared}
        if "/jobs?" in url:
            held = int(url.split("/")[-2]) in unpublished
            return {"jobs": [{"name": lg.PUBLISH_JOB, "conclusion": "failure" if held else "success"}]}
        if "/runs/" in url:
            return {"path": path, "head_sha": "sha", "head_branch": "main"}
        return {"artifacts": list(found)}

    code = lg.main(["find", "--repo", "o/r", "--run-id", "50", "--sources", '["one"]'], get)
    out = capsys.readouterr()
    return code, out.out.strip(), out.err


def test_the_newest_earlier_pull_stands_in(lg: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45))
    assert (code, out) == (0, "one 2 2026-12-15T07:00:00Z")


def test_a_source_this_run_pulled_needs_no_stand_in(
    lg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert find(lg, capsys, art(1, 15, run=45), art(2, 22, run=50))[:2] == (0, "")


def test_a_newer_published_pull_is_used_over_this_runs_own(
    lg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    """A rerun of an old refresh must not put back a pull older than the one already published."""
    assert find(lg, capsys, art(1, 15, run=50), art(2, 22, run=60))[1].split()[1] == "2"


def test_a_pull_the_gate_held_or_an_expired_one_gives_way_to_an_older_good_one(
    lg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    held = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45), unpublished=(45,))
    gone = find(lg, capsys, art(1, 8, run=40), art(2, 15, run=45, expired=True))
    assert held[1].split()[1] == gone[1].split()[1] == "1"


@pytest.mark.parametrize("changed", [{"compared": "diverged"}, {"compared": "ahead"}, {"path": "ci.yml"},
                                     {"unpublished": (45,)}])  # fmt: skip
def test_a_pull_from_code_not_on_main_never_stands_in(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], changed: dict[str, Any]
) -> None:
    """The run's branch is named main in each case: a tag can be named main too, so only its commit counts."""
    code, out, err = find(lg, capsys, art(2, 15, run=45), **changed)
    assert (code, out) == (1, "") and "No published pull" in err and "one" in err


def test_the_publish_job_it_looks_for_exists(lg: ModuleType) -> None:
    jobs = yaml.safe_load((ROOT / REFRESH).read_text(encoding="utf-8"))["jobs"]
    assert jobs["publish"]["name"] == lg.PUBLISH_JOB


def test_a_kept_pull_that_cant_be_published_is_named(
    lg: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    source = "cdc_nndss_weekly"
    assert lg.main(["stale", "--lake", str(tmp_path), "--sources", f'["{source}"]']) == 0
    assert capsys.readouterr().out.strip() == source


def test_a_brief_github_error_is_asked_again_and_a_refusal_is_not(lg: ModuleType) -> None:
    asked: list[str] = []

    def fails(code: int) -> Any:
        def get(path: str) -> Any:
            asked.append(path)
            if len(asked) < 3:
                raise urllib.error.HTTPError(path, code, "no", Message(), None)
            return "answer"

        return lg._github_api.retrying(get, waits=(0, 0))

    assert fails(502)("/x") == "answer" and len(asked) == 3
    asked.clear()
    with pytest.raises(urllib.error.HTTPError):
        fails(404)("/x")
    assert len(asked) == 1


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
    [
        (CONTRACT.replace("sourceField, value: m2", "sourceField, value: m9"), "m9"),
        (CONTRACT.replace("logicalType: integer\n        description: Confirmed", "logicalType: integer\n"
                          "        required: true\n        description: Confirmed"), "cases"),
    ],
)  # fmt: skip
def test_a_rebuild_that_fails_a_check_is_left_to_a_fetch(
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


@pytest.mark.parametrize("shared", [False, True])
def test_a_person_level_pull_is_deleted_and_stops_the_run(
    lg: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kept: Path,
    shared: bool,
) -> None:
    raw = next((kept / "raw").iterdir())
    if shared:  # another source's kept pull cites the same bytes
        other = kept / "raw_records" / "other" / "x.meta.json"
        other.parent.mkdir()
        other.write_text(json.dumps({"fetches": [{"sha256": raw.name}]}))

    def refuse(*_args: object) -> None:
        raise row_guard.RowLevelRefused("one row per person")

    reg = toy(tmp_path, CONTRACT)
    monkeypatch.setattr(row_guard, "check_grain", refuse)
    assert rebuild(lg, monkeypatch, reg, kept) == 3
    assert "::error::toy_cases" in capsys.readouterr().err
    assert raw.exists() is shared
    assert (
        not (kept / "datasets" / "toy_cases").exists() and not (kept / "raw_records" / "toy_cases").exists()
    )
    assert not (tmp_path / "again").exists()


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
    [(0, 1, 0, False), (1, 0, 0, True), (1, 1, 1, True), (3, 0, 1, False)],
)
def test_the_step_asks_the_publisher_only_when_a_rebuild_fails(
    tmp_path: Path, rebuilt: int, fetched: int, code: int, asked: bool
) -> None:
    steps = yaml.safe_load((ROOT / REFRESH).read_text(encoding="utf-8"))["jobs"]["last-good"]["steps"]
    step = next(s for s in steps if s.get("name") == "Collect each missing source's last good pull")
    stub = tmp_path / "bin" / "uv"
    stub.parent.mkdir()
    stub.write_text(STUB_UV)
    stub.chmod(0o755)
    env = {"PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}", "REBUILD": str(rebuilt),
           "FETCH": str(fetched), "GITHUB_RUN_ID": "1", "GITHUB_REPOSITORY": "o/r", "PUBLIC": "[]",
           "GITHUB_TOKEN": "none"}  # fmt: skip
    (tmp_path / "step.sh").write_text(step["run"])
    ran = subprocess.run(["/bin/bash", "-eo", "pipefail", "step.sh"], cwd=tmp_path, env=env, check=False)
    calls = (tmp_path / "calls").read_text()
    assert ran.returncode == code
    assert ("health-data-registry fetch one" in calls) is asked
    # Both write to the folder the next step uploads.
    uploaded = next(s["with"]["path"] for s in steps if s.get("with", {}).get("name") == "lake-pulled-again")
    assert uploaded == "again/" and "--out again " in calls
    if asked:
        assert (tmp_path / "fetched_into").read_text().strip() == str(tmp_path / "again")
