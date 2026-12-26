"""check-crawl-keys.yml's Hugging Face check (scripts/check_crawl_token.py), against a made-up Hub."""

from __future__ import annotations

import dataclasses
import logging
import re
import warnings
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from health_data_registry import naming
from health_data_registry.registry import load_registry
from tests.script_helpers import load_script

ROOT = Path(__file__).resolve().parents[1]
HELD = "hf_made_up_value"


script = load_script("scripts/check_crawl_token.py")


class Refused(Exception):
    def __init__(self, status: int | None) -> None:
        super().__init__(f"HTTP {status}: a body naming {HELD}")
        self.response = None if status is None else SimpleNamespace(status_code=status)


class FakeApi:
    """auth_check and nothing else, so any other call (a write, a create) fails the test."""

    def __init__(self, status: dict[str, int | None] | None = None) -> None:
        self.status, self.calls = status or {}, []

    def auth_check(self, repo_id: str, *, repo_type: str, write: bool) -> None:
        assert repo_type == "dataset"
        self.calls.append((repo_id, write))
        if repo_id in self.status:
            raise Refused(self.status[repo_id])


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    with warnings.catch_warnings():
        yield
    logging.disable(logging.NOTSET)


def test_the_datasets_are_the_ones_the_jobs_use(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    reg = load_registry()
    # One dashboard marked blocked, so the report's leaving it out is still seen when the catalog blocks none.
    ds = reg.get("mdhhs_measles_county")
    assert ds.entry.history is not None
    rule = ds.entry.history.model_copy(update={"blocked": "sends no data"})
    ds = dataclasses.replace(ds, entry=ds.entry.model_copy(update={"history": rule}))
    reg = dataclasses.replace(reg, datasets={**reg.datasets, ds.id: ds})
    used = script.datasets(reg)
    assert all(r.startswith("someone/health-data-registry-") for repos in used.values() for r in repos)
    croi = "someone/health-data-registry-private-croi-abstracts-"
    assert used["crawl-croi.yml"] == {
        f"{croi}index",
        f"{croi}text",
        "someone/health-data-registry-ops-croi-crawl",
        "someone/health-data-registry-ops-host-state",  # what every job reading a publisher shares
    }
    # Not the release gate: only the publish job uses it, with hub-publish's token.
    assert used["refresh.yml"] == {"someone/health-data-registry-ops-raw-archive"}
    # The report's read check asks for every private store; a blocked source's is left out here.
    asked: list[str] = []
    read_check = load_script("scripts/read_check.py")
    read_check.private_stores(reg, Path(), lambda _lake, ds: asked.append(ds.id))
    blocked = {d.id for d in reg if d.entry.history and d.entry.history.blocked}
    assert blocked & set(asked)
    assert used["crawl-report.yml"] == {naming.private_dataset(i, "someone") for i in set(asked) - blocked}
    assert all(used.values())


def test_the_workflows_checked_are_the_ones_that_read_the_crawl_token() -> None:
    """Every workflow that reads it, but the Space deploy, this check, and refresh.yml's fetch job (fetch-sources.yml),
    which uses the private hand-off bucket alone; the check says it doesn't cover that."""
    reads = {
        p.name
        for p in (ROOT / ".github" / "workflows").glob("*.yml")
        if re.search(r"secrets\.HF_(CRAWL_)?TOKEN\b", p.read_text(encoding="utf-8"))
    }
    assert set(script.datasets(load_registry())) == reads - {
        "deploy-space.yml",
        "check-crawl-keys.yml",
        "fetch-sources.yml",
    }


@pytest.mark.parametrize(
    ("status", "write", "said"),
    [
        (403, True, script.NO_WRITE),
        (403, False, script.NOT_FOUND),
        (401, True, script.NOT_FOUND),
        (404, True, script.NOT_FOUND),
        (429, True, script.NOT_CHECKED),
        (503, False, script.NOT_CHECKED),
        (None, True, script.NOT_CHECKED),
    ],
)
def test_each_refusal_is_one_of_three(status: int | None, write: bool, said: str) -> None:
    assert script.access(FakeApi({"o/d": status}), "o/d", write=write) == said
    assert script.access(FakeApi(), "o/d", write=write) is None


def test_all_reachable_passes_and_only_the_report_is_read_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HF_TOKEN", HELD)
    api = FakeApi()
    assert script.main(api) == 0
    used = script.datasets(load_registry())
    assert {r for r, write in api.calls if not write} == used["crawl-report.yml"]
    assert len(api.calls) == sum(len(repos) for repos in used.values())
    out = capsys.readouterr().out
    assert "::error::" not in out and "can't tell whether the token came from" in out


def test_a_failure_exits_1_and_prints_counts_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HF_TOKEN", HELD)
    index = "jtouley/health-data-registry-ops-source-index"
    monkeypatch.delenv("HDR_PRIVATE_HF_OWNER", raising=False)
    assert script.main(FakeApi({index: 403})) == 1
    out = capsys.readouterr().out
    assert "document-watch.yml: 1 of 2 datasets can be written (no write access: 1)" in out
    assert HELD not in out and "jtouley" not in out and "health-data-registry-" not in out
    assert "HTTP" not in out and "body" not in out
    assert "refresh.yml: 1 of 1 datasets can be written; its private bucket is not checked" in out


def test_no_token_asks_nothing(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("HF_TOKEN", "")
    api = FakeApi()
    assert script.main(api) == 1
    assert not api.calls and "no Hugging Face token" in capsys.readouterr().out


@pytest.mark.parametrize("around", [("", "\n"), (" ", ""), ("", " x"), ("", "\t"), ("", "\x1b")])
def test_a_token_that_cannot_be_sent_as_saved_asks_nothing(
    around: tuple[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HF_TOKEN", HELD.join(around))
    api = FakeApi()
    assert script.main(api) == 1
    out = capsys.readouterr().out
    assert not api.calls and "can't be sent as it is saved" in out and HELD not in out


def test_the_job_tests_the_token_the_moved_jobs_get_on_main_only() -> None:
    workflow: dict[Any, Any] = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "check-crawl-keys.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["hugging-face"]
    assert job["environment"] == "crawl" and job["needs"] == "main-only"
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "read"}
    (step,) = [s for s in job["steps"] if "secrets." in yaml.safe_dump(s)]
    assert step["env"] == {"HF_TOKEN": "${{ secrets.HF_CRAWL_TOKEN || secrets.HF_TOKEN }}"}
    assert step["run"] == "uv run --no-sync python scripts/check_crawl_token.py"
    # The key check still checks nothing out and uses no action.
    assert not any("uses" in s for s in workflow["jobs"]["check"]["steps"])
