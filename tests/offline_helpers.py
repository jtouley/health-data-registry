"""Offline, enforced: any socket connection off this machine fails. Shared by the smoke journey
(tests/smoke/conftest.py) and the ingest smoke test (tests/ingest_smoke_helpers.py)."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

import pytest

LOCAL_NAMES = {"localhost", ""}


class NetworkBlocked(AssertionError):
    """A smoke test tried to reach the network."""


def _is_local(address: Any) -> bool:
    if not isinstance(address, tuple):  # AF_UNIX path: never leaves the machine
        return True
    raw = address[0]
    host = raw.decode() if isinstance(raw, bytes) else str(raw)
    if host in LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False  # a host name: resolving it would already be network use


def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guard(address: Any) -> None:
        if not _is_local(address):
            raise NetworkBlocked(f"the smoke tests are offline; a test tried to connect to {address!r}")

    def connect(self: socket.socket, address: Any) -> None:
        guard(address)
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        guard(address)
        return real_connect_ex(self, address)

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        guard((host if host is not None else "", 0))  # a DNS lookup for a remote host is network use too
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
