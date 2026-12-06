"""Benchmark P4 (plans/1.0.0.md, "Unattended run", Benchmarks): admin API latency on the live
cluster. 200 sequential `GET /v1/status` and 200 sequential small `PUT /v1/blueprint` over one
keep-alive HTTPS connection with the bearer token. Prints `bench:` lines; exit 1 when a p99 is
1 s or more, or when a request failed.

  NCA_TOKEN=... python3 bench.py HOST:PORT CA_FILE
"""

import http.client
import json
import math
import os
import ssl
import sys
import time
import uuid

N = 200
# Small, and the same body each time after the first: an identical apply adds no revision
# (B05), so the 200 writes do not roll anything out on the cluster.
BODY = json.dumps(
    {"apps": [{"name": "bench", "pods": [{"name": "idle", "image": "busybox:stable", "replicas": 0}]}]}
).encode()


def pct(samples, p):
    s = sorted(samples)
    return s[max(0, math.ceil(p * len(s)) - 1)]


def run(conn, method, path, body, token):
    times, errors = [], 0
    for _ in range(N):
        headers = {"Authorization": "Bearer " + token}
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = str(uuid.uuid4())
        t0 = time.perf_counter()
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            resp.read()
            ok = 200 <= resp.status < 300
        except (OSError, http.client.HTTPException):
            ok = False
            conn.close()
        times.append(time.perf_counter() - t0)
        errors += 0 if ok else 1
    return times, errors


def main():
    host, port = sys.argv[1].rsplit(":", 1)
    ctx = ssl.create_default_context(cafile=sys.argv[2])
    # The CA is verified; the machine certificate's names are not part of this measurement.
    ctx.check_hostname = False
    conn = http.client.HTTPSConnection(host, int(port), context=ctx, timeout=10)
    token = os.environ["NCA_TOKEN"]
    worst = 0.0
    failed = 0
    for name, method, path, body in (
        ("get_status", "GET", "/v1/status", None),
        ("put_blueprint", "PUT", "/v1/blueprint", BODY),
    ):
        times, errors = run(conn, method, path, body, token)
        p50, p99 = pct(times, 0.50) * 1000, pct(times, 0.99) * 1000
        worst = max(worst, p99)
        failed += errors
        print(f"bench: P4 {name} n={N} p50_ms={p50:.1f} p99_ms={p99:.1f} errors={errors}")
    verdict = "PASS" if worst < 1000 and failed == 0 else "FAIL"
    print(f"bench: P4 criterion p99<1000ms worst_p99_ms={worst:.1f} errors={failed} {verdict}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
