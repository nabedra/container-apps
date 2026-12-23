#!/usr/bin/env python3
"""One machine's write load for SEC-029: 50 writes a second with one token to one controller.

stdin, line 1: JSON {host, ca, token, specs, rate, threads, start, tag}; line 2 (later): the wall time to stop at.
stdout: JSON list of [i, t_send, t_answer, status, code, revision]. Nothing printed holds the token.
"""

import http.client
import json
import ssl
import sys
import threading
import time

cfg = json.loads(sys.stdin.readline())
ctx = ssl.create_default_context(cadata=cfg["ca"])
stop_at = [cfg["start"] + 120.0]  # a lane never outlives a lost harness
rows = []
lock = threading.Lock()
next_i = [0]
bodies = [json.dumps({"resources": [{"kind": "app", "spec": spec}]}).encode() for spec in cfg["specs"]]


def sender():
    conn = None
    while True:
        with lock:
            i = next_i[0]
            next_i[0] += 1
        due = cfg["start"] + i / cfg["rate"]
        while True:
            now = time.time()
            if due >= stop_at[0] or now >= stop_at[0]:
                return
            if now >= due:
                break
            time.sleep(min(due - now, 0.05))
        headers = {"Authorization": "Bearer " + cfg["token"], "X-NCA-API-Version": "3",
                   "Content-Type": "application/json", "Idempotency-Key": f"{cfg['tag']}-{i}"}
        status, code, revision = 0, None, None
        t0 = time.time()
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(cfg["host"], 7400, context=ctx, timeout=30)
                conn.connect()
                t0 = time.time()
            conn.request("POST", "/v3/deploy", body=bodies[i % 2], headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
            try:
                body = json.loads(raw)
                if status < 300:
                    revision = body.get("revision")
                else:
                    code = body["error"]["code"]
            except (ValueError, KeyError, TypeError, AttributeError):
                code = "unparsed"
        except (http.client.HTTPException, OSError, ssl.SSLError) as error:
            code = "transport:" + type(error).__name__
            if conn is not None:
                conn.close()
            conn = None
        row = [i, t0, time.time(), status, code, revision]
        # The daemon may close the connection behind a refusal without saying so: never reuse it for the next write
        # (no write is ever sent twice).
        if not 200 <= status < 300 and conn is not None:
            conn.close()
            conn = None
        with lock:
            rows.append(row)


def stopper():
    line = sys.stdin.readline()
    stop_at[0] = float(line) if line.strip() else time.time()


threading.Thread(target=stopper, daemon=True).start()
workers = [threading.Thread(target=sender) for _ in range(cfg["threads"])]
for worker in workers:
    worker.start()
for worker in workers:
    worker.join()
rows.sort()
json.dump(rows, sys.stdout)
