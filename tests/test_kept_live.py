"""Saved tables of sources read live (kept_live): intermediate and mart only, private, immutable, and read only when
the publisher can't be reached. Made-up rows from the transform fixtures (hard rule 5)."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from huggingface_hub.utils import filter_repo_objects

from health_data_registry import ingest, kept_live, private, tools
from health_data_registry.landing import ingestion
from health_data_registry.publish import export_public
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import RawFetch
from tests.conftest import raw_fetch
from tests.fixture_lake_helpers import fixture_records, registry, series
from tests.publish_helpers import RUN, make_lake, write_hub_registry

DS = "cdc_nwss_mpox"
API = "https://data.cdc.gov/resource/xpxn-rzgz.json"
ASK = {"condition": "mpox wastewater", "locations": ["Michigan"], "source_id": DS}


def _get(records: list[dict[str, Any]]) -> Any:
    def get(url: str) -> RawFetch:
        assert url.startswith(API), url
        return raw_fetch(API, records)

    return get


def _down(url: str) -> RawFetch:
    raise OSError("connection refused")


def _keep(lake: Path, records: list[dict[str, Any]] | None = None) -> str | None:
    ds = registry().get(DS)
    return kept_live.read_and_save(lake, ds, _get(fixture_records(DS) if records is None else records))


def _engine(lake: Path, get: Any) -> Engine:
    return Engine(registry=registry(), lake=lake, hub=None, fetch_at_run_time=True, getter=get)


def _files(lake: Path) -> dict[str, bytes]:
    return {p.relative_to(lake).as_posix(): p.read_bytes() for p in sorted(lake.rglob("*")) if p.is_file()}


def test_only_the_intermediate_and_mart_tables_are_saved_with_their_provenance(tmp_path: Path) -> None:
    name = _keep(tmp_path)
    assert name is not None
    kept = f"private/{DS}/kept/{name}"
    mart = f"{kept}/fct_{DS}.jsonl"
    assert set(_files(tmp_path)) == {
        f"{kept}/int_{DS}.jsonl",
        mart,
        f"{kept}/copy.manifest.json",
    }  # no raw response, no raw records, no staging rows
    assert all(stat.S_IMODE(p.stat().st_mode) & 0o077 == 0 for p in (tmp_path / "private").rglob("*"))
    m = json.loads((tmp_path / kept / "copy.manifest.json").read_text(encoding="utf-8"))
    assert m["source_urls"] and all(u.startswith(API) for u in m["source_urls"])
    assert m["raw_sha256"] == [raw_fetch(API, fixture_records(DS)).sha256]
    assert m["retrieved_at"] and m["licence"] and m["attribution"]
    assert m["contract_version"] == registry().get(DS).contract.version
    assert m["quality"]["results"] and set(m["tables"]) == {f"int_{DS}", m["mart"]}


def test_identical_rows_add_nothing_and_new_figures_add_a_copy_beside_the_old_one(tmp_path: Path) -> None:
    first = _keep(tmp_path)
    before = _files(tmp_path)
    assert _keep(tmp_path) is None
    assert _files(tmp_path) == before
    changed = fixture_records(DS)
    changed[0] = {**changed[0], "pcr_target_avg_conc": "12345.0"}
    second = _keep(tmp_path, changed)
    assert second is not None and second != first
    assert {k: v for k, v in _files(tmp_path).items() if k in before} == before  # never rewritten


def test_a_copy_is_never_overwritten(tmp_path: Path) -> None:
    private.write_kept(tmp_path, DS, "20260101t000000z-abc", {"a.jsonl": "1\n"})
    with pytest.raises(private.PrivateRefused, match="already there"):
        private.write_kept(tmp_path, DS, "20260101t000000z-abc", {"a.jsonl": "2\n"})


def test_a_read_of_some_states_is_never_saved_as_the_sources_copy(tmp_path: Path) -> None:
    ds = registry().get(DS)
    table = kept_live.fetch_live(ds, _get(fixture_records(DS)), scope={"state_territory": frozenset({"mi"})})
    with pytest.raises(kept_live.NotKept, match="never saved"):
        kept_live.save(tmp_path, ds, table)
    assert _files(tmp_path) == {}


@pytest.mark.parametrize("dataset_id", ["cdc_svi_county", "mdhhs_measles_county"])
def test_only_a_source_read_live_is_saved_this_way(tmp_path: Path, dataset_id: str) -> None:
    with pytest.raises(kept_live.NotKept, match="not read live"):
        kept_live.read_and_save(tmp_path, registry().get(dataset_id), _down)


def test_the_server_writes_nothing_on_a_live_read(tmp_path: Path) -> None:
    engine = _engine(tmp_path, _get(fixture_records(DS)))
    assert series(engine, **ASK)
    assert _files(tmp_path) == {}


def test_an_unreached_publisher_is_answered_from_the_saved_mart_with_the_period_it_runs_through(
    tmp_path: Path,
) -> None:
    live = series(_engine(tmp_path / "none", _get(fixture_records(DS))), **ASK)
    _keep(tmp_path)
    before = _files(tmp_path)
    engine = _engine(tmp_path, _down)
    out = tools.get_series(engine.registry, engine, fmt="json", **ASK)
    assert isinstance(out, dict) and not out.get("refused"), out
    assert [r["value"] for r in series(engine, **ASK)] == [r["value"] for r in live]
    said = " ".join(out["notes"])
    assert "saved copy" in said and "runs through 20" in said
    assert not any(
        word in said.lower() for word in ("unreachable", "failed", "could not be reached", "error")
    )
    assert _files(tmp_path) == before  # the server only reads


@pytest.mark.parametrize("spoil", ["none saved", "older contract", "changed rows"])
def test_without_a_usable_copy_the_publishers_refusal_stands(tmp_path: Path, spoil: str) -> None:
    if spoil != "none saved":
        copy = tmp_path / "private" / DS / "kept" / str(_keep(tmp_path))
        record = copy / "copy.manifest.json"
        m = json.loads(record.read_text(encoding="utf-8"))
        if spoil == "older contract":
            record.write_text(json.dumps({**m, "contract_version": "0.0.0"}), encoding="utf-8")
        else:
            rows = copy / f"{m['mart']}.jsonl"
            rows.write_text(rows.read_text(encoding="utf-8").replace("1", "2"), encoding="utf-8")
    engine = _engine(tmp_path, _down)
    out = tools.get_series(engine.registry, engine, fmt="json", **ASK)
    assert isinstance(out, dict) and out.get("refused"), out
    assert not out.get("rows")


class _Api:
    """A Hugging Face that holds every repo as private, and records what was asked of it."""

    def __init__(self) -> None:
        self.downloads: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []

    def repo_info(self, repo_id: str, **_: Any) -> Any:
        return SimpleNamespace(private=True, id=repo_id)

    def snapshot_download(self, repo_id: str, **kwargs: Any) -> None:
        self.downloads.append({"repo": repo_id, **kwargs})

    def upload_folder(self, **kwargs: Any) -> None:
        self.uploads.append(kwargs)


def _ingest(lake: Path, api: Any, get: Any, waited: list[float] | None = None) -> int:
    """`health-data-registry ingest <live source>`, with a fake publisher and hub."""
    config = ingestion(registry().root)
    assert config is not None
    job = ingest.Job(registry(), lake, registry().get(DS), config.crawl, get=get)
    return ingest.ingest(job, api=api, sleep=(lambda _s: None) if waited is None else waited.append)


def test_ingest_sends_only_the_saved_tables_to_the_sources_folder_of_one_private_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    api = _Api()
    assert _ingest(tmp_path, api, _get(fixture_records(DS))) == 0
    [sent] = api.uploads
    assert sent["repo_id"] == "someone/health-data-registry-private-saved-live-tables"
    assert Path(sent["folder_path"]) == tmp_path / "private" / DS / "kept"
    assert sent["path_in_repo"] == f"{DS}/kept"
    names = [p.relative_to(sent["folder_path"]).as_posix() for p in Path(sent["folder_path"]).rglob("*.*")]
    matched = filter_repo_objects(
        names, allow_patterns=sent["allow_patterns"], ignore_patterns=sent["ignore_patterns"]
    )
    assert sorted(matched) == sorted(names) and names  # the patterns reach the copy's own folder
    assert api.downloads[0]["allow_patterns"] == [f"{DS}/kept/*.manifest.json"]
    assert not list(tmp_path.rglob("raw"))  # no checkpoint, so no response is kept


def test_ingest_tries_a_publisher_error_again_and_then_fails_keeping_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    waited: list[float] = []
    assert _ingest(tmp_path, None, _down, waited) == 1
    assert waited and "FAIL" in capsys.readouterr().err and _files(tmp_path / "private") == {}


def test_ingest_reads_nothing_when_it_has_nowhere_to_keep_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert ingest.command(registry(), tmp_path, DS, years=None, scheduled=True, store=True) == 1
    assert "HF_TOKEN" in capsys.readouterr().err and _files(tmp_path) == {}


def test_the_job_list_is_the_catalogs_live_sources() -> None:
    listed = ingest.jobs(registry(), "keep")
    assert DS in listed and listed == sorted(d.id for d in registry() if d.entry.tier == "live")


def test_a_saved_copy_with_a_check_that_did_not_run_is_held_back_as_a_stored_copy_is(tmp_path: Path) -> None:
    record = tmp_path / "private" / DS / "kept" / str(_keep(tmp_path)) / "copy.manifest.json"
    m = json.loads(record.read_text(encoding="utf-8"))
    record.write_text(json.dumps({**m, "quality": {**m["quality"], "results": []}}), encoding="utf-8")
    engine = _engine(tmp_path, _down)
    out = tools.get_series(engine.registry, engine, fmt="json", **ASK)
    assert isinstance(out, dict) and out.get("refused") and not out.get("rows"), out


def test_the_server_reads_the_copy_from_the_private_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = tmp_path / "job"
    name = str(_keep(held))
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    monkeypatch.setenv("HDR_PRIVATE_HF_TOKEN", "read-token")

    def download(repo: str, token: str, folder: Path) -> str:
        for rel, body in _files(private.private_root(held)).items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_bytes(body)
        return "a" * 40

    found = kept_live.newest(tmp_path / "server", registry().get(DS), downloader=download)
    assert found is not None and found.folder.name == name


def test_a_public_release_holds_nothing_of_a_saved_copy(tmp_path: Path) -> None:
    root = write_hub_registry(tmp_path / "reg")
    reg = load_registry(root)
    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    private.write_kept(
        lake, "toy_listed", "20260101t000000z-abc", {"int_toy_listed.jsonl": '{"saved": "marker-7f3"}\n'}
    )
    out = tmp_path / "hub"
    export_public(reg, lake, str(out), run_date=RUN)
    assert not any(b"marker-7f3" in body for body in _files(out).values())
    assert not any("kept" in path.split("/") for path in _files(out))


def test_the_workflow_keeps_one_source_at_a_time_and_stores_only_from_main() -> None:
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/keep-live.yml").read_text(
        encoding="utf-8"
    )
    job = yaml.safe_load(text)["jobs"]["keep"]
    assert job["strategy"]["max-parallel"] == 1
    env = job["steps"][-1]["env"]
    assert "refs/heads/main" in env["HF_TOKEN"] and "--no-store" in env["KEEP"]
