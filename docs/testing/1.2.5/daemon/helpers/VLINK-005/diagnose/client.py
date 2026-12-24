#!/usr/bin/env python3
"""The request client of the first VLINK-005 check, with more written down for each request.

This is `requests` of docs/testing/1.2.4/daemon/helpers/shared/clients.py: the same rate, the same 2 s
timeout per socket operation, the same pool, one new TCP connection per request, the same rule for what
a failed request is. Added: the header `X-Req: <n>` (it is passed on to the pod, so a capture shows which
pod got which request), and in each line the local port, the time the TCP connection took, the step a
failure happened in, the response's first bytes and the time the request ended. It records; it decides
nothing.

  client.py --url URL --host NAME --rate 10 --out FILE      until SIGTERM; then FILE.summary.json
"""
import argparse
import concurrent.futures
import http.client
import json
import signal
import threading
import time
import urllib.parse

STOP = threading.Event()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--rate", type=float, default=10)
    parser.add_argument("--timeout", type=float, default=2)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: STOP.set())

    url = urllib.parse.urlsplit(args.url)
    path = url.path or "/"
    out = open(args.out, "a")
    lock = threading.Lock()
    total = {"sent": 0, "ok": 0, "failed": 0, "failures": {}, "max_ms": 0.0}

    def one(number, due):
        wall, begin = time.time(), time.monotonic()
        status, error, body, port, connected, step = None, None, None, None, None, "connect"
        connection = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=args.timeout)
        try:
            connection.connect()
            connected = round((time.monotonic() - begin) * 1000, 1)
            port = connection.sock.getsockname()[1]
            step = "send"
            connection.request("GET", path, headers={"Host": args.host, "Connection": "close",
                                                     "X-Req": str(number)})
            step = "response"
            response = connection.getresponse()
            step = "body"
            body = response.read().decode("utf-8", "replace")[:40].strip()
            status = response.status
        except Exception as failure:  # every failure is a result of this request
            error = type(failure).__name__ + ": " + str(failure)[:200]
        finally:
            connection.close()
        elapsed = time.monotonic() - begin
        kind = None
        if error:
            kind = error.split(":")[0]
        elif status != 200:
            kind = f"status {status}"
        elif elapsed > args.timeout:
            kind = "over the timeout"
        entry = {"n": number, "wall": round(wall, 3), "end": round(time.time(), 3), "ms": round(elapsed * 1000, 1),
                 "status": status, "error": error, "ok": kind is None, "late_ms": round((begin - due) * 1000, 1),
                 "port": port, "connect_ms": connected, "step": None if kind is None else step, "body": body}
        with lock:
            out.write(json.dumps(entry) + "\n")
            out.flush()
            total["sent"] += 1
            total["max_ms"] = max(total["max_ms"], entry["ms"])
            if kind is None:
                total["ok"] += 1
            else:
                total["failed"] += 1
                total["failures"][kind] = total["failures"].get(kind, 0) + 1

    started = time.time()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=int(args.rate * args.timeout * 4) + 10)
    zero, number = time.monotonic(), 0
    while not STOP.is_set():
        due = zero + number / args.rate
        if STOP.wait(max(0.0, due - time.monotonic())):
            break
        pool.submit(one, number, due)
        number += 1
    pool.shutdown(wait=True)
    with open(args.out + ".summary.json", "w") as summary:
        json.dump({"url": args.url, "host": args.host, "rate": args.rate, "timeout_s": args.timeout,
                   "started_wall": round(started, 3), "finished_wall": round(time.time(), 3), **total},
                  summary, indent=1)


if __name__ == "__main__":
    main()
