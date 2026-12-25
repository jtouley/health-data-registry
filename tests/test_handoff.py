"""handoff.py: the lake goes from one refresh job to the next through a private bucket, and no workflow puts raw
bytes or raw records into anything a reader of the public repository can download."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import huggingface_hub
import pytest
import yaml

from health_data_registry import handoff, naming
from tests.handoff_helpers import FakeBuckets

ROOT = Path(__file__).resolve().parents[1]
BUCKET = "jtouley/health-data-registry-ops-refresh-handoff"
PULLED = datetime(2026, 12, 15, 7, tzinfo=UTC).isoformat()


@pytest.fixture(autouse=True)
def _owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(naming.OWNER_ENV, raising=False)


def lake(root: Path, source: str = "one", pulled: str = PULLED, raw: str = "a" * 64) -> Path:
    sid = "20261215T070000Z-000000000000"
    snapshot = root / "datasets" / source / "run_date=2026-12-15" / sid
    snapshot.mkdir(parents=True)
    manifest = {
        "dataset": source, "snapshot_id": sid, "contract_version": "1", "semantic_version": "1",
        "catalog_status": "draft", "retrieved_at": pulled, "source_urls": [], "raw_sha256": [raw],
        "row_count": 1, "licence": "x", "redistribution": True, "partial": False,
    }  # fmt: skip
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    (root / "datasets" / source / "LATEST").write_text(sid + "\n")
    for rel in (f"raw/{raw}", f"raw_records/{source}/{sid}.ndjson", f"fetch_log/source={source}/r.jsonl"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("{}\n")
    (root / "raw" / "half.tmp").write_text("x")
    (root / "ops").mkdir()
    (root / "ops" / "SERVING").write_text("x")
    return root


def test_a_missing_bucket_is_created_private(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub", private=None)
    handoff.push(handoff.Bucket(api), lake(tmp_path / "lake"), "runs/1/pull/one")
    assert api.private is True and api.writes


def test_nothing_is_written_to_or_read_from_a_public_bucket(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub", private=False)
    bucket = handoff.Bucket(api)
    with pytest.raises(naming.NotPrivate, match="public"):
        handoff.push(bucket, lake(tmp_path / "lake"), "runs/1/pull/one")
    with pytest.raises(naming.NotPrivate, match="public"):
        bucket.download("runs/1", tmp_path / "out")
    assert not api.writes


def test_a_bucket_of_another_owner_is_refused(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub")
    with pytest.raises(naming.NotPrivate, match="not a private or ops bucket"):
        handoff.Bucket(api, "someone/health-data-registry-ops-refresh-handoff").files("runs")


def test_each_jobs_pull_merges_back_into_one_lake_without_temporary_files_or_gate_state(
    tmp_path: Path,
) -> None:
    api = FakeBuckets(tmp_path / "hub")
    for source, raw in (("one", "a" * 64), ("two", "b" * 64)):
        handoff.push(handoff.Bucket(api), lake(tmp_path / source, source, raw=raw), f"runs/1/pull/{source}")
    assert handoff.Bucket(api).download("runs/1/pull", tmp_path / "merged", strip=1) == 10
    merged = {p.relative_to(tmp_path / "merged").as_posix() for p in (tmp_path / "merged").rglob("*")}
    assert {f"raw/{'a' * 64}", f"raw/{'b' * 64}", "datasets/one/LATEST", "datasets/two/LATEST"} <= merged
    assert not any(p.startswith("ops") or p.endswith(".tmp") for p in merged)


def test_a_rerun_replaces_its_own_pull_and_drops_its_blocked_one(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub")
    bucket = handoff.Bucket(api)
    handoff.push(bucket, lake(tmp_path / "bad"), "runs/1/blocked/one")
    handoff.push(bucket, lake(tmp_path / "good", raw="b" * 64), "runs/1/pull/one", drop="runs/1/blocked/one")
    assert all(p.startswith("runs/1/pull/one/") for p in api.paths())


def test_an_empty_lake_is_refused_only_when_one_is_required(tmp_path: Path) -> None:
    bucket = handoff.Bucket(FakeBuckets(tmp_path / "hub"))
    (tmp_path / "lake").mkdir()
    assert handoff.push(bucket, tmp_path / "lake", "runs/1/kept") == 0
    with pytest.raises(handoff.HandoffFailed):
        handoff.push(bucket, tmp_path / "lake", "runs/1/kept", require=True)


def test_the_last_good_pull_is_replaced_only_by_a_newer_one(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub")
    bucket = handoff.Bucket(api)
    newer = lake(tmp_path / "newer", raw="b" * 64)
    older = lake(tmp_path / "older", pulled="2026-12-01T07:00:00+00:00")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert handoff.keep_good(bucket, older, ["one"], scratch) == ["one"]
    assert handoff.keep_good(bucket, newer, ["one"], scratch) == ["one"]
    assert handoff.keep_good(bucket, older, ["one"], scratch) == []
    assert f"good/one/raw/{'b' * 64}" in api.paths() and f"good/one/raw/{'a' * 64}" not in api.paths()
    back = tmp_path / "back"
    bucket.download("good/one", back)
    assert (back / "datasets" / "one" / "LATEST").is_file() and not (back / "pulled.json").exists()


@pytest.mark.parametrize(("done", "left"), [("true", []), ("false", ["runs/2/kept/x"])])
def test_a_successful_run_clears_the_hand_off_and_a_failed_one_keeps_its_own(
    tmp_path: Path, done: str, left: list[str]
) -> None:
    api = FakeBuckets(tmp_path / "hub")
    (tmp_path / "x").write_text("x")
    for path in ("runs/1/kept/x", "runs/2/kept/x", "good/one/x"):
        api.put(path, tmp_path / "x")
    assert handoff.main(["sweep", "--run-id", "2", "--done", done], api=api) == 0
    assert api.paths() == ["good/one/x", *left]


def test_the_commands_say_why_in_plain_words(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    api = FakeBuckets(tmp_path / "hub", private=False)
    assert handoff.main(["pull", "--from", "runs/1", "--lake", str(tmp_path)], api=api) == 1
    assert "public on Hugging Face" in capsys.readouterr().err


# Every file or folder any workflow uploads as an artifact or caches. The repository is public, so anyone signed in
# to GitHub can download an artifact: none of these may hold raw bytes, raw records or a lake. A new one is added
# here only after checking that.
MAY_LEAVE_A_RUNNER = {
    "report.md\nchanges.md\n",  # branch hygiene
    "dist/projects-kit/",
    "transform/dbt_packages",  # cache: third-party dbt packages
    "coverage-${{ matrix.python-version }}-${{ matrix.shard }}.db",
    "${{ runner.temp }}/read.md",
    "${{ runner.temp }}/out/",  # go-live eval: questions, answers and scores
    "control_plane/readiness_runs/",
    ".mutmut-cache/stats.json",
    "mutation-report/",
    "mutation-queue/left-out.json",  # module names the manual mutation run left out
    "*.mcpb",
    "transform/target/build-pin.json\ntransform/target/build-outputs.json\n"
    "transform/target/run_results.json\ntransform/target/manifest.json\n",  # hashes and dbt's run record
    "build/release-preview/publish-checklist.md",
    "dist/",
    "kit/",
    "sbom/",
    "signatures/",
    "results.sarif",
    "not-taken.txt",
    "site",  # GitHub Pages: the committed pages, public by design
    "tools/site_check/screenshots",  # pictures of those pages
}


def test_no_workflow_uploads_or_caches_a_lake() -> None:
    found = set()
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                if "upload-artifact" in uses or "actions/cache" in uses or "upload-pages-artifact" in uses:
                    found.add(step["with"]["path"])
    assert found <= MAY_LEAVE_A_RUNNER, found - MAY_LEAVE_A_RUNNER


def test_a_bucket_path_never_writes_outside_the_lake(tmp_path: Path) -> None:
    outside = tmp_path / "outside"

    class Anchored(FakeBuckets):
        def paths(self) -> list[str]:
            return [f"runs/1/pull/{outside}"]

        def download_bucket_files(self, bucket_id: str, files: Any, **_kw: Any) -> None:
            raise AssertionError(f"asked to download {files}")

    bucket = handoff.Bucket(Anchored(tmp_path / "hub"))
    assert bucket.download("runs/1/pull", tmp_path / "lake") == 0 and not outside.exists()


def stored(api: FakeBuckets, scratch: Path, *paths: str, text: str = "x") -> None:
    scratch.write_text(text)
    for path in paths:
        api.put(path, scratch)


class HubListing(FakeBuckets):
    """The Hub's listing: folders beside files, and only the top level unless the walk is recursive."""

    def list_bucket_tree(self, bucket_id: str, prefix: str = "", *, recursive: bool = False) -> list[Any]:
        found = [p for p in self.paths() if p.startswith(prefix)]
        if not recursive:
            found = [p for p in found if "/" not in p[len(prefix) :]]
        folder = SimpleNamespace(type="directory", path=f"{prefix}sub")
        untyped = SimpleNamespace(path=f"{prefix}untyped")
        neighbour = SimpleNamespace(type="file", path="runs/10/x")
        return [folder, untyped, neighbour, *(SimpleNamespace(type="file", path=p) for p in found)]


