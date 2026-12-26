"""scripts/fetch_group.py: one refresh job reads every source of one host, and each one's data, failure streak and
result stay its own. tests/test_refresh_jobs.py runs it in the whole refresh."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import handoff
from health_data_registry.access import FailureStreaks
from tests.handoff_helpers import FakeBuckets
from tests.script_helpers import load_script

group = load_script("scripts/fetch_group.py")
ALL = ["a", "b", "c"]
# Stands in for `uv run ... health-data-registry <command>`: writes into the source's lake, and does what PLAN says.
COMMAND = """
import json, os, pathlib, sys, time
command, source = sys.argv[1], sys.argv[-1]
does = json.loads(os.environ["PLAN"]).get(source + " " + command, "")
lake = pathlib.Path(os.environ["HDR_LAKE"])
if command == "fetch":
    (lake / "raw").mkdir(exist_ok=True)
    (lake / "raw" / source).write_text(source)
if does == "hang":
    time.sleep(60)
if does:
    print(does)
    sys.exit(1)
"""


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeBuckets:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "command.py").write_text(COMMAND)
    monkeypatch.setattr(group, "UV", (sys.executable, str(tmp_path / "command.py")))
    monkeypatch.setenv("PLAN", "{}")
    api = FakeBuckets(tmp_path / "hub")
    monkeypatch.setattr(handoff, "client", lambda: api)
    return api


def _job(sources: list[str] = ALL, *, seconds: float = 30) -> tuple[int, list[float]]:
    """The job's steps in order: its result, and the pauses it made."""
    pauses: list[float] = []
    group.take(sources, "7")
    group.fetch(sources, seconds / 60, 1, pause_s=10, sleep=pauses.append)
    group.hand_on(sources, "7")
    return group.report(sources, handed=True), pauses


def _files(api: FakeBuckets, folder: str) -> list[str]:
    return [f for f in handoff.Bucket(api).files(folder) if "/handed/" not in f]


def _fail_upload_of(api: FakeBuckets, monkeypatch: pytest.MonkeyPatch, wanted: str) -> None:
    """The bucket fails as a real one does, in the middle of an upload, when a file's path holds ``wanted``."""
    real = api.batch_bucket_files
    monkeypatch.setattr(handoff, "BATCH", 1)

    def upload(bucket: str, *, add: Any = None, **kw: Any) -> None:
        if any(wanted in remote for _, remote in add or []):
            raise OSError("a private address")
        real(bucket, add=add, **kw) if add else real(bucket, **kw)

    monkeypatch.setattr(api, "batch_bucket_files", upload)


def _streak(api: FakeBuckets, source: str, tmp: Path) -> None:
    held = tmp / "streak.json"
    held.write_text(json.dumps({"first_failure_at": "2026-12-01T00:00:00+00:00", "failed_runs": 1}))
    handoff.Bucket(api).upload([(held, f"streaks/{source}.json")])


