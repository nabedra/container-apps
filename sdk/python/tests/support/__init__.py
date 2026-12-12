"""Test support: a throwaway PKI, API key builders and a scripted fake cluster endpoint.

Importing this package first makes the package under test importable from ``../src`` when it is
not installed (an installed copy always wins, so the same tests run against a wheel).
"""

from __future__ import annotations

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
try:
    import nabedra_container_apps  # noqa: F401
except ImportError:  # not installed: use the source tree
    sys.path.insert(0, _SRC)

from .case import AuditRecorder, FakeCase, call, exception_text, fast_backoff, leaks, run_parallel  # noqa: E402
from .fake_cluster import (  # noqa: E402
    Action, BlackholeServer, Cut, Delay, Drop, FakeCluster, Gate, Hang, PlainHttpServer, Raw, Reply, Request,
    Stall, Stream, Trickle, error, ok, unavailable, unknown_outcome,
)
from .clock import VirtualClock, virtual_time  # noqa: E402
from .daemon import FakeDaemon  # noqa: E402
from .keys import CLUSTER_ID, MadeKey, b64url, make_key  # noqa: E402
from .pki import pki  # noqa: E402

__all__ = [
    "FakeDaemon", "VirtualClock", "virtual_time",
    "Action", "AuditRecorder", "BlackholeServer", "CLUSTER_ID", "Cut", "Delay", "Drop", "FakeCase",
    "FakeCluster", "Gate", "Hang", "MadeKey", "PlainHttpServer", "Raw", "Reply", "Request", "Stall", "Stream", "Trickle",
    "b64url", "call", "error", "exception_text", "fast_backoff", "leaks", "make_key", "run_parallel", "ok", "pki", "unavailable",
    "unknown_outcome",
]
