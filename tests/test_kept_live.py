"""Saved tables of sources read live (kept_live): intermediate and mart only, private, immutable, and read only when
the publisher can't be reached. Made-up rows from the transform fixtures (hard rule 5)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest
import yaml
from huggingface_hub.utils import filter_repo_objects

from health_data_registry import crawl, deadline, ingest, kept_live, private, tools
from health_data_registry.adapters import tableau
from health_data_registry.fetch import FetchRefused
from health_data_registry.landing import ingestion
from health_data_registry.live import LiveTable
from health_data_registry.publish import export_public
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import Manifest, RawFetch
from tests.conftest import raw_fetch
from tests.fixture_lake_helpers import fixture_records, registry, series
from tests.publish_helpers import RUN, make_lake, write_hub_registry
from tests.workflows_helpers import workflow_jobs

LIVE = kept_live.live_sources(registry())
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


@pytest.fixture(autouse=True)
def _forget_the_hub() -> None:
    kept_live.forget()


def _read(dataset_id: str, fetched: str) -> LiveTable:
    """A whole read of a source's fixture records, as live.fetch_live would give it at `fetched`."""
    ds = registry().get(dataset_id)
    records = fixture_records(dataset_id)
    if any("document_retrieved_at" in r for r in records):  # the adapter stamps each fetch's own time
        records = [{**r, "document_retrieved_at": fetched} for r in records]
    manifest = Manifest(
        dataset=ds.id,
        snapshot_id=f"live-{fetched}",
        contract_version=ds.contract.version,
        semantic_version=ds.semantic.version,
        catalog_status=ds.entry.status,
        retrieved_at=fetched,
        source_urls=[ds.entry.source.api_url],
        raw_sha256=[hashlib.sha256(fetched.encode()).hexdigest()],
        row_count=len(records),
        licence=ds.entry.licence.id,
        redistribution=False,
        partial=False,
        origin="publisher",
        notes=["attribution", "kept in memory"],
    )
    return LiveTable(records=records, manifest=manifest, fetched=0.0, scope=kept_live.full_scope(ds))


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
        f"private/{DS}/kept/checked.manifest.json",
    }  # no raw response, no raw records, no staging rows
    assert all(stat.S_IMODE(p.stat().st_mode) & 0o077 == 0 for p in (tmp_path / "private").rglob("*"))
    m = json.loads((tmp_path / kept / "copy.manifest.json").read_text(encoding="utf-8"))
    assert m["source_urls"] and all(u.startswith(API) for u in m["source_urls"])
    assert m["raw_sha256"] == [raw_fetch(API, fixture_records(DS)).sha256]
    assert m["retrieved_at"] and m["licence"] and m["contract_sha256"] and m["models_sha256"]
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


@pytest.mark.parametrize("dataset_id", LIVE)
def test_every_live_source_saves_once_and_reloads(tmp_path: Path, dataset_id: str) -> None:
    ds = registry().get(dataset_id)
    assert kept_live.save(tmp_path, ds, _read(dataset_id, "2026-01-08T00:00:00+00:00")) is not None
    assert (
        kept_live.save(tmp_path, ds, _read(dataset_id, "2026-01-15T00:00:00+00:00")) is None
    )  # same figures
    copy = kept_live.newest(tmp_path, ds)
    assert copy is not None
    held = kept_live.as_read(registry(), ds, copy)
    con = duckdb.connect()
    kept_live.load(con, ds, copy)
    row = con.execute(f'SELECT COUNT(*) FROM "{ds.id}"').fetchone()
    assert row == (held.manifest.row_count,) and held.manifest.row_count > 0
    through = kept_live.period(ds, copy)
    assert through is None or through[:2] == "20"  # a year or a date, never a label


def test_an_empty_read_is_not_saved_over_the_newest_copy(tmp_path: Path) -> None:
    _keep(tmp_path)
    before = _files(tmp_path / "private")
    ds = registry().get(DS)
    empty = replace(_read(DS, "2026-02-01T00:00:00+00:00"), records=[])
    with pytest.raises((kept_live.NotKept, ValueError)):
        kept_live.save(tmp_path, ds, empty)
    assert _files(tmp_path / "private") == before


