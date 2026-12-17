"""The access audit (#908): records, outcomes, the report and the export, on synthetic fixtures only."""

from __future__ import annotations

import csv
import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from health_data_registry import access_audit as aa
from health_data_registry import cli
from health_data_registry.store import FetchLog, read_fetch_log

FIXTURES = Path(__file__).parent / "fixtures" / "access_audit"
NINE = {"policy_exclusion", "timeout", "access_denied", "browser_only", "parse_failed", "suppressed",
        "wrong_geography", "no_qualifying_result", "success"}  # fmt: skip


@pytest.fixture
def audit() -> aa.Audit:
    return aa.load(FIXTURES)


def attempt(**kw: str) -> aa.Attempt:
    base = dict(attempt_id="x", resource_id="r_c1_report", task_id="t_c1", method="automated",
                attempted_at="2026-05-01T00:00:00Z", locator="", discovery_path="", outcome="success", format="",
                period="", scope="whole", flags="", evidence_locator="", resource_state="current")  # fmt: skip
    return aa.Attempt(**{**base, **kw})


def copy_fixtures(tmp_path: Path) -> Path:
    folder = tmp_path / "audit"
    shutil.copytree(FIXTURES, folder)
    return folder


def rewrite(path: Path, edit: dict[str, str] | None = None, extra: dict[str, str] | None = None) -> None:
    """Change the first data row of a CSV (``edit``) or add columns to every row (``extra``)."""
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rows[0].update(edit or {})
    for row in rows:
        row.update(extra or {})
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def test_the_fixtures_hold_every_outcome_apart(audit: aa.Audit) -> None:
    assert {a.outcome for a in audit.attempts} == NINE


def test_the_report_on_the_fixtures(audit: aa.Audit) -> None:
    r = aa.report(audit)
    # cty_1 has a homepage, a report and a dashboard on two sites: one agency. cty_4 is not eligible.
    assert r["eligible_agencies"] == 5
    assert r["resources_of_eligible_agencies"] == {"dashboard": 1, "data_file": 1, "homepage": 1, "page": 2,
                                                   "report": 2}  # fmt: skip
    assert r["tasks"] == 5 and r["attempted_tasks"] == 4
    assert r["service_area_exclusions"] == 1 and r["tasks_in_part_served_places"] == 1
    assert r["manual_success"] == 1 and r["machine_given_verified_manual"] == {"answered": 1}
    assert r["full_cohort"] == {
        "answered": 1,
        "not_found": 1,
        "partial_only": 1,
        "suppressed": 1,
        "unknown": 1,
    }
    assert r["full_cohort_yield"] == pytest.approx(0.2)
    status = {row["task_id"]: row for row in r["per_task"]}
    assert "t_c4" not in status
    # A county report that leaves out City X never stands for the whole county.
    assert status["t_c2"]["status"] == "partial_only" and status["t_c2"]["manual"] == "partial_only"
    # Never tried by anyone: unknown, counted in the denominator.
    assert status["t_c3"] == {"task_id": "t_c3", "agency_id": "cty_3", "geography_id": "county_3",
                              "status": "unknown", "manual": "unknown", "machine": "not_attempted"}  # fmt: skip
    assert status["t_c3b"]["status"] == "not_found"
    # The program was kept out by our own policy: what it would have found is unknown, not "not attempted".
    assert status["t_cx"] == {
        **status["t_cx"],
        "status": "suppressed",
        "manual": "suppressed",
        "machine": "unknown",
    }


def test_a_blocked_homepage_and_a_working_report_coexist(audit: aa.Audit) -> None:
    t_c1 = next(row for row in aa.report(audit)["per_task"] if row["task_id"] == "t_c1")
    # A state-hosted county table (a referral) answered it for the reviewer; the county's report for the program.
    assert t_c1["status"] == t_c1["manual"] == t_c1["machine"] == "answered"
    home = [a for a in aa.export(audit)["attempts"] if a["resource_id"] == "r_c1_home"]
    assert [a["outcome"] for a in home] == ["access_denied"]


