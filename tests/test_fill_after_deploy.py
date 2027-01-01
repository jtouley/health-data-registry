"""After a Space deploy, fill-private.yml reads again only the private copies the served release doesn't read (#1273),
judged from what is stored by the rule an answer reads it by (ADR 0026).

Synthetic pages and records only; every store here is a temporary folder.
"""

from __future__ import annotations

import json
import os
import runpy
import subprocess
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import ingest, private
from health_data_registry.landing import ingestion
from health_data_registry.registry import Registry
from tests.adapters.helpers import Site, fetch_of
from tests.mdhhs_pdf_helpers import fixture_records
from tests.workflows_helpers import workflow_jobs

DS = "mdhhs_hiv_trends"


def _store(catalogue: Registry, lake: Path) -> Path:
    """The source's one partition, as a fill leaves it; its manifest."""
    records = fixture_records(DS)
    url = "https://www.michigan.gov/report.pdf"
    private.write_records(lake, catalogue.get(DS), "all", records, [fetch_of(url, b"x")])
    return private.area(lake, DS) / "all.manifest.json"


def test_a_partition_the_server_would_not_read_counts_as_unread(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get(DS)
    assert private.unread_partitions(tmp_path, ds) == ["all"]  # nothing stored
    manifest = _store(catalogue, tmp_path)
    assert private.unread_partitions(tmp_path, ds) == []
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**saved, "contract_version": "999.0.0", "contract_sha256": "0" * 64}))
    assert private.unread_partitions(tmp_path, ds) == ["all"]  # saved for a contract this code doesn't know


class _Hub:
    """The private datasets, with nothing to restore or send: the test's lake already holds the store."""

    def repo_info(self, repo_id: str, **kwargs: Any) -> Any:
        return type("Info", (), {"private": True, "sha": "0" * 40})()

    def snapshot_download(self, *args: Any, **kwargs: Any) -> None:
        pass

    def upload_folder(self, *args: Any, **kwargs: Any) -> None:
        pass


@pytest.mark.parametrize("scheduled", [False, True])
def test_a_copy_that_is_all_read_is_not_asked_for_again(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    scheduled: bool,
) -> None:  # fmt: skip
    """The daily look for missing parts runs scheduled: a store that is all there is asked nothing and is no pull."""
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    config = ingestion(catalogue.root)
    assert config is not None
    _store(catalogue, tmp_path)
    site = Site({})
    job = ingest.Job(
        catalogue, tmp_path, catalogue.get(DS), config.crawl, unread=True, scheduled=scheduled, get=site
    )
    assert ingest.ingest(job, api=_Hub()) == 0
    assert site.calls == []
    assert (f"::notice title={ingest.PARTIAL_TITLE}::" in capsys.readouterr().out) is scheduled


def _step(name: str, job: str, step_id: str) -> dict[str, Any]:
    (step,) = [s for s in workflow_jobs(name)[job]["steps"] if s.get("id") == step_id]
    return dict(step)


def test_every_fill_takes_the_served_release_as_keep_live_does() -> None:
    """Word for word keep-live.yml's steps, whose behaviour tests/test_kept_live.py runs."""
    fill, keep = (
        _step("fill-private.yml", "plan", "release"),
        _step("keep-live.yml", "plan", "release"),
    )
    # keep-live alone is also run ahead of a deploy (AHEAD), which the fill never is.
    env = {k: v for k, v in keep["env"].items() if k != "AHEAD"}
    assert fill["run"] == keep["run"] and fill["env"] == env and "if" not in fill
    listed = _step("keep-live.yml", "plan", "list")["run"]
    assert _step("fill-private.yml", "plan", "list")["run"] == listed.replace(
        "ingest-jobs keep", "ingest-jobs fill --scheduled"
    )
    jobs = workflow_jobs("fill-private.yml")
    assert jobs["plan"]["outputs"]["commit"] == "${{ steps.release.outputs.commit }}"
    (checkout,) = [s for s in jobs["fill"]["steps"] if "actions/checkout" in s.get("uses", "")]
    assert checkout["with"]["ref"] == "${{ needs.plan.outputs.commit }}"
    assert jobs["fill"]["strategy"]["max-parallel"] == 1
    assert (
        jobs["fill"]["steps"][-1]["env"]["UNREAD"]
        == "${{ (inputs.release || github.event.schedule == '43 7 * * *') && '--unread' || '' }}"
    )


