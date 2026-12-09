"""Benchmark P4 (plans/1.0.0.md, "Unattended run", Benchmarks): admin API latency on the live
cluster. 200 sequential `GET /v2/cluster/status` and 200 sequential `PUT /v2/apps/bench` of the
same small app over one keep-alive HTTPS connection, with the API key as the bearer and TLS that
trusts only the CA inside the key (admin API v2). Prints `bench:` lines; exit 1 when a p99 is
1 s or more, or when a request failed.

  NCA_API_KEY=nca_v1... python3 bench.py HOST:PORT
"""

import base64
import http.client
import json
import math
import os
import ssl
import sys
import time
import uuid

N = 200
# The same body each time: after the first deploy an identical declaration is a no-op (v2.md
# section 8), so the 200 writes roll nothing out. Scale 0: no pod runs.
BODY = json.dumps(
    {"id": "bench", "pod_spec": {"image": "busybox:stable", "cpu": 0.01, "memory": 6291456}, "scale": 0}
).encode()


def pct(samples, p):
    s = sorted(samples)
    return s[max(0, math.ceil(p * len(s)) - 1)]


def key_ca(key):
    """The CA certificate inside an `nca_v1.<metadata>.<secret>` key (PEM or base64 DER)."""
    meta = key.strip().split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca
    return base64.b64decode(ca + "=" * (-len(ca) % 4))


def run(conn, method, path, body, key):
    times, errors = [], 0
    for _ in range(N):
        headers = {"Authorization": "Bearer " + key, "X-NCA-API-Version": "2"}
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = uuid.uuid4().hex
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
    key = os.environ["NCA_API_KEY"]
    ctx = ssl.create_default_context(cadata=key_ca(key))
    # The CA is verified; the machine certificate's names are not part of this measurement.
    ctx.check_hostname = False
    conn = http.client.HTTPSConnection(host, int(port), context=ctx, timeout=10)
    worst = 0.0
    failed = 0
    for name, method, path, body in (
        ("get_cluster_status", "GET", "/v2/cluster/status", None),
        ("put_app", "PUT", "/v2/apps/bench", BODY),
    ):
        times, errors = run(conn, method, path, body, key)
        p50, p99 = pct(times, 0.50) * 1000, pct(times, 0.99) * 1000
        worst = max(worst, p99)
        failed += errors
        print(f"bench: P4 {name} n={N} p50_ms={p50:.1f} p99_ms={p99:.1f} errors={errors}")
    verdict = "PASS" if worst < 1000 and failed == 0 else "FAIL"
    print(f"bench: P4 criterion p99<1000ms worst_p99_ms={worst:.1f} errors={failed} {verdict}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