def test_each_source_is_handed_on_apart_with_a_pause_between_them(
    hub: FakeBuckets, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _job() == (0, [10, 10])
    assert _files(hub, "runs/7") == [f"runs/7/pull/{s}/raw/{s}" for s in ALL]
    assert capsys.readouterr().out.splitlines()[-1] == "::notice title=Pulled::a, b, c"


def test_a_source_that_fails_costs_only_itself(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = {
        "a fetch": "FAIL a: the publisher answered 503",
        "b check-contracts": "DRIFT b: 100% of x is gone",
    }
    monkeypatch.setenv("PLAN", json.dumps(plan))
    assert _job()[0] == 1
    assert _files(hub, "runs/7") == [
        "runs/7/blocked/a/raw/a",
        "runs/7/blocked/b/raw/b",
        "runs/7/pull/c/raw/c",
    ]
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "::notice title=Pulled::c",
        "::error title=Not pulled::a: FAIL a: the publisher answered 503%0Ab: DRIFT b: 100%25 of x is gone",
    ]


def test_a_source_that_hangs_is_stopped_and_the_next_is_read(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLAN", json.dumps({"a fetch": "hang"}))
    assert _job(["a", "b"], seconds=1.5)[0] == 1
    assert "runs/7/pull/b/raw/b" in _files(hub, "runs/7") and not _files(hub, "runs/7/pull/a")
    assert "a: it was stopped, because its time ran out" in capsys.readouterr().out


def test_running_the_job_again_reads_only_what_this_run_doesnt_hold(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLAN", json.dumps({"b fetch": "FAIL b: no answer"}))
    assert _job()[0] == 1
    monkeypatch.setenv("PLAN", json.dumps({s: "FAIL: asked again" for s in ("a fetch", "c fetch")}))
    (tmp_path / "again").mkdir()
    monkeypatch.chdir(tmp_path / "again")  # a new runner
    assert _job() == (0, [])
    assert _files(hub, "runs/7") == [f"runs/7/pull/{s}/raw/{s}" for s in ALL]
    assert capsys.readouterr().out.splitlines()[-1] == "::notice title=Pulled::a, b, c"


def test_an_upload_that_breaks_off_costs_one_source_and_the_re_run_repairs_it(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLAN", json.dumps({"a fetch": ""}))
    with monkeypatch.context() as m:
        _fail_upload_of(hub, m, "pull/a/raw/a")
        extra = tmp_path / "lakes" / "a" / "early"  # a first file, uploaded before the one that fails
        extra.parent.mkdir(parents=True)
        extra.write_text("x")
        assert _job()[0] == 1
    out = capsys.readouterr().out
    assert "a: it couldn't be handed to the later jobs (OSError)" in out and "private address" not in out
    assert _files(hub, "runs/7") == ["runs/7/pull/b/raw/b", "runs/7/pull/c/raw/c"]
    (tmp_path / "again").mkdir()
    monkeypatch.chdir(tmp_path / "again")
    assert _job()[0] == 0 and "runs/7/pull/a/raw/a" in _files(hub, "runs/7")


def test_a_whole_pull_the_run_holds_outlives_a_failed_second_read(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert _job(["a"])[0] == 0
    monkeypatch.setenv("PLAN", json.dumps({"a fetch": "FAIL a: no answer"}))
    (tmp_path / "again").mkdir()
    monkeypatch.chdir(tmp_path / "again")
    group.fetch(
        ["a"], 1, 1, pause_s=0
    )  # `take` couldn't read the bucket, so it knows nothing of the first pull
    group.hand_on(["a"], "7")
    assert _files(hub, "runs/7") == ["runs/7/pull/a/raw/a"] and group.report(["a"], handed=True) == 0


def test_part_of_a_pull_left_by_a_job_that_was_lost_is_never_taken_for_it(
    hub: FakeBuckets, tmp_path: Path
) -> None:
    part = tmp_path / "part"
    part.write_text("x")
    handoff.Bucket(hub).upload([(part, "runs/7/pull/a/part")])
    assert _job(["a"])[0] == 0 and _files(hub, "runs/7") == ["runs/7/pull/a/raw/a"]


def test_a_host_that_refuses_two_sources_running_is_not_asked_for_the_rest(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = f"{group.REFUSED}403"
    monkeypatch.setenv("PLAN", json.dumps({s: refused for s in ("a fetch", "c fetch", "d fetch")}))
    assert _job(["a", "b", "c", "d", "e"])[1] == [10, 10, 10]
    assert _files(hub, "runs/7/pull") == ["runs/7/pull/b/raw/b"]  # one refusal can be that page's alone
    assert "e: not asked, because its host had just refused two other sources" in capsys.readouterr().out


def test_no_source_is_started_once_the_hosts_time_is_up(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLAN", json.dumps({"a fetch": "hang"}))
    group.fetch(ALL, 1, 1.5 / 60, pause_s=0)
    assert group.record("a")["reason"] == "it was stopped, because its time ran out"
    assert not group.record("b") and group.report(["a", "b"], handed=False) == 1


def test_every_sources_reason_fits_in_the_annotation(
    hub: FakeBuckets, capsys: pytest.CaptureFixture[str]
) -> None:
    many = [f"source_{n}" for n in range(40)]
    for source in many:
        group.record(source, reason="x" * 900)
    group.report(many, handed=False)
    said = capsys.readouterr().out.strip().partition("Not pulled::")[2].replace("%0A", "\n")
    assert len(said) <= 4096 and [line.partition(": ")[0] for line in said.splitlines()] == many


def test_the_streaks_stay_each_sources_own(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for source in ALL:
        _streak(hub, source, tmp_path)
    monkeypatch.setenv("PLAN", json.dumps({"b fetch": "FAIL b: no answer"}))
    group.take(ALL, "7")
    assert all(FailureStreaks(Path("lakes") / s).get(s).failed_runs == 1 for s in ALL)
    for source in ("a", "c"):  # as the fetch command does when it succeeds
        FailureStreaks(Path("lakes") / source).succeeded(source)
    group.fetch(ALL, 1, 1, pause_s=0)
    group.hand_on(ALL, "7")
    assert _files(hub, "streaks") == ["streaks/b.json"]


def test_a_bucket_that_fails_stops_no_fetch_and_is_never_called_a_pull(
    hub: FakeBuckets, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def down(*_a: Any, **_kw: Any) -> Any:
        raise OSError("a private address")

    monkeypatch.setattr(handoff.Bucket, "files", down)
    monkeypatch.setattr(handoff, "main", lambda _argv: 1)
    assert _job(["a"])[0] == 1
    out = capsys.readouterr().out
    assert "earlier failures couldn't be read" in out and "a: it couldn't be handed to the later jobs" in out
    assert "private address" not in out and "Pulled::" not in out.replace("Not pulled::", "")


def test_a_source_the_job_never_reached_is_said(hub: FakeBuckets, capsys: pytest.CaptureFixture[str]) -> None:
    group.fetch(["a"], 1, 1, pause_s=0)
    assert group.report(["a", "b"], handed=False) == 1  # a branch run hands nothing on, and a was pulled
    out = capsys.readouterr().out
    assert "::notice title=Pulled::a\n" in out and "b: it wasn't reached before the job's time ran out" in out