def test_a_blocked_program_leaves_manual_availability_unknown(audit: aa.Audit) -> None:
    only_automated = replace(audit, attempts=tuple(a for a in audit.attempts if a.method == "automated"))
    t_c1 = next(
        row
        for row in aa.report(only_automated, aa.when("2026-02-01"))["per_task"]
        if row["task_id"] == "t_c1"
    )
    assert t_c1 == {**t_c1, "status": "unknown", "manual": "unknown", "machine": "unknown"}


def test_observations_survive_retry_relocation_and_retirement(audit: aa.Audit) -> None:
    moved = "https://county-one.example/archive/2023.pdf"
    later = audit.with_attempts([
        attempt(attempt_id="a20", attempted_at="2026-04-01", locator=moved, resource_state="relocated"),
        attempt(attempt_id="a21", attempted_at="2026-05-01", locator=moved, outcome="no_qualifying_result", scope="",
                resource_state="retired"),
    ])  # fmt: skip
    kept = [a for a in aa.export(later)["attempts"] if a["resource_id"] == "r_c1_report"]
    assert [(a["attempt_id"], a["outcome"], a["resource_state"]) for a in kept] == [
        ("a03", "parse_failed", "current"),
        ("a05", "success", "current"),
        ("a20", "success", "relocated"),
        ("a21", "no_qualifying_result", "retired"),
    ]

    def machine(as_of: str) -> str:
        rows = aa.report(later, aa.when(as_of))["per_task"]
        return str(next(r["machine"] for r in rows if r["task_id"] == "t_c1"))

    assert machine("2026-02-01") == "unknown"  # the parse failure, before the retry
    assert machine("2026-03-02") == machine("2026-04-02") == "answered"
    assert (
        machine("2026-06-01") == "unknown"
    )  # retired: the earlier success stays in the record, not in force


def test_recovery_is_kept_apart_from_the_full_cohort_transition(audit: aa.Audit) -> None:
    r = aa.report(audit)
    # Failed first: the homepage, the dashboard, the report, County Two's timeout, City X (reviewer and program)
    # and County Three's page. Observed again: the report (parse fixed) and City X's page (after an exclusion).
    assert r["recovery_among_rechecked"] == {"rechecked": 2, "recovered": 2}
    assert r["full_cohort_transition"] == {"failed_first": 7, "recovered": 2, "not_rechecked": 5}
    assert r["success_after_policy_exclusion"] == 1
    assert "says nothing about a change in the publisher's policy" in r["note"]
    # The exclusion is still on record as an exclusion, never rewritten by the later success.
    a09 = next(a for a in audit.attempts if a.attempt_id == "a09")
    assert a09.outcome == "policy_exclusion"


def test_a_same_time_observation_is_not_a_recheck() -> None:
    first = attempt(attempt_id="1", outcome="timeout", scope="")
    again = attempt(attempt_id="2", attempted_at=first.attempted_at)
    assert aa.recovery([first, again])["recovery_among_rechecked"] == {"rechecked": 0, "recovered": 0}


def test_the_export_keeps_out_raw_rows_reviewers_and_credentials(tmp_path: Path) -> None:
    folder = copy_fixtures(tmp_path)
    rewrite(folder / "attempts.csv",
            edit={"locator": "https://u:pw-SECRET@county-one.example/?api_key=KEY-SECRET&page=2",
                  "evidence_locator": "https://county-one.example/terms?token=TOKEN-SECRET"},
            extra={"reviewer": "Dr Reviewer-SECRET", "reviewer_email": "reviewer@SECRET.example",
                   "raw_row": "county_3,2023,17,ROW-SECRET", "value": "17-SECRET"})  # fmt: skip
    rewrite(folder / "tasks.csv", extra={"project_note": "unpublished-SECRET"})
    out = aa.export(aa.load(folder))
    text = json.dumps(out)
    assert "SECRET" not in text
    first = out["attempts"][0]
    assert first["locator"] == "https://county-one.example/?page=2"
    assert first["evidence_locator"] == "https://county-one.example/terms"
    by_id = {a["attempt_id"]: a for a in out["attempts"]}
    # A path into the reviewer's workspace, and evidence about a restricted source, stay out.
    assert by_id["a08"]["evidence_locator"] == ""
    assert by_id["a04"]["evidence_locator"] == "https://data.state-a.example/about"


