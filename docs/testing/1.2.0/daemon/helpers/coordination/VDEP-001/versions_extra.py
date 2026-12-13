#!/usr/bin/env python3
"""More incompatible-version probes on each controller's TLS listener (client container).

versions.py sends version 2 to /v2/deploy and /v3/deploy. This adds other mismatched
`X-NCA-API-Version` values on reads and writes, and the control: the matching header is served.
"""
import http.client
import json
import os
from urllib.parse import urlsplit

from nabedra_container_apps._key import ApiKey

origin = urlsplit(os.environ["NCA_ENDPOINT"]).hostname.rsplit(".", 1)[0]
key = ApiKey.parse(os.environ["NCA_API_KEY"])
failures = 0


def request(host, method, path, headers):
    connection = http.client.HTTPSConnection(host, 7400, context=key.tls_context(), timeout=10)
    body = "{}" if method == "POST" else None
    try:
        connection.request(method, path, body, {"Authorization": f"Bearer {key.bearer()}"} | headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else None
    finally:
        connection.close()


for suffix in (11, 12, 14):
    host = f"{origin}.{suffix}"
    before = request(host, "GET", "/v3/cluster/status", {})
    for method, path in (("GET", "/v3/cluster/status"), ("GET", "/v3/apps"), ("POST", "/v3/deploy"),
                         ("POST", "/v3/machines:invite")):
        for value in ("1", "2", "4", "abc"):
            status, data = request(host, method, path, {"X-NCA-API-Version": value})
            code = (data or {}).get("error", {}).get("code")
            ok = status == 410 and code == "incompatible_api"
            failures += not ok
            print(json.dumps({"target": host, "request": f"{method} {path}", "X-NCA-API-Version": value,
                              "status": status, "error": code, "expected": "410 incompatible_api",
                              "ok": ok}, sort_keys=True))
    status, data = request(host, "GET", "/v3/cluster/status", {"X-NCA-API-Version": "3"})
    ok = status == 200
    failures += not ok
    print(json.dumps({"target": host, "request": "GET /v3/cluster/status", "X-NCA-API-Version": "3",
                      "status": status, "control": "matching header is served", "ok": ok}, sort_keys=True))
    after = request(host, "GET", "/v3/cluster/status", {})
    assert after == before, (before, after)
print(json.dumps({"summary": "TLS version probes", "unexpected": failures}))
raise SystemExit(1 if failures else 0)
