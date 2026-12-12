"""The hosted server's parts one at a time: middleware, rate limits, privacy filter, guard and counters.

The round trip in test_hosted.py shows they work together; these pin each rule down exactly, so a change to one of
them (a limit off by one, a header dropped, a log line that leaks) fails a test.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, get_args

import pytest

from health_data_registry import hosted, limits, private, sql_guard
from health_data_registry.deadline import DeadlineExceeded
from health_data_registry.hosted import (
    ANONYMOUS,
    BUSY,
    MCP_PATH,
    SESSION_HEADER,
    CallGuard,
    HostedConfig,
    HostedMiddleware,
    Metrics,
    PrivacyFilter,
    RateLimiter,
)
from health_data_registry.tools import Fmt

Scope = dict[str, Any]


def cfg(tmp_path: Path, **kw: Any) -> HostedConfig:
    base: dict[str, Any] = {"hub_url": "unused", "cache": tmp_path / "cache", "tool_timeout_s": 5.0,
                            "max_result_chars": 140_000, "rate_per_session": 30,
                            "rate_global": 300}  # fmt: skip
    return HostedConfig(**{**base, **kw})


# ------------------------------------------------------------------------------------------ the middleware


class Inner:
    """A stand-in for the MCP app: records what reached it and answers 200 (or `status`)."""

    def __init__(self, status: int = 200, headers: list[tuple[bytes, bytes]] | None = None) -> None:
        self.calls: list[tuple[Scope, list[dict[str, Any]]]] = []
        self.status, self.headers = status, headers or []

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        got = [await receive(), await receive()]
        self.calls.append((scope, got))
        await send({"type": "http.response.start", "status": self.status, "headers": list(self.headers)})
        await send({"type": "http.response.body", "body": b"{}"})


def issued(name: str) -> str:
    """A session id this server would have issued (a 32-hex nonce and its signature), named for the test."""
    import hashlib

    nonce = hashlib.sha256(name.encode()).hexdigest()[:32]
    return f"{nonce}.{hosted.sign('session', nonce)}"


def scope(
    method: str = "POST", path: str = MCP_PATH, session: str | None = None, kind: str = "http"
) -> Scope:
    headers = [(b"content-type", b"application/json")]
    if session is not None:
        headers.append((SESSION_HEADER.encode(), session.encode("latin-1")))
    return {"type": kind, "path": path, "method": method, "headers": headers}


def call(mw: HostedMiddleware, sc: Scope, *bodies: bytes, disconnect: bool = False) -> list[dict[str, Any]]:
    """Run one request through the middleware: the body in `bodies` chunks, then the next receive()."""
    queue: list[dict[str, Any]] = [
        {"type": "http.request", "body": b, "more_body": i < len(bodies) - 1} for i, b in enumerate(bodies)
    ]
    if disconnect:
        queue.insert(1, {"type": "http.disconnect"})
    after = {"type": "http.disconnect", "after": True}
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return queue.pop(0) if queue else after

    async def send(m: dict[str, Any]) -> None:
        sent.append(m)

    asyncio.run(mw(sc, receive, send))
    return sent


def mw_with(inner: Inner, per_session: float = 30, overall: float = 300) -> tuple[HostedMiddleware, Metrics]:
    m = Metrics(frozenset({"get_series", "query_sql"}))
    return HostedMiddleware(inner, RateLimiter(per_session, overall), m, {"get_series", "query_sql"}), m


def tool_call(name: Any = "get_series", rid: Any = 7) -> bytes:
    return json.dumps(
        {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name}}
    ).encode()


def headers_of(sent: list[dict[str, Any]]) -> dict[bytes, bytes]:
    return dict(sent[0]["headers"])


def test_other_paths_methods_and_scopes_pass_straight_through() -> None:
    for sc in (scope("GET"), scope(path="/healthz"), scope(path="/mcpx"), scope(kind="websocket"),
               scope("DELETE")):  # fmt: skip
        inner = Inner()
        mw, metrics = mw_with(inner, per_session=1, overall=1)
        for _ in range(3):  # never rate limited: only tool calls on POST /mcp count
            sent = call(mw, sc, b"x")
            assert sent[0]["status"] == 200 and SESSION_HEADER.encode() not in headers_of(sent)
        assert inner.calls[0][1][0] == {"type": "http.request", "body": b"x", "more_body": False}
        assert not metrics.counts


def test_a_trailing_slash_is_the_same_endpoint_and_the_body_is_replayed_once() -> None:
    inner = Inner()
    mw, _ = mw_with(inner)
    body = tool_call()
    sent = call(mw, scope(path=MCP_PATH + "/"), body[:10], body[10:])
    assert sent[0]["status"] == 200
    ((_, got),) = inner.calls
    assert got[0] == {"type": "http.request", "body": body, "more_body": False}  # whole body, in one piece
    assert got[1] == {"type": "http.disconnect", "after": True}  # then the real receive()


def test_a_disconnect_mid_body_stops_reading() -> None:
    inner = Inner()
    mw, _ = mw_with(inner)
    call(mw, scope(), b'{"a":', b"1}", disconnect=True)
    ((_, got),) = inner.calls
    assert got[0]["body"] == b'{"a":'  # only what arrived before the disconnect
    assert got[1] == {"type": "http.request", "body": b"1}", "more_body": False}


def test_tool_calls_are_rate_limited_with_429_retry_after_and_a_counter() -> None:
    inner = Inner()
    mw, metrics = mw_with(inner, per_session=2, overall=300)
    ok = [call(mw, scope(session=issued("abc")), tool_call()) for _ in range(2)]
    assert all(s[0]["status"] == 200 for s in ok)
    sent = call(mw, scope(session=issued("abc")), tool_call("query_sql", "r-9"))
    assert sent[0]["status"] == 429
    head = headers_of(sent)
    assert head[b"retry-after"] == b"30"  # 2 a minute: one token back in 30 s
    body = json.loads(sent[1]["body"])
    assert body == {"jsonrpc": "2.0", "id": "r-9", "error": {"code": -32000, "message": hosted.rate_limited_message("session", 30.0)}}  # fmt: skip
    assert len(inner.calls) == 2
    assert dict(metrics.counts) == {("query_sql", "refused:rate_limited", "<1s"): 1}
    other = call(mw, scope(session=issued("xyz")), tool_call("not-a-tool", [1]))  # another conversation runs
    assert other[0]["status"] == 200
    call(mw, scope(session=issued("xyz")), tool_call("not-a-tool", [1]))
    late = call(mw, scope(session=issued("xyz")), tool_call({"x": 1}, {"bad": "id"}))
    assert late[0]["status"] == 429 and json.loads(late[1]["body"])["id"] is None
    assert metrics.counts[("other", "refused:rate_limited", "<1s")] == 1


def test_the_overall_limit_covers_calls_without_a_session() -> None:
    mw, metrics = mw_with(Inner(), per_session=100, overall=1)
    assert call(mw, scope(), tool_call())[0]["status"] == 200
    sent = call(mw, scope(), json.dumps({"method": "tools/call", "id": 3, "params": "junk"}).encode())
    assert sent[0]["status"] == 429 and headers_of(sent)[b"retry-after"] == b"60"
    assert "everyone using the hosted server" in json.loads(sent[1]["body"])["error"]["message"]
    assert dict(metrics.counts) == {("other", "refused:rate_limited", "<1s"): 1}
    # Not a tool call (a list, a bad body, another method): never counted against the limit.
    for body in (b"[1, 2]", b"{not json", json.dumps({"method": "tools/list"}).encode()):
        assert call(mw, scope(), body)[0]["status"] == 200


def test_initialize_without_a_session_gets_a_fresh_opaque_id() -> None:
    mw, _ = mw_with(Inner())
    init = json.dumps({"method": "initialize", "id": 1}).encode()
    first = headers_of(call(mw, scope(), init))[SESSION_HEADER.encode()]
    second = headers_of(call(mw, scope(), init))[SESSION_HEADER.encode()]
    nonce, _, sig = first.partition(b".")
    assert len(nonce) == 32 and len(sig) == 32 and first != second
    assert all(c in b"0123456789abcdef." for c in first)
    assert hosted._session_id(scope(session=first.decode())) == nonce.decode()  # one this server recognises
    # A client that already has one keeps it; a failed initialize gets none; a header the app set is kept.
    assert SESSION_HEADER.encode() not in headers_of(call(mw, scope(session=issued("mine")), init))
    failing, _ = mw_with(Inner(status=400))
    assert SESSION_HEADER.encode() not in headers_of(call(failing, scope(), init))
    own, _ = mw_with(Inner(headers=[(b"Mcp-Session-Id", b"from-app")]))
    head = call(own, scope(), init)[0]["headers"]
    assert head == [(b"Mcp-Session-Id", b"from-app")]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(issued("abc"), issued("abc")[:32]), ("abc", None), ("x" * 128, None), ("", None), ("caf\xe9", None),
     ("a\tb", None), (issued("abc")[:-1] + ("1" if issued("abc").endswith("0") else "0"), None),
     (issued("abc")[:32], None),
     ("0" * 32 + "." + issued("abc")[33:], None), (issued("abc") + "0", None)],
    # Fixed ids: the signed values change with each process's signing key, and pytest-xdist needs every worker to
    # collect the same test names.
    ids=["signed", "unsigned", "too-long", "empty", "non-ascii", "tab", "bad-signature", "nonce-only",
         "zero-nonce", "trailing-digit"],
)  # fmt: skip
def test_only_session_ids_this_server_signed_count(value: str, expected: str | None) -> None:
    assert hosted._session_id(scope(session=value)) == expected
    assert hosted._session_id({"type": "http"}) is None
    assert hosted._session_id(scope()) is None


# ------------------------------------------------------------------------------------------ rate limiter


def test_token_buckets_refill_at_the_rate_and_cap_at_the_burst() -> None:
    now = [0.0]
    rl = RateLimiter(per_session=6, overall=1000, clock=lambda: now[0])
    for _ in range(6):
        assert rl.check("s") is None
    assert rl.check("s") == ("session", pytest.approx(10.0))  # 6 a minute: one every 10 s
    now[0] = 5.0
    assert rl.check("s") == ("session", pytest.approx(5.0))
    now[0] = 10.0
    assert rl.check("s") is None
    now[0] = 10_000.0  # a long pause refills only up to the burst
    assert all(rl.check("s") is None for _ in range(6)) and rl.check("s") is not None
    assert rl.check(None) is None  # no session: the one shared bucket, at the per-session rate unless told
    assert all(rl.check(None) is None for _ in range(5)) and (rl.check(None) or ("",))[0] == "sessionless"


def test_calls_without_a_session_have_their_own_rate() -> None:
    now = [0.0]
    rl = RateLimiter(per_session=2, overall=1000, clock=lambda: now[0], sessionless=4)
    assert all(rl.check(None) is None for _ in range(4))
    assert rl.check(None) == ("sessionless", pytest.approx(15.0))  # 4 a minute: one every 15 s
    assert rl.check("a") is None and rl.check("a") is None  # a session's own bucket is untouched by them
    assert rl.check("a") == ("session", pytest.approx(30.0))
    now[0] = 15.0
    assert rl.check(None) is None and rl.check(None) is not None


def test_rate_limit_buckets_stay_bounded() -> None:
    rl = RateLimiter(per_session=5, overall=1000, clock=lambda: 0.0, max_keys=4)
    rl.check(None)  # the sessionless bucket, oldest of all
    for s in "abcde":
        rl.check(s)
    assert list(rl._buckets) == ["*", ANONYMOUS, "s:d", "s:e"]  # least recently used sessions dropped first


def test_the_shared_buckets_are_never_trimmed() -> None:
    """Dropping the overall or sessionless bucket would hand every caller a fresh burst: they always stay."""
    rl = RateLimiter(per_session=5, overall=1000, clock=lambda: 0.0, sessionless=1, max_keys=3)
    assert rl.check(None) is None
    for s in range(50):
        assert rl.check(f"id{s}") is None
        assert len(rl._buckets) <= 3 and set(rl._buckets) >= {"*", ANONYMOUS}
    assert rl.check(None) == ("sessionless", pytest.approx(60.0))  # its spent token was kept


def test_the_new_limits_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HDR_RATE_SESSIONLESS", raising=False)
    monkeypatch.delenv("HDR_RATE_KEYS", raising=False)
    config = limits.rate_limits()
    assert (HostedConfig().rate_sessionless, HostedConfig().rate_keys) == (
        config.sessionless,
        config.max_keys,
    )
    monkeypatch.setenv("HDR_RATE_SESSIONLESS", "12.5")
    monkeypatch.setenv("HDR_RATE_KEYS", str(config.min_keys))
    assert (HostedConfig().rate_sessionless, HostedConfig().rate_keys) == (12.5, config.min_keys)
    below = str(config.min_keys - 1)
    for name, raw in (("HDR_RATE_SESSIONLESS", "0"), ("HDR_RATE_KEYS", below), ("HDR_RATE_KEYS", "many")):
        monkeypatch.setenv(name, raw)
        with pytest.raises(ValueError, match=f"^{name} must be"):
            HostedConfig()
        monkeypatch.delenv(name)


@pytest.mark.parametrize(
    ("env", "names"),
    [
        ({"HDR_RATE_SESSIONLESS": "300"}, "HDR_RATE_SESSIONLESS"),
        ({"HDR_RATE_SESSIONLESS": "10", "HDR_RATE_GLOBAL": "5"}, "HDR_RATE_SESSIONLESS"),
        ({"HDR_RATE_PER_SESSION": "300"}, "HDR_RATE_PER_SESSION"),
    ],
)
def test_one_callers_rate_must_stay_below_the_overall_one(
    env: dict[str, str], names: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """sharp-edges: sessionless calls (or one conversation) at the overall rate could use it all up."""
    monkeypatch.delenv("HDR_PAGE_CHARS", raising=False)
    for k in ("HDR_RATE_SESSIONLESS", "HDR_RATE_PER_SESSION", "HDR_RATE_GLOBAL"):
        monkeypatch.delenv(k, raising=False)
    hosted.check_limits(HostedConfig(cache=tmp_path))  # the defaults pass
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValueError, match=f"^{names} .* is not below HDR_RATE_GLOBAL"):
        hosted.check_limits(HostedConfig(cache=tmp_path))


@pytest.mark.parametrize(
    "rates", [(0, 10, None), (5, 0, None), (5, 10, 0), (5, 10, math.inf), (5, math.nan, 1)]
)
def test_a_rate_that_is_not_positive_is_refused(rates: tuple[float, float, float | None]) -> None:
    per_session, overall, sessionless = rates
    with pytest.raises(ValueError, match="positive number"):
        RateLimiter(per_session, overall, sessionless=sessionless)


@pytest.mark.parametrize("keys", [0, 1, 2])
def test_too_few_keys_is_refused(keys: int) -> None:
    with pytest.raises(ValueError, match="at least 3"):
        RateLimiter(per_session=5, overall=10, max_keys=keys)


def test_limit_words() -> None:
    assert hosted.rate_limited_message("session", 0.2) == (
        "Too many questions from this conversation in the last minute, so this one wasn't run. Wait about 1 "
        "seconds and ask again; nothing was lost."
    )
    assert "from everyone using the hosted server right now" in hosted.rate_limited_message("overall", 12.6)
    sessionless = hosted.rate_limited_message("sessionless", 3)
    assert "this conversation" not in sessionless and "without a conversation id" in sessionless
    assert "Wait about 13 seconds" in hosted.rate_limited_message("overall", 12.6)
    assert hosted.too_large_message(150_000, 140_000) == (
        "One row of this answer is too long to send in a reply (about 150,000 characters; the limit is 140,000), "
        "so nothing was sent. Ask again for fewer columns or one measure, or use describe_dataset to see which "
        "columns hold long text."
    )


@pytest.mark.parametrize(
    ("seconds", "bucket"),
    [(0.0, "<1s"), (0.99, "<1s"), (1.0, "1-5s"), (4.99, "1-5s"), (5.0, "5-30s"), (30.0, "30-120s"),
     (119.9, "30-120s"), (120.0, ">120s")],
)  # fmt: skip
def test_latency_buckets(seconds: float, bucket: str) -> None:
    assert hosted.latency_bucket(seconds) == bucket


# ------------------------------------------------------------------------------------------ privacy filter


def record(name: str, level: int, msg: str, exc: BaseException | None = None) -> logging.LogRecord:
    exc_info = (type(exc), exc, None) if exc else None
    return logging.LogRecord(name, level, "f.py", 1, msg, ("arg",), exc_info)


def test_privacy_filter_keeps_only_logger_level_and_exception_type() -> None:
    f = PrivacyFilter()
    counters = record(hosted.METRICS_LOGGER, logging.INFO, "tool calls: %s")
    assert f.filter(counters) is True and counters.msg == "tool calls: %s" and counters.args == ("arg",)
    assert f.filter(record("mcp", logging.INFO, "question %s")) is False
    assert f.filter(record("mcp", logging.DEBUG, "question %s")) is False
    warn = record("uvicorn.error", logging.WARNING, "secret %s")
    warn.exc_text, warn.stack_info = "secret trace", "secret stack"
    assert f.filter(warn) is True
    assert (
        warn.getMessage()
        == "uvicorn.error: warning - details withheld so no question or argument is ever logged"
    )
    assert (warn.args, warn.exc_info, warn.exc_text, warn.stack_info) == (None, None, None, None)
    err = record("mcp", logging.ERROR, "bad %s", ValueError("secret input"))
    assert f.filter(err) is True
    assert (
        err.getMessage()
        == "mcp: error (ValueError) - details withheld so no question or argument is ever logged"
    )
    assert "secret" not in err.getMessage()


def test_configure_logging_routes_everything_through_the_filter() -> None:
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    libs = {
        n: (list(logging.getLogger(n).handlers), logging.getLogger(n).propagate)
        for n in ("mcp", "uvicorn", "httpx2", "httpcore2")
    }
    access = logging.getLogger("uvicorn.access").disabled
    try:
        logging.getLogger("mcp").addHandler(logging.NullHandler())
        logging.getLogger("uvicorn").propagate = False
        logging.getLogger("httpx2").addHandler(logging.NullHandler())  # the client the lock installs
        logging.getLogger("httpcore2").propagate = False
        buf = io.StringIO()
        handler = hosted.configure_logging(buf)
        assert root.handlers == [handler] and root.level == logging.INFO
        assert any(isinstance(f, PrivacyFilter) for f in handler.filters)
        assert isinstance(handler.formatter, hosted.HourFormatter)  # every line timed to the hour
        assert logging.getLogger("mcp").handlers == [] and logging.getLogger("uvicorn").propagate is True
        assert logging.getLogger("httpx2").handlers == [] and logging.getLogger("httpcore2").propagate is True
        assert logging.getLogger("uvicorn.access").disabled is True
        logging.getLogger("mcp").warning("leak %s", "zz-secret")
        logging.getLogger(hosted.METRICS_LOGGER).info("counts %s", "{}")
        out = buf.getvalue()
        assert "zz-secret" not in out and "mcp: warning - details withheld" in out and "counts {}" in out
        assert " WARNING " in out and " INFO " in out
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved[0]:
            root.addHandler(h)
        root.setLevel(saved[1])
        for n, (hs, prop) in libs.items():
            logging.getLogger(n).handlers[:] = hs
            logging.getLogger(n).propagate = prop
        logging.getLogger("uvicorn.access").disabled = access


# ------------------------------------------------------------------------------------------ guard and counters


def test_guard_statuses_reach_the_counters(tmp_path: Path) -> None:
    metrics = Metrics(frozenset({"get_series", "get_rate", "get_trend", "x"}))
    guard = CallGuard(cfg(tmp_path), metrics)
    assert guard("get_series", lambda: "a,b\n", "csv") == "a,b\n"

    class Refused(Exception):
        code = "no_snapshot"

    out = guard("get_rate", lambda: (_ for _ in ()).throw(Refused("Nothing loaded.")), "json")
    assert isinstance(out, dict) and out.get("refused") == "no_snapshot"
    guard("get_trend", lambda: (_ for _ in ()).throw(DeadlineExceeded()), "csv")
    assert dict(metrics.counts) == {
        ("get_series", "answered", "<1s"): 1, ("get_rate", "refused:no_snapshot", "<1s"): 1,
        ("get_trend", "failed:timeout", "<1s"): 1,
    }  # fmt: skip
    small = CallGuard(cfg(tmp_path, max_result_chars=10), metrics)
    assert small("x", lambda: "12345", "csv") == "12345"  # 10 characters on the wire: exactly the cap
    too = small("x", lambda: "123456", "json")
    assert too == {
        "message": hosted.too_large_message(12, 10),
        "refused": "too_large",
        "next_step": hosted.tools.next_step_for("too_large"),
    }
    assert (
        metrics.counts[("x", "refused:too_large", "<1s")] == 1
        and metrics.counts[("x", "answered", "<1s")] == 1
    )


def test_guard_waits_its_budget_for_the_engine_then_says_busy(tmp_path: Path) -> None:
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=0.2), Metrics())
    guard._lock.acquire()
    try:
        start = time.monotonic()
        assert guard("q", lambda: "x", "json") == {
            "message": BUSY,
            "refused": "busy",
            "next_step": "Try again in a minute.",
        }
        assert time.monotonic() - start >= 0.2
    finally:
        guard._lock.release()
    assert guard("q", lambda: "x", "csv") == "x"  # the lock is free again after every call


def test_guard_interrupts_the_engine_when_a_body_overruns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosted, "GRACE_S", 0.05)

    class Con:
        hits = 0

        def interrupt(self) -> None:
            Con.hits += 1
            raise RuntimeError("already closed")  # best effort: never reaches the clinician

    class Eng:
        _con = Con()

    guard = CallGuard(cfg(tmp_path, tool_timeout_s=0.1), Metrics(), Eng())
    out = guard("q", lambda: time.sleep(1.0) or "late", "csv")
    assert out == hosted.tools.refusal(DeadlineExceeded(0.1), "csv") and Con.hits == 1
    CallGuard(cfg(tmp_path), Metrics(), object())._interrupt()  # no connection: nothing to do


def test_metrics_flush_on_schedule_and_only_when_there_is_something(caplog: pytest.LogCaptureFixture) -> None:
    now = [7 * 3600 + 1234.5]  # 07:20:34.5 UTC
    m = Metrics(frozenset({"a", "b"}), clock=lambda: now[0])
    assert m.next_summary_at() == 8 * 3600  # the next summary is at 08:00, whatever the calls do
    now[0] = 8 * 3600
    assert m.next_summary_at() == 9 * 3600  # on the hour: the one after
    now[0] = 9 * 3600 - 0.0001
    assert m.next_summary_at() == 10 * 3600  # a moment before the hour: that window joins the next one
    now[0] = 9 * 3600 - hosted.MIN_WINDOW_S
    assert m.next_summary_at() == 9 * 3600
    with caplog.at_level(logging.INFO, logger=hosted.METRICS_LOGGER):
        m.record("a", "answered", None, 0)
        m.record("a", "answered", None, 0)
        m.record("b", "answered", None, 2)
        assert not caplog.records and m.counts[("a", "answered", "<1s")] == 2  # a call never writes a summary
        assert (
            m._summary() == {"a|answered|<1s": 2, "b|answered|1-5s": 1} and m.counts
        )  # read without clearing
        m.flush(7 * 3600)
        assert len(caplog.records) == 1 and not m.counts
        assert caplog.records[0].getMessage().startswith("tool calls in the hour from 1970-01-01T07:00Z: ")
        m.flush()  # nothing new: nothing logged
        assert len(caplog.records) == 1
    assert json.loads(caplog.records[0].getMessage().split(": ", 1)[1]) == {
        "a|answered|<1s": 2,
        "b|answered|1-5s": 1,
    }

    wall = [8 * 3600.0]

    class Stop:
        waits: list[float] = []

        def wait(self, seconds: float) -> bool:
            Stop.waits.append(seconds)
            # The monotonic wait ends 50 ms before the wall clock's hour the first time, on time after that.
            wall[0] += seconds - (0.05 if len(Stop.waits) == 1 else 0)
            return len(Stop.waits) > 3  # two summaries, then stop

    class Counting(Metrics):
        hours: list[float | None] = []

        def flush(self, hour: float | None = None) -> None:
            Counting.hours.append(hour)

    Counting(clock=lambda: wall[0]).run(Stop())  # a stand-in for threading.Event
    # The early return waits out the last 50 ms instead of writing the 08:00 hour's summary under 08:00.
    assert Stop.waits == [3600, pytest.approx(0.05), 3600, 3600]
    assert Counting.hours == [8 * 3600, 9 * 3600]  # each summary names the hour it covers


_DECLINE_LITERAL = re.compile(
    r'refused="([a-z_]+)"|(?:Refused|Error|Exceeded)\(\s*"([a-z_]+)"|^\s+code(?::\s*str)?\s*=\s*"([a-z_]+)"'
    r'|(?:\(|return )"refused", "([a-z_]+)"|^\s+return "([a-z_]+)", [A-Z_]+\s*(?:#|$)',
    re.M,
)


def test_every_decline_code_in_the_source_is_a_counter_label() -> None:
    """A new decline code is added to hosted.TOOL_KINDS with it, or the counters would show it only as "other"."""
    src = Path(hosted.__file__).parent
    found = {
        next(g for g in m.groups() if g)
        for p in src.rglob("*.py")
        for m in _DECLINE_LITERAL.finditer(p.read_text(encoding="utf-8"))
    }
    # Codes held in tables rather than written at a raise: sql_guard's engine errors.
    found |= {code for _, code, _ in sql_guard._COULD_NOT_RUN}
    assert len(found) > 50  # the scan still finds the codes
    assert {"not_allowed", "engine_failed", "too_slow", "slow_function"} <= found
    assert found - hosted.REFUSAL_KINDS - hosted.FAILURE_KINDS - hosted.FAULT_CODES.keys() == set()
    assert hosted.FAILURE_KINDS.isdisjoint(hosted.REFUSAL_KINDS) and hosted.OTHER not in hosted.REFUSAL_KINDS
    assert (
        hosted.REFUSAL_KINDS.isdisjoint(hosted.FAULT_CODES)
        and set(hosted.FAULT_CODES.values()) <= hosted.FAILURE_KINDS
    )


def test_outcome_labels_come_only_from_the_enumerations() -> None:
    assert hosted.outcome_label("answered", "anything") == "answered"
    assert hosted.outcome_label("refused", "no_denominator") == "refused:no_denominator"
    assert hosted.outcome_label("refused", "Michigan") == "refused:other"
    assert hosted.outcome_label("refused", None) == "refused:other"
    assert hosted.outcome_label("failed", "timeout") == "failed:timeout"
    assert hosted.outcome_label("failed", "no_denominator") == "failed:error"
    assert hosted.outcome_of("a,b\n") == ("answered", None)
    assert hosted.outcome_of({"refused": "error", "message": "x"}) == ("failed", "error")
    assert hosted.outcome_of({"refused": "timeout"}) == ("failed", "timeout")
    assert hosted.outcome_of({"refused": "no_rate"}) == ("refused", "no_rate")
    assert hosted.outcome_of({"refused": ["no_rate"]}) == ("answered", None)  # not a code: never a label
    # The engine's own faults are failures, whatever the tool that met them called them.
    assert hosted.outcome_of({"refused": "too_slow"}) == ("failed", "timeout")
    assert hosted.outcome_of({"refused": "engine_failed"}) == ("failed", "error")
    assert hosted.outcome_of({"refused": "slow_function"}) == ("refused", "slow_function")
    assert hosted.outcome_of({"refused": "not_allowed"}) == ("refused", "not_allowed")


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_an_exception_escaping_a_tool_counts_by_its_code_never_its_answer(tmp_path: Path, fmt: Fmt) -> None:
    """An exception with a code that isn't a known decline code (an int, an HTTP status) is a fault."""

    class Status(Exception):
        code = 404

    class Odd(Exception):
        code = "ECONNRESET"

    class Declined(Exception):
        code = "no_rate"

    class Slow(Exception):
        code = "too_slow"

    cases = [(Status(), "failed:error"), (Odd(), "failed:error"), (ValueError(), "failed:error"),
             (Declined(), "refused:no_rate"), (Slow(), "failed:timeout")]  # fmt: skip
    for exc, label in cases:
        metrics = Metrics(frozenset({"q"}))

        def boom(e: Exception = exc) -> str:
            raise e

        CallGuard(cfg(tmp_path), metrics)("q", boom, fmt)
        assert metrics._summary() == {f"q|{label}|<1s": 1}, (exc, fmt)


