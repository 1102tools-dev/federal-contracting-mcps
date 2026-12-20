"""No test reaches the network: any connection to a host other than this machine fails at once."""
from __future__ import annotations

import socket

import pytest

_LOCAL = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    real_connect = socket.socket.connect

    def guarded(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in _LOCAL:
            raise OSError(f"network blocked in tests: {address[0]}")
        return real_connect(self, address)

    def no_lookup(host, *args, **kwargs):
        if host not in _LOCAL and host is not None:
            raise OSError(f"network blocked in tests: {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
