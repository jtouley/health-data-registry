"""The hosted MCP test's findings (scratchpad mcp-test-hosted, live and HAI reports), each from the exact call.

Synthetic data only: a toy hub release in a local directory stands in for hf://datasets/..., and live publishers
are fake getters.
"""

from __future__ import annotations

import io
import json
import logging
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from health_data_registry import calllog, deadline, hosted, hub, limits, paging, query, tools
from health_data_registry.fetch import FetchRefused
from health_data_registry.hosted import HostedConfig, RateLimiter, build_hosted, configure_logging
from health_data_registry.hub import Hub
from health_data_registry.publish import export_public
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from tests.conftest import RECORDS
from tests.test_hosted import Running, cfg
from tests.test_publish import RUN, make_lake, write_hub_registry

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def reg(tmp_path: Path) -> Registry:
    return load_registry(write_hub_registry(tmp_path / "reg"))


@pytest.fixture
def released(tmp_path: Path, reg: Registry) -> Path:
    lake = make_lake(tmp_path / "maint-lake", reg, tmp_path)
    out = tmp_path / "hub-release"
    export_public(reg, lake, str(out), run_date=RUN)
    return out


@pytest.fixture
def older(released: Path) -> Path:
    """The hosted report's F1: the release was built with an earlier contract (0.1.0 vs 0.1.2 on main), and it
    predates the release manifest's contract sha256, so no maintainer decision can apply to it."""
    rel = json.loads((released / "manifest.json").read_text())
    rel["sources"]["toy_cases"]["contract"] = {"id": "toy_cases", "version": "0.0.9", "status": "draft"}
    (released / "manifest.json").write_text(json.dumps(rel))
    return released


def _as(out: Any, fmt: str) -> Any:
    """A tool's answer as rendered text or JSON, whether it came back as a Result or already rendered."""
    return out.render(fmt) if isinstance(out, tools.Result) else out


def engine(reg: Registry, tmp_path: Path, hub_dir: Path | None, **kw: Any) -> Engine:
    h = Hub(url=str(hub_dir), cache=tmp_path / "cache") if hub_dir else None
    return Engine(registry=reg, lake=tmp_path / "no-lake", hub=h, cache=tmp_path / "cache", **kw)


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    stream = io.StringIO()
    configure_logging(stream)
    hub._OPS_SEEN.clear()
    yield stream
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved[0]:
        root.addHandler(h)
    root.setLevel(saved[1])
    hub._OPS_SEEN.clear()


# ------------------------------------------------------------------- F1: a release this server can't read


def test_publish_records_the_contract_sha256_so_a_decision_can_apply(released: Path, reg: Registry) -> None:
    rel = json.loads((released / "manifest.json").read_text())
    assert rel["sources"]["toy_cases"]["contract"]["sha256"] == reg.get("toy_cases").contract_sha256


def test_get_series_on_an_unreadable_release_is_a_refusal_not_an_empty_table(
    tmp_path: Path, reg: Registry, older: Path
) -> None:
    """get_series(condition="C. auris", ...) came back as an empty CSV header with the reason as a # note."""
    eng = engine(reg, tmp_path, older)
    out = tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"])
    text = _as(out, "csv")
    assert isinstance(text, str) and not text.startswith("location,")
    assert "No numbers were read" in text and "Next step:" in text and "can't be read on this server" in text
    assert "different condition labels" not in text  # no notes about rows that don't exist
    j = tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], source_id="toy_cases",
                         fmt="json")  # fmt: skip
    j = _as(j, "json")
    assert isinstance(j, dict) and j["refused"] == "contract_mismatch" and j["next_step"]
    aligned = tools.get_aligned_with_gbd(
        reg, eng, condition="legionellosis", locations=["Michigan"], fmt="json"
    )
    aligned = _as(aligned, "json")
    assert (
        isinstance(aligned, dict)
        and aligned["refused"]
        and "can't be read on this server" in aligned["message"]
    )