def test_a_decline_counts_as_one_only_when_it_is_the_answer(tmp_path: Path) -> None:
    """declined() tells a decline by identity, never by reading the answer's text."""
    tools = hosted.tools
    decline = tools.message("No source covers that.", "csv", refused="place_not_covered")
    assert tools.declined(decline) == "place_not_covered"
    assert (
        tools.declined("No source covers that.\nNext step: x") is None
    )  # the same words, built elsewhere: an answer
    assert tools.declined(tools.message("plain note", "csv")) is None

    def inner_decline_then_rows() -> str:
        tools.message("one source declined", "csv", refused="no_rate")  # kept as a note by the tool
        return "location,year,value\nMichigan,2024,3\n"

    metrics = Metrics(frozenset({"get_rate"}))
    guard = CallGuard(cfg(tmp_path), metrics)
    guard("get_rate", inner_decline_then_rows, "csv")
    guard("get_rate", lambda: tools.message("No rate.", "csv", refused="no_rate"), "csv")
    guard("get_rate", lambda: tools.message("No rate.", "json", refused="no_rate"), "json")
    guard("get_rate", lambda: (_ for _ in ()).throw(RuntimeError("Michigan 2024")), "csv")
    assert dict(metrics.counts) == {
        ("get_rate", "answered", "<1s"): 1, ("get_rate", "refused:no_rate", "<1s"): 2,
        ("get_rate", "failed:error", "<1s"): 1,
    }  # fmt: skip


