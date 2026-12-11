"""Fail-closed network guard of the AWS handler's test suite.

No test of ``aws-handler/tests`` may reach a real endpoint: not AWS, not DNS, not the instance
metadata service. Python imports a ``sitecustomize`` module at start-up when it is on the path, so
the harness puts this directory first on the ``PYTHONPATH`` of every handler process it starts, and
imports ``install()`` for its own process. From then on any socket connection to an address that is
not loopback, and any name lookup of a name that is not loopback, raises ``OSError`` before a
packet leaves the machine.

The module is self-contained on purpose: it runs inside the handler's process, where only the
standard library and the SDK are importable.
"""

from __future__ import annotations

import ipaddress
import socket

_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost"}


def is_loopback(host: object) -> bool:
    """True for a loopback address literal or name (and for the wildcard of a bind)."""
    if host is None or host == "" or host == b"":
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    text = str(host).strip("[]").split("%")[0].lower()
    if text in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def install() -> None:
    """Idempotent: wraps ``getaddrinfo``, ``connect`` and ``connect_ex``."""
    if getattr(socket, "_nca_test_guard", False):
        return
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        if not is_loopback(host):
            raise OSError(f"blocked by the test network guard: lookup of {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    def checked(self, address):  # type: ignore[no-untyped-def]
        if self.family in (socket.AF_INET, socket.AF_INET6) and not is_loopback(address[0]):
            raise OSError(f"blocked by the test network guard: connection to {address[0]!r}")

    def connect(self, address):  # type: ignore[no-untyped-def]
        checked(self, address)
        return real_connect(self, address)

    def connect_ex(self, address):  # type: ignore[no-untyped-def]
        checked(self, address)
        return real_connect_ex(self, address)

    socket.getaddrinfo = getaddrinfo
    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    socket._nca_test_guard = True  # type: ignore[attr-defined]


install()
