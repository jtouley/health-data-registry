"""Each source's notes, on made-up hosts and sources: read once, kept by sha256, changes named by source."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

from health_data_registry import editions, source_notes
from health_data_registry.fetch import FetchResult

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _crawl_slo() -> ModuleType:
    sys.path.insert(0, str(SCRIPTS))  # it imports its sibling script
    try:
        spec = importlib.util.spec_from_file_location("crawl_slo_notes", SCRIPTS / "crawl_slo.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


crawl_slo = _crawl_slo()

NOW = datetime(2031, 3, 5, tzinfo=UTC)
SHARED = "https://health.toyland.gov/codebook"
PDF = "https://health.toyland.gov/notes.pdf"
WHO = "https://cdn.who.int/notes.pdf"


def source(id_: str, codebook: str, *defined: str) -> Any:
    settings = SimpleNamespace(
        dashboard_export=None,
        browser=False,
        host="health.toyland.gov",
        government_host=True,
        min_interval_s=None,
    )
    entry = SimpleNamespace(codebook_url=codebook, source=settings)
    definitions = [{"type": "businessDefinition", "url": u} for u in defined]
    definitions.append({"type": "canonicalUrl", "url": "https://health.toyland.gov/dataset"})
    return SimpleNamespace(
        id=id_,
        entry=entry,
        contract=SimpleNamespace(raw={"schema": [{"authoritativeDefinitions": definitions}]}),
    )


SOURCES = {s.id: s for s in (source("toy_a", SHARED, PDF), source("toy_b", SHARED, WHO))}


def reader_for(asked: list[str], pages: dict[str, bytes]) -> Any:
    def reader(url: str, **_: Any) -> editions.Read:
        if "who.int" in url:
            return editions.Read("skipped", reason="a host that is never fetched")
        asked.append(url)
        if url not in pages:
            return editions.Read("failed", http=500, reason="http_error")
        body = pages[url]
        digest = hashlib.sha256(body).hexdigest()
        return editions.Read("ok", FetchResult(url, url, 200, body, None, digest, NOW), http=200)

    return reader


def run(tmp_path: Path, pages: dict[str, bytes], history: list[dict[str, Any]]) -> tuple[Any, list[str]]:
    asked: list[str] = []

    store = editions.Editions(tmp_path, "run", (r["sha256"] for r in history if "sha256" in r))
    registry: Any = SimpleNamespace(get=SOURCES.__getitem__)
    result = source_notes.save(
        registry, sorted(SOURCES), history, store, now=NOW, net=editions.Net(reader_for(asked, pages))
    )
    return result, asked


def logged(tmp_path: Path) -> dict[str, dict[str, Any]]:
    return {r["url"]: r for r in editions.rows([tmp_path / "log" / "run.ndjson"])}


def test_a_shared_address_is_read_once_and_who_is_never_read(tmp_path: Path) -> None:
    result, asked = run(tmp_path, {SHARED: b"<html><p>codes</p>", PDF: b"%PDF notes"}, [])
    assert sorted(asked) == [SHARED, PDF]
    assert (result.declared, result.read, result.failed) == (3, 2, 1)
    assert logged(tmp_path)[SHARED]["sources"] == ["toy_a", "toy_b"]
    assert len(list((tmp_path / "raw").iterdir())) == 2


def test_new_wording_names_the_sources_and_new_plumbing_does_not(tmp_path: Path) -> None:
    run(tmp_path / "one", {SHARED: b"<html><script>1</script><p>codes</p>", PDF: b"%PDF old"}, [])
    history = list(logged(tmp_path / "one").values())
    result, _ = run(
        tmp_path / "two", {SHARED: b"<html><script>2</script><p>codes</p>", PDF: b"%PDF new"}, history
    )
    assert result.changed == {"toy_a"}


def test_a_page_that_fails_is_recorded_and_keeps_the_last_good_copy(tmp_path: Path) -> None:
    run(tmp_path / "one", {SHARED: b"<html><p>codes</p>", PDF: b"%PDF old"}, [])
    history = list(logged(tmp_path / "one").values())
    result, _ = run(tmp_path / "two", {PDF: b"<html>moved</html>"}, history)
    assert result.failed == 3 and result.changed == set()
    assert not (tmp_path / "two" / "raw").exists()
    lines = "\n".join(source_notes.messages(result, sorted(SOURCES)))
    assert "toy_a, toy_b" in lines and "toyland" not in lines


def test_a_portals_usage_counts_are_not_a_change_of_wording() -> None:
    def doc(views: int, note: str) -> bytes:
        return json.dumps(
            {"viewCount": views, "description": note, "cachedContents": {"top": str(views)}}
        ).encode()

    assert source_notes.wording(doc(1, "a"), None) == source_notes.wording(doc(2, "a"), None)
    assert source_notes.wording(doc(1, "a"), None) != source_notes.wording(doc(1, "b"), None)


def test_the_weekly_report_gives_what_the_refresh_said_of_the_notes() -> None:
    run_ = {
        "id": 7,
        "status": "completed",
        "created_at": "2031-03-04T06:20:00+00:00",
        "html_url": "https://x/run",
    }
    answers = {
        "actions/runs/7/jobs": {
            "total_count": 1,
            "jobs": [{"id": 9, "name": crawl_slo.NOTES_JOB, "conclusion": "success"}],
        },
        "check-runs/9/annotations": [
            {"title": "Publisher notes", "message": "2 read, 1 not read."},
            {"title": None, "message": "something else"},
        ],
    }

    def get(path: str) -> Any:
        if path.startswith("actions/workflows/"):
            return {"workflow_runs": [run_]}
        return answers[path.split("?")[0]]

    lines = crawl_slo.notes_lines(get, NOW, NOW)
    assert lines == ["- `2 read, 1 not read.`", "- [run](https://x/run)"]


def test_a_failed_notes_job_is_said_in_the_report() -> None:
    run_ = {
        "id": 7,
        "status": "completed",
        "created_at": "2031-03-04T06:20:00+00:00",
        "html_url": "https://x/run",
    }
    job = {"id": 9, "name": crawl_slo.NOTES_JOB, "conclusion": "failure", "steps": []}

    def get(path: str) -> Any:
        if path.startswith("actions/workflows/"):
            return {"workflow_runs": [run_]}
        if path.startswith("actions/runs/"):
            return {"total_count": 1, "jobs": [job]}
        return [{"title": "Publisher notes", "annotation_level": "notice", "message": "2 read."}]

    assert "The notes job failed" in crawl_slo.notes_lines(get, NOW, NOW)[0]


def test_the_notes_job_never_requests_who() -> None:
    robots = editions.access_policy(frozenset(), [], budget_s=1)
    assert editions.read(WHO, hosts=frozenset({"cdn.who.int"}), robots=robots).status == "skipped"
