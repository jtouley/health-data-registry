"""scripts/last_good.py: which earlier pull stands in for a source this refresh didn't pull, and how one made under
an earlier contract is rebuilt from its own raw bytes."""

from __future__ import annotations

import importlib.util
import json
import urllib.error
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

import health_data_registry.registry as registry_module
from health_data_registry.crawl import rebuild_dataset, refresh_dataset
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import RawFetch, latest_snapshot
from tests.conftest import CONTRACT, RECORDS, raw_fetch, write_registry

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


@pytest.fixture
def kept(tmp_path: Path, registry: Registry) -> Path:
    def get(url: str) -> RawFetch:
        return raw_fetch(url, RECORDS if "offset=0" in url else [], PULLED)

    refresh_dataset(registry.get("toy_cases"), tmp_path / "kept", get)
    return tmp_path / "kept"


def later(tmp_path: Path, contract: str) -> Registry:
    return load_registry(write_registry(tmp_path / "later", contract=contract))


def test_a_rebuild_keeps_the_pull_date_urls_and_hashes(tmp_path: Path, kept: Path) -> None:
    before = latest_snapshot(kept, "toy_cases")
    assert before is not None
    reg = later(tmp_path, CONTRACT.replace("version: 0.1.0", "version: 0.2.0"))
    new = rebuild_dataset(reg.get("toy_cases"), kept, tmp_path / "again")
    old = before[1]
    assert new.contract_version == "0.2.0" and new.snapshot_id != old.snapshot_id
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
    lg: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kept: Path, registry: Registry
) -> None:
    assert rebuild(lg, monkeypatch, registry, kept) == 0
    assert latest_snapshot(tmp_path / "again", "toy_cases") is not None


@pytest.mark.parametrize(
    "contract",
    [
        # A field the saved bytes don't carry, and a required value they leave empty.
        CONTRACT.replace("sourceField, value: m2", "sourceField, value: m9"),
        CONTRACT.replace("logicalType: integer\n        description: Confirmed", "logicalType: integer\n"
                         "        required: true\n        description: Confirmed"),
    ],
)  # fmt: skip
def test_a_rebuild_that_fails_a_check_is_left_to_a_fetch(
    lg: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kept: Path, contract: str
) -> None:
    assert contract != CONTRACT
    assert rebuild(lg, monkeypatch, later(tmp_path, contract), kept) == 1
    assert not (tmp_path / "again").exists()


@pytest.mark.parametrize("damage", ["raw", "meta"])
def test_a_pull_without_its_bytes_or_fetch_dates_is_not_rebuilt(
    lg: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kept: Path,
    registry: Registry,
    damage: str,
) -> None:
    path = next((kept / "raw").iterdir()) if damage == "raw" else next(kept.glob("raw_records/*/*.meta.json"))
    path.unlink()
    assert rebuild(lg, monkeypatch, registry, kept) == 1
    assert not (tmp_path / "again").exists()


def test_the_workflow_asks_the_publisher_only_when_a_rebuild_fails() -> None:
    text = (ROOT / ".github/workflows/refresh.yml").read_text(encoding="utf-8")
    tried = text.index("if uv run --no-sync python scripts/last_good.py rebuild")
    assert tried < text.index('if ! uv run --no-sync health-data-registry fetch "$source"')
