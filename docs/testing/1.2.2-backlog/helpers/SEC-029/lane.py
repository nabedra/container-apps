#!/usr/bin/env python3
"""One machine's load for SEC-029: `rate` requests a second with one token to one controller, offered open loop.

A request is handed to a sender when it is due, whatever the earlier ones are doing; a new sender (with its own
connection) is started when none is idle. So a slow cluster gets the same number of requests, more of them at once.

stdin, line 1: JSON {host, ca, token, rate, start, tag, method, path, specs}; line 2 (later): the wall time to stop at.
stdout: JSON list of [i, t_send, t_answer, status, code, revision, t_offered]. Nothing printed holds the token.
"""

import http.client
import json
import queue
import ssl
import sys
import threading
import time

MAX_SENDERS = 1500

cfg = json.loads(sys.stdin.readline())
ctx = ssl.create_default_context(cadata=cfg["ca"])
stop_at = [cfg["start"] + 300.0]  # a lane never outlives a lost harness
rows = []
lock = threading.Lock()
jobs = queue.SimpleQueue()
idle = threading.Semaphore(0)
write = cfg["method"] == "POST"
bodies = [json.dumps({"resources": [{"kind": "app", "spec": spec}]}).encode() for spec in cfg.get("specs") or []]


def sender(started_with_a_job):
    conn = None
    ready = started_with_a_job
    while True:
        if not ready:
            idle.release()
        ready = False
        job = jobs.get()
        if job is None:
            return
        i, offered = job
        headers = {"Authorization": "Bearer " + cfg["token"], "X-NCA-API-Version": "3"}
        if write:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = f"{cfg['tag']}-{i}"
        status, code, revision = 0, None, None
        t0 = time.time()
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(cfg["host"], 7400, context=ctx, timeout=30)
                conn.connect()
                t0 = time.time()
            conn.request(cfg["method"], cfg["path"], body=bodies[i % 2] if write else None, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
            try:
                if status >= 300:
                    code = json.loads(raw)["error"]["code"]
                elif write:
                    revision = json.loads(raw).get("revision")
            except (ValueError, KeyError, TypeError, AttributeError):
                code = "unparsed"
        except (http.client.HTTPException, OSError, ssl.SSLError) as error:
            code = "transport:" + type(error).__name__
            if conn is not None:
                conn.close()
            conn = None
        row = [i, t0, time.time(), status, code, revision, offered]
        # The daemon may close the connection behind a refusal without saying so: never reuse it for the next request
        # (no request is ever sent twice).
        if not 200 <= status < 300 and conn is not None:
            conn.close()
            conn = None
        with lock:
            rows.append(row)


def stopper():
    line = sys.stdin.readline()
    stop_at[0] = float(line) if line.strip() else time.time()


threading.Thread(target=stopper, daemon=True).start()
threading.stack_size(512 * 1024)
senders = []
i = 0
while True:
    due = cfg["start"] + i / cfg["rate"]
    while time.time() < due and due < stop_at[0]:
        time.sleep(min(max(0.0, due - time.time()), 0.05))
    if due >= stop_at[0]:
        break
    spawn = not idle.acquire(blocking=False) and len(senders) < MAX_SENDERS
    jobs.put((i, time.time()))
    if spawn:
        senders.append(threading.Thread(target=sender, args=(True,)))
        senders[-1].start()
    i += 1
for _ in senders:
    jobs.put(None)
for thread in senders:
    thread.join()
rows.sort()
json.dump(rows, sys.stdout)
