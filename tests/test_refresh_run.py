"""The weekly refresh's per-source isolation: failure kinds, deferred rounds, parking, the run ledger, and that one
source's failure never holds back another (refresh_run.py, refresh.yml). Synthetic data only."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import cli, refresh_run
from health_data_registry.access import Dormant
from health_data_registry.adapters.errors import LayoutError
from health_data_registry.deadline import DeadlineExceeded
from health_data_registry.fetch import FetchRefused
from health_data_registry.quality import QualityBlocked
from health_data_registry.refresh_run import Attempts, Outcome, failure_kind, load_config

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 2, 6, 17, tzinfo=UTC)
CFG = {
    "version": 1,
    "retry": {"rounds": 2, "backoffs_s": [10, 40], "spread_s": 0, "max_wait_s": 100, "deadline_s": 1000},
    "park": {"after_s": 3600, "max_after_s": 86400},
    "kinds": {
        "rate_limited": "retry", "server_error": "retry", "timeout": "retry", "connect": "retry", "dns": "retry",
        "tls": "park", "blocked": "park", "http_error": "park", "schema_drift": "report", "data_rule": "report",
        "gate_held": "report", "dormant": "report", "job_lost": "park", "unknown": "park",
    },
}  # fmt: skip


@pytest.fixture
def cfg(tmp_path: Path) -> refresh_run.Config:
    p = tmp_path / "refresh.yaml"
    p.write_text(yaml.safe_dump(CFG))
    return load_config(p)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.slept: list[float] = []

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s

    def __call__(self) -> float:
        return self.t


def attempts(cfg: refresh_run.Config, clock: Clock, source: str = "toy_cases") -> Attempts:
    return Attempts(source, cfg, sleep=clock.sleep, clock=clock, now=lambda: NOW, log=lambda _l: None)


def failing(*errors: BaseException, then: str | None = "snap-1") -> Any:
    left = list(errors)

    def attempt() -> str | None:
        if left:
            raise left.pop(0)
        return then

    return attempt


# failure kinds ------------------------------------------------------------------------------------------------------


def _chained() -> BaseException:
    try:
        try:
            raise FetchRefused("dns_failed", "The host data.example could not be found.")
        except FetchRefused as inner:
            raise RuntimeError("the page could not be read") from inner
    except RuntimeError as outer:
        return outer


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (FetchRefused("http_error", "busy", status=429, retry_after=30), "rate_limited"),
        (FetchRefused("blocked", "kept answering 429", status=429), "rate_limited"),
        (FetchRefused("blocked", "refused", status=403), "blocked"),
        (FetchRefused("robots_disallowed", "robots.txt says no"), "blocked"),
        (FetchRefused("http_error", "server", status=502), "server_error"),
        (FetchRefused("http_error", "gone", status=404), "http_error"),
        (FetchRefused("timeout", "slow"), "timeout"),
        (FetchRefused("dns_failed", "no host"), "dns"),
        (FetchRefused("tls_error", "bad cert"), "tls"),
        (FetchRefused("connect_failed", "reset"), "connect"),
        (DeadlineExceeded(), "timeout"),
        (QualityBlocked("the error-severity check x failed"), "data_rule"),
        (LayoutError("a column moved"), "schema_drift"),
        (refresh_run.SchemaDrift("the publisher no longer serves m1"), "schema_drift"),
        (Dormant("8 weeks"), "dormant"),
        (KeyError("surprise"), "unknown"),
        (_chained(), "dns"),
    ],
)
def test_each_failure_has_one_kind(error: BaseException, kind: str) -> None:
    assert failure_kind(error) == kind


def test_the_repository_config_names_every_kind() -> None:
    cfg = load_config(ROOT / "config" / "refresh.yaml")
    assert set(cfg.kinds) == set(refresh_run.KINDS)
    assert cfg.disposition("data_rule") == "report"  # never retried blindly (ADR 0018, #243)


@pytest.mark.parametrize(
    "change",
    [
        {"kinds": {**CFG["kinds"], "unheard_of": "retry"}},
        {"kinds": {k: v for k, v in CFG["kinds"].items() if k != "tls"}},
        {"retry": {**CFG["retry"], "rounds": -1}},
        {"retry": {**CFG["retry"], "backoffs_s": [-5]}},
        {"park": {"after_s": 0, "max_after_s": 1}},
        {"surprise": True},
    ],
)
def test_the_config_is_strict(tmp_path: Path, change: dict[str, Any]) -> None:
    p = tmp_path / "refresh.yaml"
    p.write_text(yaml.safe_dump({**CFG, **change}))
    with pytest.raises(refresh_run.RefreshConfigError):
        load_config(p)


# deferred rounds ----------------------------------------------------------------------------------------------------


def test_a_transient_failure_is_retried_and_succeeds(cfg: refresh_run.Config) -> None:
    clock = Clock()
    o = attempts(cfg, clock).run(failing(FetchRefused("http_error", "busy", status=503)))
    assert (o.status, o.attempts, o.snapshot_id) == ("ok", 2, "snap-1")
    assert clock.slept == [10]


def test_retry_after_is_respected_when_longer_than_the_backoff(cfg: refresh_run.Config) -> None:
    clock = Clock()
    busy = FetchRefused("http_error", "busy", status=429, retry_after=75)
    o = attempts(cfg, clock).run(failing(busy, FetchRefused("timeout", "slow")))
    assert o.fresh and clock.slept == [75, 40]


def test_the_spread_is_fixed_by_the_source_and_differs_between_sources() -> None:
    a, b = refresh_run.spread_offset("cdc_a", 60), refresh_run.spread_offset("cdc_b", 60)
    assert a == refresh_run.spread_offset("cdc_a", 60) and a != b and 0 <= a < 60 and 0 <= b < 60


def test_still_failing_after_the_last_round_is_parked(cfg: refresh_run.Config) -> None:
    clock = Clock()
    down = [FetchRefused("http_error", "down", status=500) for _ in range(3)]
    o = attempts(cfg, clock).run(failing(*down))
    assert (o.status, o.kind, o.attempts) == ("parked", "server_error", 3)
    assert o.not_before == (NOW + timedelta(seconds=3600)).isoformat(timespec="seconds")


def test_a_long_retry_after_parks_at_once_and_sets_the_not_before(cfg: refresh_run.Config) -> None:
    clock = Clock()
    o = attempts(cfg, clock).run(failing(FetchRefused("http_error", "busy", status=429, retry_after=7200)))
    assert o.status == "parked" and clock.slept == []
    assert o.not_before == (NOW + timedelta(seconds=7200)).isoformat(timespec="seconds")


def test_no_round_starts_past_the_deadline(cfg: refresh_run.Config) -> None:
    clock = Clock()
    run = attempts(cfg, clock)
    run.started = -995.0  # the job began 995 s ago; a 10 s wait would end past the 1000 s deadline
    o = run.run(failing(FetchRefused("timeout", "slow")))
    assert o.status == "parked" and clock.slept == []


@pytest.mark.parametrize(
    "error",
    [QualityBlocked("the error-severity check interval_filled_where_percent failed"), LayoutError("moved")],
)
def test_a_data_rule_or_schema_failure_is_not_retried_blindly(
    cfg: refresh_run.Config, error: Exception
) -> None:
    clock = Clock()
    o = attempts(cfg, clock).run(failing(error))
    assert (o.status, o.attempts, o.not_before) == ("failed", 1, None) and clock.slept == []
    assert o.reason and "retried" in refresh_run.retry_note(o)


def test_a_block_parks_without_an_in_run_retry(cfg: refresh_run.Config) -> None:
    clock = Clock()
    o = attempts(cfg, clock).run(failing(FetchRefused("blocked", "refused", status=403)))
    assert (o.status, o.kind, o.attempts) == ("parked", "blocked", 1) and clock.slept == []


def test_a_reason_never_carries_a_key() -> None:
    e = FetchRefused("http_error", "failed at https://data.example/x.json?$$app_token=SECRET&year=2024")
    assert "SECRET" not in refresh_run.plain_reason(e) and "year=2024" in refresh_run.plain_reason(e)


# planning and the ledger --------------------------------------------------------------------------------------------


def _parked(source: str, not_before: datetime) -> Outcome:
    return Outcome(source, "parked", NOW.isoformat(), "rate_limited", "busy", 3, not_before.isoformat())


def test_a_parked_source_waits_for_its_not_before_then_is_retried_next_run() -> None:
    prev = {"a": _parked("a", NOW + timedelta(hours=2)), "b": _parked("b", NOW - timedelta(minutes=1))}
    full = refresh_run.plan(["a", "b", "c"], prev, NOW, parked_only=False)
    assert full.fetch == ["b", "c"] and [w.source for w in full.waiting] == ["a"]
    retry = refresh_run.plan(["a", "b", "c"], prev, NOW, parked_only=True)
    assert retry.fetch == ["b"]  # the retry schedule asks only the parked sources now due
    later = refresh_run.plan(["a", "b", "c"], prev, NOW + timedelta(hours=3), parked_only=True)
    assert later.fetch == ["a", "b"]


def test_a_damaged_previous_ledger_plans_every_source(tmp_path: Path) -> None:
    bad = tmp_path / "ledger.json"
    bad.write_text('{"sources": [{"source": "../x", "status": "parked"}]}')
    assert refresh_run.read_ledger(bad) == {}
    assert refresh_run.plan(["a"], refresh_run.read_ledger(bad), NOW, parked_only=False).fetch == ["a"]


def test_the_ledger_marks_lost_jobs_gate_holds_and_waiting_sources(cfg: refresh_run.Config) -> None:
    ok = Outcome("a", "ok", NOW.isoformat(), attempts=1, snapshot_id="s")
    held = Outcome("b", "ok", NOW.isoformat(), attempts=1, snapshot_id="s")
    waiting = [_parked("d", NOW + timedelta(hours=1))]
    rows = refresh_run.merge(
        ["a", "b", "c"], {"a": ok, "b": held}, waiting,
        {"a": {"passed": True}, "b": {"passed": False, "reason": "1 error-severity check(s) failed (x)"}},
        cfg, NOW, run_id="42",
    )  # fmt: skip
    by = {r.source: r for r in rows}
    assert by["a"].fresh and by["a"].run_id == "42"
    assert (by["b"].status, by["b"].kind) == ("failed", "gate_held") and "x" in str(by["b"].reason)
    assert (by["c"].status, by["c"].kind) == ("parked", "job_lost") and by["c"].not_before
    assert by["d"].status == "skipped" and by["d"].not_before == waiting[0].not_before
    text = refresh_run.summary(rows)
    assert text.index("`b`") < text.index("`c`") < text.index("`a`")
    body = refresh_run.issue_body(rows, "https://github.com/o/r/actions/runs/1")
    assert "`b`: gate_held" in body and "`c`: job_lost" in body and "`a`" not in body and "`d`" not in body
    assert "asked again by the first run after" in body


def test_carry_notes_say_last_good_and_why() -> None:
    assert refresh_run.carry_note("failed", "data_rule", "the check x failed", "2026-11-25") == (
        "last good from 2026-11-25, today's refresh failed: the check x failed"
    )
    assert "not refreshed in this run" in refresh_run.carry_note("unchanged", None, None, "2026-11-25")


# the command line ---------------------------------------------------------------------------------------------------


def _toy_registry(tmp_path: Path) -> Any:
    from health_data_registry.registry import load_registry
    from tests.test_publish import write_hub_registry

    root = write_hub_registry(tmp_path / "reg")
    (root / "config").mkdir()
    (root / "config" / "refresh.yaml").write_text(yaml.safe_dump(CFG))
    return load_registry(root)


def _run(argv: list[str], registry: Any) -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd")
    refresh_run.add_arguments(sub.add_parser("refresh-run"))
    return refresh_run.main(
        p.parse_args(["refresh-run", *argv]), registry=registry, lake=registry.root / "lake"
    )


def test_one_source_failing_still_leaves_the_others_to_publish(tmp_path: Path) -> None:
    """The merge: every planned source gets an end status; only the failed one is carried forward, and every public
    source the run didn't plan keeps its served copy unchanged."""
    reg = _toy_registry(tmp_path)
    outs = tmp_path / "outcome"
    outs.mkdir()
    (outs / "toy_cases.json").write_text(
        json.dumps(
            Outcome("toy_cases", "failed", NOW.isoformat(), "data_rule", "the check x failed", 1).to_json()
        )
    )
    prev = tmp_path / "prev.json"
    prev.write_text('{"sources": []}')
    gh = tmp_path / "gh_output"
    assert _run(["merge", "--planned", '["toy_cases"]', "--outcomes", str(outs), "--previous", str(prev),
                 "--out", str(tmp_path / "ledger.json"), "--carry", str(tmp_path / "carry.json"),
                 "--github-output", str(gh)], reg) == 0  # fmt: skip
    carry = json.loads((tmp_path / "carry.json").read_text())
    assert carry["toy_cases"]["kind"] == "data_rule"
    assert "fresh=[]" in gh.read_text() and "failures=1" in gh.read_text()


