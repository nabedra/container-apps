#!/usr/bin/env python3
"""IDM-004 diagnostics (not part of the record's check), on the product cluster after the main run.

    python3 probe.py label        label K1 {a: 1}, label with another key {a: 2}, repeat K1: what the stored answer says
    python3 probe.py tokens SECS  poll GET /v3/tokens every 10 s for SECS seconds with no write at all, print every change of the list

Prints no key and no token value (token ids, scopes and expiry times only).
"""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402
from lib import send  # noqa: E402

mode = sys.argv[1]
if mode == "label":
    path = "/v3/machines/0000000000000003:label"
    b1 = json.dumps({"labels": {"idm4probe": "one"}}, separators=(",", ":")).encode()
    b2 = json.dumps({"labels": {"idm4probe": "two"}}, separators=(",", ":")).encode()
    a = send("m1", "POST", path, b1, key="idm4-probe-label-a-0001")
    print("first   ", a.status, "labels", a.js["labels"], "last_seen", a.js["last_seen"])
    time.sleep(2)
    b = send("m2", "POST", path, b2, key="idm4-probe-label-b-0002")
    print("other   ", b.status, "labels", b.js["labels"], "last_seen", b.js["last_seen"])
    time.sleep(2)
    r = send("m4", "POST", path, b1, key="idm4-probe-label-a-0001")
    print("repeat 1", r.status, "labels", r.js["labels"], "last_seen", r.js["last_seen"], "(same key and body as the first)")
    cur = lib.get("m1", "/v3/machines/0000000000000003")
    print("machine now: labels", cur["labels"])
    send("m1", "POST", path, json.dumps({"labels": {"idm4probe": None}}).encode())
elif mode == "tokens":
    secs = int(sys.argv[2])
    t_end = time.time() + secs
    last = None
    while time.time() < t_end:
        items = lib.list_all("m1", "/v3/tokens")
        view = sorted((t["id"], t["scope"], t["expires_at"], t["uses_left"]) for t in items)
        if view != last:
            print(time.strftime("%H:%M:%S", time.gmtime()), "tokens:", [(i, s, None if e is None else time.strftime("%H:%M:%S", time.gmtime(e / 1000)), u) for i, s, e, u in view], flush=True)
            last = view
        time.sleep(10)
