"""request_stream.py OUT IPS HOSTS [TIMEOUT]: one thread per (ip, host) sends GET / about 10 times a second
(new TCP connection each time, like curl) until OUT.stop exists. One line per request:
start_ms end_ms ip host code seconds error
Environment: FLOW_PERIOD (seconds between request starts per thread, 0.1), FLOW_THREADS (threads per
(ip, host), 1), FLOW_BODY=1 (an eighth column: the first 40 characters of the answer, spaces as _, so a
check can tell which pod answered and which version), FLOW_PATH (the request path, "/").
FLOW_OPEN_LOOP=1 schedules independent fresh connections every FLOW_PERIOD per ingress and host.
The ninth column is dispatch lag in milliseconds. A lack of capacity to issue a scheduled
request is recorded as a failure."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import math
import multiprocessing
import os
import sys
import threading
import time

out_path, ips, hosts = sys.argv[1], sys.argv[2].split(","), sys.argv[3].split(",")
timeout = float(sys.argv[4]) if len(sys.argv) > 4 else 3.0
lock = threading.Lock()
out_fd = os.open(out_path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o666)


def record(ip, host, start, end, duration, code, error, body="-", lag=None):
    line = "%d %d %s %s %d %.3f %s%s%s\n" % (
        start * 1000, end * 1000, ip, host, code, duration, error,
        (" " + body) if WANT_BODY else "",
        (" %.3f" % (lag * 1000)) if lag is not None else "",
    )
    # One O_APPEND write keeps a row intact even with an independent process per ingress.
    with lock:
        os.write(out_fd, line.encode())


def request(ip, host, due=None):
    start = time.time()
    begun = time.monotonic()
    lag = max(0, begun - due) if due is not None else None
    code, err, body = 0, "-", "-"
    port = 0
    c = http.client.HTTPConnection(ip, 80, timeout=timeout)

    def apply_remaining(sock):
        if OPEN_LOOP:
            remaining = timeout - (time.monotonic() - begun)
            if remaining <= 0:
                raise TimeoutError("request deadline exceeded")
            sock.settimeout(remaining)

    try:
        c.connect()
        sock = c.sock
        port = sock.getsockname()[1]
        apply_remaining(sock)
        c.request("GET", PATH, headers={"Host": host, "Connection": "close"})
        apply_remaining(sock)
        response = c.getresponse()
        apply_remaining(sock)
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
    record(ip, host, start, time.time(), elapsed, code, err, body, lag)
    return elapsed


def run(ip, host):
    while not os.path.exists(out_path + ".stop"):
        time.sleep(max(0.0, PERIOD - request(ip, host)))


def run_scheduled(ip, host):
    # Bound in-flight work to the timeout and lateness window. Scheduler pauses may
    # delay an arrival but do not delete it or shift future deadlines.
    capacity = math.ceil((timeout + 0.1) / PERIOD) + 1
    available = threading.BoundedSemaphore(capacity)
    started = time.monotonic()
    due = started
    cutoff = None
    scheduled = 0
    with ThreadPoolExecutor(max_workers=capacity) as pool:
        while True:
            time.sleep(max(0.0, due - time.monotonic()))
            if cutoff is None:
                try:
                    with open(out_path + ".stop") as stop:
                        cutoff = float(stop.read())
                except FileNotFoundError:
                    pass
            if cutoff is not None and due >= cutoff:
                break
            late = time.monotonic() - due
            if available.acquire(blocking=False):
                pool.submit(request, ip, host, due).add_done_callback(lambda _: available.release())
            else:
                wall_due = time.time() - late
                record(ip, host, wall_due, wall_due, 0, 0, "DispatchCapacity", lag=late)
            due += PERIOD
            scheduled += 1
    with open(out_path + ".plan", "a") as plan:
        plan.write(f"{ip} {host} {max(0, cutoff - started):.6f} {scheduled}\n")


PERIOD = float(os.environ.get("FLOW_PERIOD", "0.1"))
WANT_BODY = os.environ.get("FLOW_BODY") == "1"
PATH = os.environ.get("FLOW_PATH", "/")
PER_PAIR = int(os.environ.get("FLOW_THREADS", "1"))
OPEN_LOOP = os.environ.get("FLOW_OPEN_LOOP") == "1"
if OPEN_LOOP:
    workers = [
        multiprocessing.get_context("fork").Process(target=run_scheduled, args=(ip, h))
        for ip in ips for h in hosts
    ]
else:
    workers = [
        threading.Thread(target=run, args=(ip, h), daemon=True)
        for ip in ips for h in hosts for _ in range(PER_PAIR)
    ]
for worker in workers:
    worker.start()
for worker in workers:
    worker.join()
if OPEN_LOOP and any(worker.exitcode for worker in workers):
    sys.exit(1)
