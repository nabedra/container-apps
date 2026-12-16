#!/usr/bin/env python3
"""SEC-043 sender. Runs inside a client container with a fixed address; standard library only.

Reads one JSON plan from stdin: {"host", "port", "requests": [{"at", "method", "path", "headers", "body", "label"}]}.
Request i is sent `at` seconds after the first one (absolute schedule, so a slow answer does not
shift the later ones), each on its own TCP+TLS connection (no verification: the check is about the
daemon's counting, not about TLS). Writes one JSON object to stdout: {"started", "results": [...]}
where each result has `i`, `label`, `method`, `path`, `sent` (wall clock seconds, just before the
connect), `status`, `code` (the error code of the body, if JSON) and `error` (a connection error).
Header values are never echoed: only their names are in the result.
"""

import http.client
import json
import ssl
import sys
import time


def main():
    plan = json.load(sys.stdin)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    results = []
    t0 = time.monotonic()
    w0 = time.time()
    for i, r in enumerate(plan["requests"]):
        delay = t0 + r["at"] - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        rec = {"i": i, "label": r.get("label"), "method": r["method"], "path": r["path"],
               "header_names": sorted(r.get("headers", {})), "sent": time.time()}
        try:
            conn = http.client.HTTPSConnection(plan["host"], plan["port"], context=ctx, timeout=15)
            headers = dict(r.get("headers", {}))
            headers["Connection"] = "close"
            body = r.get("body")
            conn.request(r["method"], r["path"], body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            rec["status"] = resp.status
            try:
                rec["code"] = json.loads(data)["error"]["code"]
            except Exception:
                rec["code"] = None
            conn.close()
        except Exception as e:  # noqa: BLE001
            rec["error"] = type(e).__name__
        rec["done"] = time.time()
        results.append(rec)
    json.dump({"started": w0, "ended": time.time(), "results": results}, sys.stdout)


main()