def test_log_lines_are_timed_to_the_hour_in_utc() -> None:
    rec = logging.LogRecord(hosted.METRICS_LOGGER, logging.INFO, __file__, 1, "tool calls: %s", ("{}",), None)
    rec.created = 1_800_000_000.123 + 25 * 60 + 7  # 2027-01-15T08:25:07.123Z
    out = hosted.HourFormatter("%(asctime)s %(levelname)s %(message)s").format(rec)
    assert out == "2027-01-15T08:00Z INFO tool calls: {}"


def test_default_cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_CACHE_DIR", "~/hdr-cache")
    assert hosted.default_cache_dir() == Path("~/hdr-cache").expanduser()
    monkeypatch.delenv("HDR_CACHE_DIR")
    data = Path("/data")
    expected = (
        data / "health-data-registry"
        if data.is_dir() and hosted.os.access(data, hosted.os.W_OK)
        else Path("/tmp/health-data-registry")  # noqa: S108
    )
    assert hosted.default_cache_dir() == expected


def test_build_hosted_reads_only_the_hub_and_never_a_lake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry.registry import load_registry
    from tests.test_publish import write_hub_registry

    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    c = cfg(tmp_path, hub_url="hf://datasets/x/y@release-2026-11-24", cache=tmp_path / "a" / "b")
    app, state = hosted.build_hosted(c, reg)
    assert (tmp_path / "a" / "b").is_dir()  # the cache directory is made, parents included
    eng = state.engine
    assert eng.lake == tmp_path / "a" / "b" / "no-local-lake" and not eng.lake.exists()
    assert eng.hub.url == c.hub_url and eng.cache == c.cache
    assert (
        eng.require_live is True
    )  # hard rule 17: the hosted engine serves only what passed the go-live gate
    assert (
        state.guard.engine is eng
        and state.guard.cfg is c
        and state.metrics.tool_names == frozenset(app.tool_names)
    )
    assert (state.limiter.per_session, state.limiter.overall) == (30, 300)
    assert isinstance(app, HostedMiddleware) and {"get_series", "query_sql", "list_sources"} <= app.tool_names
    hosted.build_hosted(c, reg)  # an existing cache directory is fine


