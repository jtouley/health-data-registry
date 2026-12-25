# SPDX-License-Identifier: Apache-2.0
"""The fetcher's network guards at their edges, with stand-ins for sockets, the clock and DNS (no server).

test_fetch.py runs the whole fetcher against a local HTTPS server; here each guard is asked directly.
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import socket
import ssl
import threading
import tracemalloc
import zlib
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import fetch as fetch_mod
from health_data_registry.fetch import FetchRefused, validate_url

HOST = "data.example.test"
ALLOWED = frozenset({HOST})


class FakeSocket:
    def __init__(self, incoming: bytes = b"", *, shutdown_error: OSError | None = None) -> None:
        self.incoming = incoming
        self.sent = b""
        self.closed = False
        self.timeouts: list[float] = []
        self.shutdowns: list[int] = []
        self.was_shut = threading.Event()
        self.shutdown_error = shutdown_error

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, size: int) -> bytes:
        data, self.incoming = self.incoming[:size], self.incoming[size:]
        return data

    def settimeout(self, seconds: float) -> None:
        self.timeouts.append(seconds)

    def shutdown(self, how: int) -> None:
        self.shutdowns.append(how)
        self.was_shut.set()
        if self.shutdown_error:
            raise self.shutdown_error

    def close(self) -> None:
        self.closed = True


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def fetch_clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(fetch_mod, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


# ---------------------------------------------------------------------------
# Links, addresses, DNS, caller headers
# ---------------------------------------------------------------------------


def test_validateUrl_lengthAndCharacterBoundaries() -> None:
    longest = f"https://{HOST}/".ljust(fetch_mod.MAX_URL_LENGTH, "a")
    assert validate_url(longest, ALLOWED).hostname == HOST
    for bad in (longest + "a", f"https://{HOST}/a\x7fb", f"https://{HOST}/a\x00b"):
        with pytest.raises(FetchRefused) as caught:
            validate_url(bad, ALLOWED)
        assert caught.value.code == "invalid_url"
    # "!" (0x21) is the first printable character after the space: it is part of a link.
    assert validate_url(f"https://{HOST}/a!b", ALLOWED).path == "/a!b"


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_resolve_literalAddress_answersItOnce(address: str) -> None:
    assert fetch_mod._resolve(address) == [address]


@pytest.mark.parametrize("error", [socket.gaierror(), UnicodeError()])
def test_resolve_lookupFailure_dnsFailed(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def fail(*_args: object, **_kwargs: object) -> list[object]:
        raise error

    monkeypatch.setattr(fetch_mod.socket, "getaddrinfo", fail)
    with pytest.raises(FetchRefused) as caught:
        fetch_mod._resolve(HOST)
    assert caught.value.code == "dns_failed"


def test_checkHeaders_ordinaryValueKept_lineBreaksAndNulRefused() -> None:
    assert fetch_mod._check_headers({"X-App-Token": "aXb 9"}) == {"X-App-Token": "aXb 9"}
    assert fetch_mod._check_headers(None) == {}
    for value in ("a\rb", "a\nb", "a\x00b"):
        with pytest.raises(FetchRefused):
            fetch_mod._check_headers({"X-A": value})


# ---------------------------------------------------------------------------
# Proxy setting, TLS, TCP
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://proxy.test:3128", fetch_mod._Proxy("proxy.test", 3128)),
        ("  HTTP://proxy.test  ", fetch_mod._Proxy("proxy.test", 80)),
        ("   ", None),
    ],
)
def test_proxyFromEnv_givenSettings_read(value: str, expected: object) -> None:
    assert fetch_mod._proxy_from_env({"HDR_HTTPS_PROXY": value}) == expected


@pytest.mark.parametrize("value", ["http://user@proxy.test:1", "http://:pw@proxy.test:1"])
def test_proxyFromEnv_anyCredential_refused(value: str) -> None:
    with pytest.raises(FetchRefused) as caught:
        fetch_mod._proxy_from_env({"HDR_HTTPS_PROXY": value})
    assert caught.value.code == "proxy_config"


@pytest.mark.parametrize("proxied", [False, True])
def test_tlsContext_strictFlagIsAddedToTheDefaults(proxied: bool) -> None:
    default = ssl.create_default_context().verify_flags
    flags = fetch_mod._tls_context(proxied=proxied).verify_flags
    assert flags & default == default
    assert flags & ssl.VERIFY_X509_STRICT


def test_openTcp_passesAddressAndTimeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []

    def connect(address: tuple[str, int], timeout: float | None = None) -> str:
        calls.append((address, timeout))
        return "socket"

    monkeypatch.setattr(fetch_mod.socket, "create_connection", connect)
    assert fetch_mod._open_tcp("93.184.215.14", 443, 7.0) == "socket"
    assert calls == [(("93.184.215.14", 443), 7.0)]


# ---------------------------------------------------------------------------
# CONNECT tunnel
# ---------------------------------------------------------------------------


def _tunnel(monkeypatch: pytest.MonkeyPatch, sock: FakeSocket) -> list[tuple[object, ...]]:
    opened: list[tuple[object, ...]] = []

    def open_tcp(address: str, port: int, timeout: float) -> FakeSocket:
        opened.append((address, port, timeout))
        return sock

    monkeypatch.setattr(fetch_mod, "_open_tcp", open_tcp)
    fetch_mod._open_tunnel(fetch_mod._Proxy("proxy.test", 3128), HOST, 7.0)
    return opened


@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.1 200\r\n\r\n",
        b"HTTP/1.0 200 OK\r\n\r\n",
        b"HTTP/1.1 200 Connection established\r\nX: y\r\n\r\n",
        b"HTTP/1.1 200 " + b"a" * (fetch_mod.MAX_PROXY_REPLY_BYTES - 17) + b"\r\n\r\n",
    ],
    ids=["no-reason", "http10", "extra-header", "exactly-at-the-limit"],
)
def test_openTunnel_200_keepsTheSocketAndReadsNothingPastTheReply(
    monkeypatch: pytest.MonkeyPatch, reply: bytes
) -> None:
    sock = FakeSocket(reply + b"tls bytes")
    opened = _tunnel(monkeypatch, sock)
    assert opened == [("proxy.test", 3128, 7.0)]
    assert sock.sent == f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n".encode()
    assert sock.incoming == b"tls bytes"
    assert not sock.closed


@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n",
        b"HTTP/1.1 201 Created\r\n\r\n",
        b"ICY 200 OK\r\n\r\n",
        b"HTTP/1.1\r\n\r\n",
        b"\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n",
        b"HTTP/1.1 200 " + b"a" * (fetch_mod.MAX_PROXY_REPLY_BYTES - 16) + b"\r\n\r\n",
    ],
    ids=["407", "201", "not-http", "no-status", "empty", "cut-short", "one-over-the-limit"],
)
def test_openTunnel_anythingElse_refusedAndClosed(monkeypatch: pytest.MonkeyPatch, reply: bytes) -> None:
    sock = FakeSocket(reply)
    with pytest.raises(fetch_mod._ProxyError):
        _tunnel(monkeypatch, sock)
    assert sock.closed


# ---------------------------------------------------------------------------
# The guarded connection
# ---------------------------------------------------------------------------


class Context:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.seen: list[tuple[object, str, object]] = []
        self.connection: fetch_mod._GuardedHTTPSConnection | None = None

    def wrap_socket(self, raw: object, *, server_hostname: str) -> str:
        assert self.connection is not None
        self.seen.append((raw, server_hostname, self.connection.live_socket))
        if self.error:
            raise self.error
        return "tls socket"


def _connection(
    context: Context,
    addresses: list[str],
    proxy: fetch_mod._Proxy | None = None,
    timeout: float = 7.0,
) -> fetch_mod._GuardedHTTPSConnection:
    made = fetch_mod._GuardedHTTPSConnection(HOST, addresses, proxy, timeout, context)  # type: ignore[arg-type]
    context.connection = made
    return made


def test_connect_triesCheckedAddressesInOrder_thenWrapsForTheHostName(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried: list[tuple[str, int, float]] = []
    raw = FakeSocket()

    def open_tcp(address: str, port: int, timeout: float) -> FakeSocket:
        tried.append((address, port, timeout))
        if len(tried) == 1:
            raise OSError("first is down")
        return raw

    monkeypatch.setattr(fetch_mod, "_open_tcp", open_tcp)
    context = Context()
    connection = _connection(context, ["93.184.215.14", "93.184.215.15", "93.184.215.16"])
    assert connection.live_socket is None
    connection.connect()
    assert tried == [("93.184.215.14", 443, 7.0), ("93.184.215.15", 443, 7.0)]
    # The raw socket is already reachable (by the watchdog) while the handshake runs.
    assert context.seen == [(raw, HOST, raw)]
    assert connection.sock == connection.live_socket == "tls socket"


def test_connect_everyAddressFails_raisesTheLastError(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [OSError("one"), OSError("two")]
    left = list(errors)

    def open_tcp(address: str, port: int, timeout: float) -> FakeSocket:
        raise left.pop(0)

    monkeypatch.setattr(fetch_mod, "_open_tcp", open_tcp)
    with pytest.raises(OSError) as caught:
        _connection(Context(), ["93.184.215.14", "93.184.215.15"]).connect()
    assert caught.value is errors[1]
    with pytest.raises(OSError):
        _connection(Context(), []).connect()


def test_connect_viaProxy_tunnelsToTheHostNameWithTheTimeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    proxy = fetch_mod._Proxy("proxy.test", 3128)
    raw = FakeSocket()

    def open_tunnel(*args: object) -> FakeSocket:
        calls.append(args)
        return raw

    monkeypatch.setattr(fetch_mod, "_open_tunnel", open_tunnel)
    _connection(Context(), ["93.184.215.14"], proxy).connect()
    assert calls == [(proxy, HOST, 7.0)]


def test_connect_handshakeFails_closesTheRawSocket(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = FakeSocket()
    monkeypatch.setattr(fetch_mod, "_open_tcp", lambda *_: raw)
    with pytest.raises(ssl.SSLError):
        _connection(Context(ssl.SSLError("bad certificate")), ["93.184.215.14"]).connect()
    assert raw.closed


# ---------------------------------------------------------------------------
# Deadline and watchdog
# ---------------------------------------------------------------------------


def test_deadline_remainingUntilTheExactEnd(fetch_clock: Clock) -> None:
    deadline = fetch_mod._Deadline(10.0)
    fetch_clock.now += 9.5
    assert deadline.remaining() == 0.5
    fetch_clock.now += 0.5
    with pytest.raises(FetchRefused) as caught:
        deadline.remaining()
    assert caught.value.code == "timeout"


@pytest.mark.parametrize("error", [None, OSError("already closed")])
def test_watchdog_whenTimeIsUp_shutsTheLiveSocket(error: OSError | None) -> None:
    sock = FakeSocket(shutdown_error=error)
    watchdog = fetch_mod._Watchdog(SimpleNamespace(live_socket=sock), 60.0)  # type: ignore[arg-type]
    assert watchdog.fired is False
    watchdog._fire()
    watchdog.cancel()
    assert watchdog.fired is True
    assert sock.shutdowns == [socket.SHUT_RDWR]


def test_watchdog_firesByItselfAndIsADaemon() -> None:
    sock = FakeSocket()
    watchdog = fetch_mod._Watchdog(SimpleNamespace(live_socket=sock), 0.001)  # type: ignore[arg-type]
    assert watchdog._timer.daemon is True  # never keeps the process alive
    assert sock.was_shut.wait(2.0)
    assert watchdog.fired is True
    idle = fetch_mod._Watchdog(SimpleNamespace(live_socket=None), 60.0)  # type: ignore[arg-type]
    idle._fire()
    idle.cancel()
    assert idle.fired is True


# ---------------------------------------------------------------------------
# The body
# ---------------------------------------------------------------------------


def _gzip_members(*parts: bytes) -> bytes:
    return b"".join(gzip.compress(part, mtime=0) for part in parts)


def _raw_deflate(data: bytes) -> bytes:
    packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return packer.compress(data) + packer.flush()


def _collect(encoding: str | None, max_bytes: int, *chunks: bytes) -> bytes:
    body = fetch_mod._BoundedBody(encoding, max_bytes)
    for chunk in chunks:
        body.feed(chunk)
    return body.finish()


TEXT = bytes(range(50))


@pytest.mark.parametrize(
    ("encoding", "wire"),
    [
        (None, TEXT),
        ("", TEXT),
        ("  ", TEXT),
        ("identity", TEXT),
        (" GZIP ", gzip.compress(TEXT, mtime=0)),
        ("x-gzip", gzip.compress(TEXT, mtime=0)),
        ("deflate", zlib.compress(TEXT)),
        ("deflate", _raw_deflate(TEXT)),
    ],
    ids=["none", "empty", "blank", "identity", "gzip", "x-gzip", "zlib-deflate", "raw-deflate"],
)
def test_boundedBody_knownEncodings_readWholeOneByteAtATime(encoding: str | None, wire: bytes) -> None:
    assert _collect(encoding, 1000, *(wire[i : i + 1] for i in range(len(wire)))) == TEXT


@pytest.mark.parametrize(
    ("encoding", "chunks", "max_bytes"),
    [
        (None, (b"a" * 6, b"a" * 5), 10),
        # Inflated size adds up across members.
        ("gzip", (_gzip_members(b"a" * 600, b"a" * 600),), 1000),
        # The compressed bytes alone are over the cap, though what they hold is not.
        (
            "gzip",
            (gzip.compress(TEXT, mtime=0)[:40], gzip.compress(TEXT, mtime=0)[40:]),
            len(gzip.compress(TEXT, mtime=0)) - 1,
        ),
    ],
    ids=["identity-in-chunks", "inflated-in-members", "wire-in-chunks"],
)
def test_boundedBody_overTheCapInTotal_tooLarge(
    encoding: str | None, chunks: tuple[bytes, ...], max_bytes: int
) -> None:
    with pytest.raises(FetchRefused) as caught:
        _collect(encoding, max_bytes, *chunks)
    assert caught.value.code == "too_large"


def test_boundedBody_exactlyAtTheCap_kept() -> None:
    assert _collect(None, 10, b"a" * 6, b"a" * 4) == b"a" * 10
    assert _collect("gzip", len(gzip.compress(TEXT, mtime=0)), gzip.compress(TEXT, mtime=0)) == TEXT
    # A first member that fills the cap, then an empty one.
    assert _collect("gzip", 1000, _gzip_members(b"a" * 1000, b"")) == b"a" * 1000


def test_boundedBody_bomb_isStoppedWithoutBeingInflated() -> None:
    bomb = gzip.compress(bytes(20_000_000), mtime=0)
    body = fetch_mod._BoundedBody("gzip", 100_000)
    tracemalloc.start()
    try:
        with pytest.raises(FetchRefused) as caught:
            body.feed(bomb)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert caught.value.code == "too_large"
    assert peak < 5_000_000


def test_boundedBody_gzipLabelOnRawDeflate_damaged() -> None:
    with pytest.raises(FetchRefused) as caught:
        _collect("gzip", 1000, _raw_deflate(TEXT))
    assert caught.value.code == "damaged"


def test_boundedBody_sink_getsTheBytesAsTheyArrive() -> None:
    sink = io.BytesIO()
    body = fetch_mod._BoundedBody(None, 100, sink)
    body.feed(b"ab")
    assert sink.getvalue() == b"ab"
    assert body.finish() == b""
    assert body.digest.hexdigest() == hashlib.sha256(b"ab").hexdigest()


class Response:
    """What fetch reads of an http.client response: status, headers (any case), then the body in chunks."""

    def __init__(
        self,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        chunks: tuple[bytes, ...] = (b"abc", b"def"),
        *,
        ends: bool = True,
        clock: Clock | None = None,
        seconds_per_read: float = 0.0,
    ) -> None:
        self.status = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.chunks = list(chunks)
        self.ends = ends  # False: never marks itself closed, so only an empty read ends the body
        self.clock = clock
        self.seconds_per_read = seconds_per_read
        self.amounts: list[int] = []
        self.closed = False

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def isclosed(self) -> bool:
        return self.ends and not self.chunks

    def read(self, amount: int) -> bytes:
        self.amounts.append(amount)
        if self.clock:
            self.clock.now += self.seconds_per_read
        return self.chunks.pop(0) if self.chunks else b""

    def close(self) -> None:
        self.closed = True


class ReadSocket(FakeSocket):
    def __init__(self, fileno: int = 3) -> None:
        super().__init__()
        self.number = fileno

    def fileno(self) -> int:
        return self.number


def _read(
    response: Response, sock: FakeSocket | None, *, max_bytes: int = 100, seconds: float = 100.0
) -> tuple[bytes, str]:
    return fetch_mod._read_body(response, sock, fetch_mod._Deadline(seconds), max_bytes, 30.0)  # type: ignore[arg-type]


def test_readBody_eachReadIsBoundedAndTimedByTheLesserLimit(fetch_clock: Clock) -> None:
    response, sock = Response(clock=fetch_clock, seconds_per_read=15.0), ReadSocket()
    content, digest = _read(response, sock, seconds=40.0)
    assert content == b"abcdef" and digest == hashlib.sha256(b"abcdef").hexdigest()
    assert response.amounts == [fetch_mod.CHUNK_BYTES] * 2
    assert sock.timeouts == [30.0, 25.0]


@pytest.mark.parametrize("sock", [None, ReadSocket(-1)], ids=["no-socket", "closed-socket"])
def test_readBody_withoutAUsableSocket_stillReads(sock: ReadSocket | None) -> None:
    assert _read(Response(), sock)[0] == b"abcdef"
    assert sock is None or sock.timeouts == []


def test_readBody_emptyReadEndsTheBody() -> None:
    assert _read(Response(ends=False), None)[0] == b"abcdef"


def test_readBody_declaredLengthOverTheCap_refusedUnread() -> None:
    response = Response(headers={"Content-Length": " 101 "})
    with pytest.raises(FetchRefused) as caught:
        _read(response, None)
    assert caught.value.code == "too_large"
    assert response.amounts == []
    assert _read(Response(headers={"Content-Length": "100"}), None)[0] == b"abcdef"
    assert _read(Response(headers={"Content-Length": "lots"}), None)[0] == b"abcdef"


def test_readBody_deadlinePassesDuringTheLastRead_timeout(fetch_clock: Clock) -> None:
    with pytest.raises(FetchRefused) as caught:
        _read(Response(chunks=(b"abc",), clock=fetch_clock, seconds_per_read=11.0), None, seconds=10.0)
    assert caught.value.code == "timeout"


# ---------------------------------------------------------------------------
# fetch() itself, over a stand-in connection
# ---------------------------------------------------------------------------


class Net:
    """Stands in for DNS, the connection and the watchdog; records what fetch asked of each."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.replies: list[Response | Exception] = []
        self.connections: list[dict[str, Any]] = []
        self.watchdogs: list[SimpleNamespace] = []
        self.fire_on_request = False
        self.seconds_per_request = 0.0
        self.no_socket = False

    def connect(
        self, host: str, addresses: list[str], proxy: object, timeout: float, context: object
    ) -> SimpleNamespace:
        record: dict[str, Any] = {"host": host, "connect_timeout": timeout, "closed": False}
        self.connections.append(record)
        sock = None if self.no_socket else ReadSocket()
        record["socket"] = sock

        def request(method: str, target: str, body: bytes | None, headers: dict[str, str]) -> None:
            record.update(method=method, target=target, body=body, headers=headers)
            self.clock.now += self.seconds_per_request
            if self.fire_on_request:
                self.watchdogs[-1].fired = True

        def getresponse() -> Response:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            record["response"] = reply
            return reply

        return SimpleNamespace(
            live_socket=sock,
            connected=True,  # the handshake is done: each stand-in failure is in the exchange after it
            request=request,
            getresponse=getresponse,
            close=lambda: record.update(closed=True),
        )

    def watchdog(self, connection: object, seconds: float) -> SimpleNamespace:
        made = SimpleNamespace(fired=False, seconds=seconds, cancelled=False)
        made.cancel = lambda: setattr(made, "cancelled", True)
        self.watchdogs.append(made)
        return made