def test_a_saved_copy_answers_without_reading_the_publisher(tmp_path: Path) -> None:
    live = series(_engine(tmp_path / "none", _get(fixture_records(DS))), **ASK)
    _keep(tmp_path)
    before = _files(tmp_path)
    engine = _engine(tmp_path, _down)  # asked, it would fail
    with deadline.call_deadline(60):
        out = tools.get_series(engine.registry, engine, fmt="json", **ASK)
    assert isinstance(out, dict) and not out.get("refused"), out
    assert [r["value"] for r in series(engine, **ASK)] == [r["value"] for r in live]
    said = json.dumps(out, default=str).lower()
    assert "saved copy" in said and "running through 20" in said and "read from the publisher on 20" in said
    assert not any(
        word in said for word in ("fetched live", "not stored", "unreachable", "could not be reached")
    )
    assert engine.provenance(DS)["data_from"].startswith("the registry's saved copy, read from ")
    assert _files(tmp_path) == before  # the server only reads


@pytest.mark.parametrize("spoil", ["none saved", "older contract", "other models", "changed rows"])
def test_without_a_usable_copy_the_publisher_is_read_as_before(tmp_path: Path, spoil: str) -> None:
    if spoil != "none saved":
        copy = tmp_path / "private" / DS / "kept" / str(_keep(tmp_path))
        record = copy / "copy.manifest.json"
        m = json.loads(record.read_text(encoding="utf-8"))
        if spoil == "older contract":
            record.write_text(json.dumps({**m, "contract_version": "0.0.0"}), encoding="utf-8")
        elif spoil == "other models":
            record.write_text(json.dumps({**m, "models_sha256": "0" * 64}), encoding="utf-8")
        else:
            rows = copy / f"{m['mart']}.jsonl"
            rows.write_text(rows.read_text(encoding="utf-8").replace("1", "2"), encoding="utf-8")
    asked: list[str] = []
    get = _get(fixture_records(DS))

    def counted(url: str) -> RawFetch:
        asked.append(url)
        return get(url)

    before = _files(tmp_path)
    assert series(_engine(tmp_path, counted), **ASK)
    assert asked and _files(tmp_path) == before  # read live, and nothing of the read kept
    out = tools.get_series(registry(), _engine(tmp_path, _down), fmt="json", **ASK)
    assert isinstance(out, dict) and out.get("refused") and not out.get("rows"), out


def test_a_saved_copy_with_a_check_that_did_not_run_is_held_back_as_a_stored_copy_is(tmp_path: Path) -> None:
    record = tmp_path / "private" / DS / "kept" / str(_keep(tmp_path)) / "copy.manifest.json"
    m = json.loads(record.read_text(encoding="utf-8"))
    record.write_text(json.dumps({**m, "quality": {**m["quality"], "results": []}}), encoding="utf-8")
    engine = _engine(tmp_path, _down)
    out = tools.get_series(engine.registry, engine, fmt="json", **ASK)
    assert isinstance(out, dict) and out.get("refused") and not out.get("rows"), out


class _Api:
    """A Hugging Face that holds every repo as private, and records what was asked of it."""

    def __init__(self, files: list[str] | None = None) -> None:
        self.files = files or []
        self.downloads: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.squashed: list[str] = []

    def repo_info(self, repo_id: str, **_: Any) -> Any:
        return SimpleNamespace(private=True, id=repo_id)

    def repo_exists(self, repo_id: str, **_: Any) -> bool:
        return True

    def list_repo_files(self, repo_id: str, **_: Any) -> list[str]:
        return self.files

    def delete_folder(self, path_in_repo: str, **_: Any) -> None:
        self.deleted.append(path_in_repo)

    def super_squash_history(self, repo_id: str, **_: Any) -> None:
        self.squashed.append(repo_id)

    def delete_repo(self, repo_id: str, **_: Any) -> None:
        pass

    def snapshot_download(self, repo_id: str, **kwargs: Any) -> None:
        self.downloads.append({"repo": repo_id, **kwargs})

    def upload_folder(self, **kwargs: Any) -> None:
        self.uploads.append(kwargs)