# --------------------------------------------------------------------------- fix round: bodies, limits, guard


def test_a_body_over_the_cap_is_refused_with_413_before_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosted, "MAX_BODY_BYTES", 10)
    inner = Inner()
    mw, _ = mw_with(inner)
    declared = scope()
    declared["headers"].append((b"content-length", b"11"))
    sent = call(mw, declared, b"x" * 11)
    assert sent[0]["status"] == 413 and not inner.calls
    body = json.loads(sent[1]["body"])
    assert body == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": hosted.TOO_LARGE_REQUEST},
    }
    # No length given (chunked): reading stops at the first chunk past the cap; the rest is never received.
    left: list[dict[str, Any]] = [
        {"type": "http.request", "body": b"y" * 6, "more_body": True} for _ in range(5)
    ]
    out: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return left.pop(0)

    async def send(m: dict[str, Any]) -> None:
        out.append(m)

    asyncio.run(mw(scope(), receive, send))
    assert out[0]["status"] == 413 and len(left) == 3 and not inner.calls
    # Exactly at the cap, or a length that isn't a number, is read as before.
    at_cap = scope()
    at_cap["headers"].append((b"content-length", b"junk"))
    assert call(mw, at_cap, b"{}" * 5)[0]["status"] == 200
    assert "1 MiB" in hosted.TOO_LARGE_REQUEST and "fewer words" in hosted.TOO_LARGE_REQUEST