def test_the_source_command_retries_then_records_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import adapters, crawl

    reg = _toy_registry(tmp_path)
    calls: list[int] = []

    class Snap:
        snapshot_id, partial, quality = "20261202T061700Z-abc", False, None

    def refresh(ds: Any, lake: Path, get: Any, **kw: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise FetchRefused("http_error", "busy", status=503)
        return Snap()

    monkeypatch.setattr(crawl, "refresh_dataset", refresh)
    monkeypatch.setattr(
        adapters,
        "publisher_fields",
        lambda entry, get: {c.source_field for c in reg.get("toy_cases").contract.columns},
    )
    monkeypatch.setattr(refresh_run.time, "sleep", lambda s: None)
    out = tmp_path / "o" / "toy_cases.json"
    assert _run(["source", "toy_cases", "--out", str(out)], reg) == 0
    o = Outcome.from_json(json.loads(out.read_text()))
    assert (o.status, o.attempts, o.snapshot_id) == ("ok", 3, "20261202T061700Z-abc")  # 2 fetches + 1 check
    assert _run(["source", "toy_listed", "--out", str(out)], reg) == 1  # not a public source


def test_schema_drift_from_the_contract_check_fails_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import adapters, crawl

    reg = _toy_registry(tmp_path)

    class Snap:
        snapshot_id, partial, quality = "s", False, None

    monkeypatch.setattr(crawl, "refresh_dataset", lambda *a, **k: Snap())
    monkeypatch.setattr(adapters, "publisher_fields", lambda entry, get: set())
    out = tmp_path / "toy_cases.json"
    assert _run(["source", "toy_cases", "--out", str(out)], reg) == 1
    o = Outcome.from_json(json.loads(out.read_text()))
    assert (o.status, o.kind) == ("failed", "schema_drift") and "no longer serves" in str(o.reason)


def test_mark_plan_issue_and_record(tmp_path: Path) -> None:
    reg = _toy_registry(tmp_path)
    out = tmp_path / "toy_cases.json"
    out.write_text(json.dumps(Outcome("toy_cases", "ok", NOW.isoformat(), attempts=1).to_json()))
    assert _run(["mark", "--out", str(out), "--kind", "gate_held", "--reason", "held"], reg) == 0
    assert Outcome.from_json(json.loads(out.read_text())).status == "failed"
    ledger = tmp_path / "ledger.json"
    refresh_run.write_ledger(
        ledger, [_parked("toy_cases", datetime.now(UTC) + timedelta(days=1))], run_id="7"
    )
    gh = tmp_path / "gh"
    assert _run(["plan", "--previous", str(ledger), "--github-output", str(gh)], reg) == 0
    assert "sources=[]" in gh.read_text()  # parked, not yet due: not asked
    assert _run(["plan", "--previous", str(ledger), "--only", "nope"], reg) == 1
    assert _run(["issue", "--ledger", str(ledger), "--run-url", "https://x/1"], reg) == 0
    ops = tmp_path / "ops"
    assert _run(["record", "--ledger", str(ledger), "--ops", str(ops)], reg) == 0
    assert json.loads((ops / refresh_run.LEDGER_LOG).read_text().splitlines()[0])["source"] == "toy_cases"


def test_the_cli_registers_refresh_run(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["refresh-run", "--help"])
    assert "merge" in capsys.readouterr().out


# the workflow -------------------------------------------------------------------------------------------------------


def _workflow() -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "refresh.yml").read_text(encoding="utf-8"))