def test_discovery_tools_say_up_front_that_the_source_cant_be_read(
    tmp_path: Path, reg: Registry, older: Path
) -> None:
    """list_sources, suggest_datasets, describe_dataset and list_caveats steered the clinician into the refusal."""
    eng = engine(reg, tmp_path, older)
    listed = tools.list_sources(reg, eng)
    assert isinstance(listed, str)
    first_note = listed.split("\n# ", 1)[1]
    assert first_note.startswith("toy_cases: ") and "can't be read on this server right now" in first_note
    assert "earlier version" in first_note
    described = tools.describe_dataset(reg, "toy_cases", eng)
    assert isinstance(described, str) and "can't be read on this server right now" in described.split("\n")[0]
    info = tools.describe_dataset(reg, "toy_cases", eng, fmt="json")
    assert isinstance(info, dict) and "earlier version" in info["readable_here"]
    suggested = tools.suggest_datasets(reg, "legionellosis in Michigan", engine=eng, fmt="json")
    assert isinstance(suggested, dict)
    row = next(r for r in suggested["rows"] if r[0] == "toy_cases")
    assert row[1] == "no" and "can't be read on this server right now" in row[2].split(";")[0]
    caveats = tools.list_caveats(reg, source_id="toy_cases", engine=eng, fmt="json")
    assert isinstance(caveats, dict) and caveats["rows"][0][1] == "can't be read here"
    # get_provenance: still refused, but the clinician gets the publisher's page and the citation.
    prov = tools.get_provenance(reg, eng, source_id="toy_cases")
    assert isinstance(prov, str) and "Cite as:" in prov and "earlier version" in prov
    assert not list((tmp_path / "cache").rglob("*.parquet"))  # describing never downloaded the data


def test_a_readable_release_is_described_before_anything_was_read(
    tmp_path: Path, reg: Registry, released: Path
) -> None:
    """HAI F7: before the first get_series, list_sources said 'not fetched yet' and describe_dataset had no values."""
    eng = engine(reg, tmp_path, released)
    listed = tools.list_sources(reg, eng, fmt="json")
    assert isinstance(listed, dict)
    row = dict(zip(listed["columns"], next(r for r in listed["rows"] if r[0] == "toy_cases"), strict=True))
    assert row["last_fetched"] != "not fetched yet" and row["retrieved_at"] != "not fetched yet"
    assert row["data_from"].startswith(f"the open data hub, release release-{RUN}")
    assert "toy_cases" not in eng.manifests  # listing downloaded nothing
    info = tools.describe_dataset(reg, "toy_cases", eng, fmt="json")
    assert isinstance(info, dict) and info["readable_here"] is None
    assert any(v["from"] == "the loaded copy of the data" for v in info["dimension_values"].values())


def test_the_operator_log_names_the_dataset_and_reason_and_healthz_lists_it(
    tmp_path: Path, reg: Registry, older: Path, log_stream: io.StringIO
) -> None:
    eng = engine(reg, tmp_path, older)
    app, state = build_hosted(cfg(tmp_path), reg, eng)
    state.warm_up()
    logged = log_stream.getvalue()
    assert re.search(
        r"event=contract_mismatch dataset=toy_cases installed_contract=0\.1\.0 release=release-\S+ "
        r"release_contract=0\.0\.9 release_contract_sha256=not-recorded",
        logged,
    ), logged
    assert "details withheld" not in logged
    tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"])
    assert log_stream.getvalue().count("event=contract_mismatch") == 1  # once per process, not per question
    with Running(app) as srv:
        health = httpx2.get(srv.url + "/healthz")
    assert health.status_code == 200  # everything else is still served: not a failed health check
    assert health.json()["datasets_not_served"] == {"toy_cases": "contract_mismatch"}
    assert health.json()["status"] == "degraded"


def test_an_ops_record_carrying_anything_but_plain_tokens_is_redacted(log_stream: io.StringIO) -> None:
    ops = logging.getLogger(hub.OPS_LOGGER)
    ops.warning("event=%s dataset=%s", "x", "is C. auris rising in my clinic?")
    ops.warning("event=%s question %s", "x", "y")  # text outside the key=value form
    logged = log_stream.getvalue()
    assert "rising" not in logged and "question y" not in logged and logged.count("details withheld") == 2


# --------------------------------------------------------------------------------------- F7 and §4: limits


