"""scripts/crawl_slo.py: the weekly crawl report, its reasons and budget, and the rerun of failed jobs."""

from __future__ import annotations

import importlib.util
import sys
import urllib.error
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs

import pytest
import yaml

from health_data_registry.retries import REFUSED_TITLE

ROOT = Path(__file__).resolve().parents[1]
AT = datetime(2026, 12, 24, 13, 23, tzinfo=UTC)  # a Thursday
CONFIG: dict[str, Any] = {
    "target": 0.9, "window_weeks": 1, "grace_days": 1, "attempts": 3, "retry_days": 2,
    "retry_after_hours": [1, 4], "checks": ["check.yml"],
    "workflows": {
        "weekly.yml": {"job": "Fetch {source}", "also": "Publish", "sources": "public"},
        "daily.yml": {"job": "Read {source}", "trim": "_x", "sources": ["two_x"], "counts": "one slice"},
    },
}  # fmt: skip


@pytest.fixture
def slo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("crawl_slo", ROOT / "scripts" / "crawl_slo.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "crawl_slo", module)
    spec.loader.exec_module(module)
    flows = tmp_path / "flows"
    flows.mkdir()
    for name, cron in (("weekly", "17 6 * * 2"), ("daily", "23 0,12 * * *"), ("check", "37 5 * * 5")):
        text = f'on:\n  schedule:\n    - cron: "{cron}"\n'
        (flows / f"{name}.yml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(module, "FLOWS", flows)
    return module


class Hub:
    """The GitHub answers the script reads: each workflow's runs, their jobs and the reason each job gave."""

    def __init__(self, **runs: list[dict[str, Any]]) -> None:
        self.runs = {f"{k}.yml": v for k, v in runs.items()}
        self.sent: list[str] = []
        self.refuse = ""

    def __call__(self, path: str) -> Any:
        parts = path.split("?")[0].split("/")
        if parts[1] == "workflows":
            since, until = parse_qs(path)["created"][0].split("..")
            return {
                "workflow_runs": [r for r in self.runs.get(parts[2], []) if since <= r["created_at"] <= until]
            }
        every = [r for rs in self.runs.values() for r in rs]
        if parts[0] == "check-runs":
            notes = [j["notes"] for r in every for j in r["jobs"] if str(j["id"]) == parts[1]][0]
            # A note written "Title|message" has that title, as a workflow command's title= gives it.
            split = (m.rpartition("|") for m in notes)
            return [{"annotation_level": "failure", "title": t, "message": m} for t, _, m in split]
        return {"jobs": next(r["jobs"] for r in every if str(r["id"]) == parts[2])}

    def send(self, method: str, path: str, body: dict[str, Any]) -> None:
        if self.refuse and self.refuse in path:
            raise urllib.error.HTTPError(path, 403, "Forbidden", Message(), None)
        self.sent.append(f"{method} {path}")


def run(number: int, attempt: int = 1, day: int = 23, hour: int = 6, **jobs: str) -> dict[str, Any]:
    """One finished run: job="success", or job="<conclusion>: <the reason it gave>"."""
    made = []
    for i, (name, said) in enumerate(jobs.items()):
        conclusion, _, note = said.partition(": ")
        made.append({"id": number * 100 + i, "name": name.replace("_", " "), "conclusion": conclusion,
                     "notes": [note, "Process completed with exit code 1."] if note else [],
                     "steps": [{"name": "Get the page", "conclusion": conclusion}]})  # fmt: skip
    ok = all(j["conclusion"] == "success" for j in made)
    return {"id": number, "run_attempt": attempt, "created_at": f"2026-12-{day:02}T{hour:02}:17:00Z", "jobs": made,
            "updated_at": f"2026-12-{day:02}T{hour:02}:47:00Z", "status": "completed", "display_title": "Crawl",
            "conclusion": "success" if ok else "failure", "html_url": f"https://example.org/{number}"}  # fmt: skip


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    for name, hosting in (("one", "public"), ("two_x", "private"), ("live", "private")):
        (tmp_path / f"{name}.yaml").write_text(f"id: {name}\nhosting: {hosting}\n", encoding="utf-8")
    return tmp_path


def all_good() -> Hub:
    return Hub(
        weekly=[run(1, Fetch_one="success", Publish="success")],
        daily=[run(2, hour=14, Read_two="success")],
        check=[run(3, day=18, c="success")],
    )


def test_every_source_pulled_meets_the_target(slo: ModuleType, catalog: Path) -> None:
    text = slo.report(all_good(), CONFIG, catalog, AT)
    assert "**Met:** 2 of 2 scheduled sources were pulled on time (100.0%" in text
    assert "100% left" in text and "Not pulled" not in text and "`check.yml`: passed" in text
    assert "kept: live." in text  # catalogued, and no workflow pulls it
    assert "`daily.yml`: one slice." in text


def test_a_miss_gives_the_jobs_own_reason_and_spends_the_budget(slo: ModuleType, catalog: Path) -> None:
    hub = Hub(
        weekly=[run(1, Fetch_one="failure: the `publisher` answered 503 @someone", Publish="skipped")],
        daily=[run(2, hour=14, Read_two="failure")],
        check=[run(3, day=18, c="failure")],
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


def test_a_source_the_catalog_marks_blocked_is_a_miss_with_its_reason(slo: ModuleType, catalog: Path) -> None:
    (catalog / "two_x.yaml").write_text(
        "id: two_x\nhosting: private\nhistory: {blocked: its dashboard sends no data}\n", encoding="utf-8"
    )
    text = slo.report(all_good(), CONFIG, catalog, AT)
    assert "1 of 2" in text and "**two_x** (`daily.yml`): `its dashboard sends no data`" in text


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


@pytest.mark.parametrize(
    ("jobs", "reason"),
    [
        ({"Host group (www.cdc.gov) / Fetch (two)": "success"}, 'the run had no job "Fetch one"'),
        ({"Host group (www.cdc.gov) / Fetch (one)": "cancelled"}, "the job ended as cancelled"),
        (
            {"Host group (www.cdc.gov) / Fetch (one)": "skipped"},
            '"Fetch one" was skipped, because an earlier job failed',
        ),
        # The whole group never ran: GitHub lists only the calling job.
        ({"Host group": "skipped"}, 'the run had no job "Fetch one"'),
    ],
)
def test_a_source_of_a_called_workflow_that_didnt_pass_is_not_pulled(
    slo: ModuleType, jobs: dict[str, str], reason: str
) -> None:
    hub = Hub(weekly=[run(1, **jobs, Publish="success")])
    got = slo.pull(hub, "weekly.yml", CONFIG["workflows"]["weekly.yml"], "one", hub.runs["weekly.yml"])
    assert not got.ok and got.reason == reason


def test_a_called_workflows_job_is_found_by_its_own_name(slo: ModuleType) -> None:
    # Runs from before and after the refresh called a workflow for its fetches.
    rule = CONFIG["workflows"]["weekly.yml"]
    for name in ("Fetch one", "Host group (www.cdc.gov) / Fetch (one)"):
        hub = Hub(weekly=[run(1, **{name: "success"}, Publish="success")])
        assert slo.pull(hub, "weekly.yml", rule, "one", hub.runs["weekly.yml"]).ok


def test_a_run_for_another_source_doesnt_hide_the_reason(slo: ModuleType, catalog: Path) -> None:
    hub = Hub(weekly=[run(1, day=22, Fetch_one="failure: it answered 503", Publish="success"),
                      run(2, day=23, Fetch_new="success", Publish="success")])  # fmt: skip
    (catalog / "new.yaml").write_text("id: new\nhosting: public\n", encoding="utf-8")
    pulls = {p.source: p for p in slo.measure(hub, CONFIG, catalog, AT)}
    assert pulls["new"].ok and pulls["one"].reason == "it answered 503" and pulls["one"].url.endswith("/1")


def test_last_weeks_pull_is_never_this_weeks(slo: ModuleType, catalog: Path) -> None:
    """Wednesday's late run is within eight days of the next report, and is still last week's."""
    late = run(1, day=16, hour=23, Fetch_one="success", Publish="success")
    hub = Hub(weekly=[late], daily=[run(2, hour=14, Read_two="success")])
    got = [slo.measure(hub, CONFIG, catalog, AT.replace(day=day))[0].ok for day in (17, 24)]
    assert got == [True, False]


def test_an_earlier_good_run_since_it_was_due_counts(slo: ModuleType, catalog: Path) -> None:
    hub = Hub(weekly=[run(1, day=22, Fetch_one="success", Publish="success"),
                      run(2, day=23, Fetch_one="failure", Publish="skipped")])  # fmt: skip
    pulls = {p.source: p for p in slo.measure(hub, CONFIG, catalog, AT)}
    assert pulls["one"].ok and not pulls["two_x"].ok


@pytest.mark.parametrize(("cron", "due"), [("17 6 * * 2", 22), ("23 0,12 * * *", 24), ("13 9 17 * *", 17),
                                           ("23 14 * * 4", 17), ("0 1 * * 0", 20)])  # fmt: skip
def test_the_last_due_time_comes_from_the_workflows_schedule(slo: ModuleType, cron: str, due: int) -> None:
    (slo.FLOWS / "x.yml").write_text(f'on:\n  schedule:\n    - cron: "{cron}"\n', encoding="utf-8")
    assert slo.last_due("x.yml", AT).day == due


@pytest.mark.parametrize(
    ("attempt", "hours", "sent"), [(1, 0, 0), (1, 1, 1), (2, 3, 0), (2, 4, 1), (3, 24, 0)]
)
def test_retry_waits_longer_each_time_until_the_attempts_are_spent(
    slo: ModuleType, attempt: int, hours: int, sent: int
) -> None:
    hub = Hub(
        weekly=[run(1, attempt=attempt, Fetch_one="failure")], daily=[run(2, hour=14, Read_two="failure")]
    )
    at = datetime(2026, 12, 23, 6, 50, tzinfo=UTC) + timedelta(hours=hours)  # the run ended at 06:47
    lines, ok = slo.retry(hub, hub.send, "o/r", CONFIG, at)
    assert ok and len(lines) == 1  # the daily crawl resumes by itself
    assert hub.sent == ["POST /repos/o/r/actions/runs/1/rerun-failed-jobs"] * sent


def test_a_run_a_publisher_refused_is_not_run_again_and_another_is(slo: ModuleType) -> None:
    assert slo.REFUSED_TITLE == REFUSED_TITLE
    turned_away = run(
        1, hour=9, Fetch_one=f"failure: {REFUSED_TITLE}|blocked", Fetch_two="failure: timed out"
    )
    passing = run(2, day=23, hour=8, Fetch_one="failure: no answer")
    hub = Hub(weekly=[turned_away, passing])
    lines, ok = slo.retry(hub, hub.send, "o/r", CONFIG, AT.replace(hour=15))
    assert ok and "not rerun, because a publisher refused it" in lines[0]
    assert hub.sent == ["POST /repos/o/r/actions/runs/2/rerun-failed-jobs"]


def test_a_good_run_for_one_source_leaves_the_others_to_be_retried(slo: ModuleType) -> None:
    failed = run(1, day=22, hour=14, Fetch_one="failure", Fetch_two="failure", Publish="success")
    other = run(2, Fetch_two="success", Publish="success")
    hub = Hub(weekly=[other, failed])
    slo.retry(hub, hub.send, "o/r", CONFIG, AT.replace(hour=5))
    assert len(hub.sent) == 1 and "/runs/1/" in hub.sent[0]
    hub = Hub(weekly=[run(3, hour=9, Fetch_one="success", Publish="success"), other, failed])
    assert slo.retry(hub, hub.send, "o/r", CONFIG, AT.replace(hour=5)) == ([], True) and hub.sent == []


@pytest.mark.parametrize("changed", [{"conclusion": "cancelled"}, {"conclusion": "success"}])
def test_retry_leaves_a_good_or_a_cancelled_run_alone(slo: ModuleType, changed: dict[str, str]) -> None:
    hub = Hub(weekly=[run(1, Fetch_one="failure") | changed])
    assert slo.retry(hub, hub.send, "o/r", CONFIG, AT) == ([], True) and hub.sent == []


def test_retry_runs_a_crawl_again_that_ran_out_of_time(slo: ModuleType) -> None:
    late = "cancelled: The job has exceeded the maximum execution time of 2h0m0s"
    hub = Hub(weekly=[run(1, Fetch_one=late) | {"conclusion": "cancelled"}])
    slo.retry(hub, hub.send, "o/r", CONFIG, AT)
    assert hub.sent == ["POST /repos/o/r/actions/runs/1/rerun-failed-jobs"]


def test_a_run_of_chosen_years_counts_for_nothing(slo: ModuleType, catalog: Path) -> None:
    narrow = {"display_title": "Crawl (2021 only)"}
    good = run(2, day=23, Fetch_one="success", Publish="success") | narrow
    failed = run(1, day=22, hour=14, Fetch_one="failure: it answered 503", Publish="skipped")
    hub = Hub(weekly=[good, failed])
    assert slo.measure(hub, CONFIG, catalog, AT)[0].reason == "it answered 503"
    slo.retry(hub, hub.send, "o/r", CONFIG, AT.replace(hour=5))
    assert hub.sent == ["POST /repos/o/r/actions/runs/1/rerun-failed-jobs"]
    hub = Hub(weekly=[run(3, Fetch_one="failure") | narrow])
    assert slo.retry(hub, hub.send, "o/r", CONFIG, AT) == ([], True)


@pytest.mark.parametrize("name", ["crawl-croi.yml", "crawl-doi.yml"])
def test_the_workflows_mark_a_run_of_chosen_years(slo: ModuleType, name: str) -> None:
    flow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    assert f"format(' ({{0}}{slo.NARROWED}'" in flow["run-name"]


def test_retry_never_pushes_out_a_run_that_is_waiting(slo: ModuleType) -> None:
    hub = Hub(weekly=[run(2, hour=9) | {"status": "queued"}, run(1, Fetch_one="failure")])
    lines, _ = slo.retry(hub, hub.send, "o/r", CONFIG, AT)
    assert "under way or waiting" in lines[0] and hub.sent == []


def test_a_refused_rerun_is_an_error_and_the_next_crawl_is_still_tried(slo: ModuleType) -> None:
    (slo.FLOWS / "second.yml").write_bytes((slo.FLOWS / "weekly.yml").read_bytes())
    config = CONFIG | {"workflows": {"weekly.yml": {}, "second.yml": {}}}
    hub = Hub(weekly=[run(1, Fetch_one="failure")], second=[run(2, Fetch_one="failure")])
    hub.refuse = "/runs/1/"
    lines, ok = slo.retry(hub, hub.send, "o/r", config, AT)
    assert not ok and lines[0].startswith("::error::weekly.yml") and "/runs/2/" in hub.sent[0]


@pytest.mark.parametrize(("key", "value", "said"), [("target", 99, "target"), ("target", 1.0, "target"),
    ("attempts", 0, "attempts"), ("attempts", 2, "one wait"), ("retry_after_hours", 1, "list"),
    ("sources", "pubic", "sources"), ("sources", ["nope"], "sources"),
    ("sources", {"hosting": "pubic"}, "sources"), ("sources", {}, "sources"),
    ("sources", {"hosting": None}, "sources"), ("sources", {"hosting": "public", "privat_store": None}, "sources"),
    ("sources", {"privat_store": "records"}, "sources"), ("checks", ["gone.yml"], "gone.yml")])  # fmt: skip
def test_a_wrong_setting_stops_the_run(
    slo: ModuleType, catalog: Path, tmp_path: Path, key: str, value: Any, said: str
) -> None:
    config = yaml.safe_load(yaml.safe_dump(CONFIG))
    path = tmp_path / "flows" / "slo.yaml"  # beside the catalog, not in it
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    assert slo.settings(path, catalog) == CONFIG
    (config["workflows"]["weekly.yml"] if key == "sources" else config)[key] = value
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ValueError, match=said):
        slo.settings(path, catalog)


@pytest.mark.parametrize(("due", "taken"), [("43 4 * * 1", True), ("13 9 17 * *", False)])
def test_a_window_is_one_of_the_workflows_own_schedules(
    slo: ModuleType, catalog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, due: str, taken: bool
) -> None:
    monkeypatch.setattr(slo, "crons", lambda name: [["43", "4", "*", "*", "1"]])
    config = yaml.safe_load(yaml.safe_dump(CONFIG))
    config["workflows"]["weekly.yml"] |= {"due": due, "whole_only": True}
    path = tmp_path / "flows" / "slo.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    if taken:
        assert slo.settings(path, catalog) == config
        return
    with pytest.raises(ValueError, match="due must be one of"):
        slo.settings(path, catalog)


def test_a_workflows_sources_can_be_every_catalog_entry_with_a_value(slo: ModuleType, catalog: Path) -> None:
    (catalog / "doi.yaml").write_text("id: doi\nhosting: private\nsource: {portal: doi}\n", encoding="utf-8")
    assert slo.pulled({"sources": {"source.portal": "doi", "hosting": "private"}}, catalog) == ["doi"]
    assert slo.pulled({"sources": "public"}, catalog) == ["one"]


def test_each_crawl_is_measured_on_the_sources_the_catalog_gives_it(slo: ModuleType) -> None:
    """The report's lists against the catalog, so a new source is never crawled unmeasured or measured without a
    crawl."""
    catalog = ROOT / "catalog"
    rules = yaml.safe_load(slo.CONFIG.read_text(encoding="utf-8"))["workflows"]
    for name, value in (("crawl-croi.yml", {"source.host": "www.croiconference.org"}),
                        ("crawl-doi.yml", {"source.portal": "doi"}),
                        ):  # fmt: skip
        assert sorted(slo.pulled(rules[name], catalog)) == slo.pulled({"sources": value}, catalog), name
    # fill-private.yml fills the stores of records with no dated reads; fill-dashboards.yml fills the others.
    stores = slo.pulled({"sources": {"private_store": "records"}}, catalog)
    dated = {e["id"] for e in slo.entries(catalog) if "history" in e}
    assert sorted(slo.pulled(rules["fill-private.yml"], catalog)) == [s for s in stores if s not in dated]


@pytest.mark.parametrize(
    ("name", "job", "kind"),
    [("crawl-doi.yml", "harvest", "harvest"), ("fill-private.yml", "fill", "fill"),
     ("fill-dashboards.yml", "fill", "dashboard")],
)  # fmt: skip
def test_the_crawls_read_their_sources_from_the_catalog(name: str, job: str, kind: str) -> None:
    flow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    listing = flow["jobs"]["plan"]["steps"][-1]["run"]
    assert f"health-data-registry ingest-jobs {kind}" in listing
    # GitHub fails a job with an empty matrix: with nothing to run, the job is skipped.
    listed, guard = "needs.plan.outputs.sources", ""
    if name == "fill-private.yml":  # `unread` narrows the list on the days it runs
        listed = "needs.unread.outputs.sources || needs.plan.outputs.sources"
        guard = "!cancelled() && needs.plan.result == 'success' && "
    said = f"({listed})" if guard else listed
    assert flow["jobs"][job]["if"] == f"{guard}{said} != '[]'"
    assert flow["jobs"][job]["strategy"]["matrix"]["source"] == f"${{{{ fromJSON({listed}) }}}}"


FILLS = {**CONFIG, "workflows": {"fill.yml": {"job": "Fill {source}", "due": "13 9 17 * *", "whole_only": True,
                                             "sources": ["one"]}}}  # fmt: skip
DAILY_CRONS = [["13", "9", str(day), "*", "*"] for day in range(17, 24)]


@pytest.mark.parametrize(
    ("later", "ok", "said"),
    [
        ({}, True, ""),  # the later days found nothing to do, or were skipped
        ({"Fill_one": "success: Partial read|the host is left alone"}, True, ""),
        ({"Fill_one": "cancelled"}, True, "dropped before finishing"),
    ],
)
def test_the_fill_is_judged_on_its_last_whole_read_since_the_window_opened(
    slo: ModuleType,
    catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    later: dict[str, str],
    ok: bool,
    said: str,
) -> None:
    monkeypatch.setattr(slo, "crons", lambda name: DAILY_CRONS)
    hub = Hub(fill=[run(2, day=23, hour=10, **later), run(1, day=17, hour=10, Fill_one="success")], check=[])
    (got,) = slo.measure(hub, FILLS, catalog, AT)
    assert got.ok is ok
    assert said in "\n".join(slo.dropped_section(hub, FILLS, AT))


def test_a_fill_that_only_read_part_is_not_a_pull(
    slo: ModuleType, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(slo, "crons", lambda name: DAILY_CRONS)
    part = "success: Partial read|the host is left alone"
    hub = Hub(fill=[run(1, day=17, hour=10, Fill_one=part)], check=[])
    (got,) = slo.measure(hub, FILLS, catalog, AT)
    assert not got.ok and got.reason == "the host is left alone"


IDLE = "success: Nothing read|everything was read, so no read is due yet"


@pytest.mark.parametrize(
    ("earlier", "reason", "by"),
    [
        ({"Fill_one": "failure: 1 partitions couldn't be read"}, "1 partitions couldn't be read", 1),
        ({"Fill_one": "success: Partial read|the host is left alone"}, "the host is left alone", 1),
        ({"Fill_two": "success"}, "everything was read, so no read is due yet", 2),
    ],
)
def test_a_run_that_read_nothing_hides_no_earlier_reason(
    slo: ModuleType,
    catalog: Path,
    monkeypatch: pytest.MonkeyPatch,
    earlier: dict[str, str],
    reason: str,
    by: int,
) -> None:
    monkeypatch.setattr(slo, "crons", lambda name: DAILY_CRONS)
    hub = Hub(fill=[run(2, day=18, hour=10, Fill_one=IDLE), run(1, day=17, hour=10, **earlier)], check=[])
    (got,) = slo.measure(hub, FILLS, catalog, AT)
    assert (got.ok, got.reason, got.url) == (False, reason, f"https://example.org/{by}")


def test_the_config_is_valid_and_names_jobs_that_exist(
    slo: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A renamed job would otherwise be reported as a miss every week."""
    monkeypatch.setattr(slo, "FLOWS", ROOT / ".github" / "workflows")
    config = slo.settings(slo.CONFIG, ROOT / "catalog")
    for name, rule in config["workflows"].items():
        jobs = list(yaml.safe_load((slo.FLOWS / name).read_text(encoding="utf-8"))["jobs"].values())
        called: list[dict[str, Any]] = []
        for job in [j for j in jobs if j.get("uses", "").startswith("./")]:
            called += yaml.safe_load((ROOT / job["uses"]).read_text(encoding="utf-8"))["jobs"].values()
        names = {j["name"].replace("${{ matrix.source }}", "{source}") for j in jobs}
        # GitHub adds the matrix value to a matrix job's literal name.
        names |= {
            f"{j['name']} ({{source}})"
            for j in jobs
            if "source" in j.get("strategy", {}).get("matrix", {}) and "${{" not in j["name"]
        }
        # A called workflow's job is "caller / name (<source>)", which slo.jobs keeps as "name <source>".
        names |= {
            f"{j['name']} {{source}}" for j in called if "source" in j.get("strategy", {}).get("matrix", {})
        }
        assert {rule["job"], rule.get("also", rule["job"])} <= names, name
    for name in (*config["workflows"], *config["checks"]):
        assert slo.last_due(name, AT) <= AT
    # A daily workflow resumes by itself, so it is never retried: CROI's slices, the dashboard reads and the
    # private fill, which looks each day for a part no answer could use, and OpenAlex lookups (listed here ahead of
    # its crawl_slo entry, which changes in a pull request of its own).
    resumed = {w for w in config["workflows"] if slo.daily(w)}
    daily = {"crawl-croi.yml", "fill-dashboards.yml", "fill-private.yml", "crawl-openalex.yml"}
    assert {"crawl-croi.yml"} <= resumed <= daily
