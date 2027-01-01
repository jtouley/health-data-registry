"""The private follow-on mart: built by dbt after the walks, kept like a saved live table, never released (ADR
0032). dbt is stood in for here; the model itself has dbt unit tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import build_manifest, cli, openalex_marts, openalex_sample, private
from health_data_registry.publish import export_public
from health_data_registry.registry import load_registry
from tests.publish_helpers import RUN, make_lake, write_hub_registry
from tests.workflows_helpers import workflow_jobs

REPO = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(REPO)
WORKS = REGISTRY.get("openalex_works")
MART = "fct_openalex_followups"
CODE = {"commit": "a" * 40, "uv_lock_sha256": "b" * 64, "uncommitted_sha256": None}
NOW = datetime(2026, 12, 30, tzinfo=UTC)


@pytest.fixture(name="lake")
def openalex_lake(tmp_path: Path) -> Path:
    for store in ("openalex_works", "openalex_lookups"):
        fixtures = REPO / "tests" / "fixtures" / "transform" / "private" / store
        shutil.copytree(fixtures, tmp_path / "lake" / "private" / store)
    return tmp_path / "lake"


class Dbt:
    """Stands for dbt and the package check: writes the mart, or fails naming a test."""

    def __init__(self, asked_id: str = "doi:10.9999/synthetic.1", fails: bool = False) -> None:
        self.asked_id, self.fails, self.ran = asked_id, fails, []

    def __call__(self, command: Sequence[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.ran.append(list(command))
        assert not {"OPENALEX_API_KEY", "HF_TOKEN", "HDR_PRIVATE_HF_TOKEN"} & set(kw["env"])
        if command[:2] != ["dbt", "build"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        target = Path(kw["env"]["HDR_TRANSFORM_DB"]).parent
        if self.fails:
            results = {
                "results": [{"unique_id": "test.synthetic_rule", "status": "fail", "message": "10.9999"}]
            }
            (target / "run_results.json").write_text(json.dumps(results))
            return subprocess.CompletedProcess(command, 1, "10.9999/in-the-output", "")
        con = duckdb.connect(kw["env"]["HDR_TRANSFORM_DB"])
        con.execute("CREATE SCHEMA main_private")
        con.execute(f"CREATE TABLE main_private.{MART} (asked_id VARCHAR, retrieved_at VARCHAR)")
        con.execute(f"INSERT INTO main_private.{MART} VALUES (?, '2026-12-30')", [self.asked_id])
        con.close()
        return subprocess.CompletedProcess(command, 0, "", "")


def _build(lake: Path, dbt: Dbt, now: datetime = NOW) -> list[str]:
    # Its own target folder: the checkout's is shared by every test worker.
    return openalex_marts.build(
        REGISTRY, lake, WORKS, code=CODE, run=dbt, now=now, target=lake.parent / "target"
    )


def _copies(lake: Path) -> list[Path]:
    return sorted(private.kept_area(lake, WORKS.id).glob("[!.]*"))


def test_the_mart_is_kept_once_with_what_it_was_built_from(
    lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for secret in ("OPENALEX_API_KEY", "HF_TOKEN", "HDR_PRIVATE_HF_TOKEN"):
        monkeypatch.setenv(secret, "synthetic")
    dbt = Dbt()
    said = _build(lake, dbt)
    assert said[0] == f"openalex_works: saved {MART} with 1 rows"
    build = next(c for c in dbt.ran if c[:2] == ["dbt", "build"])
    assert f"+{MART}" in build and "{private_tier: true}" in build
    (copy,) = _copies(lake)
    manifest = json.loads((copy / f"copy{private.MANIFEST_SUFFIX}").read_text())
    assert manifest["mart"] == MART and manifest["tables"][MART]["rows"] == 1
    assert set(manifest["inputs"]) == {"openalex_works", "openalex_lookups"}
    assert manifest["contract_sha256"] == WORKS.contract_sha256 and manifest["models_sha256"]
    assert "unchanged" in _build(lake, Dbt(), NOW + timedelta(days=1))[0] and len(_copies(lake)) == 1


def test_a_failed_build_keeps_the_last_copy_and_names_what_failed_without_a_value(lake: Path) -> None:
    _build(lake, Dbt())
    before = _copies(lake)
    with pytest.raises(openalex_marts.MartRefused) as refused:
        _build(lake, Dbt(fails=True), NOW + timedelta(days=1))
    assert "test.synthetic_rule" in str(refused.value) and "10.9999" not in str(refused.value)
    assert _copies(lake) == before


def test_only_the_named_stores_are_pinned(lake: Path) -> None:
    pinned = build_manifest.pin(
        REGISTRY, lake, code=CODE, private_tier=True, only=["openalex_works", "openalex_lookups"]
    )
    assert set(pinned["inputs"]) == {"openalex_works", "openalex_lookups"}
    assert pinned["inputs"]["openalex_works"]["private_store"]["version"]
    with pytest.raises(build_manifest.BuildManifestError, match="not a private-tier source"):
        build_manifest.pin(REGISTRY, lake, code=CODE, private_tier=True, only=["cdc_nndss_weekly"])


def test_a_public_release_holds_nothing_of_the_mart(tmp_path: Path, lake: Path) -> None:
    root = write_hub_registry(tmp_path / "reg")
    reg = load_registry(root)
    public = make_lake(tmp_path / "public", reg, tmp_path)
    _build(lake, Dbt(asked_id="doi:10.9999/marker-7f3"))
    shutil.copytree(lake / "private", public / "private")
    out = tmp_path / "hub"
    export_public(reg, public, str(out), run_date=RUN)
    held = [p for p in out.rglob("*") if p.is_file()]
    assert held and not any(MART in p.as_posix() or b"marker-7f3" in p.read_bytes() for p in held)


def test_the_command_takes_the_token_the_workflow_step_holds_and_says_no_address(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (step,) = [
        s for s in workflow_jobs("crawl-openalex.yml")["lookup"]["steps"] if "keep-mart" in str(s.get("run"))
    ]
    for name in step["env"]:
        monkeypatch.setenv(name, "synthetic")

    def broken(*_args: Any, **_kwargs: Any) -> list[str]:
        raise OSError("https://huggingface.co/datasets/synthetic/private")

    monkeypatch.setattr(openalex_marts, "keep", broken)
    assert cli.main(["keep-mart", "openalex_works"]) == 1
    said = capsys.readouterr().err
    assert "OSError" in said and "huggingface" not in said and "is not set" not in said


def test_the_pairs_are_drawn_from_the_database_the_build_wrote(
    lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def draw(*args: Any, **_kwargs: Any) -> list[str]:
        con = duckdb.connect(str(args[3]), read_only=True)
        seen.extend(r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall())
        con.close()
        return []

    monkeypatch.setattr(openalex_sample, "draw", draw)
    _build(lake, Dbt())
    assert seen == [MART]
