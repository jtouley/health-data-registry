"""The access audit (#908): records, outcomes, the report and the export, on synthetic fixtures only."""

from __future__ import annotations

import csv
import json
import re
import shutil
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from health_data_registry import access_audit as aa
from health_data_registry import cli
from health_data_registry.store import FetchLog, Manifest, read_fetch_log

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


def rewrite(
    path: Path, edit: dict[str, str] | None = None, extra: dict[str, str] | None = None, row: int = 0
) -> None:
    """Change one data row of a CSV (``edit``, the first by default) or add columns to every row (``extra``)."""
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rows[row].update(edit or {})
    for row in rows:
        row.update(extra or {})
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def test_the_fixtures_hold_every_outcome_apart(audit: aa.Audit) -> None:
    assert NINE <= {a.outcome for a in audit.attempts} <= aa.OUTCOMES


def test_the_report_on_the_fixtures(audit: aa.Audit) -> None:
    r = aa.report(audit)
    # cty_1 has a homepage, a report and a dashboard on two sites: one agency. cty_4 is not eligible.
    assert r["eligible_agencies"] == 5
    assert r["resources_of_eligible_agencies"] == {"dashboard": 2, "data_file": 2, "homepage": 1, "page": 2,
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
    # A county report that leaves out City X never stands for the whole county, and the program's later timeout
    # doesn't undo what the reviewer found.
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
    # Not reached first: the homepage, the dashboard, the report (parse failure), County Two's timeout and City
    # X's page for the program. Observed again: the report (parsed) and City X's page (downloaded after an
    # exclusion). City X's suppression and County Three's "nothing found" reached their resources: not failures.
    assert r["recovery_among_rechecked"] == {"rechecked": 2, "recovered": 2}
    assert r["full_cohort_transition"] == {"failed_first": 5, "recovered": 2, "not_rechecked": 3}
    assert r["reached_after_policy_exclusion"] == 1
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
    rewrite(folder / "attempts.csv", row=3,
            edit={"evidence_locator": "https://data.state-a.example/about?token=TOKEN-SECRET",
                  "discovery_path": "https://search.example/?q=x&api_key=KEY-SECRET"})  # fmt: skip
    rewrite(folder / "tasks.csv", extra={"project_note": "unpublished-SECRET"})
    out = aa.export(aa.load(folder))
    text = json.dumps(out)
    assert "SECRET" not in text
    by_id = {a["attempt_id"]: a for a in out["attempts"]}
    assert by_id["a01"]["locator"] == "https://county-one.example/?page=2"
    # Terms not checked: the evidence stays in the workspace, as does a workspace path and a restricted source's.
    assert by_id["a01"]["evidence_locator"] == by_id["a08"]["evidence_locator"] == ""
    assert by_id["a04"]["evidence_locator"] == "https://data.state-a.example/about"
    assert by_id["a04"]["discovery_path"] == "https://search.example/?q=x"


@pytest.mark.parametrize(
    "edit",
    [
        {"institutional_interpretation": "reuse_not_allowed"},
        {"application_policy": "live_only"},
        {"actual_storage": "live_only"},
        {"publisher_terms": "no_language_located"},
    ],
)
def test_evidence_leaves_only_for_a_resource_whose_reuse_is_permitted(
    tmp_path: Path, edit: dict[str, str]
) -> None:
    folder = copy_fixtures(tmp_path)
    rewrite(folder / "resources.csv", edit=edit)  # r_st_table, whose evidence otherwise leaves
    a04 = next(a for a in aa.export(aa.load(folder))["attempts"] if a["attempt_id"] == "a04")
    assert a04["evidence_locator"] == ""


@pytest.mark.parametrize(
    "locator",
    [
        "data.state.example/x.csv?api_key=abc",
        "https://u:p@[bad/x",
        "ftp://county-one.example/x",
        "workspace:x",
    ],
)
def test_a_locator_that_is_not_an_address_is_refused(tmp_path: Path, locator: str) -> None:
    folder = copy_fixtures(tmp_path)
    rewrite(folder / "attempts.csv", edit={"locator": locator})
    with pytest.raises(aa.AuditError, match="absolute http"):
        aa.load(folder)


def test_a_spreadsheet_byte_order_mark_is_read(tmp_path: Path) -> None:
    folder = copy_fixtures(tmp_path)
    table = folder / "attempts.csv"
    table.write_bytes(b"\xef\xbb\xbf" + table.read_bytes())
    assert len(aa.load(folder).attempts) == len(aa.load(FIXTURES).attempts)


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
        (
            "attempts.csv",
            {"outcome": "success", "scope": "whole", "resource_state": "retired"},
            "never of a retired",
        ),
        ("attempts.csv", {"task_id": "", "outcome": "suppressed"}, "suppressed needs a task"),
        ("resources.csv", {"locator": "https://dash.county-one.example/view"}, "each locator belongs to one"),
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
    assert out["report"]["as_of"] == "2026-06-30T23:59:59.999999+00:00"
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


def test_a_date_as_of_counts_the_whole_day(audit: aa.Audit) -> None:
    # a05, the program's success, was at 10:00 on 1 March: a date counts it, a time before it does not.
    def machine(as_of: datetime) -> str:
        return str(next(r["machine"] for r in aa.report(audit, as_of)["per_task"] if r["task_id"] == "t_c1"))

    assert machine(aa.cutoff("2026-03-01")) == "answered"
    assert machine(aa.cutoff("2026-03-01T09:59:00Z")) == "unknown"
    # The export's records are cut at the same moment as its report.
    ids = [a["attempt_id"] for a in aa.export(audit, aa.cutoff("2026-01-20"))["attempts"]]
    assert ids == ["a01", "a02", "a03", "a04"]


def test_a_reviewers_retirement_ends_the_programs_success(audit: aa.Audit) -> None:
    retired = audit.with_attempts([
        attempt(attempt_id="m1", method="manual", outcome="no_qualifying_result", scope="", resource_state="retired",
                attempted_at="2026-05-01"),
    ])  # fmt: skip
    t_c1 = next(r for r in aa.report(retired)["per_task"] if r["task_id"] == "t_c1")
    # The state table still answers it for the reviewer; the county report no longer does for anyone.
    assert t_c1["status"] == t_c1["manual"] == "answered" and t_c1["machine"] == "answered"
    only_report = replace(
        retired, attempts=tuple(a for a in retired.attempts if a.resource_id == "r_c1_report")
    )
    t_c1 = next(r for r in aa.report(only_report)["per_task"] if r["task_id"] == "t_c1")
    # Each method keeps its own latest observation; the combined status takes the latest judgement of either.
    assert (t_c1["status"], t_c1["manual"], t_c1["machine"]) == ("not_found", "not_found", "answered")


def test_a_retirement_recorded_for_the_resource_reaches_its_tasks(audit: aa.Audit) -> None:
    only_report = replace(audit, attempts=tuple(a for a in audit.attempts if a.resource_id == "r_c1_report"))
    retired = only_report.with_attempts([
        attempt(attempt_id="r1", task_id="", outcome="no_qualifying_result", scope="", resource_state="retired"),
    ])  # fmt: skip
    t_c1 = next(r for r in aa.report(retired)["per_task"] if r["task_id"] == "t_c1")
    assert t_c1["status"] == t_c1["machine"] == "unknown"


@pytest.mark.parametrize(
    ("row", "outcome", "flags"),
    [
        ({"code": "blocked", "http_status": 429}, "fetch_failed", ["http_429", "rate_limited"]),
        ({"code": "http_error", "http_status": 429}, "fetch_failed", ["http_429", "rate_limited"]),
        ({"code": "blocked", "http_status": None}, "policy_exclusion", ["host_blocked_this_run"]),
        ({"code": "blocked", "http_status": 200}, "access_denied", ["http_200"]),
        ({"code": "crawl_delay_budget"}, "policy_exclusion", []),
        ({"code": "host_not_allowed"}, "policy_exclusion", []),
        ({"code": "rate_limited", "http_status": 503}, "fetch_failed", ["http_503"]),
        ({"code": "dns_failed"}, "fetch_failed", []),
    ],
)
def test_fetch_log_codes_name_their_outcome(row: dict[str, object], outcome: str, flags: list[str]) -> None:
    assert aa.fetch_outcome({"status": "error", **row}) == (outcome, flags)


def test_every_refusal_code_is_classified_on_purpose() -> None:
    src = Path(aa.__file__).parent
    raised = {
        m for p in src.rglob("*.py") for m in re.findall(r'FetchRefused\(\s*"([a-z_]+)"', p.read_text())
    }
    assert raised and raised <= aa.POLICY_CODES | aa.FAILED_CODES | {"timeout", "blocked"}
    assert not aa.POLICY_CODES & aa.FAILED_CODES


def test_the_dictionary_lists_every_value_the_code_accepts() -> None:
    doc = (Path(__file__).parents[1] / "docs" / "dev" / "access-audit.md").read_text(encoding="utf-8")
    missing = sorted(v for values in aa.CHOICES.values() for v in values if f"`{v}`" not in doc)
    assert missing == []


def test_policy_conflicts_are_listed_for_the_maintainer(audit: aa.Audit) -> None:
    out = aa.export(audit)
    assert next(iter(out)) == "policy_conflicts"  # unresolved conflicts first (#908)
    assert out["policy_conflicts"] == [
        {"resource_id": "r_c3_dash", "agency_id": "cty_3",
         "conflicts": ["held_beyond_policy", "snapshot_with_reuse_unknown"]},
        {"resource_id": "r_c3_table", "agency_id": "cty_3",
         "conflicts": ["policy_beyond_reuse_terms", "stored_beyond_reuse_terms", "interpretation_opposes_terms"]},
    ]  # fmt: skip
    # The audit lists them and changes nothing: the four fields stay as the reviewer wrote them.
    table = next(r for r in out["resources"] if r["resource_id"] == "r_c3_table")
    assert table["application_policy"] == table["actual_storage"] == "snapshot"


@pytest.mark.parametrize(
    ("fields", "found"),
    [
        (("permits_reuse", "reuse_allowed", "snapshot", "snapshot"), []),
        (("restricts_reuse", "reuse_not_allowed", "live_only", "live_only"), []),
        # No reuse language located is an unknown, never a prohibition: a live read raises nothing.
        (("no_language_located", "not_reviewed", "live_only", "live_only"), []),
        (("not_checked", "not_reviewed", "maintainer_decision_pending", "metadata_only"), []),
        (("permits_reuse", "reuse_not_allowed", "metadata_only", "live_only"),
         ["held_beyond_policy", "interpretation_opposes_terms"]),
        (("restricts_reuse", "unclear", "live_only", "snapshot"),
         ["held_beyond_policy", "stored_beyond_reuse_terms"]),
        (("no_language_located", "unclear", "snapshot", "none"), ["snapshot_with_reuse_unknown"]),
    ],
)  # fmt: skip
def test_conflicts_between_the_four_reuse_fields(fields: tuple[str, str, str, str], found: list[str]) -> None:
    terms, reading, policy, storage = fields
    r = aa.Resource("r", "a", "page", "", "", terms, reading, policy, storage)
    assert aa.conflicts(r) == found


def write_manifest(
    lake: Path, dataset: str, snapshot: str, urls: list[str], *, partial: bool = False, legacy: bool = False
) -> Path:
    day = f"{snapshot[:4]}-{snapshot[4:6]}-{snapshot[6:8]}"
    folder = lake / "datasets" / dataset / (snapshot if legacy else f"run_date={day}/{snapshot}")
    folder.mkdir(parents=True)
    m = Manifest(dataset=dataset, snapshot_id=snapshot, contract_version="1.0.0", semantic_version="1.0.0",
                 catalog_status="draft", retrieved_at=f"{day}T10:00:00+00:00", source_urls=urls,
                 raw_sha256=["0" * 64] * len(urls), row_count=3, licence="public domain", redistribution=True,
                 partial=partial)  # fmt: skip
    (folder / "manifest.json").write_text(json.dumps(asdict(m)), encoding="utf-8")
    return folder / "manifest.json"


REPORT = "https://county-one.example/reports/2023.pdf"


def test_snapshot_manifests_become_automated_attempts(tmp_path: Path, audit: aa.Audit) -> None:
    write_manifest(
        tmp_path, "toy", "20260601T100000Z-aaaaaaaaaaaa", [REPORT, REPORT, "https://elsewhere.example/x"]
    )
    write_manifest(tmp_path, "toy", "20260602T100000Z-bbbbbbbbbbbb", [REPORT + "?token=T"], partial=True)
    got, unreadable = aa.attempts_from_manifests(tmp_path, audit)
    assert unreadable == []
    # One attempt per address per snapshot, however many requests went to it.
    assert [(a.resource_id, a.task_id, a.outcome, a.flags, a.attempted_at[:10]) for a in got] == [
        ("r_c1_report", "t_c1", "downloaded", "snapshot_built;dated_by_snapshot", "2026-06-01"),
        (
            "r_c1_report",
            "t_c1",
            "downloaded",
            "snapshot_built;partial_snapshot;dated_by_snapshot",
            "2026-06-02",
        ),
    ]
    assert got[1].locator == REPORT and got[0].attempt_id != got[1].attempt_id
    # A download reaches the resource but judges no task: the program's earlier success stays in force.
    t_c1 = next(r for r in aa.report(audit.with_attempts(got))["per_task"] if r["task_id"] == "t_c1")
    assert t_c1["machine"] == "answered"


def test_a_manifest_attempt_is_dated_by_its_own_fetch(tmp_path: Path, audit: aa.Audit) -> None:
    snapshot = "20260601T100000Z-aaaaaaaaaaaa"
    dash = "https://dash.county-one.example/view"
    write_manifest(tmp_path, "toy", snapshot, [REPORT, dash])
    meta = tmp_path / "raw_records" / "toy" / f"{snapshot}.meta.json"
    meta.parent.mkdir(parents=True)
    fetches = [{"url": REPORT, "retrieved_at": "2026-05-20T08:00:00+00:00"},
               {"url": REPORT, "retrieved_at": "2026-05-21T08:00:00+00:00"}]  # fmt: skip
    meta.write_text(json.dumps({"fetches": fetches}), encoding="utf-8")
    got, _ = aa.attempts_from_manifests(tmp_path, audit)
    # The report was fetched weeks before the snapshot's last fetch; the dashboard has no time of its own.
    assert [(a.resource_id, a.attempted_at, a.flags) for a in got] == [
        ("r_c1_report", "2026-05-20T08:00:00+00:00", "snapshot_built"),
        ("r_c1_dash", "2026-06-01T10:00:00+00:00", "snapshot_built;dated_by_snapshot"),
    ]
    meta.write_text("{not json", encoding="utf-8")  # unreadable metadata: the snapshot's time, flagged
    got, _ = aa.attempts_from_manifests(tmp_path, audit)
    assert got[0].flags == "snapshot_built;dated_by_snapshot"


def test_a_page_of_a_paged_source_matches_its_resource(tmp_path: Path, audit: aa.Audit) -> None:
    pages = [f"{REPORT}?$limit=50000&$offset={n}" for n in (0, 50000)]
    write_manifest(tmp_path, "toy", "20260601T100000Z-aaaaaaaaaaaa", pages)
    got, _ = aa.attempts_from_manifests(tmp_path, audit)
    assert [a.resource_id for a in got] == ["r_c1_report", "r_c1_report"]
    # An address two resources share without their queries is ambiguous, so it matches neither.
    shared = replace(audit, resources=(
        *audit.resources,
        aa.Resource("r_c1_report_b", "cty_1", "report", REPORT + "?part=b", "", "not_checked", "not_reviewed",
                    "maintainer_decision_pending", "none"),
    ))  # fmt: skip
    got, _ = aa.attempts_from_manifests(tmp_path, shared)
    assert got == []
    assert aa._base("https://[bad/x") == ""  # an address that won't parse matches nothing


def test_a_snapshot_under_both_lake_layouts_counts_once(tmp_path: Path, audit: aa.Audit) -> None:
    snapshot = "20260601T100000Z-aaaaaaaaaaaa"
    write_manifest(tmp_path, "toy", snapshot, [REPORT])
    write_manifest(tmp_path, "toy", snapshot, [REPORT], legacy=True)
    got, _ = aa.attempts_from_manifests(tmp_path, audit)
    assert len(got) == 1 and audit.with_attempts(got)


@pytest.mark.parametrize(
    "doc",
    ["{not json", "[]", '{"dataset": "toy"}',
     json.dumps({"dataset": "toy", "snapshot_id": "s", "retrieved_at": "2026-06-01", "source_urls": None}),
     json.dumps({"dataset": "toy", "snapshot_id": "s", "retrieved_at": 7, "source_urls": []}),
     json.dumps({"dataset": "toy", "snapshot_id": "s", "retrieved_at": "2026-06-01", "source_urls": [1]})],
)  # fmt: skip
def test_an_unreadable_manifest_is_left_out_and_named(tmp_path: Path, audit: aa.Audit, doc: str) -> None:
    write_manifest(tmp_path, "toy", "20260601T100000Z-aaaaaaaaaaaa", [REPORT])
    bad = tmp_path / "datasets" / "bad" / "manifest.json"
    bad.parent.mkdir()
    bad.write_text(doc, encoding="utf-8")
    got, unreadable = aa.attempts_from_manifests(tmp_path, audit)
    assert len(got) == 1 and unreadable == ["datasets/bad/manifest.json"]


def test_a_manifest_with_keys_the_store_no_longer_writes_is_read(tmp_path: Path, audit: aa.Audit) -> None:
    path = write_manifest(tmp_path, "toy", "20260601T100000Z-aaaaaaaaaaaa", [REPORT])
    doc = json.loads(path.read_text(encoding="utf-8")) | {"retired_key": 1}
    path.write_text(json.dumps(doc), encoding="utf-8")
    got, unreadable = aa.attempts_from_manifests(tmp_path, audit)
    assert len(got) == 1 and unreadable == []


def test_main_reads_manifests_and_names_one_it_cannot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lake = tmp_path / "lake"
    write_manifest(lake, "toy", "20260601T100000Z-aaaaaaaaaaaa", ["https://county-three.example/stats"])
    (lake / "datasets" / "bad").mkdir()
    (lake / "datasets" / "bad" / "manifest.json").write_text("[]", encoding="utf-8")
    assert cli.main(["access-audit", str(FIXTURES), "--lake", str(lake)]) == 0
    printed = capsys.readouterr()
    out = json.loads(printed.out)
    assert (
        out["attempts"][-1]["flags"].startswith("snapshot_built")
        and out["attempts"][-1]["task_id"] == "t_c3b"
    )
    assert out["unreadable_manifests"] == ["datasets/bad/manifest.json"]
    assert "1 snapshot manifest(s)" in printed.err and "health-data-registry refresh" in printed.err


def test_every_policy_and_storage_value_has_a_rank_and_every_conflict_is_documented() -> None:
    assert set(aa.HOLDS) >= aa.CHOICES["application_policy"] | aa.CHOICES["actual_storage"]
    doc = (Path(__file__).parents[1] / "docs" / "dev" / "access-audit.md").read_text(encoding="utf-8")
    everything = aa.Resource(
        "r", "a", "page", "", "", "restricts_reuse", "reuse_allowed", "snapshot", "snapshot"
    )
    names = {*aa.conflicts(everything), "held_beyond_policy", "snapshot_with_reuse_unknown"}
    assert all(f"`{name}`" in doc for name in names)


def test_main_without_a_lake_reads_only_the_tables(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["access-audit", str(FIXTURES)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [a["attempt_id"] for a in out["attempts"]] == [a.attempt_id for a in aa.load(FIXTURES).attempts]