def test_a_folder_lists_its_own_files_at_every_depth_and_nothing_else(tmp_path: Path) -> None:
    api = HubListing(tmp_path / "hub")
    stored(api, tmp_path / "x", "runs/1/a", "runs/1/deep/b", "runs/2/c")
    assert handoff.Bucket(api).files("/runs/1/") == ["runs/1/a", "runs/1/deep/b", "runs/1/untyped"]


def test_many_files_go_in_bounded_batches_and_all_arrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handoff, "BATCH", 2)
    sizes: list[int] = []

    class Counting(FakeBuckets):
        def batch_bucket_files(self, bucket_id: str, **kw: Any) -> None:
            sizes.append(len(kw.get("add") or kw.get("delete") or []))
            super().batch_bucket_files(bucket_id, **kw)

        def download_bucket_files(self, bucket_id: str, files: Any, **kw: Any) -> None:
            sizes.append(len(files))
            super().download_bucket_files(bucket_id, files, **kw)

    (tmp_path / "lake").mkdir()
    for name in "abcde":
        (tmp_path / "lake" / name).write_text(name)
    api = Counting(tmp_path / "hub")
    bucket = handoff.Bucket(api)
    assert handoff.push(bucket, tmp_path / "lake", "/runs/1/kept/") == 5
    assert api.paths() == [f"runs/1/kept/{n}" for n in "abcde"]
    assert bucket.download("/runs/1/kept/", tmp_path / "back") == 5
    assert sorted(p.read_text() for p in (tmp_path / "back").iterdir()) == list("abcde")
    bucket.delete(api.paths())
    assert api.paths() == [] and sizes == [2, 2, 1] * 3