def _ingest(
    lake: Path, api: Any, get: Any, *, scheduled: bool = False, waited: list[float] | None = None
) -> int:
    """`health-data-registry ingest <live source>`, with a fake publisher and hub."""
    config = ingestion(registry().root)
    assert config is not None
    job = ingest.Job(registry(), lake, registry().get(DS), config.crawl, scheduled=scheduled, get=get)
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
    assert sorted(matched) == sorted(names) and "checked.manifest.json" in names
    hosts, kept = api.downloads[:2]  # what the jobs share about the host, then the saved tables' manifests
    assert hosts["repo"] == "someone/health-data-registry-ops-host-state"
    assert kept["allow_patterns"] == [f"{DS}/kept/*.manifest.json", f"{DS}/pages/*.page.json"]
    assert not list(tmp_path.rglob("raw"))


def test_ingest_of_a_live_source_fetches_without_a_log_so_no_file_reaches_lake_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs: list[Any] = []

    def fetcher(_registry: Any, log: Any, **_: Any) -> Any:
        logs.append(log)
        return _get(fixture_records(DS))

    monkeypatch.setattr(crawl, "fetcher", fetcher)
    assert _ingest(tmp_path, None, None) == 0
    assert logs == [None]


def test_a_scheduled_run_reads_only_when_the_sources_cadence_makes_it_due(tmp_path: Path) -> None:
    read = _get(fixture_records(DS))

    def get(url: str) -> RawFetch:
        return replace(read(url), retrieved_at=datetime.now(UTC))

    assert _ingest(tmp_path, None, get, scheduled=True) == 0  # nothing kept yet, so it is due
    assert _ingest(tmp_path, None, _down, scheduled=True) == 0  # just read: nothing is fetched
    ds = registry().get(DS)
    days = kept_live.CADENCE_DAYS[ds.entry.refresh]
    today = datetime.now(UTC).date()
    assert not kept_live.is_due(tmp_path, ds, today + timedelta(days=days - 1))
    assert kept_live.is_due(tmp_path, ds, today + timedelta(days=days))


@pytest.mark.parametrize(
    ("limit", "due_after"),
    [(None, 365), (7, 7), (400, 365)],
)
def test_a_copy_is_due_at_the_sooner_of_its_cadence_and_the_configured_age(
    tmp_path: Path, limit: int | None, due_after: int
) -> None:
    annual = "who_gho_hiv_incidence"
    ds = registry().get(annual)
    assert ds.entry.refresh == "annual"
    read = _read(annual, datetime.now(UTC).isoformat())
    kept_live.save(tmp_path, ds, read)
    dated = private.kept_area(tmp_path, annual) / kept_live.CHECKED
    today = datetime.now(UTC).date()
    dated.write_text(json.dumps({"checked_on": today.isoformat()}), encoding="utf-8")
    assert not kept_live.is_due(tmp_path, ds, today + timedelta(days=due_after - 1), limit)
    assert kept_live.is_due(tmp_path, ds, today + timedelta(days=due_after), limit)


@pytest.mark.parametrize(
    ("error", "tries"),
    [
        (FetchRefused("timeout", "slow"), 3),
        (OSError("connection reset"), 3),
        (FetchRefused("blocked", "no"), 1),
        (ValueError("the layout changed"), 1),
    ],
)
def test_ingest_tries_only_a_passing_publisher_error_again(
    tmp_path: Path, error: Exception, tries: int
) -> None:
    asked: list[str] = []

    def get(url: str) -> RawFetch:
        asked.append(url)
        raise error

    assert _ingest(tmp_path, None, get, waited=[]) == 1
    assert len(asked) == tries and _files(tmp_path / "private") == {}


