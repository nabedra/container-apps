#!/usr/bin/env python3
"""COR-036 request client: runs inside the ``cli`` pod (python:3.11-alpine).

Every 100 ms (fixed schedule: request i is planned at start + 0.1 i, a late tick is still sent) it starts one
request thread. The thread resolves ``web.internal`` through the pod's own resolver, takes the addresses in a
random order, and opens ``GET /health`` against them one after another until one answers (timeout 1 s per
attempt). One JSON line per request goes to /tmp/req.jsonl (flushed at once):

  i      request number          t      time sent (epoch seconds)      dt     seconds until the end
  naddr  addresses in the answer first_ok  the first address tried answered 200
  ok     some address answered 200   status  status of the last attempt   addr  address that answered
  err    text of the last error (or null)   tried  addresses tried, in order

``first_ok`` false with ``ok`` true is a request that met a dead or not yet removed address and went on to
the next one; ``ok`` false is a request that failed for the caller.
"""
import http.client
import json
import random
import socket
import threading
import time

HOST, PORT, PATH = "web.internal", 8080, "/health"
LOCK = threading.Lock()
OUT = open("/tmp/req.jsonl", "a", buffering=1)


def one(i):
    t0 = time.time()
    rec = {"i": i, "t": t0, "naddr": 0, "first_ok": False, "ok": False, "status": None, "addr": None, "err": None, "tried": []}
    try:
        addrs = sorted({a[4][0] for a in socket.getaddrinfo(HOST, PORT, socket.AF_INET, socket.SOCK_STREAM)})
    except Exception as e:  # noqa: BLE001
        rec["err"] = "dns: " + type(e).__name__ + ": " + str(e)[:80]
        addrs = []
    random.shuffle(addrs)
    rec["naddr"] = len(addrs)
    for k, a in enumerate(addrs):
        rec["tried"].append(a)
        try:
            c = http.client.HTTPConnection(a, PORT, timeout=1.0)
            c.request("GET", PATH)
            r = c.getresponse()
            r.read()
            rec["status"] = r.status
            c.close()
            if r.status == 200:
                rec["ok"] = True
                rec["addr"] = a
                rec["err"] = None
                rec["first_ok"] = k == 0
                break
            rec["err"] = f"status {r.status}"
        except Exception as e:  # noqa: BLE001
            rec["err"] = type(e).__name__ + ": " + str(e)[:80]
    rec["dt"] = time.time() - t0
    with LOCK:
        OUT.write(json.dumps(rec) + "\n")


def main():
    start = time.time()
    i = 0
    while True:
        planned = start + 0.1 * i
        delay = planned - time.time()
        if delay > 0:
            time.sleep(delay)
        threading.Thread(target=one, args=(i,), daemon=True).start()
        i += 1


main()