def test_a_pull_skips_only_the_entries_it_must_not_write(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub")
    stored(api, tmp_path / "x", "runs/1/pulled.json", "runs/1/z")
    listed = ["runs/1/pulled.json", "runs/1/../escape", "runs/1/z"]
    bucket = handoff.Bucket(api)
    bucket.files = lambda _prefix: listed  # a hostile or odd listing
    assert bucket.download("runs/1", tmp_path / "out" / "lake") == 1
    assert [p.name for p in (tmp_path / "out").rglob("*") if p.is_file()] == ["z"]


@pytest.mark.parametrize("read", ["download", "read_json"])
def test_a_file_that_vanished_after_the_listing_fails_the_read(tmp_path: Path, read: str) -> None:
    bucket = handoff.Bucket(FakeBuckets(tmp_path / "hub"))
    bucket.files = lambda _prefix: ["runs/1/gone"]
    with pytest.raises(FileNotFoundError):
        if read == "download":
            bucket.download("runs/1", tmp_path / "lake")
        else:
            bucket.read_json("runs/1/gone", tmp_path)


def test_a_kept_record_that_is_not_an_object_reads_as_none(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub")
    stored(api, tmp_path / "x", "good/one/pulled.json", text="[1]")
    assert handoff.Bucket(api).read_json("good/one/pulled.json", tmp_path) is None


@pytest.mark.parametrize("held", ["{}", json.dumps({"retrieved_at": PULLED})])
def test_a_pull_no_older_than_the_kept_one_replaces_it(tmp_path: Path, held: str) -> None:
    api = FakeBuckets(tmp_path / "hub")
    stored(api, tmp_path / "x", "good/two_words/pulled.json", text=held)
    root = lake(tmp_path / "lake", "two_words")
    assert handoff.keep_good(handoff.Bucket(api), root, ["two_words"], tmp_path) == ["two_words"]
    assert f"good/two_words/raw/{'a' * 64}" in api.paths()


def test_a_skipped_source_does_not_stop_the_others_being_kept(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub")
    stored(api, tmp_path / "x", "good/one/pulled.json", text=json.dumps({"retrieved_at": "2999-01-01"}))
    root = lake(tmp_path / "lake")
    other = lake(tmp_path / "other", "two", raw="b" * 64)
    (other / "datasets" / "two").rename(root / "datasets" / "two")
    assert handoff.keep_good(handoff.Bucket(api), root, ["one", "two"], tmp_path) == ["two"]


def test_a_raw_file_only_the_fetch_record_names_goes_with_its_source(tmp_path: Path) -> None:
    root = lake(tmp_path / "lake")
    meta = {"fetches": [{"sha256": "c" * 64}]}
    (root / "raw_records" / "one" / "load.meta.json").write_text(json.dumps(meta))
    (root / "raw" / ("c" * 64)).write_text("c")
    (root / "raw" / ("d" * 64)).write_text("another source's")
    taken = {p.name for p in handoff.source_files(root, "one") if p.parent.name == "raw"}
    assert taken == {"a" * 64, "c" * 64}


def test_the_commands_carry_one_lake_from_push_to_the_last_good_folder(tmp_path: Path) -> None:
    api = FakeBuckets(tmp_path / "hub")
    root = lake(tmp_path / "lake")
    stored(api, tmp_path / "x", "runs/1/blocked/one/y")
    push = ["push", "--lake", str(root), "--to", "runs/1/pull/one", "--require"]
    assert handoff.main([*push, "--drop", "runs/1/blocked/one"], api=api) == 0
    assert not [p for p in api.paths() if not p.startswith("runs/1/pull/one/")]
    back = tmp_path / "back"
    take = ["pull", "--from", "runs/1/pull/one", "--lake", str(back), "--require"]
    assert handoff.main(take, api=api) == 0
    assert (back / "datasets" / "one" / "LATEST").is_file()  # nothing stripped unless asked
    stripped = tmp_path / "stripped"
    assert handoff.main(["pull", "--from", "runs/1", "--lake", str(stripped), "--strip", "2"], api=api) == 0
    assert (stripped / "datasets" / "one" / "LATEST").is_file()
    assert handoff.main(["keep-good", "--lake", str(back), "--sources", '["one"]'], api=api) == 0
    assert f"good/one/raw/{'a' * 64}" in api.paths()
    assert handoff.main(["sweep", "--run-id", "1", "--done", "false"], api=api) == 0
    assert any(p.startswith("runs/1/") for p in api.paths())


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["pull", "--from", "runs/1", "--lake", "{lake}"], 0),
        (["pull", "--from", "runs/1", "--lake", "{lake}", "--require"], 1),
        (["push", "--lake", "{lake}", "--to", "runs/1/kept"], 0),
        (["push", "--lake", "{lake}", "--to", "runs/1/kept", "--require"], 1),
        (["keep-good", "--lake", "{lake}", "--sources", '["one"]'], 1),  # it has no snapshot
    ],
)
def test_the_exit_code_says_whether_the_hand_off_happened(tmp_path: Path, argv: list[str], code: int) -> None:
    api = FakeBuckets(tmp_path / "hub")
    (tmp_path / "lake").mkdir()
    assert handoff.main([a.replace("{lake}", str(tmp_path / "lake")) for a in argv], api=api) == code
    assert not api.writes