def test_sessionless_calls_share_a_bucket_sized_for_everyone_and_are_told_so() -> None:
    now = [0.0]
    rl = RateLimiter(per_session=2, overall=100, clock=lambda: now[0], sessionless=5)
    assert all(rl.check(None) is None for _ in range(5))
    which, wait = rl.check(None) or ("", 0.0)
    assert which == "sessionless"
    said = hosted.rate_limited_message(which, wait)
    assert "this conversation" not in said and "everyone using it" in said
    assert rl.check("a") is None  # a conversation with its own session id is not held up by them
    assert HostedConfig().rate_sessionless == limits.RATE_SESSIONLESS.default


def test_wait_about_one_second_is_singular() -> None:
    assert "Wait about 1 second and" in hosted.rate_limited_message("session", 0.4)


def test_every_limit_is_in_the_hosting_docs_with_its_default() -> None:
    """The request body was 1 MiB in code and 4 MiB in docs/dev/hosting.md's table."""
    doc = (REPO / "docs" / "dev" / "hosting.md").read_text(encoding="utf-8")
    for lim in limits.ALL:
        shown = limits.size_words(lim.default) if lim.unit == "bytes" else f"{lim.default:,g}"
        row = next(
            (line for line in doc.splitlines() if f"`{lim.env}`" in line and line.startswith("|")), None
        )
        assert row is not None, f"{lim.env} is missing from the limits table"
        assert f"`{lim.env}` ({shown}" in row, f"{lim.env}: the table doesn't say {shown}"
    assert "| Request body | 4 MiB" not in doc and "(the SDK's default)" not in doc


def test_the_request_cap_is_config_and_its_message_says_the_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_MAX_REQUEST_BYTES", str(2 * 1024 * 1024))
    assert HostedConfig().max_request_bytes == 2 * 1024 * 1024
    assert "over 2 MiB" in hosted.too_large_request(2 * 1024 * 1024)
    monkeypatch.setenv("HDR_MAX_REQUEST_BYTES", "10")
    with pytest.raises(ValueError, match="HDR_MAX_REQUEST_BYTES must be a whole number of at least 65,536"):
        HostedConfig()


# -------------------------------------------------------------------------------- F6: query_sql's cap


