# SPDX-License-Identifier: Apache-2.0
"""The fetcher's network guards at their edges, with stand-ins for sockets, the clock and DNS (no server).

test_fetch.py runs the whole fetcher against a local HTTPS server; here each guard is asked directly.
"""

from __future__ import annotations

import socket
import ssl
import threading
from types import SimpleNamespace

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
