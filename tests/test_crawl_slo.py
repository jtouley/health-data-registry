"""scripts/crawl_slo.py: the weekly crawl report, its reasons and budget, and the rerun of failed jobs."""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
AT = datetime(2026, 12, 23, 13, 23, tzinfo=UTC)
CONFIG: dict[str, Any] = {
    "target": 0.9, "window_weeks": 1, "grace_days": 1, "attempts": 3, "retry_days": 2, "checks": ["check.yml"],
    "workflows": {
        "weekly.yml": {"every_days": 7, "job": "Fetch {source}", "also": "Publish", "sources": "public"},
        "daily.yml": {"every_days": 1, "job": "Read {source}", "trim": "_x", "sources": ["two_x"]},
    },
}  # fmt: skip


@pytest.fixture
def slo(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("crawl_slo", ROOT / "scripts" / "crawl_slo.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "crawl_slo", module)
    spec.loader.exec_module(module)
    return module


class Hub:
    """The GitHub answers the script reads: each workflow's runs, their jobs and the reason each job gave."""

    def __init__(self, **runs: list[dict[str, Any]]) -> None:
        self.runs = {f"{k}.yml": v for k, v in runs.items()}
        self.sent: list[str] = []

    def __call__(self, path: str) -> Any:
        parts = path.split("?")[0].split("/")
        if parts[1] == "workflows":
            return {"workflow_runs": self.runs.get(parts[2], [])}
        every = [r for rs in self.runs.values() for r in rs]
        if parts[0] == "check-runs":
            notes = [j["notes"] for r in every for j in r["jobs"] if str(j["id"]) == parts[1]][0]
            return [{"annotation_level": "failure", "message": m} for m in notes]
        return {"jobs": next(r["jobs"] for r in every if str(r["id"]) == parts[2])}

    def send(self, method: str, path: str, body: dict[str, Any]) -> None:
        self.sent.append(f"{method} {path}")


def run(number: int, attempt: int = 1, day: int = 22, **jobs: str) -> dict[str, Any]:
    """One finished run: job="success", or job="<conclusion>: <the reason it gave>"."""
    made = []
    for i, (name, said) in enumerate(jobs.items()):
        conclusion, _, note = said.partition(": ")
        made.append({"id": number * 100 + i, "name": name.replace("_", " "), "conclusion": conclusion,
                     "notes": [note, "Process completed with exit code 1."] if note else [],
                     "steps": [{"name": "Get the page", "conclusion": conclusion}]})  # fmt: skip
    ok = all(j["conclusion"] == "success" for j in made)
    return {"id": number, "run_attempt": attempt, "created_at": f"2026-12-{day}T06:17:00Z", "jobs": made,
            "conclusion": "success" if ok else "failure", "html_url": f"https://example.org/{number}"}  # fmt: skip


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    for name, hosting in (("one", "public"), ("two_x", "private"), ("live", "private")):
        (tmp_path / f"{name}.yaml").write_text(f"id: {name}\nhosting: {hosting}\n", encoding="utf-8")
    return tmp_path


def test_every_source_pulled_meets_the_target(slo: ModuleType, catalog: Path) -> None:
    hub = Hub(
        weekly=[run(1, Fetch_one="success", Publish="success")],
        daily=[run(2, Read_two="success")],
        check=[run(3, c="success")],
    )
    text = slo.report(hub, CONFIG, catalog, AT)
    assert "**Met:** 2 of 2 scheduled sources were pulled on time (100.0%" in text
    assert "100% left" in text and "Not pulled" not in text and "`check.yml`: passed" in text
    assert "kept: live." in text  # catalogued, and no workflow pulls it


def test_a_miss_gives_the_jobs_own_reason_and_spends_the_budget(slo: ModuleType, catalog: Path) -> None:
    hub = Hub(
        weekly=[run(1, Fetch_one="failure: the `publisher` answered 503 @someone", Publish="skipped")],
        daily=[run(2, Read_two="failure")],
        check=[run(3, c="failure")],
    )
    text = slo.report(hub, CONFIG, catalog, AT)
    assert "**Missed:** 0 of 2" in text and "overspent, 10.0 times" in text
    # Shown as code, so a log line can't mention anyone or add markup.
    assert (
        "**one** (`weekly.yml`): `the 'publisher' answered 503 @someone` ([run](https://example.org/1))"
        in text
    )
    assert '**two_x** (`daily.yml`): `the step "Get the page" failed`' in text
    assert '`check.yml`: **failed**, `the step "Get the page" failed`' in text


def test_a_source_fetched_but_not_kept_or_never_started_is_a_miss(slo: ModuleType) -> None:
    rule = CONFIG["workflows"]["weekly.yml"]
    held = Hub(weekly=[run(1, Fetch_one="success", Publish="skipped")])
    got = slo.pull(held, "weekly.yml", rule, "one", held.runs["weekly.yml"])
    assert not got.ok and got.reason == '"Publish" was skipped, because an earlier job failed'
    assert (
        slo.pull(held, "weekly.yml", rule, "new", held.runs["weekly.yml"]).reason
        == 'the run had no job "Fetch new"'
    )
    assert "did not run" in slo.pull(held, "weekly.yml", rule, "one", []).reason


def test_an_earlier_good_run_in_the_interval_counts(slo: ModuleType, catalog: Path) -> None:
    hub = Hub(weekly=[run(1, day=17, Fetch_one="success", Publish="success"),
                      run(2, day=22, Fetch_one="failure", Publish="skipped")])  # fmt: skip
    pulls = {p.source: p for p in slo.measure(hub, CONFIG, ["one"], AT)}
    assert pulls["one"].ok and not pulls["two_x"].ok


@pytest.mark.parametrize(("attempt", "sent"), [(1, 1), (3, 0)])
def test_retry_reruns_failed_jobs_until_the_attempts_are_spent(
    slo: ModuleType, attempt: int, sent: int
) -> None:
    hub = Hub(weekly=[run(1, attempt=attempt, Fetch_one="failure")], daily=[run(2, Read_two="failure")])
    lines = slo.retry(hub, hub.send, "o/r", CONFIG, AT)
    assert len(lines) == 1 and len(hub.sent) == sent  # the daily crawl resumes by itself
    assert hub.sent == ["POST /repos/o/r/actions/runs/1/rerun-failed-jobs"] * sent


def test_retry_leaves_a_good_run_alone(slo: ModuleType) -> None:
    hub = Hub(weekly=[run(1, Fetch_one="success")])
    assert slo.retry(hub, hub.send, "o/r", CONFIG, AT) == [] and hub.sent == []


@pytest.mark.skipif("MUTANT_UNDER_TEST" in os.environ, reason=".github/ is not in mutants/")
def test_the_config_names_jobs_and_sources_that_exist(slo: ModuleType) -> None:
    """A renamed job would otherwise be reported as a miss every week."""
    config = yaml.safe_load(slo.CONFIG.read_text(encoding="utf-8"))
    flows = ROOT / ".github" / "workflows"
    for name, rule in config["workflows"].items():
        jobs = yaml.safe_load((flows / name).read_text(encoding="utf-8"))["jobs"].values()
        names = {j["name"].replace("${{ matrix.source }}", "{source}") for j in jobs}
        assert {rule["job"], rule.get("also", rule["job"])} <= names, name
        if rule["sources"] != "public":
            assert all((ROOT / "catalog" / f"{s}.yaml").is_file() for s in rule["sources"])
    assert all((flows / c).is_file() for c in config["checks"])