def test_query_sql_says_the_true_total_when_it_caps(
    tmp_path: Path, reg: Registry, released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """query_sql("SELECT * FROM census_county_pop") said 'The full answer has 5,000 rows'; the table has 19,170."""
    monkeypatch.setattr(query, "MAX_ROWS", 2)
    eng = engine(reg, tmp_path, released)
    raw = eng.query_sql("SELECT * FROM toy_cases")
    assert raw["truncated"] is True and len(raw["rows"]) == 2 and raw["matched_rows"] == len(RECORDS)
    out = tools.query_sql(eng, "SELECT * FROM toy_cases", fmt="json")
    assert isinstance(out, dict)
    note = next(n for n in out["notes"] if n.startswith("Only the first"))
    assert f"of the {len(RECORDS)} the query matches" in note and "OFFSET" in note and "WHERE" in note
    own = eng.query_sql("SELECT * FROM toy_cases LIMIT 3")  # the user's own LIMIT counts
    assert own["matched_rows"] == 3
    whole = eng.query_sql("SELECT count(*) AS n FROM toy_cases")
    assert whole["truncated"] is False and whole["matched_rows"] == 1


def test_a_capped_answer_never_calls_its_cap_the_full_answer() -> None:
    head = paging.header(1, 5, 1, 1087, 5000, 19_170)
    assert "The full answer has" not in head and "capped at 5,000 rows; the question matches 19,170" in head
    assert paging.header(2, 3, 1001, 2000, 2500).endswith("The full answer has 2,500 rows.")


# --------------------------------------------------------------------------------- F4: live reads


def _live_reg(tmp_path: Path) -> Registry:
    """The toy registry with a second live source on the same publisher host (as the Detroit dashboards are)."""
    root = write_hub_registry(tmp_path / "reg")
    for d, ext in (("catalog", ".yaml"), ("contracts", ".odcs.yaml"), ("semantic", ".yaml")):
        src = (root / d / f"toy_listed{ext}").read_text()
        (root / d / f"toy_listed2{ext}").write_text(src.replace("toy_listed", "toy_listed2"))
    return load_registry(root)


def test_a_failed_live_read_says_what_happened_and_is_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live F4: 'opened but sent no data' was reported as 'could not be reached', and retried on every question."""
    monkeypatch.setenv("HDR_CRAWL_LOCKS", str(tmp_path / "locks"))
    reg = _live_reg(tmp_path)
    calls: list[str] = []

    def no_data(url: str) -> Any:
        calls.append(url)
        raise FetchRefused("no_data", "The dashboard at example.org opened but sent no data for this view.")

    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=no_data, live_failure_s=0.3)
    with pytest.raises(QueryRefused) as first:
        eng.manifest("toy_listed")
    assert first.value.code == "publisher_sent_nothing" and "opened but sent no data" in str(first.value)
    assert (
        "Try again in a few minutes" not in str(first.value)
        and "publisher's own page" in first.value.next_step
    )
    n = len(calls)
    started = time.monotonic()
    with pytest.raises(QueryRefused) as again:
        eng.manifest("toy_listed")
    assert again.value.code == "publisher_sent_nothing" and " ago; " in str(again.value)
    assert len(calls) == n and time.monotonic() - started < 0.2  # answered from memory, at once
    time.sleep(0.35)
    with pytest.raises(QueryRefused):
        eng.manifest("toy_listed")
    assert len(calls) > n  # asked again once the configured time is over


def test_a_slow_live_source_is_bounded_and_does_not_sink_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted F4: one slow live source held get_series for 134-201 s and sank the whole answer at the deadline."""
    monkeypatch.setenv("HDR_CRAWL_LOCKS", str(tmp_path / "locks"))
    reg = _live_reg(tmp_path)

    def slow(url: str) -> Any:
        time.sleep(deadline.cap(30))  # a getter that honours the deadline, as crawl's does
        raise deadline.DeadlineExceeded()

    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=slow, live_read_s=0.3)
    started = time.monotonic()
    with deadline.call_deadline(20):
        failed = eng.prefetch_live([reg.get("toy_listed"), reg.get("toy_listed2")])
    took = time.monotonic() - started
    assert {k: getattr(v, "code", None) for k, v in failed.items()} == {
        "toy_listed": "publisher_too_slow",
        "toy_listed2": "publisher_too_slow",
    }
    assert took < 5  # each bounded at 0.3 s (one host: one after the other), never the 20 s deadline
    started = time.monotonic()
    with deadline.call_deadline(20):
        out = tools.get_series(reg, eng, condition="legionellosis", fmt="json")
    out = _as(out, "json")
    assert isinstance(out, dict) and out["refused"] and "didn't answer within" in out["message"]
    assert time.monotonic() - started < 2  # the failures are remembered: no second wait