@pytest.fixture
def net(fetch_clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Iterator[Net]:
    fake = Net(fetch_clock)
    monkeypatch.delenv("HDR_HTTPS_PROXY", raising=False)
    monkeypatch.setattr(fetch_mod, "public_addresses", lambda host: ["93.184.215.14"])
    monkeypatch.setattr(fetch_mod, "_GuardedHTTPSConnection", fake.connect)
    monkeypatch.setattr(fetch_mod, "_Watchdog", fake.watchdog)
    yield fake
    # Whatever happened, nothing stays open and no timer stays armed.
    assert all(c["closed"] for c in fake.connections)
    assert all(c["response"].closed for c in fake.connections if "response" in c)
    assert all(w.cancelled for w in fake.watchdogs)


def _fetch(path: str = "/a.csv", **kwargs: Any) -> fetch_mod.FetchResult:
    return fetch_mod.fetch(f"https://{HOST}{path}", allowed_hosts=ALLOWED, **kwargs)


def _refused(**kwargs: Any) -> FetchRefused:
    with pytest.raises(FetchRefused) as caught:
        _fetch(**kwargs)
    return caught.value


def test_fetch_resultCarriesTheResponsesProvenance(net: Net) -> None:
    stamp = "Tue, 01 Dec 2026 10:00:00 GMT"
    net.replies.append(Response(headers={"Content-Type": "text/csv", "ETag": '"v1"', "Last-Modified": stamp}))
    before = datetime.now(UTC)
    result = _fetch()
    assert before <= result.retrieved_at <= datetime.now(UTC)
    assert (result.content, result.status, result.method, result.path) == (b"abcdef", 200, "GET", None)
    assert result.sha256 == hashlib.sha256(b"abcdef").hexdigest()
    assert (result.content_type, result.etag, result.last_modified) == ("text/csv", '"v1"', stamp)


@pytest.mark.parametrize(("path", "target"), [("", "/"), ("/a/b?x=1&y=2#frag", "/a/b?x=1&y=2")])
def test_fetch_asksForThePathAndQueryWithItsOwnHeaders(net: Net, path: str, target: str) -> None:
    net.replies.append(Response())
    _fetch(path)
    (sent,) = net.connections
    assert (sent["method"], sent["target"], sent["body"]) == ("GET", target, None)
    assert sent["headers"] == {
        "User-Agent": fetch_mod.USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "close",
    }


@pytest.mark.parametrize(
    ("limits", "total", "connect", "read"),
    [
        ({}, 60.0, 15.0, 30.0),  # the defaults
        ({"timeout": 10.0}, 10.0, 10.0, 8.0),  # 2 of the 10 s are gone once the request is sent
        ({"timeout": 100.0, "read_timeout": 40.0}, 100.0, 15.0, 40.0),
    ],
)
def test_fetch_everyWaitIsCappedByItsLimitAndTheDeadline(
    net: Net, limits: dict[str, float], total: float, connect: float, read: float
) -> None:
    net.seconds_per_request = 2.0
    net.replies.append(Response(chunks=()))
    _fetch(**limits)
    (sent,) = net.connections
    assert sent["connect_timeout"] == connect
    assert net.watchdogs[0].seconds == total
    assert sent["socket"].timeouts == [read]


@pytest.mark.parametrize(("proxy_setting", "proxied"), [(None, False), ("http://proxy.test:1", True)])
def test_fetch_trustsTheExtraCaOnlyThroughAProxy(
    net: Net, monkeypatch: pytest.MonkeyPatch, proxy_setting: str | None, proxied: bool
) -> None:
    asked: list[bool] = []
    if proxy_setting:
        monkeypatch.setenv("HDR_HTTPS_PROXY", proxy_setting)
    monkeypatch.setattr(fetch_mod, "_tls_context", lambda *, proxied: asked.append(proxied))
    net.replies.append(Response())
    _fetch()
    assert asked == [proxied]
    assert asked[0] is proxied


def test_fetch_connectionWithoutASocket_stillReads(net: Net) -> None:
    net.no_socket = True
    net.replies.append(Response())
    assert _fetch().content == b"abcdef"


@pytest.mark.parametrize(
    ("limits", "body_bytes"),
    [({"max_bytes": 1}, 1), ({"timeout": 0.5}, 6), ({"read_timeout": 0.5}, 6), ({}, 6)],
)
def test_fetch_smallestAllowedLimits_accepted(net: Net, limits: dict[str, float], body_bytes: int) -> None:
    net.replies.append(Response(chunks=(b"abcdef"[:body_bytes],)))
    assert len(_fetch(**limits).content) == body_bytes


@pytest.mark.parametrize(("size", "refused"), [(50_000_000, False), (50_000_001, True)])
def test_fetch_defaultSizeCap(net: Net, size: int, refused: bool) -> None:
    net.replies.append(Response(headers={"Content-Length": str(size)}))
    if refused:
        assert _refused().code == "too_large"
    else:
        assert _fetch().content == b"abcdef"


def test_fetch_postBodyAtTheCap_sent(net: Net) -> None:
    body = b"x" * fetch_mod.MAX_POST_BODY
    for sent in (body, b"x"):
        net.replies.append(Response())
        kind = "application/x-www-form-urlencoded"
        result = _fetch(method="POST", body=sent, content_type=kind, max_redirects=0)
        assert result.request_sha256 == hashlib.sha256(sent).hexdigest()
        assert net.connections[-1]["body"] == sent
        assert net.connections[-1]["headers"]["Content-Type"] == kind


@pytest.mark.parametrize(
    ("status", "retry_after"),
    [(429, 7.0), (503, 7.0), (404, None), (500, None)],
)
def test_fetch_errorStatus_retryAfterOnlyWhereItMeansWait(
    net: Net, status: int, retry_after: float | None
) -> None:
    net.replies.append(Response(status, {"Retry-After": "7"}))
    error = _refused()
    assert (error.code, error.status, error.retry_after) == ("http_error", status, retry_after)
    assert net.connections[0]["response"].amounts == []  # the body of a refusal is never read


@pytest.mark.parametrize("limit", [0, 2, fetch_mod.MAX_REDIRECTS])
def test_fetch_redirects_followsExactlyTheLimit(net: Net, limit: int) -> None:
    net.replies += [Response(302, {"Location": f" /hop{i} "}) for i in range(limit + 1)]
    kwargs = {} if limit == fetch_mod.MAX_REDIRECTS else {"max_redirects": limit}
    error = _refused(**kwargs)
    assert (error.code, error.status) == ("too_many_redirects", 302)
    assert error.location == f"https://{HOST}/hop{limit}"
    assert len(net.connections) == limit + 1


@pytest.mark.parametrize(
    ("failure", "fired", "code"),
    [
        (TimeoutError(), False, "timeout"),
        (ssl.SSLError("bad"), False, "tls_error"),
        (ssl.SSLError("cut"), True, "timeout"),
        (ConnectionResetError(), False, "connect_failed"),
        (ValueError("read of closed file"), False, "connect_failed"),
        (ValueError("read of closed file"), True, "timeout"),
        (http.client.BadStatusLine("x"), False, "connect_failed"),
        (fetch_mod._ProxyError("no"), False, "proxy_error"),
        (FetchRefused("damaged", "x"), False, "damaged"),
        (FetchRefused("damaged", "x"), True, "timeout"),
    ],
)
def test_fetch_failuresDuringTheExchange_becomeRefusals(
    net: Net, failure: Exception, fired: bool, code: str
) -> None:
    net.fire_on_request = fired
    net.replies.append(failure)
    error = _refused()
    assert error.code == code
    if code == "timeout":
        assert error.sent  # the publisher may have had the request


# ---------------------------------------------------------------------------
# Spooled bodies
# ---------------------------------------------------------------------------


def test_fetch_spool_streamsToAFileNamedByItsHash(net: Net, tmp_path: Path) -> None:
    spool = tmp_path / "raw" / "objects"  # neither folder exists yet
    digest = hashlib.sha256(b"abcdef").hexdigest()
    for _ in range(2):  # the second time the file is already there
        net.replies.append(Response())
        result = _fetch(spool=spool)
        assert result.path == spool / digest
        assert result.content == b"" and result.sha256 == digest
        assert list(spool.iterdir()) == [spool / digest]
        assert result.path.read_bytes() == b"abcdef"
        assert net.connections[-1]["socket"].timeouts == [30.0, 30.0, 30.0]


@pytest.mark.parametrize("held", [b"abcdef", b"damaged since"])
def test_receive_spool_keepsAnIntactFile_andReplacesADamagedOne(tmp_path: Path, held: bytes) -> None:
    digest = hashlib.sha256(b"abcdef").hexdigest()
    kept = tmp_path / digest
    kept.write_bytes(held)
    before = kept.stat().st_ino
    watchdog: Any = SimpleNamespace(fired=False)
    content, sha, path, size = fetch_mod._receive(
        Response(),
        None,
        fetch_mod._Deadline(10.0),
        100,
        30.0,
        watchdog,
        tmp_path,  # type: ignore[arg-type]
    )
    assert (content, sha, path, size) == (b"", digest, kept, len(b"abcdef"))
    assert kept.read_bytes() == b"abcdef"
    aside = [p.read_bytes() for p in tmp_path.glob(".flagged/*")]
    if held == b"abcdef":
        assert kept.stat().st_ino == before and aside == []  # never rewritten
    else:
        assert aside == [held]


@pytest.mark.parametrize("spooled", [False, True])
def test_receive_cutByTheWatchdog_timeoutAndNothingLeftBehind(tmp_path: Path, spooled: bool) -> None:
    watchdog: Any = SimpleNamespace(fired=True)
    with pytest.raises(FetchRefused) as caught:
        fetch_mod._receive(
            Response(),
            None,
            fetch_mod._Deadline(10.0),
            100,
            30.0,
            watchdog,  # type: ignore[arg-type]
            tmp_path if spooled else None,
        )
    assert caught.value.code == "timeout"
    assert list(tmp_path.iterdir()) == []