def test_a_refused_call_spends_no_token_and_writes_no_bucket() -> None:
    now = [0.0]
    rl = RateLimiter(per_session=2, overall=1, clock=lambda: now[0])
    assert rl.check("a") is None
    assert rl.check("a") == ("overall", pytest.approx(60.0))  # the session's second token is still there
    assert rl._buckets["s:a"] == (1.0, 0.0)
    assert rl.check("b") is not None and "s:b" not in rl._buckets  # refused: nothing stored for it
    now[0] = 60.0
    assert rl.check("a") is None and rl._buckets["s:a"] == (pytest.approx(1.0), 60.0)
    assert rl.check("a") == ("overall", pytest.approx(60.0))


def test_buckets_stay_bounded_while_everyone_is_limited() -> None:
    rl = RateLimiter(per_session=5, overall=1, clock=lambda: 0.0, max_keys=3)
    assert rl.check("first") is None
    for s in range(50):  # a flood of new ids while the overall limit is hit
        assert rl.check(f"id{s}") is not None
    assert len(rl._buckets) <= 3


def test_calls_without_a_signed_session_share_one_bucket() -> None:
    inner = Inner()
    mw, _ = mw_with(inner, per_session=2, overall=100)
    forged = [scope(), scope(session="made-up-1"), scope(session="0" * 32 + "." + "0" * 32)]
    assert [call(mw, sc, tool_call())[0]["status"] for sc in forged] == [200, 200, 429]
    assert (
        call(mw, scope(session=issued("real")), tool_call())[0]["status"] == 200
    )  # an issued id has its own