def test_live_reads_of_one_host_take_turns_across_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live report: per-host pace wasn't shared between processes. A held host lock (another process's crawl)
    makes the live read wait, then refuse in plain words, instead of reading beside it."""
    from health_data_registry.access import HostLock

    monkeypatch.setenv("HDR_CRAWL_LOCKS", str(tmp_path / "locks"))
    reg = _live_reg(tmp_path)
    eng = engine(reg, tmp_path, None, fetch_at_run_time=True, getter=lambda url: pytest.fail("read beside a lock"),
                 live_read_s=0.3)  # fmt: skip
    started = time.monotonic()
    with (
        HostLock(reg.get("toy_listed").entry.source.host),
        deadline.call_deadline(1.0),
        pytest.raises(QueryRefused) as e,
    ):
        eng.manifest("toy_listed")
    assert e.value.code == "publisher_busy" and "Another read" in str(e.value)
    assert time.monotonic() - started < 1.0  # it stopped waiting while a whole read still fitted the deadline


# ---------------------------------------------------------------- the call log: provenance for the operators


ASKED = "zz-clinic-question-0xFEED"  # stands in for a clinician's words


def _records(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        start = line.find('{"time"')
        if start >= 0:
            out.append(json.loads(line[start:]))
    return out


def test_every_hosted_call_logs_its_provenance_and_nothing_of_the_question(
    tmp_path: Path, reg: Registry, released: Path, log_stream: io.StringIO
) -> None:
    eng = engine(reg, tmp_path, released)
    _, state = build_hosted(cfg(tmp_path), reg, eng)
    guard = state.guard
    guard("get_series", lambda: tools.get_series(reg, eng, condition="legionellosis", locations=[ASKED, "Ohio"]),
          "csv")  # fmt: skip
    guard("get_series", lambda: tools.get_series(reg, eng, condition=ASKED), "csv")
    guard("query_sql", lambda: tools.query_sql(eng, f"SELECT '{ASKED}' AS q FROM toy_cases"), "csv")
    logged = log_stream.getvalue()
    assert ASKED not in logged and "Ohio" not in logged and "legionellosis" not in logged
    first, declined, third = _records(logged)
    assert list(first) == list(calllog.FIELDS) and first["tool"] == "get_series"
    m = eng.manifests["toy_cases"]
    assert first["datasets"] == [
        {
            "dataset": "toy_cases",
            "origin": "hub",
            "hub_release": f"release-{RUN}",
            "release_id": m.release_id,
            "snapshot_id": m.snapshot_id,
            "raw_sha256": list(m.raw_sha256),
            "contract_version": m.contract_version,
            "contract_sha256": m.contract_sha256 or calllog.NOT_RECORDED,
        }
    ]
    assert first["outcome"] in ("answered", "declined") and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", first["time"]
    )
    assert (
        declined["outcome"] == "declined" and declined["datasets"] == []
    )  # an unknown condition reads nothing
    assert third["tool"] == "query_sql" and [d["dataset"] for d in third["datasets"]] == ["toy_cases"]


def test_no_request_content_can_reach_the_call_log(log_stream: io.StringIO) -> None:
    """Even a record built wrong upstream: a value that isn't a plain identifier is never written."""

    class M:
        dataset = "toy_cases"
        origin = "hub"
        release_ref = f"is {ASKED} rising?"
        release_id = None
        snapshot_id = "s1"
        raw_sha256 = ["a" * 64, f"{ASKED} in my clinic"]
        contract_version = "0.1.0"
        contract_sha256 = None

    rec = calllog.build(f"get series {ASKED}", "answered", [M()])
    assert ASKED not in json.dumps(rec) and rec["tool"] == "other"
    assert rec["datasets"][0]["hub_release"] == calllog.NOT_RECORDED and rec["datasets"][0]["raw_sha256"] == [
        "a" * 64
    ]
    calllog.write(rec)
    calllog.write({**rec, "question": ASKED})  # not the declared fields: never written
    logging.getLogger(calllog.CALL_LOGGER).warning("%s", json.dumps({**rec, "tool": ASKED + " x"}))
    logging.getLogger(calllog.CALL_LOGGER).warning("asked about %s", ASKED)
    logged = log_stream.getvalue()
    assert ASKED not in logged and len(_records(logged)) == 1


def test_the_stdio_call_log_is_off_by_default_and_goes_to_its_sink(
    tmp_path: Path, reg: Registry, released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from health_data_registry.server import build_server

    eng = engine(reg, tmp_path, released)
    server = build_server(reg, eng)
    monkeypatch.delenv(calllog.SINK_ENV, raising=False)
    asyncio.run(server.call_tool("get_series", {"condition": "legionellosis", "locations": [ASKED]}))
    sink = tmp_path / "calls.log"
    assert not sink.exists()
    monkeypatch.setenv(calllog.SINK_ENV, str(sink))
    monkeypatch.setattr(calllog, "_SINK", None)
    try:
        asyncio.run(server.call_tool("get_series", {"condition": "legionellosis", "locations": [ASKED]}))
    finally:
        if calllog._SINK is not None:
            calllog.log.removeHandler(calllog._SINK)
            calllog._SINK.close()
    text = sink.read_text()
    assert ASKED not in text and "legionellosis" not in text
    (rec,) = _records(text)
    assert rec["tool"] == "get_series" and rec["datasets"][0]["dataset"] == "toy_cases"