def test_ingest_reads_nothing_when_it_has_nowhere_to_keep_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert ingest.command(registry(), tmp_path, DS, years=None, scheduled=True, store=True) == 1
    assert "HF_TOKEN" in capsys.readouterr().err and _files(tmp_path) == {}


def test_the_job_list_is_the_catalogs_live_sources() -> None:
    assert ingest.jobs(registry(), "keep") == LIVE and DS in LIVE


def _hub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    monkeypatch.setenv("HDR_PRIVATE_HF_TOKEN", "read-token")


def test_the_server_reads_the_copy_from_the_private_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = tmp_path / "job"
    name = str(_keep(held))
    _hub(monkeypatch)

    def download(repo: str, token: str, folder: Path) -> str:
        for rel, body in _files(private.private_root(held)).items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_bytes(body)
        return "a" * 40

    found = kept_live.newest(tmp_path / "server", registry().get(DS), downloader=download)
    assert found is not None and found.folder.name == name


def test_a_slow_hub_is_left_at_the_calls_deadline_and_a_failed_read_is_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hub(monkeypatch)
    release = threading.Event()
    tried: list[str] = []

    def slow(repo: str, token: str, folder: Path) -> str:
        tried.append(repo)
        release.wait(60)
        return "a" * 40

    started = time.monotonic()
    with deadline.call_deadline(5):  # long enough to reach the download on a loaded machine
        assert kept_live.newest(tmp_path, registry().get(DS), downloader=slow) is None
    assert time.monotonic() - started < 30
    assert kept_live.newest(tmp_path, registry().get(DS), downloader=slow) is None
    assert len(tried) == 1
    release.set()
    for t in threading.enumerate():
        if t.name == "deadline-bounded":
            t.join(10)


def test_purge_deletes_a_live_sources_folder_of_the_shared_dataset_and_its_history(tmp_path: Path) -> None:
    api = _Api([f"{DS}/kept/x/copy.manifest.json", "other/kept/y/copy.manifest.json"])
    done = private.purge(tmp_path, DS, api=api, owner="org")
    assert api.deleted == [DS] and api.squashed == ["org/health-data-registry-private-saved-live-tables"]
    assert any("saved tables" in line for line in done)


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


ROOT = Path(__file__).resolve().parents[1]
SERVED = "a" * 40


def _run_step(tmp_path: Path, step_id: str, stubs: dict[str, str], env: dict[str, str]) -> tuple[int, str]:
    """Run one step of keep-live.yml's plan job, with stand-ins for the commands it calls."""
    (step,) = [s for s in workflow_jobs("keep-live.yml")["plan"]["steps"] if s.get("id") == step_id]
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    out = tmp_path / "out"
    out.write_text("", encoding="utf-8")
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out), **env}
    done = subprocess.run(["bash", "-c", step["run"]], cwd=ROOT, env=env, capture_output=True, check=False)  # noqa: S603, S607
    return done.returncode, out.read_text(encoding="utf-8")


def _resolve(
    tmp_path: Path, *, served: str = "9.8.7", wanted: str = "", status: str = "behind"
) -> tuple[int, str]:
    stubs = {
        "curl": f'echo "$@" >> "{tmp_path}/asked"; echo \'{{"version": "{served}"}}\'',
        "gh": f'case "$2" in */commits/refs/tags/v9.8.7) echo {SERVED};; */compare/main...*) echo {status};; '
        "*) exit 1;; esac",
    }
    env = {"GITHUB_REPOSITORY": "org/repo", "WANTED": wanted, "TRIES": "2", "WAIT_S": "0"}
    return _run_step(tmp_path, "release", stubs, env)