def test_publisher_terms_and_policy_stay_four_fields(audit: aa.Audit) -> None:
    dash = next(r for r in aa.export(audit)["resources"] if r["resource_id"] == "r_c1_dash")
    assert (dash["publisher_terms"], dash["institutional_interpretation"], dash["application_policy"],
            dash["actual_storage"]) == ("no_language_located", "not_reviewed", "not_fetched", "none")  # fmt: skip


@pytest.mark.parametrize(
    ("table", "edit", "says"),
    [
        ("attempts.csv", {"outcome": "failed"}, "outcome is 'failed'"),
        ("attempts.csv", {"outcome": "success", "scope": ""}, "whole place or part"),
        ("attempts.csv", {"flags": "free text"}, "flags holds codes"),
        ("attempts.csv", {"attempted_at": "last Tuesday"}, "not an ISO date"),
        ("attempts.csv", {"resource_id": "r_nowhere"}, "resource_id not in its own table"),
        ("attempts.csv", {"method": ""}, "method is required"),
        ("attempts.csv", {"attempt_id": "a02"}, "repeated: a02"),
        ("tasks.csv", {"geography_id": "city_x", "agency_id": "cty_2"}, "outside cty_2's service area"),
        ("tasks.csv", {"geography_id": "county_9"}, "outside cty_1's service area"),
        (
            "coverage.csv",
            {"agency_id": "cty_1", "geography_id": "county_1", "extent": "partial"},
            "appears once",
        ),
        ("agencies.csv", {"agency_id": ""}, "agency_id is required"),
    ],
)
def test_records_follow_the_dictionary(tmp_path: Path, table: str, edit: dict[str, str], says: str) -> None:
    folder = copy_fixtures(tmp_path)
    if table == "coverage.csv":
        with (folder / table).open("a", encoding="utf-8") as fh:
            fh.write("cty_1,county_1,partial\n")
    else:
        rewrite(folder / table, edit=edit)
    with pytest.raises(aa.AuditError, match=says):
        aa.load(folder)


def test_a_table_missing_a_column_is_refused(tmp_path: Path) -> None:
    folder = copy_fixtures(tmp_path)
    (folder / "tasks.csv").write_text("task_id,agency_id\nt,cty_1\n", encoding="utf-8")
    with pytest.raises(aa.AuditError, match="tasks.csv lacks the columns geography_id, question, period"):
        aa.load(folder)