def test_each_source_runs_in_its_own_job_and_publish_takes_whatever_passed() -> None:
    jobs = _workflow()["jobs"]
    src = jobs["source"]
    assert src["strategy"]["fail-fast"] is False
    assert "environment" not in src and "secrets." not in json.dumps(src)  # no token beside third-party code
    pub = jobs["publish"]
    assert pub["environment"] == "hub-publish" and "!cancelled()" in pub["if"]
    assert "github.ref == 'refs/heads/main'" in pub["if"] and "!inputs.source" in pub["if"]
    steps = json.dumps(pub["steps"])
    assert (
        "--carry" in steps
        and "dbt build" not in steps
        and "uv run --no-sync --directory transform" not in steps
    )


def test_mutation_no_longer_gates_a_data_release() -> None:
    """The maintainer's decision of 2 Dec 2026: "Mutation shouldn't block pulling data"."""
    wf = _workflow()
    text = (ROOT / ".github" / "workflows" / "refresh.yml").read_text(encoding="utf-8")
    assert "mutation-gate" not in wf["jobs"] and "mutation_nightly" not in text
    assert all("mutation" not in str(j.get("needs", "")) for j in wf["jobs"].values())


def test_the_failure_issue_lists_each_failed_source() -> None:
    job = _workflow()["jobs"]["report-failure"]
    assert job["permissions"] == {"issues": "write"}
    assert "needs.publish.outputs.failures" in job["if"]
    assert "--body-file body.md" in job["steps"][-1]["run"]