def test_sessionless_calls_are_limited_at_their_own_rate_and_told_so() -> None:
    inner = Inner()
    m = Metrics(frozenset({"get_series"}))
    mw = HostedMiddleware(inner, RateLimiter(5, 100, sessionless=1), m, {"get_series"})
    assert call(mw, scope(), tool_call())[0]["status"] == 200
    sent = call(mw, scope(session="made-up"), tool_call())
    assert sent[0]["status"] == 429
    message = json.loads(sent[1]["body"])["error"]["message"]
    assert "without a conversation id" in message and "this conversation" not in message
    assert call(mw, scope(session=issued("real")), tool_call())[0]["status"] == 200


def test_a_stuck_worker_poisons_the_engine_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #64: a timed-out worker can't change shared state after the next request starts.

    The stuck worker writes to shared state when it finally wakes. Until then every new call is refused (plainly,
    at once), so no request starts while it could still write; once it has ended, calls run again.
    """
    import threading

    monkeypatch.setattr(hosted, "GRACE_S", 0.05)
    release = threading.Event()
    shared: list[str] = []

    def stuck() -> str:
        release.wait(5)
        shared.append("written by the stale worker")
        return "late"

    guard = CallGuard(cfg(tmp_path, tool_timeout_s=0.1), Metrics())
    out = guard("q", stuck, "csv")
    assert out == hosted.tools.refusal(DeadlineExceeded(0.1), "csv")
    assert not guard._lock.locked() and guard._owner is None  # taken back from the stuck worker
    assert guard.poisoned()
    start = time.monotonic()
    ran: list[str] = []
    refused = guard("q", lambda: ran.append("next") or "next", "json")  # type: ignore[func-returns-value]
    assert refused == {"message": hosted.POISONED, "refused": "busy", "next_step": "Try again in a minute."}
    assert not ran and time.monotonic() - start < 0.1  # refused at once, before any engine work
    assert ("other", "refused:poisoned", "<1s") in guard.metrics.counts
    release.set()  # the stuck worker finishes, writes, and must not release a lock it no longer holds
    for _ in range(100):
        if not guard.poisoned():
            break
        time.sleep(0.01)
    assert shared == ["written by the stale worker"]  # it wrote before any later request started
    assert guard("q", lambda: "again", "csv") == "again" and not guard._lock.locked()


def test_a_call_that_waited_for_the_engine_is_refused_if_it_became_poisoned(tmp_path: Path) -> None:
    import threading

    guard = CallGuard(cfg(tmp_path, tool_timeout_s=2), Metrics())
    guard._lock.acquire()
    stuck = threading.Thread(target=time.sleep, args=(0.3,))
    result: list[Any] = []
    waiter = threading.Thread(target=lambda: result.append(guard("q", lambda: "ran", "csv")))
    waiter.start()
    time.sleep(0.1)  # the call is now waiting for the engine
    stuck.start()
    guard._stuck.append(stuck)
    guard._lock.release()
    waiter.join(3)
    assert result and "still stopping an earlier question" in result[0]
    stuck.join()
    assert not guard.poisoned() and guard._stuck == []


def test_the_guard_is_poisoned_by_an_unreaped_child_or_a_straggling_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Iso:
        bad = True

        def poisoned(self) -> bool:
            return self.bad

    class Eng:
        isolation = Iso()

    guard = CallGuard(cfg(tmp_path), Metrics(), Eng())
    assert guard.poisoned()
    out = guard("q", lambda: "never", "csv")
    assert isinstance(out, str) and out.startswith(hosted.POISONED)
    Eng.isolation.bad = False
    assert not guard.poisoned() and guard("q", lambda: "ok", "csv") == "ok"
    monkeypatch.setattr(hosted, "stragglers", lambda: 1)
    assert guard.poisoned()
    monkeypatch.setattr(hosted, "stragglers", lambda: 0)
    assert not CallGuard(cfg(tmp_path), Metrics(), object()).poisoned()


def test_a_poisoned_engine_is_logged_once_shown_on_health_and_restarts_after_a_while(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """PR #92 review: work that never ends poisoned the engine for good, with nothing logged or restarted."""

    class Iso:
        bad = True

        def poisoned(self) -> bool:
            return self.bad

    class Eng:
        isolation = Iso()

    now = [100.0]
    exits: list[str] = []
    guard = CallGuard(cfg(tmp_path, poisoned_exit_s=60), Metrics(), Eng(), clock=lambda: now[0],
                      exit_fn=lambda: exits.append("exit"))  # fmt: skip
    with caplog.at_level("WARNING", logger=hosted.METRICS_LOGGER):
        assert guard.poisoned() and guard.poisoned()
        onset = [r for r in caplog.records if "engine poisoned:" in r.getMessage()]
        assert len(onset) == 1 and "a query process did not stop" in onset[0].getMessage()
        now[0] = 130.0
        status = guard.poison_status()
        assert status["poisoned"] and status["poisoned_for_s"] == 30.0 and status["poisoned_since"]
        assert status["poisoned_reasons"] == ["a query process did not stop when it was killed"]
        assert exits == []
        now[0] = 161.0
        assert guard.poisoned() and exits == ["exit"]  # past poisoned_exit_s: the process exits
        Eng.isolation.bad = False
        assert not guard.poisoned()
        assert any("no longer poisoned" in r.getMessage() for r in caplog.records)
    assert guard.poison_status() == {"poisoned": False, "poisoned_since": None, "poisoned_for_s": None,
                                     "poisoned_reasons": [], "restarts_after_s": 60}  # fmt: skip


def test_the_warm_start_measures_whether_the_memory_limit_holds(tmp_path: Path) -> None:
    measured: list[bool] = []

    class Iso:
        def measure(self) -> bool:
            measured.append(True)
            return True

    class Eng:
        hub = None
        isolation = Iso()

        def connect(self) -> None:
            raise OSError("no hub")  # a failed warm-up still measures

    state = hosted.Hosted(cfg(tmp_path), None, Eng(), CallGuard(cfg(tmp_path), Metrics()), None, Metrics())  # type: ignore[arg-type]
    state.warm_up()
    assert measured == [True] and state.warm["done"] is True


