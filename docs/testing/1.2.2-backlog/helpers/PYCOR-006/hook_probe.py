#!/usr/bin/env python3
"""PYCOR-006, a probe of the audit hook (beyond the record, run after the main check, no cluster).

The main check expected at least one `socket.connect` in the deploy window of each valid case, as a proof that the hook sees a connection. It
saw none, because `Cluster(...)` connects when it is built and `deploy` reuses the connection. This probe shows where the events are:
  1. a plain `socket.create_connection` to the scripted endpoint under the hook (the hook itself sees connect and getaddrinfo);
  2. `Cluster(...)` under the hook (the construction);
  3. `cluster.deploy(spec)` of a valid document under the hook on that cluster (what the main check did; keep-alive, so no connect is expected).

    python3 -B hook_probe.py [--sdk SDK_SRC]
"""
import argparse
import json
import os
import socket
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import hook  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--sdk", default=None)
args = ap.parse_args()
if args.sdk:
    os.environ["NCA_SDK_SRC"] = os.path.realpath(args.sdk)
import endpoint  # noqa: E402

nca = endpoint.use_sdk()


def count(w):
    return {"connect": sum(1 for n, _ in w.judged if n == "socket.connect"),
            "getaddrinfo": sum(1 for n, _ in w.judged if n == "socket.getaddrinfo"), "socket_any": len(w.judged)}


out = {}
with endpoint.Endpoint() as ep:
    ep.on("POST", "/v3/deploy", endpoint.ok({"id": "d1", "kind": "app", "resource_id": "x", "app_id": None, "revision": 1,
                                             "action": "created", "changes": []}))
    with hook.Window() as w:
        s = socket.create_connection(("127.0.0.1", ep.port), timeout=5)
        s.close()
    out["plain socket.create_connection"] = count(w)
    n0 = len(ep.log)
    with hook.Window() as w:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    out["Cluster(...) construction"] = {**count(w), "requests_logged": len(ep.log) - n0}
    spec = nca.App.from_dict({"id": "p6-probe", "image": "busybox:stable", "scale": 0})
    n0 = len(ep.log)
    with hook.Window() as w:
        cluster.deploy(spec)
    out["cluster.deploy(valid spec) on that cluster"] = {**count(w), "requests_logged": len(ep.log) - n0,
                                                         "paths": [r.path for r in ep.log[n0:]]}
    cluster.close()
print(json.dumps(out, indent=1))