@pytest.mark.parametrize(
    "argv",
    [
        "",
        "push --to runs/1",
        "push --lake l",
        "pull --lake l",
        "pull --from runs/1",
        "keep-good --sources []",
        "keep-good --lake l",
        "sweep --done true",
        "sweep --run-id 1",
        "sweep --run-id 1 --done yes",
    ],
)
def test_an_incomplete_command_exits_2_and_touches_nothing(tmp_path: Path, argv: str) -> None:
    api = FakeBuckets(tmp_path / "hub")
    stored(api, tmp_path / "x", "runs/0/a")
    with pytest.raises(SystemExit) as stopped:
        handoff.main(argv.split(), api=api)
    assert stopped.value.code == 2 and api.paths() == ["runs/0/a"]


@pytest.mark.parametrize(("token", "used"), [(" made-up ", "made-up"), ("  ", None), (None, None)])
def test_the_hub_is_reached_only_with_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str | None, used: str | None
) -> None:
    given: list[str] = []

    def hub(*, token: str) -> FakeBuckets:
        given.append(token)
        return FakeBuckets(tmp_path / "hub")

    monkeypatch.setattr(huggingface_hub, "HfApi", hub)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    if token is not None:
        monkeypatch.setenv("HF_TOKEN", token)
    assert handoff.main(["sweep", "--run-id", "1", "--done", "true"]) == (0 if used else 1)
    assert given == ([used] if used else [])


@pytest.mark.parametrize(
    ("read", "fetched", "ended", "left"),
    [
        ("true", "success", True, None),
        # Stored but flagged (the row guard): the step fails, but the publisher answered and the load ended the streak.
        ("true", "failure", True, None),
        ("true", "failure", False, "new"),
        # The bucket's streak couldn't be read: never written over, and ended by a success alone.
        ("false", "failure", False, "old"),
        ("false", "skipped", True, "old"),
        ("false", "success", True, None),
    ],
)
def test_the_buckets_streak_ends_when_the_loads_does(
    tmp_path: Path, read: str, fetched: str, ended: bool, left: str | None
) -> None:
    api, streaks = FakeBuckets(tmp_path / "hub"), handoff.FailureStreaks(tmp_path / "lake")
    path = streaks.path("one")
    path.parent.mkdir(parents=True)
    path.write_text("old")
    handoff.Bucket(api).upload([(path, "streaks/one.json")])
    path.write_text("new")
    if ended:
        streaks.succeeded("one")
    args = ["--lake", str(tmp_path / "lake"), "--source", "one", "--read", read, "--fetched", fetched]
    assert handoff.main(["keep-streak", *args], api=api) == 0
    assert handoff.Bucket(api).files("streaks") == (["streaks/one.json"] if left else [])
    if left:
        handoff.take_streak(handoff.Bucket(api), tmp_path / "again", "one")
        assert handoff.FailureStreaks(tmp_path / "again").path("one").read_text() == left