def test_the_guard_interrupts_pinned_engines_too(tmp_path: Path) -> None:
    hits: list[str] = []

    class Con:
        def __init__(self, name: str) -> None:
            self.name = name

        def interrupt(self) -> None:
            hits.append(self.name)

    class Eng:
        def __init__(self, name: str | None) -> None:
            self._con = Con(name) if name else None

    class Main(Eng):
        def engines(self) -> list[Eng]:
            return [self, Eng("pinned-1"), Eng(None), Eng("pinned-2")]

    CallGuard(cfg(tmp_path), Metrics(), Main("main"))._interrupt()
    assert hits == ["main", "pinned-1", "pinned-2"]


def test_only_a_few_calls_queue_for_the_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosted, "MAX_WAITING", 0)
    guard = CallGuard(cfg(tmp_path, tool_timeout_s=5), Metrics())
    start = time.monotonic()
    assert guard("q", lambda: "x", "json") == {
        "message": BUSY,
        "refused": "busy",
        "next_step": "Try again in a minute.",
    }
    assert time.monotonic() - start < 1  # BUSY at once, not after the 5 s budget
    assert guard._waiting == 0


@pytest.mark.parametrize(
    ("host", "on"),
    [("0.0.0.0", False), ("::", False), ("127.0.0.1", None), ("localhost", None), ("::1", None),  # noqa: S104
     ("192.168.1.5", True), ("fe80::1", True)],
)  # fmt: skip
def test_host_checks_are_on_unless_the_server_is_explicitly_public(host: str, on: bool | None) -> None:
    got = hosted.transport_security(host)
    if on is not True:
        assert got is None  # public: off; localhost: the SDK's own localhost allowlist
        return
    assert got is not None and got.enable_dns_rebinding_protection
    name = f"[{host}]" if ":" in host else host
    assert got.allowed_hosts == [name, f"{name}:*"] and f"https://{name}:*" in got.allowed_origins


def test_a_dns_rebinding_request_to_a_local_server_is_refused(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from health_data_registry.registry import load_registry
    from tests.test_publish import write_hub_registry

    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    c = cfg(tmp_path, hub_url="hf://datasets/x/y@release-2026-11-24", cache=tmp_path / "c")
    local, _ = hosted.build_hosted(c, reg)  # 127.0.0.1 by default
    public, _ = hosted.build_hosted(c, reg, host="0.0.0.0")  # noqa: S104
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    head = {"Accept": "application/json, text/event-stream", "Host": "evil.example"}
    with TestClient(local) as client:
        assert client.post("/mcp", json=body, headers=head).status_code == 421
        page = client.get("/", headers={"Host": "127.0.0.1:7860"}).text
        assert "add a custom connector with this address: http://127.0.0.1:7860/mcp\n" in page
        behind = client.get("/", headers={"Host": "x.hf.space", "X-Forwarded-Proto": "https"}).text
        assert "https://x.hf.space/mcp" in behind and "<this address>" not in behind
    with TestClient(public) as client:
        assert client.post("/mcp", json=body, headers=head).status_code != 421


@pytest.mark.parametrize("raw", ["0.5", "1999", "abc", "-3"])
def test_a_result_cap_below_one_page_stops_the_server(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_MAX_RESULT_CHARS", raw)
    with pytest.raises(ValueError, match=r"^HDR_MAX_RESULT_CHARS must be a whole number of at least 2,000"):
        HostedConfig()
    monkeypatch.setenv("HDR_MAX_RESULT_CHARS", "2000")
    assert HostedConfig().max_result_chars == 2000


# ------------------------------------------------------------------ answer shapes (12 Dec 2026)


@pytest.mark.parametrize(
    ("rows", "bucket"),
    [(0, "0"), (1, "1-50"), (50, "1-50"), (51, "51-500"), (500, "51-500"), (501, "501-4999"),
     (4999, "501-4999"), (5000, "5000+"), (250_000, "5000+")],
)  # fmt: skip
def test_rows_bucket(rows: int, bucket: str) -> None:
    assert hosted.rows_bucket(rows) == bucket


@pytest.mark.parametrize(
    ("chars", "bucket"),
    [(0, "<1k"), (999, "<1k"), (1000, "1k-10k"), (9999, "1k-10k"), (10_000, "10k-50k"), (49_999, "10k-50k"),
     (50_000, "50k+"), (140_000, "50k+"), (140_001, "very_large")],
)  # fmt: skip
def test_size_bucket(chars: int, bucket: str) -> None:
    assert hosted.size_bucket(chars, 140_000) == bucket


def _read(*sources: str, rows: int = 1) -> Any:
    from health_data_registry.query import Read

    return Read(tuple(sources), rows)


def test_record_shape_counts_one_per_source_with_only_known_labels() -> None:
    m = Metrics(frozenset({"get_series", "query_sql"}), source_ids=frozenset({"a", "b", "none", "other"}))
    m.record_shape(
        "get_series", [_read("a", rows=30), _read("a", rows=30)], 500, 140_000
    )  # rows add up per source
    m.record_shape("query_sql", [_read("a", "b", rows=5000)], 60_000, 140_000)  # a join: both sources
    m.record_shape(
        "query_sql", [_read("zz-not-a-source", rows=2)], 200_000, 140_000
    )  # very large, unknown source
    m.record_shape("query_sql", [_read("none", rows=2)], 10, 140_000)  # a catalog id spelled like a label
    m.record_shape("zz-not-a-tool", [], 10, 140_000)  # no read
    assert m._shapes() == {
        "get_series|a|51-500|<1k": 1,
        "query_sql|a|5000+|50k+": 1,
        "query_sql|b|5000+|50k+": 1,
        "query_sql|(other)|1-50|very_large": 1,
        "query_sql|none|1-50|<1k": 1,
        "other|(none)|0|<1k": 1,
    }


def test_guard_counts_the_reads_of_a_call_and_a_very_large_answer(tmp_path: Path) -> None:
    from health_data_registry.query import _note_read

    metrics = Metrics(frozenset({"get_series", "x"}), source_ids=frozenset({"a"}))
    guard = CallGuard(cfg(tmp_path, max_result_chars=10), metrics)

    def reads(text: str, rows: int = 7) -> Any:
        def body() -> str:
            _note_read(("a",), rows)
            return text

        return body

    guard("get_series", reads("1234"), "csv")
    guard("x", reads("123456", rows=6000), "csv")  # 12 characters on the wire: over HDR_MAX_RESULT_CHARS
    _note_read(("a",), 99)  # outside a call: never counted
    assert metrics._shapes() == {"get_series|a|1-50|<1k": 1, "x|a|5000+|very_large": 1}


def test_query_metric_and_query_sql_note_every_row_they_read(tmp_path: Path) -> None:
    from health_data_registry import query
    from health_data_registry.registry import load_registry
    from tests.test_publish import make_lake, write_hub_registry

    reg = load_registry(write_hub_registry(tmp_path / "reg"))
    lake = make_lake(tmp_path / "lake", reg, tmp_path)
    eng = query.Engine(registry=reg, lake=lake)
    with query.reads_in_call() as reads:
        metric = eng.query_metric("toy_cases", "case_count", group_by=["state", "year", "condition"])
        sql = eng.query_sql("SELECT year FROM toy_cases")
        limited = eng.query_sql("SELECT year FROM toy_cases LIMIT 1")  # the clinician's own LIMIT is kept
    assert [(r.sources, r.rows) for r in reads] == [
        (("toy_cases",), len(metric["rows"])), (("toy_cases",), len(sql["rows"])), (("toy_cases",), 1),
    ]  # fmt: skip
    assert len(metric["rows"]) > 1 and len(sql["rows"]) > 1 and limited["rows"] == sql["rows"][:1]


def _log(hour: str, shapes: dict[str, int]) -> str:
    return (
        f"2026-12-12T{hour}:00Z INFO {hosted.METRICS_LOGGER} {hosted.SHAPE_LOG} 2026-12-12T{hour}:00Z: "
        + (json.dumps(shapes))
    )


def test_caps_report_sums_the_hours_per_tool_and_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import cli

    lines = [
        _log("07", {"query_sql|a|5000+|50k+": 2, "get_series|a|1-50|<1k": 5}),
        '2026-12-12T07:00Z INFO x tool calls in the hour from 2026-12-12T07:00Z: {"get_series|answered|<1s": 5}',
        _log("08", {"query_sql|a|501-4999|very_large": 1, "get_series|b|5000+|10k-50k": 1}),
        f"{hosted.SHAPE_LOG} broken: not json",
        _log("09", {"bad-key": 3, "get_series|a|1-50|<1k": "3", "old|a|cap|50k+|cut": 4}),
    ]
    hits = hosted.caps_report(lines)
    assert [(h.tool, h.source, h.calls, h.many_rows, h.very_large) for h in hits] == [
        ("query_sql", "a", 3, 2, 1), ("get_series", "b", 1, 1, 0), ("get_series", "a", 5, 0, 0),
    ]  # fmt: skip
    log = tmp_path / "space.log"
    log.write_text("\n".join(lines) + "\n")
    assert cli.main(["caps-report", str(log)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "tool,source_id,calls,reads_of_5000_rows_or_more,very_large_answers", "query_sql,a,3,2,1",
        "get_series,b,1,1,0", "get_series,a,5,0,0",
    ]  # fmt: skip
    log.write_text("nothing here\n")
    assert cli.main(["caps-report", str(log)]) == 1
    assert "nothing to report" in capsys.readouterr().err
    assert cli.main(["caps-report", str(tmp_path / "missing.log")]) == 1
    assert "Check the path" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines)))
    assert cli.main(["caps-report"]) == 0 and "query_sql,a,3,2,1" in capsys.readouterr().out

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Terminal())
    assert cli.main(["caps-report"]) == 1  # never waits silently on a terminal
    assert "caps-report <log file>" in capsys.readouterr().err


