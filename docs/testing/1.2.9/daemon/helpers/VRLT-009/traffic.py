#!/usr/bin/env python3
"""Collect the HTTPS portion of one real drill; does not inject a fault."""

import argparse
import concurrent.futures
import http.client
import json
import time
from pathlib import Path
from urllib.parse import urlsplit


RATE = 10
SECONDS = 300
COUNT = RATE * SECONDS
DEADLINE = 5
REQUIRED = 2997


def get(target, timeout, *, expected=()):
    connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout)
    try:
        path = target.path or "/"
        if target.query:
            path += "?" + target.query
        connection.request("GET", path, headers={"Cache-Control": "no-cache"})
        response = connection.getresponse()
        body = response.read()
        if expected:
            # Only retain a known test replica identifier, never arbitrary responses.
            served = next((name for name in expected if body == (name + '\n').encode()), None)
            return response.status, served
        return response.status
    finally:
        connection.close()


def request(target, epoch, number, expected=()):
    scheduled = epoch + number / RATE
    deadline = scheduled + DEADLINE
    attempts = []
    for _ in range(2):
        began = time.monotonic()
        if began >= deadline:
            break
        served = None
        try:
            result = get(target, deadline - began, expected=expected)
            if expected:
                status, served = result
            else:
                status = result
            error = None
        except (OSError, http.client.HTTPException) as exc:
            status, error = None, type(exc).__name__
        finished = time.monotonic()
        succeeded = status is not None and 200 <= status < 300 and finished <= deadline
        attempts.append({"start_s": round(began - epoch, 6), "finish_s": round(finished - epoch, 6),
                         "status": status, "error": error, "success": succeeded})
        if expected:
            attempts[-1]['served'] = served
            succeeded = attempts[-1]['success'] = succeeded and served is not None
        if succeeded:
            break
    return {"sequence": number, "scheduled_s": number / RATE, "attempts": attempts,
            "success": any(a["success"] for a in attempts)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zone", choices=["A", "B", "C"])
    parser.add_argument("url", help="HTTPS endpoint of the live test app; normal certificate validation applies")
    parser.add_argument("start", type=float, help="UTC Unix timestamp of the coordinated isolation start")
    parser.add_argument("output", type=Path, help="A new file for per-request evidence")
    parser.add_argument('--web', action='store_true', help='Require a reply from one of the nine web slots')
    args = parser.parse_args()
    target = urlsplit(args.url)
    if target.scheme != "https" or not target.hostname or target.username or target.password:
        parser.error("a credential-free HTTPS URL is required")
    expected = [f'web:{slot}' for slot in range(9)] if args.web else ()
    epoch = time.monotonic() + args.start - time.time()
    if epoch <= time.monotonic():
        parser.error("isolation start must be in the future")
    with args.output.open("x", encoding="utf-8") as output:
        with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
            pending = []
            for number in range(COUNT):
                time.sleep(max(0, epoch + number / RATE - time.monotonic()))
                pending.append(pool.submit(request, target, epoch, number, expected))
            rows = [future.result() for future in pending]
        for row in rows:
            output.write(json.dumps(row, separators=(",", ":")) + "\n")
        successes = sum(row["success"] for row in rows)
        first_failures = sum(not row["attempts"] or not row["attempts"][0]["success"] for row in rows)
        summary = {"zone": args.zone, "isolation_start_utc": args.start, "scheduled": COUNT,
                   "rate_per_second": RATE, "window_seconds": SECONDS, "deadline_seconds": DEADLINE,
                   "successes": successes, "first_failures": first_failures,
                   "required_successes": REQUIRED, "https_threshold_met": successes >= REQUIRED}
        output.write(json.dumps(summary) + "\n")
    print(json.dumps(summary))
    return 0 if successes >= REQUIRED else 1


if __name__ == "__main__":
    raise SystemExit(main())