@pytest.mark.parametrize("wanted", ["", "v9.8.7"])
def test_the_workflow_checks_out_the_release_the_server_runs(tmp_path: Path, wanted: str) -> None:
    jobs = workflow_jobs("keep-live.yml")
    assert _resolve(tmp_path, wanted=wanted) == (0, f"commit={SERVED}\n")
    assert "-mcp.hf.space/healthz" in (tmp_path / "asked").read_text(encoding="utf-8")
    assert jobs["plan"]["outputs"]["commit"] == "${{ steps.release.outputs.commit }}"
    (keep,) = [s for s in jobs["keep"]["steps"] if "actions/checkout" in s.get("uses", "")]
    assert keep["with"]["ref"] == "${{ needs.plan.outputs.commit }}"
    # The plan lists the sources from that release too: its last checkout is of the same commit.
    listed = [s for s in jobs["plan"]["steps"] if "actions/checkout" in s.get("uses", "")][-1]
    assert listed["with"]["ref"] == "${{ steps.release.outputs.commit }}"


@pytest.mark.parametrize(
    "over",
    [
        {"wanted": "v9.9.0"},  # the server never comes up on the new release
        {"served": "building"},
        {"status": "ahead"},  # not on main
        {"status": "diverged"},
    ],
)
def test_the_workflow_reads_nothing_without_a_served_release_of_main(
    tmp_path: Path, over: dict[str, str]
) -> None:
    assert _resolve(tmp_path, **over) == (1, "")


@pytest.mark.parametrize("job", ["plan", "keep"])
def test_every_checkout_is_installed_before_the_registry_is_run(job: str) -> None:
    """A checkout cleans the workspace, environment and all, so each needs its own install."""
    installed, checkouts = False, 0
    for step in workflow_jobs("keep-live.yml")[job]["steps"]:
        if "actions/checkout" in step.get("uses", ""):
            installed, checkouts = False, checkouts + 1
        run = step.get("run", "")
        if "uv sync --locked" in run:
            installed = True
        if "uv run --no-sync" in run:
            assert installed, step["name"]
    assert checkouts


def test_a_source_main_no_longer_lists_is_not_read(tmp_path: Path) -> None:
    stubs = {"uv": 'echo \'sources=["kept","removed_on_main"]\''}
    env = {"MAIN": '["kept","new_on_main"]'}
    assert _run_step(tmp_path, "list", stubs, env) == (0, 'sources=["kept"]\n')


def test_one_keep_live_run_at_a_time_and_each_space_deploy_starts_one() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/keep-live.yml").read_text(encoding="utf-8"))
    assert workflow["concurrency"] == {"group": "keep-live", "cancel-in-progress": False}
    job = workflow_jobs("deploy-space.yml")["keep-live"]
    assert job["needs"] == "deploy" and job["permissions"] == {"actions": "write"}
    run = job["steps"][0]["run"]
    assert "gh workflow run keep-live.yml" in run and "--ref main" in run
    assert '-f release="$TAG" -f due_only=true' in run
    env = workflow_jobs("keep-live.yml")["keep"]["steps"][-1]["env"]
    assert "inputs.due_only" in env["SCHEDULED"]


def test_no_live_sources_catalog_text_describes_how_the_registry_stores_or_reads_it() -> None:
    """How an answer was read is something the server knows when it answers, so it is said once, in code. A caveat,
    summary or licence name keeps to the publisher and its terms."""
    ours = re.compile(
        r"(?i)read live|live from|never (?:stored|copied|mirrored|republished)|read (?:live )?at run time"
    )
    said = [
        (ds.id, text)
        for ds in (registry().get(i) for i in LIVE)
        for text in (ds.entry.summary or "", ds.entry.licence.name or "", *ds.entry.caveats)
        if ours.search(text)
    ]
    assert not said


IMM = "detroit_dhd_resp_immunization"


def _seasons(fetched: str, *seasons: str) -> LiveTable:
    """A read of the immunization tab holding these seasons' weekly rows (the age chart has none)."""
    rows = fixture_records(IMM)
    weekly = [r for r in rows if r["Season"] is not None]
    records = [r for r in rows if r["Season"] is None] + [{**r, "Season": s} for s in seasons for r in weekly]
    read = _read(IMM, fetched)
    entry = registry().get(IMM).entry
    pages = [tableau.view_url(entry, "Immunization", {"Season": s}) for s in seasons]
    return replace(read, records=records, manifest=replace(read.manifest, source_urls=pages))