def test_fetch_log_rows_become_automated_observations(tmp_path: Path, audit: aa.Audit) -> None:
    log = FetchLog(tmp_path, "toy")
    at = datetime(2026, 6, 1, tzinfo=UTC)
    home, report, dash = (r.locator for r in audit.resources[1:4])
    log.record(home, ok=False, when=at, http_status=403, error="refused", code="blocked")
    log.record(report, ok=False, when=at, error="robots.txt asks not to", code="robots_disallowed")
    log.record(dash, ok=False, when=at, error="slow", code="timeout")
    log.record(dash, ok=False, when=at, http_status=503, error="busy", code="http_error")
    log.record(home, ok=False, when=at, http_status=401, error="an older row, logged without a code")
    log.record(home, ok=False, when=at, error="an older row, logged without a code")
    log.record(report + "?apikey=K", ok=True, when=at, http_status=200, size=3, sha256="0" * 64,
               note="robots_overridden: fetched under the government-host policy")  # fmt: skip
    log.record(home, ok=False, when=at, redirected_to="https://county-one.example/new")
    log.record("https://elsewhere.example/", ok=True, when=at, http_status=200)
    got = aa.attempts_from_fetch_log(read_fetch_log(tmp_path, "toy"), audit)
    assert [(a.resource_id, a.task_id, a.outcome, a.flags) for a in got] == [
        ("r_c1_home", "t_c1", "access_denied", "http_403"),
        ("r_c1_report", "t_c1", "policy_exclusion", ""),
        ("r_c1_dash", "t_c1", "timeout", ""),
        ("r_c1_dash", "t_c1", "fetch_failed", "http_503"),
        ("r_c1_home", "t_c1", "access_denied", "http_401;no_code"),
        ("r_c1_home", "t_c1", "fetch_failed", "no_code"),
        ("r_c1_report", "t_c1", "downloaded", "http_200;robots_overridden"),
    ]
    assert all(a.method == "automated" and a.locator.startswith("https://county-one.") for a in got[:2])
    assert "apikey" not in got[-1].locator
    # A download judges nothing: the reviewer-judged success on the report stays in force.
    t_c1 = next(r for r in aa.report(audit.with_attempts(got))["per_task"] if r["task_id"] == "t_c1")
    assert t_c1["machine"] == "answered"


def test_a_fetch_log_row_for_a_resource_no_task_has_used_is_about_the_resource(audit: aa.Audit) -> None:
    row = {"source": "s", "url": "https://county-four.example/stats", "attempted_at": "2026-06-01T00:00:00+00:00",
           "status": "error", "http_status": None, "code": "timeout"}  # fmt: skip
    bare = replace(audit, attempts=())
    (got,) = aa.attempts_from_fetch_log([row], bare)
    assert (got.resource_id, got.task_id, got.outcome) == ("r_c4_page", "", "timeout")


def test_the_fetch_log_keeps_a_code_on_error_rows_only(tmp_path: Path) -> None:
    log = FetchLog(tmp_path, "toy")
    at = datetime(2026, 6, 1, tzinfo=UTC)
    failed = log.record("https://a.example/", ok=False, when=at, error="slow", code="timeout")
    fine = log.record("https://a.example/", ok=True, when=at, http_status=200, code="timeout")
    assert failed["code"] == "timeout" and "code" not in fine


def test_main_prints_the_export(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    FetchLog(tmp_path / "lake", "toy").record(
        "https://county-three.example/stats",
        ok=False,
        when=datetime(2026, 6, 1, tzinfo=UTC),
        error="x",
        code="timeout",
    )
    assert (
        cli.main(["access-audit", str(FIXTURES), "--lake", str(tmp_path / "lake"), "--as-of", "2026-06-30"])
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["report"]["as_of"] == "2026-06-30T00:00:00+00:00"
    assert out["attempts"][-1]["task_id"] == "t_c3b" and out["attempts"][-1]["outcome"] == "timeout"


def test_main_refuses_an_unreadable_audit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["access-audit", str(tmp_path)]) == 1
    assert "could not be read" in capsys.readouterr().err


def test_main_refuses_a_damaged_fetch_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lake = tmp_path / "lake"
    FetchLog(lake, "toy").record(
        "https://county-three.example/stats", ok=False, when=datetime(2026, 6, 1, tzinfo=UTC), error="x"
    )
    (log,) = (lake / "fetch_log" / "source=toy").iterdir()
    log.write_text(log.read_text(encoding="utf-8") + "{not json\n", encoding="utf-8")
    assert cli.main(["access-audit", str(FIXTURES), "--lake", str(lake)]) == 1
    assert "could not be read" in capsys.readouterr().err


def test_a_fetch_log_row_without_a_time_is_refused(audit: aa.Audit) -> None:
    row = {"source": "s", "url": "https://county-four.example/stats", "status": "error", "code": "timeout"}
    with pytest.raises(aa.AuditError, match="attempted_at is required"):
        audit.with_attempts(aa.attempts_from_fetch_log([row], audit))
