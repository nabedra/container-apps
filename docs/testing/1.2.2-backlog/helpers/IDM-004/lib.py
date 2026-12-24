"""IDM-004 library: raw HTTPS to a controller, the SDK's own request shapes, and state snapshots.

Standard library plus the SDK of this clone (``helpers/shared/endpoint.py`` ``use_sdk``). The admin key is read in memory
from the live work directory and is never printed or written.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import ssl
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
import endpoint as E  # noqa: E402

nca = E.use_sdk()
from nabedra_container_apps import _transport as _tr  # noqa: E402

KEY = live.api_key()  # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())
CONTROLLERS = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
REGISTRY = f"{live.SUBNET}.29:5000"
IMAGE = f"{REGISTRY}/live/busybox:stable"


# --------------------------------------------------------------------------------------------- raw requests
class Answer:
    __slots__ = ("status", "headers", "raw", "t0", "t1", "machine")

    def __init__(self, status, headers, raw, t0, t1, machine):
        self.status, self.headers, self.raw, self.t0, self.t1, self.machine = status, headers, raw, t0, t1, machine

    @property
    def js(self):
        return json.loads(self.raw) if self.raw else None


def send(machine, method, target, payload=None, key=None, if_match=None, tries=3):
    """One request to controller ``machine`` with the headers of the SDK's ``_head`` (the same names and order)."""
    headers = {
        "User-Agent": "nabedra-container-apps-python/idm004",
        "Accept": "application/json",
        "X-NCA-API-Version": "3",
        "Authorization": "Bearer " + KEY,
    }
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    if key is not None:
        headers["Idempotency-Key"] = key
    if if_match is not None:
        headers["If-Match"] = str(if_match)
    last = None
    for _ in range(tries):
        try:
            c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=120)
            t0 = time.time()
            c.request(method, target, body=payload if payload is not None else (b"" if method != "GET" else None), headers=headers)
            r = c.getresponse()
            raw = r.read()
            t1 = time.time()
            hd = {k.lower(): v for k, v in r.getheaders()}
            c.close()
            return Answer(r.status, hd, raw, t0, t1, machine)
        except (OSError, http.client.HTTPException) as e:  # a read; a write is never resent by this helper
            last = e
            if method != "GET":
                raise
            time.sleep(0.5)
    raise last


def get(machine, target):
    a = send(machine, "GET", target)
    if a.status != 200:
        raise RuntimeError(f"GET {target} on {machine}: {a.status} {a.raw[:200]!r}")
    return a.js


def list_all(machine, path):
    items, token = [], None
    while True:
        q = path + ("&" if "?" in path else "?") + "limit=1000" + (f"&page_token={token}" if token else "")
        js = get(machine, q)
        items += js["items"]
        token = js.get("next_page_token")
        if not token:
            return items


def leader():
    return get("m1", "/v3/cluster/status")["leader_id"]


def leader_name():
    return "m" + str(int(leader(), 16))


# --------------------------------------------------------------------------------------------- the SDK's request shapes
class Captured(BaseException):
    """Raised from the patched ``_head`` to stop the SDK before it sends."""


class Shape:
    def __init__(self, method, target, payload, key_present, if_match, stream):
        self.method, self.target, self.payload, self.key_present, self.if_match, self.stream = (
            method, target, payload, key_present, if_match, stream)


_orig_head = _tr.Transport._head


def shape_of(call):
    """Run ``call()`` (an SDK method) and return the shape of the first write it would send, then stop it.

    Patches ``Transport._head`` in this process only: the product file is not touched."""
    box = []

    def head(self, method, target, payload, key, if_match, stream):
        if method != "GET" and key is not None:
            box.append(Shape(method, target, payload, key is not None, if_match, stream))
            raise Captured()
        return _orig_head(self, method, target, payload, key, if_match, stream)

    _tr.Transport._head = head
    try:
        try:
            call()
        except Captured:
            pass
    finally:
        _tr.Transport._head = _orig_head
    if not box:
        raise RuntimeError("the SDK call sent no write")
    return box[0]


def sdk_cluster(machine="m1"):
    return nca.Cluster(f"https://{live.ip_of(machine)}:7400", api_key=KEY)


# --------------------------------------------------------------------------------------------- state
def event_page(machine, cursor):
    out, cur = [], cursor
    while True:
        js = get(machine, f"/v3/events?cursor={cur}&limit=1000")
        items = js["items"]
        out += items
        if len(items) < 1000:
            return out
        cur = items[-1]["id"]


def last_event_id(machine="m1"):
    # events are returned oldest first; walk with a large cursor step by reading all after a cursor kept by the caller
    return event_page(machine, 0)[-1]["id"]


def clean_machine(m):
    return {k: m[k] for k in ("id", "address", "role", "ingress", "labels", "state", "daemon_version")}


def view(machine, apps, jobs, base):
    """The state read through one controller, in the parts a write of the record can change."""
    st = get(machine, "/v3/cluster/status")
    v = {
        "revision": st["revision"], "app_count": st["app_count"], "machine_count": st["machine_count"],
        "apps": list_all(machine, "/v3/apps"),
        "jobs": list_all(machine, "/v3/jobs"),
        "runs": list_all(machine, "/v3/runs"),
        "secrets": list_all(machine, "/v3/secrets"),
        "tokens": list_all(machine, "/v3/tokens"),
        "machines": [clean_machine(m) for m in list_all(machine, "/v3/machines")],
        "events": [e["id"] for e in event_page(machine, base)],
    }
    for a in apps:
        s = send(machine, "GET", f"/v3/apps/{a}/status")
        v["status:" + a] = s.js if s.status == 200 else s.status
        h = send(machine, "GET", f"/v3/apps/{a}/history")
        v["history:" + a] = h.js if h.status == 200 else h.status
    return v


def sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:12]