def test_each_space_deploy_starts_the_fill_and_a_failed_one_is_reported() -> None:
    (step,) = [
        s
        for s in workflow_jobs("deploy-space.yml")["keep-live"]["steps"]
        if "fill-private.yml" in s.get("run", "")
    ]
    assert '--ref main -f release="$TAG"' in step["run"] and step["if"] == "${{ !cancelled() }}"
    report = workflow_jobs("fill-private.yml")["report-failure"]
    assert report["needs"] == ["plan", "fill"]
    # A job GitHub drops from its queue ends as cancelled, and is reported like a failure.
    assert report["if"] == (
        "${{ always() && inputs.release && (contains(needs.*.result, 'failure') "
        "|| contains(needs.*.result, 'cancelled')) }}"
    )
    assert report["permissions"] == {"contents": "read", "issues": "write"}
    deploy = workflow_jobs("deploy-space.yml")["report-failure"]["steps"][-1]["env"]
    assert report["steps"][-1]["env"]["TITLE"] == deploy["TITLE"]


@pytest.mark.parametrize(("served", "stops"), [("9.8.7", False), ("9.9.0", True), (None, True)])
def test_a_job_stops_when_the_server_no_longer_runs_its_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: str | None, stops: bool
) -> None:
    steps = workflow_jobs("fill-private.yml")["fill"]["steps"]
    (step,) = [s for s in steps if s.get("name") == "Check the server still runs this release"]
    assert steps.index(step) == len(steps) - 2  # straight before the fill
    script = tmp_path / "check.py"
    script.write_text(step["run"].split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0], encoding="utf-8")
    (tmp_path / "healthz").write_text(json.dumps({"version": served}), encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion = "9.8.7"\n[tool.health-data-registry]\nHDR_PUBLIC_URL = "{tmp_path.as_uri()}/mcp"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    if not stops:
        runpy.run_path(str(script))
        return
    with pytest.raises(SystemExit, match="not this job's release"):
        runpy.run_path(str(script))


def test_the_fill_looks_every_day_for_a_missing_part_and_a_deploy_waits_for_the_new_copies() -> None:
    fill = workflow_jobs("fill-private.yml")["fill"]["steps"][-1]["env"]
    assert "github.event.schedule == '43 7 * * *'" in fill["UNREAD"]
    space = workflow_jobs("deploy-space.yml")
    assert space["deploy"]["needs"] == ["verify", "copies"] and "!cancelled()" in space["deploy"]["if"]
    assert "!cancelled()" in space["keep-live"]["if"]  # a run by hand skips `copies`, never what follows
    step, warn = space["copies"]["steps"]
    assert "::warning::" in warn["run"] and "always()" in warn["if"]
    assert "concurrency" not in space["copies"]  # only the switch takes turns
    unread = workflow_jobs("fill-private.yml")["unread"]
    assert "concurrency" not in unread and "--unread" in unread["steps"][-1]["run"]
    checkout = unread["steps"][0]
    assert "actions/checkout" in checkout["uses"] and "ref" not in checkout.get("with", {})
    take = unread["steps"][1]
    assert take["name"] == "Take the release plan checked"
    assert take["env"]["COMMIT"] == "${{ needs.plan.outputs.commit }}"
    assert "compare/main..." in take["run"] and "git checkout --detach" in take["run"]
    assert step["continue-on-error"] is True and "-f ahead=true" in step["run"]
    assert space["copies"]["if"] == "github.event_name == 'push'"


_RELEASE = "a" * 40


def _take_release(tmp_path: Path, commit: str, status: str) -> tuple[int, str]:
    """Run the unread job's check of the commit plan named, with stand-ins for gh and git."""
    (step,) = [
        s
        for s in workflow_jobs("fill-private.yml")["unread"]["steps"]
        if s.get("name") == "Take the release plan checked"
    ]
    for name, body in {
        "gh": f'case "$2" in */compare/main...*) echo {status};; *) exit 1;; esac',
        "git": f'echo "$@" >> "{tmp_path}/git.log"',
    }.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "org/repo",
        "COMMIT": commit,
    }
    done = subprocess.run(  # noqa: S603
        ["bash", "-c", step["run"]],  # noqa: S607
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
        text=True,
    )
    log = (tmp_path / "git.log").read_text(encoding="utf-8") if (tmp_path / "git.log").exists() else ""
    return done.returncode, log


@pytest.mark.parametrize(
    ("commit", "status", "taken"),
    [
        (_RELEASE, "behind", True),
        (_RELEASE, "identical", True),
        (_RELEASE, "diverged", False),
        ("main", "behind", False),
        ("a" * 39, "behind", False),
    ],
)
def test_the_unread_job_runs_only_a_full_commit_that_is_on_main(
    tmp_path: Path, commit: str, status: str, taken: bool
) -> None:
    code, log = _take_release(tmp_path, commit, status)
    if taken:
        assert code == 0
        assert f"fetch --no-tags --depth=1 origin {commit}" in log
        assert f"checkout --detach {commit}" in log
    else:
        assert code != 0 and log == ""