def _held_seasons(lake: Path, ds: Any) -> set[str]:
    copy = kept_live.newest(lake, ds)
    assert copy is not None
    rows = (copy.folder / f"{copy.manifest['mart']}.jsonl").read_text(encoding="utf-8").splitlines()
    return {s for line in rows if (s := json.loads(line)["season"]) is not None}


def test_an_earlier_season_read_once_is_carried_into_the_next_copy(tmp_path: Path) -> None:
    ds = registry().get(IMM)
    assert kept_live.save(tmp_path, ds, _seasons("2026-12-01T00:00:00+00:00", "2025-2026", "2026-2027"))
    assert (
        kept_live.save(tmp_path, ds, _seasons("2026-12-08T00:00:00+00:00", "2026-2027")) is None
    )  # unchanged
    later = _seasons("2026-12-15T00:00:00+00:00", "2027-2028")
    assert kept_live.save(tmp_path, ds, later)
    assert _held_seasons(tmp_path, ds) == {"2025-2026", "2026-2027", "2027-2028"}


def test_a_view_read_once_is_asked_for_only_until_a_copy_holds_it(tmp_path: Path) -> None:
    ds = registry().get(IMM)

    def once(d: Any) -> list[Any]:
        return [v for v in d.entry.source.tableau.views if v.filters.get("Season")]

    # No copy: the earlier seasons are read now, so the adapter is told they are not to be skipped.
    assert [v.once for v in once(kept_live._unheld(tmp_path, ds))] == [False]
    assert kept_live.save(
        tmp_path,
        ds,
        _seasons("2026-12-01T00:00:00+00:00", "2023-2024", "2024-2025", "2025-2026", "2026-2027"),
    )
    assert once(kept_live._unheld(tmp_path, ds)) == []


def test_a_copy_whose_rows_were_not_restored_is_never_replaced_without_them(tmp_path: Path) -> None:
    ds = registry().get(IMM)
    assert kept_live.save(tmp_path, ds, _seasons("2026-12-01T00:00:00+00:00", "2025-2026"))
    copy = kept_live.newest(tmp_path, ds)
    assert copy is not None
    for path in copy.folder.glob("*.jsonl"):
        path.unlink()
    with pytest.raises(kept_live.NotKept, match="weren't restored"):
        kept_live.save(tmp_path, ds, _seasons("2026-12-08T00:00:00+00:00", "2026-2027"))


def test_a_carried_season_keeps_its_own_read_s_provenance(tmp_path: Path) -> None:
    ds = registry().get(IMM)
    first = _seasons("2026-12-01T00:00:00+00:00", "2025-2026", "2026-2027")
    assert kept_live.save(tmp_path, ds, first)
    later = _seasons("2026-12-15T00:00:00+00:00", "2027-2028")
    assert kept_live.save(tmp_path, ds, later)
    copy = kept_live.newest(tmp_path, ds)
    assert copy is not None
    m = copy.manifest
    assert m["raw_sha256"] == [*later.manifest.raw_sha256, *first.manifest.raw_sha256]
    assert [r["retrieved_at"][:10] for r in m["reads"]] == ["2026-12-15", "2026-12-01"]
    assert any("earlier seasons are from reads made on 2026-12-01" in note for note in m["notes"])


def test_a_week_in_two_seasons_is_answered_with_each_row_s_season(tmp_path: Path) -> None:
    ds = registry().get(IMM)
    rows = fixture_records(IMM)
    week = next(r for r in rows if r["worksheet"] == "Coverage by Week" and r["Vaccine Type"] == "Influenza")
    records = [*rows, {**week, "Season": "2025-2026", "SUM(Cumulative Cvg)": "44"}]
    assert kept_live.save(tmp_path, ds, replace(_read(IMM, "2026-12-01T00:00:00+00:00"), records=records))
    said = str(
        tools.get_series(
            registry(), _engine(tmp_path, _down), condition="Influenza immunization coverage",
            locations=["Detroit"], source_id=IMM,
        )
    )  # fmt: skip
    assert "season: 2025-2026" in said and "season: 2026-2027" in said