def _private_reg(*served: bool) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(id=f"s{i}", entry=SimpleNamespace(private_store="records"), golive=SimpleNamespace(served_hosted=s))
        for i, s in enumerate(served)
    ] + [SimpleNamespace(id="public_one", entry=SimpleNamespace(private_store=False),
                         golive=SimpleNamespace(served_hosted=True))]  # fmt: skip


class _WarmEng:
    hub = None
    isolation = None

    def connect(self) -> None:
        pass


def _warm_state(tmp_path: Path, reg: Any) -> hosted.Hosted:
    return hosted.Hosted(
        cfg(tmp_path), cast(Any, reg), _WarmEng(), cast(Any, None), cast(Any, None), Metrics()
    )


@pytest.mark.parametrize(
    ("states", "level"),
    [({"s0": "visible"}, logging.INFO), ({"s0": "not_visible"}, logging.WARNING)],
)
def test_the_warm_start_reports_each_served_private_store_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    states: dict[str, str], level: int,
) -> None:  # fmt: skip
    asked: list[tuple[list[str], float]] = []
    state = _warm_state(tmp_path, _private_reg(True, False))

    def visibility(ids: list[str], *, timeout_s: float) -> dict[str, str]:
        assert (
            state.warm["done"] is True
        )  # the check runs after the warm start is done: a slow hub can't hold it
        asked.append((list(ids), timeout_s))
        return states

    monkeypatch.setattr(private, "hub_visibility", visibility)
    with caplog.at_level(logging.INFO, logger=hosted.METRICS_LOGGER):
        state.warm_up()
    assert asked == [(["s0"], state.cfg.tool_timeout_s)]  # only private stores the hosted server serves
    assert state.warm["private_stores"] == states and state.warm["done"] is True
    lines = [r for r in caplog.records if r.getMessage().startswith(hosted.PRIVATE_STORES_LINE)]
    assert [r.levelno for r in lines] == [level]
    assert (
        hosted.PrivacyFilter().filter(lines[0]) and "s0" in lines[0].getMessage()
    )  # passes the filter whole


def test_the_start_up_line_holds_source_ids_and_states_only() -> None:
    # The line goes through the one logger the privacy filter passes whole, so its shape is pinned here: the fixed
    # prefix, a JSON object of source id -> HubState and, for a warning, one fixed sentence. No token, repo or reply.
    states: dict[str, private.HubState] = {"mdhhs_sti_county": "token_refused", "s1": "visible"}
    level, line = hosted.private_stores_line(states)
    assert level == logging.WARNING and line.startswith(hosted.PRIVATE_STORES_LINE)
    body = line.removeprefix(hosted.PRIVATE_STORES_LINE)
    decoded, end = json.JSONDecoder().raw_decode(body)
    assert decoded == states and set(decoded.values()) <= set(get_args(private.HubState))
    assert body[end:] == (
        "; a store that is token_refused or not_private refuses every question, and any other store not visible is "
        "read live from the publisher for a question that names places and refuses the rest. docs/dev/hosting.md "
        "gives the fix for each state"
    )
    assert hosted.private_stores_line({"s1": "visible"}) == (
        logging.INFO,
        hosted.PRIVATE_STORES_LINE + '{"s1": "visible"}',
    )


@pytest.mark.parametrize("fault", ["check", "registry"])
def test_a_failed_start_up_check_never_stops_the_warm_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fault: str
) -> None:
    def broken(ids: list[str], *, timeout_s: float) -> dict[str, str]:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(private, "hub_visibility", broken)
    reg = (
        _private_reg(True) if fault == "check" else [SimpleNamespace(id="x")]
    )  # no entry: going through it fails
    state = _warm_state(tmp_path, reg)
    with caplog.at_level(logging.WARNING, logger=hosted.METRICS_LOGGER):
        state.warm_up()
    assert state.warm["done"] is True and state.warm["private_stores"] == {}
    kind = "RuntimeError" if fault == "check" else "AttributeError"
    assert [r.getMessage() for r in caplog.records] == [
        f"private store check at start-up did not run ({kind}): each private store's state is unknown, and the "
        "server serves anyway; restart it to check again"
    ]
    assert "secret detail" not in caplog.text
