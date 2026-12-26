"""The nightly live publisher checks: .github/workflows/live-checks.yml and scripts/live_checks_nightly.py.

The workflow's safety rules are the ones a later edit could drop without any run failing: scheduled and manual
triggers only, a read-only token except for the one job that writes the tracking issue, no secrets, actions pinned
by commit sha, checkouts without credentials, a timeout on every job and a per-branch concurrency group that never
cancels a running job.
The script is run on tiny synthetic checks in a temporary git repository: nothing here reaches a publisher.
"""

from __future__ import annotations

import email.message
import importlib.util
import json
import re
import sys
import urllib.error
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from health_data_registry.access import record_stop

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "live-checks.yml"
REPO = "owner/repo"
SHA = "a" * 40
RUN_URL = "https://github.com/owner/repo/actions/runs/42"
BOT = "github-actions[bot]"
OPEN_DS = "open_ds"


@pytest.fixture
def lc(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "live_checks_nightly", ROOT / "scripts" / "live_checks_nightly.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "live_checks_nightly", mod)
    spec.loader.exec_module(mod)
    # The synthetic checks name one open dataset (_repo); the real catalog is read only by the tests that say so.
    monkeypatch.setattr(mod, "catalog_licences", lambda root: {OPEN_DS: True})
    return mod


@pytest.fixture(scope="module")
def wf() -> dict[Any, Any]:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def steps(wf: dict[Any, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [(job, s) for job, j in wf["jobs"].items() for s in j.get("steps", [])]


# the workflow ----------------------------------------------------------------------------------------------------


def test_nightly_and_manual_only(wf: dict[Any, Any]) -> None:
    on = wf[True]  # YAML reads the key `on` as true
    assert set(on) == {"schedule", "workflow_dispatch"}
    assert len(on["schedule"]) == 1 and on["schedule"][0]["cron"].split()[2:] == ["*", "*", "*"]
    assert on["workflow_dispatch"] in (None, {})


def test_least_privilege_and_only_the_report_job_writes(wf: dict[Any, Any]) -> None:
    assert wf["permissions"] == {"contents": "read"}
    assert {job: j.get("permissions") for job, j in wf["jobs"].items()} == {
        "live": None,
        "report": {"contents": "read", "issues": "write"},
    }
    report = wf["jobs"]["report"]
    assert report["needs"] == "live"
    assert report["if"] == "always() && github.ref == 'refs/heads/main'"


def test_the_checks_hold_no_secret_and_the_token_only_on_the_issue_step(wf: dict[Any, Any]) -> None:
    secret = [(job, s.get("name")) for job, s in steps(wf) if "secrets." in yaml.safe_dump(s)]
    assert secret == [("live", "Read the recorded refusals")]  # the step before the checks, never theirs
    (step,) = [s for _job, s in steps(wf) if s.get("name") == "Read the recorded refusals"]
    assert step["env"]["HF_TOKEN"].startswith("${{ github.ref == 'refs/heads/main' &&")
    assert "host-state" in step["run"] and "pytest" not in step["run"]
    assert [j.get("environment") for j in wf["jobs"].values()] == ["crawl", None]
    with_token = [(job, s.get("name")) for job, s in steps(wf) if "github.token" in yaml.safe_dump(s)]
    assert with_token == [("report", "Sync the tracking issue")]
    for job, j in wf["jobs"].items():
        assert "env" not in j, f"{job}: no job-wide env"


def test_pinned_actions_checkouts_without_credentials_and_no_cache(wf: dict[Any, Any]) -> None:
    for job, s in steps(wf):
        uses = s.get("uses")
        if not uses:
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", uses), (job, uses)
        if uses.startswith("actions/checkout@"):
            assert s["with"]["persist-credentials"] is False, job
        if uses.startswith("astral-sh/setup-uv@"):
            assert s["with"]["enable-cache"] is False, job
    text = WORKFLOW.read_text(encoding="utf-8")
    for banned in ("upload-artifact", "actions/cache", "pull_request_target", "set -x", "continue-on-error"):
        assert banned not in text, banned


def test_the_repo_pins_are_reused(wf: dict[Any, Any]) -> None:
    others = "".join(
        p.read_text("utf-8") for p in (ROOT / ".github" / "workflows").glob("*.yml") if p != WORKFLOW
    )
    for _, s in steps(wf):
        if s.get("uses"):
            assert s["uses"] in others, s["uses"]


def test_every_job_has_a_timeout_and_the_group_is_per_branch_and_never_cancels(wf: dict[Any, Any]) -> None:
    assert wf["concurrency"] == {"group": "live-checks-${{ github.ref }}", "cancel-in-progress": False}
    assert wf["jobs"]["report"]["runs-on"] == "ubuntu-24.04"
    for job, j in wf["jobs"].items():
        assert 0 < int(j["timeout-minutes"]) <= 30, job


def test_values_reach_the_shell_only_through_env(wf: dict[Any, Any]) -> None:
    for job, s in steps(wf):
        assert "${{" not in s.get("run", ""), (job, s.get("name"))


def test_the_live_job_runs_the_script_and_the_report_job_installs_nothing(wf: dict[Any, Any]) -> None:
    live = [s["run"] for s in wf["jobs"]["live"]["steps"] if "run" in s]
    assert live[-1].startswith("uv run --no-sync python scripts/live_checks_nightly.py run ")
    assert wf["jobs"]["live"]["outputs"] == {"report": "${{ steps.checks.outputs.report }}"}
    report = [s["run"] for s in wf["jobs"]["report"]["steps"] if "run" in s]
    assert report == [
        'python3 scripts/live_checks_nightly.py issue --repo "${REPO}" --run-url "${RUN_URL}" --sha "${SHA}"'
        ' --job-result "${LIVE_RESULT}"'
    ]
    env = wf["jobs"]["report"]["steps"][-1]["env"]
    assert env["LIVE_RESULT"] == "${{ needs.live.result }}"
    assert env["LIVE_REPORT"] == "${{ needs.live.outputs.report }}"


def test_the_live_checks_are_kept_enabled() -> None:
    drift = yaml.safe_load((ROOT / ".github" / "workflows" / "drift-check.yml").read_text("utf-8"))
    run = drift["jobs"]["keep-alive"]["steps"][-1]["run"]
    assert "live-checks.yml" in run.split("for wf in", 1)[1].split(";", 1)[0]


def test_the_automation_doc_lists_the_workflow_and_its_label(lc: ModuleType) -> None:
    doc = (ROOT / "docs" / "dev" / "automation.md").read_text("utf-8")
    assert "live-checks.yml" in doc and f"`{lc.LABEL}`" in doc


# the run ---------------------------------------------------------------------------------------------------------

CHECKS = """
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.network
COUNTS = Path(os.environ["COUNTS"])


def _count(name):
    COUNTS.mkdir(exist_ok=True)
    f = COUNTS / name
    n = int(f.read_text()) + 1 if f.exists() else 1
    f.write_text(str(n))
    return n


def test_passes():
    _count("passes")


def test_flaky():
    assert _count("flaky") > 1, "connection reset"


def test_broken():
    _count("broken")
    assert False, "source field `x` is no longer served\\nsecond line"


def test_offline_only_is_not_run():
    pass
"""


# A temporary control-plane config: the real control_plane/live_checks.yaml is never read by these tests.
LIVE_CONFIG = "retry_wait_s: 0.01\n"


def _repo(lc: ModuleType, tmp_path: Path, files: dict[str, str], config: str | None = LIVE_CONFIG) -> Path:
    repo = tmp_path / "repo"
    (repo / "checks").mkdir(parents=True)
    if config is not None:
        (repo / "control_plane").mkdir()
        (repo / "control_plane" / "live_checks.yaml").write_text(config, encoding="utf-8")
    for name, text in files.items():
        # Each synthetic module names one catalogued dataset, as every live check does, so its messages are shown.
        (repo / "checks" / name).write_text(f'DS = "{OPEN_DS}"\n' + text, encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\nlake/\n*.parquet\n", encoding="utf-8")
    return repo


def test_a_failed_check_is_retried_once_and_a_passing_retry_does_not_fail(
    lc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = tmp_path / "counts"
    monkeypatch.setenv("COUNTS", str(counts))
    # The offline test carries no network mark, so -m network leaves it out.
    repo = _repo(lc, tmp_path, {"test_live.py": CHECKS.replace("def test_offline_only", "def _not_a_test")})
    report = lc.run_checks(repo, "checks")
    assert report.collected == 3
    assert report.passed_on_retry == ["checks/test_live.py::test_flaky"]
    assert list(report.failed) == ["checks/test_live.py::test_broken"]
    msg = report.failed["checks/test_live.py::test_broken"]
    assert "no longer served" in msg and "\n" not in msg and "`" not in msg
    assert {p.name: int(p.read_text()) for p in counts.iterdir()} == {"passes": 1, "flaky": 2, "broken": 2}
    data = report.as_json()
    assert data["failed_total"] == 1 and data["failed"][0]["id"] == "checks/test_live.py::test_broken"
    text = lc.summary(report)
    assert "retried once, at most" in text and "Passed on retry" in text and "test_flaky" in text


def test_the_one_retry_waits_the_configured_seconds_first(
    lc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = tmp_path / "counts"
    monkeypatch.setenv("COUNTS", str(counts))
    repo = _repo(lc, tmp_path, {"test_live.py": CHECKS}, config="# seconds\nretry_wait_s: 45\n")
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        # The wait comes between the two attempts: the flaky check has run once, not yet twice.
        assert int((counts / "flaky").read_text()) == 1
        waits.append(seconds)

    report = lc.run_checks(repo, "checks", sleep=sleep)
    assert waits == [45.0]
    assert report.passed_on_retry == ["checks/test_live.py::test_flaky"]


def test_no_wait_when_every_check_passes_first_time(lc: ModuleType, tmp_path: Path) -> None:
    ok = "import pytest\npytestmark = pytest.mark.network\n\ndef test_ok():\n    pass\n"
    waits: list[float] = []
    report = lc.run_checks(_repo(lc, tmp_path, {"test_ok.py": ok}), "checks", sleep=waits.append)
    assert not report.failed and waits == []


@pytest.mark.parametrize(
    "config",
    [
        None,
        "other: 1\n",
        "[60]\n",
        "retry_wait_s: 0\n",
        "retry_wait_s: -5\n",
        "retry_wait_s: '60'\n",
        "retry_wait_s: true\n",
        "retry_wait_s: .nan\n",
        "retry_wait_s: [1\n",
    ],
)
def test_a_missing_or_wrong_retry_wait_runs_no_check_and_fails_in_plain_words(
    lc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str | None
) -> None:
    counts = tmp_path / "counts"
    monkeypatch.setenv("COUNTS", str(counts))
    repo = _repo(lc, tmp_path, {"test_live.py": CHECKS}, config=config)
    report = lc.run_checks(repo, "checks", sleep=lambda s: pytest.fail("no wait without a config"))
    assert list(report.failed) == [lc.RUN_ID] and report.collected == 0
    message = report.failed[lc.RUN_ID]
    assert "retry_wait_s" in message and "control_plane/live_checks.yaml" in message
    assert "Traceback" not in message and "\n" not in message
    assert not counts.exists()  # no check ran
    with pytest.raises(lc.ConfigError):
        lc.retry_wait(repo)


def test_the_retry_wait_is_read_as_seconds(lc: ModuleType, tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "control_plane").mkdir(parents=True)
    (root / "control_plane" / "live_checks.yaml").write_text("retry_wait_s: 2.5\n", encoding="utf-8")
    assert lc.retry_wait(root) == 2.5
    assert lc.LIVE_CHECKS_CONFIG.as_posix() == "control_plane/live_checks.yaml"


RESTRICTED = """
import pytest

pytestmark = pytest.mark.network
DS = "who_like"


def test_value():
    assert "SECRET-VALUE-123" == "other", "publisher value SECRET-VALUE-123"
"""


def test_a_restricted_licence_check_is_named_and_its_details_stay_private(
    lc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COUNTS", str(tmp_path / "counts"))
    unnamed = (
        "import pytest\npytestmark = pytest.mark.network\n\ndef test_x():\n    assert False, 'VALUE-456'\n"
    )
    repo = _repo(lc, tmp_path, {"test_live.py": CHECKS, "test_who.py": RESTRICTED})
    (repo / "checks" / "test_unnamed.py").write_text(unnamed, encoding="utf-8")  # no DS line
    seen: list[Path] = []

    def catalog(root: Path) -> dict[str, bool]:
        seen.append(root)
        return {OPEN_DS: True, "who_like": False}

    report = lc.run_checks(repo, "checks", sleep=lambda s: None, catalog=catalog)
    assert seen == [repo]
    who = report.failed["checks/test_who.py::test_value"]
    assert "who_like" in who and "not quoted" in who and "SECRET-VALUE-123" not in who
    unknown = report.failed["checks/test_unnamed.py::test_x"]
    assert "names no catalogued dataset" in unknown and "VALUE-456" not in unknown
    # An open dataset's message is still shown.
    assert "no longer served" in report.failed["checks/test_live.py::test_broken"]
    body = lc.issue_body(lc.parse_report(json.dumps(report.as_json())), "failure", RUN_URL, SHA)
    assert "checks/test_who.py::test_value" in body and "SECRET-VALUE-123" not in body
    assert "VALUE-456" not in body and "SECRET-VALUE-123" not in lc.summary(report)


def test_a_module_naming_an_open_and_a_restricted_dataset_stays_private(
    lc: ModuleType, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    (root / "t").mkdir(parents=True)
    (root / "t" / "test_m.py").write_text("A = 'open_ds'\nB = \"who_like\"\n", encoding="utf-8")
    licences = {"open_ds": True, "who_like": False}
    assert "who_like" in (lc.private_reason(root, "t/test_m.py::test_a[x]", licences) or "")
    assert lc.private_reason(root, "t/test_m.py::test_a", {"open_ds": True, "who_like": True}) is None
    assert "could not be read" in (lc.private_reason(root, "t/test_m.py::test_a", None) or "")
    assert "names no catalogued" in (lc.private_reason(root, "../outside.py::t", licences) or "")
    assert (
        lc.private_reason(root, lc.RUN_ID, None) is None
        and lc.private_reason(root, lc.WRITES_ID, None) is None
    )


def test_an_unreadable_catalog_keeps_every_message_private(lc: ModuleType, tmp_path: Path) -> None:
    repo = _repo(lc, tmp_path, {"test_who.py": RESTRICTED})
    report = lc.run_checks(repo, "checks", sleep=lambda s: None, catalog=lambda root: None)
    assert "could not be read" in report.failed["checks/test_who.py::test_value"]


def test_the_real_catalog_gives_who_gho_a_restricted_licence(
    lc: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fresh copy of the script: the lc fixture (which puts scripts/ on sys.path) stubs its catalog.
    spec = importlib.util.spec_from_file_location("lcn_real", ROOT / "scripts" / "live_checks_nightly.py")
    assert spec and spec.loader
    real = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "lcn_real", real)
    spec.loader.exec_module(real)
    found = real.catalog_licences(ROOT)
    assert found is not None and found["who_gho_hiv_incidence"] is False and found["cdc_nndss_weekly"] is True
    reason = real.private_reason(
        ROOT, "tests/integration/test_live_who_gho_hiv_incidence.py::test_contract_structure", found
    )
    assert reason and "who_gho_hiv_incidence" in reason
    assert real.catalog_licences(ROOT / "no-such-root") is None


def test_a_module_that_cannot_be_collected_fails_and_the_others_still_run(
    lc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COUNTS", str(tmp_path / "counts"))
    ok = "import pytest\npytestmark = pytest.mark.network\n\ndef test_ok():\n    pass\n"
    repo = _repo(lc, tmp_path, {"test_ok.py": ok, "test_gone.py": "import a_module_that_does_not_exist\n"})
    report = lc.run_checks(repo, "checks")
    assert list(report.failed) == ["checks/test_gone.py"]
    assert "a_module_that_does_not_exist" in report.failed["checks/test_gone.py"]
    assert report.collected == 1 and not report.passed_on_retry


def test_no_checks_collected_fails(lc: ModuleType, tmp_path: Path) -> None:
    repo = _repo(lc, tmp_path, {"test_off.py": "def test_off():\n    pass\n"})
    report = lc.run_checks(repo, "checks")
    assert list(report.failed) == [lc.RUN_ID] and "no live check was collected" in report.failed[lc.RUN_ID]


def test_a_check_that_writes_to_the_lake_or_the_checkout_fails(lc: ModuleType, tmp_path: Path) -> None:
    writes = (
        "import os\nfrom pathlib import Path\nimport pytest\npytestmark = pytest.mark.network\n\n"
        "def test_writes():\n"
        "    (Path(os.environ['HDR_LAKE']) / 'raw').mkdir()\n"
        "    (Path(os.environ['HDR_LAKE']) / 'raw' / 'x').write_text('x')\n"
        "    Path('stray.csv').write_text('x')\n"
    )
    repo = _repo(lc, tmp_path, {"test_writes.py": writes})
    report = lc.run_checks(repo, "checks")
    assert list(report.failed) == [lc.WRITES_ID]
    assert "lake: raw/x" in report.failed[lc.WRITES_ID] and "added stray.csv" in report.failed[lc.WRITES_ID]


def test_hypothesis_keeps_its_files_out_of_the_checkout(lc: ModuleType, tmp_path: Path) -> None:
    # #693: a module that runs a Hypothesis test wrote .hypothesis/ into the checkout, which failed the writes check.
    check = (
        "import pytest\nfrom hypothesis import given, strategies as st\npytestmark = pytest.mark.network\n\n"
        "@given(st.integers())\n"
        "def test_property(n):\n"
        "    assert n == n\n"
    )
    repo = _repo(lc, tmp_path, {"test_property.py": check})
    report = lc.run_checks(repo, "checks")
    assert report.failed == {}, report.failed
    assert not (repo / ".hypothesis").exists()


def test_the_writes_check_sees_ignored_files_and_rewrites_of_files_already_there(
    lc: ModuleType, tmp_path: Path
) -> None:
    writes = (
        "from pathlib import Path\nimport pytest\npytestmark = pytest.mark.network\n\n"
        "def test_writes():\n"
        "    Path('lake').mkdir(exist_ok=True)\n"
        "    Path('lake/x.ndjson').write_text('x')\n"
        "    Path('y.parquet').write_text('y')\n"
        "    Path('dirty.txt').write_text('rewritten, and longer')\n"
    )
    repo = _repo(lc, tmp_path, {"test_writes.py": writes})
    (repo / "dirty.txt").write_text("already here", encoding="utf-8")
    message = lc.run_checks(repo, "checks").failed[lc.WRITES_ID]
    for change in ("added lake/x.ndjson", "added y.parquet", "rewrote dirty.txt"):
        assert change in message, change


def test_a_skipped_check_counts_as_passed_and_is_counted(lc: ModuleType, tmp_path: Path) -> None:
    skips = (
        "import pytest\npytestmark = pytest.mark.network\n\n"
        "def test_ok():\n    pass\n\n"
        "def test_skips():\n    pytest.skip('no key')\n"
    )
    repo = _repo(lc, tmp_path, {"test_skips.py": skips})
    report = lc.run_checks(repo, "checks")
    assert not report.failed and report.collected == 2 and report.skipped == 1
    assert report.as_json()["skipped"] == 1 and "1 skipped (counted as passed)" in lc.summary(report)


def test_the_run_command_writes_the_summary_and_one_line_of_output(
    lc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = lc.Report(collected=2, failed={"t.py::a": "boom"}, passed_on_retry=["t.py::b"])
    monkeypatch.setattr(lc, "run_checks", lambda: report)
    out, summ = tmp_path / "out", tmp_path / "summary"
    assert lc.main(["run", "--github-output", str(out), "--summary", str(summ)]) == 1
    (line,) = out.read_text("utf-8").splitlines()
    assert line.startswith("report=") and json.loads(line.removeprefix("report="))["failed_total"] == 1
    assert "t.py::a" in summ.read_text("utf-8")
    monkeypatch.setattr(lc, "run_checks", lambda: lc.Report(collected=2))
    assert lc.main(["run"]) == 0


def test_a_check_of_a_host_left_alone_is_neither_passed_nor_failed(
    lc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.fetch import STOPPED

    assert lc.LEFT_ALONE == STOPPED  # the script reads the fetchers' own words
    stopped = (
        "import pytest\nfrom health_data_registry.fetch import refuse_stopped\npytestmark = pytest.mark.network\n\n"
        "def test_asks():\n    refuse_stopped('data.example.gov')\n"
    )
    record_stop(tmp_path / "stops", "data.example.gov", hours=24, status=403)
    monkeypatch.setenv("HDR_HOST_STOPS", str(tmp_path / "stops"))
    repo = _repo(lc, tmp_path, {"test_stopped.py": stopped})
    report = lc.run_checks(repo, "checks", sleep=lambda s: pytest.fail("a check not run is never retried"))
    assert report.failed == {} and report.left_alone == ["checks/test_stopped.py::test_asks"]
    text = lc.summary(report)
    assert "Not run" in text and "passed on the first try" not in text and "data.example.gov" not in text
    api = Api([_issue(5)])
    done = lc.sync_issue(api.get, api.send, REPO, "success", lc.parse_report(json.dumps(report.as_json())),
                         RUN_URL, SHA)  # fmt: skip
    assert api.sent == [] and "not run" in done[0]  # an open issue isn't closed by it


# the issue -------------------------------------------------------------------------------------------------------


class Api:
    """A fake GitHub: the open issues the label query returns, and every write."""

    def __init__(self, issues: list[dict[str, Any]], label_exists: bool = True):
        self.issues, self.label_exists = issues, label_exists
        self.sent: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, path: str) -> Any:
        assert path.startswith(f"/repos/{REPO}/issues?")
        assert (
            "labels=live-checks-failing" in path and "state=open" in path and "creator=github-actions" in path
        )
        return self.issues

    def send(self, method: str, path: str, body: dict[str, Any]) -> Any:
        self.sent.append((method, path, body))
        if path.endswith("/labels") and self.label_exists:
            raise urllib.error.HTTPError(path, 422, "exists", email.message.Message(), None)
        return {"number": 77}


def _issue(
    number: int, login: str = BOT, body: str = "old body\n<!-- live-checks-nightly -->", **extra: Any
) -> dict[str, Any]:
    labels = [{"name": "live-checks-failing"}]
    return {"number": number, "user": {"login": login}, "labels": labels, "body": body, **extra}


FAILED = {
    "collected": 25,
    "skipped": 0,
    "failed": [
        {"id": "tests/integration/test_live_x.py::test_contract_structure", "message": "field gone @someone"}
    ],
    "failed_total": 1,
    "passed_on_retry": ["tests/integration/test_live_y.py::test_z"],
}


def test_a_failure_opens_one_labelled_issue(lc: ModuleType) -> None:
    api = Api([])
    done = lc.sync_issue(api.get, api.send, REPO, "failure", FAILED, RUN_URL, SHA)
    assert done == ["opened #77"]
    assert [(m, p) for m, p, _ in api.sent] == [
        ("POST", f"/repos/{REPO}/labels"),
        ("POST", f"/repos/{REPO}/issues"),
    ]
    issue = api.sent[1][2]
    assert (
        issue["labels"] == ["live-checks-failing", "type: data", "area: data", "priority: p2"]
        and issue["title"] == lc.TITLE
    )
    body = issue["body"]
    assert "`tests/integration/test_live_x.py::test_contract_structure`: `field gone @someone`" in body
    assert RUN_URL in body and SHA[:12] in body and "test_live_y.py::test_z" in body
    assert "1 failures after one retry, among 25 checks collected" in body
    assert body.endswith(lc.ISSUE_MARK)
    # A mention can appear only inside a code span, where GitHub does not notify anyone.
    assert all(part.count("`") % 2 == 1 for part in body.split("@")[:-1])


def test_a_failure_updates_the_open_issue_closes_duplicates_and_ignores_others(lc: ModuleType) -> None:
    others = [_issue(3, login="someone"), _issue(4, pull_request={}), _issue(6, body="Sealed TEST use log")]
    api = Api([*others, _issue(5), _issue(9)])
    done = lc.sync_issue(api.get, api.send, REPO, "failure", FAILED, RUN_URL, SHA)
    assert done == ["updated #5", "closed #9 as a duplicate of #5"]
    assert [(m, p) for m, p, _ in api.sent] == [
        ("PATCH", f"/repos/{REPO}/issues/5"),
        ("POST", f"/repos/{REPO}/issues/5/comments"),
        ("POST", f"/repos/{REPO}/issues/9/comments"),
        ("PATCH", f"/repos/{REPO}/issues/9"),
    ]
    assert "test_contract_structure" in api.sent[0][2]["body"] and RUN_URL in api.sent[1][2]["body"]
    assert api.sent[3][2] == {"state": "closed", "state_reason": "not_planned"}


def test_a_job_that_ended_without_a_report_still_opens_the_issue(lc: ModuleType) -> None:
    api = Api([], label_exists=False)
    lc.sync_issue(api.get, api.send, REPO, "cancelled", None, RUN_URL, SHA)
    body = api.sent[-1][2]["body"]
    assert "ended 'cancelled' before it reported" in body


def test_a_passed_job_whose_report_was_lost_changes_nothing(lc: ModuleType) -> None:
    api = Api([_issue(5)])
    done = lc.sync_issue(api.get, api.send, REPO, "success", None, RUN_URL, SHA)
    assert api.sent == [] and done[0].startswith("::warning::")


def test_a_green_run_closes_the_issue(lc: ModuleType) -> None:
    api = Api([_issue(5), _issue(6, login="someone"), _issue(7, body="a mutation-survivors issue")])
    green = {"collected": 25, "failed": [], "failed_total": 0, "passed_on_retry": []}
    assert lc.sync_issue(api.get, api.send, REPO, "success", green, RUN_URL, SHA) == ["closed #5"]
    assert api.sent == [
        ("POST", f"/repos/{REPO}/issues/5/comments", {"body": f"Green again: {RUN_URL}. Closing."}),
        ("PATCH", f"/repos/{REPO}/issues/5", {"state": "closed", "state_reason": "completed"}),
    ]
    quiet = Api([])
    assert lc.sync_issue(quiet.get, quiet.send, REPO, "success", green, RUN_URL, SHA)[0].startswith("Every")
    assert quiet.sent == []
    skipped = Api([])
    lc.sync_issue(skipped.get, skipped.send, REPO, "skipped", None, RUN_URL, SHA)
    assert skipped.sent == []


def test_the_report_is_cleaned_again_before_it_reaches_the_issue(lc: ModuleType) -> None:
    raw = json.dumps({**FAILED, "failed": [{"id": "a`b", "message": "x\n" + "y" * 500}]})
    data = lc.parse_report(raw)
    assert data["failed"][0]["id"] == "a b" and len(data["failed"][0]["message"]) == lc.MESSAGE_MAX
    assert "\n" not in data["failed"][0]["message"]
    assert lc.parse_report("") is None and lc.parse_report('{"failed": 3}') is None


def test_the_issue_command_checks_its_arguments_and_fails_in_plain_words(
    lc: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["issue", "--repo", REPO, "--sha", SHA, "--job-result", "failure", "--run-url"]
    with pytest.raises(SystemExit):
        lc.main([*args, "http://evil.example/x"], lambda p: [], lambda *a: None)
    monkeypatch.setenv("LIVE_REPORT", json.dumps(FAILED))
    api = Api([])
    assert lc.main([*args, RUN_URL], api.get, api.send) == 0
    assert api.sent[-1][1] == f"/repos/{REPO}/issues"

    def broken(path: str) -> Any:
        raise urllib.error.URLError("down")

    assert lc.main([*args, RUN_URL], broken, api.send) == 1
    assert "::error::The tracking issue could not be updated" in capsys.readouterr().out


def test_restricted_pytest_output_never_reaches_public_log(
    lc: ModuleType, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(lc, tmp_path, {"test_who.py": RESTRICTED})
    report = lc.run_checks(repo, "checks", sleep=lambda s: None, catalog=lambda _r: {"who_like": False})
    captured = capfd.readouterr()
    assert "SECRET-VALUE-123" not in captured.out and "SECRET-VALUE-123" not in captured.err
    msg = report.failed["checks/test_who.py::test_value"]
    assert "not quoted" in msg and "in the run's own pytest output" not in msg


@pytest.mark.parametrize("raw", [".inf", "6000"])
def test_retry_wait_rejects_non_finite_and_excessive_values(lc: ModuleType, tmp_path: Path, raw: str) -> None:
    cfg = tmp_path / lc.LIVE_CHECKS_CONFIG
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f"retry_wait_s: {raw}\n", encoding="utf-8")
    with pytest.raises(lc.ConfigError):
        lc.retry_wait(tmp_path)
