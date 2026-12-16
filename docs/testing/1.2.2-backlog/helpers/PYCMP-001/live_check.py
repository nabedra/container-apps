#!/usr/bin/env python3
"""PYCMP-001, live part: runs inside the client container of the live fixture (the SDK of this clone is mounted).

    live client m2 python3 - ENDPOINT [ENDPOINT ...] < live_check.py     (NCA_API_KEY is set by the fixture)

For each controller endpoint: a fresh Cluster, one call of ``status()``, and the requests the SDK sent, recorded by
wrapping ``Transport._call``. Prints one JSON line per endpoint: the requests, the daemon version and api_version the SDK
learned (``Transport.server_info``), the cluster revision. The API key is never printed.
"""

import json
import os
import sys

import nabedra_container_apps as nca
from nabedra_container_apps import _transport

calls = []
original = _transport.Transport._call


def recording(self, method, path, *rest, **kwargs):
    calls.append(f"{method} {path}")
    return original(self, method, path, *rest, **kwargs)


_transport.Transport._call = recording

for endpoint in sys.argv[1:]:
    calls.clear()
    cluster = nca.Cluster(endpoint, api_key=os.environ["NCA_API_KEY"])
    try:
        status = cluster.status()
        info = cluster._transport.server_info or {}
        print(json.dumps({"endpoint": endpoint, "sdk": nca.__version__, "first_call": "ok", "calls": list(calls),
                          "daemon_version": info.get("daemon_version"), "api_version": info.get("api_version"),
                          "revision": status.revision, "voters": len(status.voter_ids)}), flush=True)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"endpoint": endpoint, "first_call": "raised", "error": type(exc).__name__,
                          "code": getattr(exc, "code", None), "calls": list(calls)}), flush=True)
    finally:
        cluster.close()
