"""request_stream.py OUT IPS HOSTS [TIMEOUT]: one thread per (ip, host) sends GET / about 10 times a second
(new TCP connection each time, like curl) until OUT.stop exists. One line per request:
start_ms end_ms ip host code seconds error
Environment: FLOW_PERIOD (seconds between request starts per thread, 0.1), FLOW_THREADS (threads per
(ip, host), 1), FLOW_BODY=1 (an eighth column: the first 40 characters of the answer, spaces as _, so a
check can tell which pod answered and which version), FLOW_PATH (the request path, "/").
FLOW_OPEN_LOOP=1 schedules independent fresh connections every FLOW_PERIOD per ingress and host.
Any missed scheduled request is recorded as a failure."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import math
import os
import sys
import threading
import time

out_path, ips, hosts = sys.argv[1], sys.argv[2].split(","), sys.argv[3].split(",")
timeout = float(sys.argv[4]) if len(sys.argv) > 4 else 3.0
lock = threading.Lock()
out = open(out_path, "a", buffering=1)


def record(ip, host, start, end, duration, code, error, body="-"):
    with lock:
        out.write("%d %d %s %s %d %.3f %s%s\n" %
                  (start * 1000, end * 1000, ip, host, code, duration, error,
                   (" " + body) if WANT_BODY else ""))


def request(ip, host, due=None):
    start = time.time()
    begun = time.monotonic()
    if due is not None and begun - due >= PERIOD:
        wall_due = start - (begun - due)
        record(ip, host, wall_due, wall_due, 0, 0, "MissedDispatch")
        return 0
    code, err, body = 0, "-", "-"
    port = 0
    c = http.client.HTTPConnection(ip, 80, timeout=timeout)
    try:
        c.connect()
        port = c.sock.getsockname()[1]
        c.request("GET", PATH, headers={"Host": host, "Connection": "close"})
        response = c.getresponse()
        raw = response.read()
        if WANT_BODY:
            body = raw[:40].decode("latin-1").strip().replace(" ", "_").replace("\n", "") or "-"
        code = response.status
    except Exception as e:  # noqa: BLE001
        err = type(e).__name__ + ":" + str(e).replace(" ", "_")[:60] + ":port=%d" % port
    finally:
        c.close()
    elapsed = time.monotonic() - begun
    if OPEN_LOOP and code and elapsed > timeout:
        code, err = 0, "RequestDeadlineExceeded"
    record(ip, host, start, time.time(), elapsed, code, err, body)
    return elapsed


def run(ip, host):
    while not os.path.exists(out_path + ".stop"):
        time.sleep(max(0.0, PERIOD - request(ip, host)))


def run_scheduled(ip, host):
    # One independent worker per possible in-flight arrival. Never queue another period
    # of load behind those requests or replay a late arrival in a burst.
    capacity = math.ceil(timeout / PERIOD) + 1
    available = threading.BoundedSemaphore(capacity)
    with ThreadPoolExecutor(max_workers=capacity) as pool:
        due = time.monotonic()
        while not os.path.exists(out_path + ".stop"):
            time.sleep(max(0.0, due - time.monotonic()))
            if os.path.exists(out_path + ".stop"):
                break
            late = time.monotonic() - due
            error = None
            if late >= PERIOD:
                error = "MissedDispatch"
            elif not available.acquire(blocking=False):
                error = "DispatchCapacity"
            else:
                pool.submit(request, ip, host, due).add_done_callback(lambda _: available.release())
            if error:
                wall_due = time.time() - late
                record(ip, host, wall_due, wall_due, 0, 0, error)
            due += PERIOD


PERIOD = float(os.environ.get("FLOW_PERIOD", "0.1"))
WANT_BODY = os.environ.get("FLOW_BODY") == "1"
PATH = os.environ.get("FLOW_PATH", "/")
PER_PAIR = int(os.environ.get("FLOW_THREADS", "1"))
OPEN_LOOP = os.environ.get("FLOW_OPEN_LOOP") == "1"
threads = [
    threading.Thread(target=run_scheduled if OPEN_LOOP else run, args=(ip, h), daemon=True)
    for ip in ips
    for h in hosts
    for _ in range(1 if OPEN_LOOP else PER_PAIR)
]
for t in threads:
    t.start()
for t in threads:
    t.join()
