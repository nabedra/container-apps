#!/usr/bin/env python3
"""COR-103 transport: raw HTTPS to the three controllers of a live cluster (``~/nca123/bin/live``), standard library only.

The admin key stays in memory. Nothing here prints or stores it.
"""
import http.client
import json
import os
import ssl
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

CTRL = ["m1", "m2", "m4"]
_ca = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
_ca.write(live.ca_pem())
_ca.close()
CTX = ssl.create_default_context(cafile=_ca.name)
os.unlink(_ca.name)
ADMIN = live.api_key()
REGISTRY = f"{live.SUBNET}.29:5000"


def call(machine, method, path, body=None, headers=None, timeout=60):
    """(status, parsed JSON or None, raw bytes, t_start wall seconds, duration seconds)."""
    h = {"X-NCA-API-Version": "3", "Authorization": "Bearer " + ADMIN}
    h.update(headers or {})
    data = None
    if body is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=timeout)
    t_wall, t0 = time.time(), time.monotonic()
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return r.status, parsed, raw, t_wall, time.monotonic() - t0
    finally:
        c.close()


def leader():
    st, j, _, _, _ = call("m2", "GET", "/v3/cluster/status")
    assert st == 200, st
    return "m" + str(int(j["leader_id"], 16)), j


def events(machine, cursor=0, types="app.*,pod.*", limit=1000):
    """Every committed event with id > cursor of the given types, through ``machine``, in order."""
    out, token = [], None
    while True:
        q = f"/v3/events?cursor={cursor}&types={types}&limit={limit}"
        if token:
            q += f"&page_token={token}"
        st, j, raw, _, _ = call(machine, "GET", q)
        if st != 200:
            raise RuntimeError(f"events via {machine}: {st} {raw[:200]!r}")
        out.extend(j["items"])
        token = j.get("next_page_token")
        if not token:
            return out


def head(machine):
    """The newest committed event id (all types) through ``machine``."""
    last = 0
    token = None
    while True:
        q = "/v3/events?cursor=0&limit=1000" + (f"&page_token={token}" if token else "")
        st, j, raw, _, _ = call(machine, "GET", q)
        if st != 200:
            raise RuntimeError(f"events head via {machine}: {st}")
        if j["items"]:
            last = j["items"][-1]["id"]
        token = j.get("next_page_token")
        if not token:
            return last
