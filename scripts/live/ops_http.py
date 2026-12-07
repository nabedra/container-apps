"""Ordinary HTTPS requests for the isolated daemon operations fleet."""

import http.client
import json
import os
import ssl
import sys
from contextlib import closing


ca_file, *machines = sys.argv[1:]
context = ssl.create_default_context(cafile=ca_file)
# The fleet certificates are verified against their own CA. Endpoint-name verification
# is evaluated separately by the CLI contract (SEC-010).
context.check_hostname = False
admin, read, join = (os.environ[f"NCA_BOUNDARY_{scope}"] for scope in ("ADMIN", "READ", "JOIN"))
read_routes = (
    "/v1/status", "/v1/apps", "/v1/blueprint", "/v1/blueprint/history", "/v1/machines",
    "/v1/events", "/v1/resources", "/v1/metrics", "/v1/secrets", "/v1/tokens",
)
failures = 0


def request(connection, path, method="GET", token=None, body=None, headers=None):
    headers = {"Accept": "application/json", **(headers or {})}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    payload = response.read()
    content = json.loads(payload) if "json" in response.getheader("Content-Type", "") else None
    return response.status, content, len(payload)


def expect(record, name, response, status, code=None):
    global failures
    received, content, _ = response
    observed_code = content.get("error", {}).get("code") if isinstance(content, dict) else None
    passed = received == status and (code is None or observed_code == code)
    print(f"{record} {name} status={received} code={observed_code} matched={str(passed).lower()}")
    failures += not passed


for machine in machines:
    for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
        fixed = ssl.create_default_context(cafile=ca_file)
        fixed.check_hostname = False
        fixed.minimum_version = fixed.maximum_version = version
        with closing(http.client.HTTPSConnection(machine, 7400, context=fixed, timeout=5)) as connection:
            expect("SEC-007", f"{machine} protocol={version.name}", request(connection, "/v1/status", token=admin), 200)

    with closing(http.client.HTTPSConnection(machine, 7400, context=context, timeout=5)) as connection:
        for route in read_routes:
            expect("SEC-028", f"{machine} missing {route}", request(connection, route), 401, "unauthenticated")
            expect("SEC-028", f"{machine} malformed {route}", request(connection, route, token="x"), 401, "unauthenticated")
            expect("SEC-031", f"{machine} {route}", request(connection, route, token=join), 403, "forbidden")
            expect("SEC-033", f"{machine} {route}", request(connection, route, token=read), 200)
        cases = (
            ("PUT", "/v1/blueprint", {"apps": []}),
            ("PUT", "/v1/secrets/ops-boundary", {"value": "ephemeral-review-fixture"}),
            ("POST", "/v1/apps/web/pods/nginx:scale", {"replicas": 2}),
            ("POST", "/v1/blueprint/rollback", {"revision": 1}),
        )
        for method, route, body in cases:
            expect("SEC-033", f"{machine} {method} {route}", request(connection, route, method, read, body), 403, "forbidden")
        expect(
            "SEC-033", f"{machine} blueprint plan",
            request(connection, "/v1/blueprint/plan", "POST", read, {"apps": []}), 200,
        )
        for route in ("/v1/local/webhooks", "/v1/events?scope=daemon"):
            expect("SEC-035", f"{machine} {route}", request(connection, route, token=admin), 403, "forbidden")
        for scope, token in (("read", read), ("join", join)):
            expect("SEC-041", f"{machine} backup {scope}", request(connection, "/v1/backup", token=token), 403, "forbidden")

with closing(http.client.HTTPSConnection(machines[0], 7400, context=context, timeout=5)) as connection:
    role = {"name": "ops-viewer", "permissions": ["apps.read", "pods.read"]}
    expect("SEC-034", "create viewer", request(connection, "/v1/roles", "POST", admin, role), 200)
    status, content, size = request(connection, "/v1/tokens", "POST", admin, {"role": role["name"]})
    viewer = content.get("token") if isinstance(content, dict) else None
    print(f"SEC-034 create viewer token status={status} token_issued={bool(viewer)}")
    if viewer:
        expect(
            "SEC-034", "viewer pod status",
            request(connection, "/v1/apps/web/pods/nginx", token=viewer), 200,
        )
        expect("SEC-034", "viewer secrets", request(connection, "/v1/secrets", token=viewer), 403, "forbidden")
    else:
        failures += 1
    invalid = {"name": "ops-invalid", "permissions": ["bogus.read"]}
    expect(
        "SEC-034", "unknown permission",
        request(connection, "/v1/roles", "POST", admin, invalid), 400, "invalid",
    )
    for scope in ("admin", "read", "join"):
        headers = {"Idempotency-Key": f"ops-review-{scope}"}
        body = {"scope": scope, "expires_in": "10m"}
        first_status, first, _ = request(connection, "/v1/tokens", "POST", admin, body, headers)
        replay_status, replay, _ = request(connection, "/v1/tokens", "POST", admin, body, headers)
        matched = (
            first_status == replay_status == 200 and first.get("token")
            and first.get("id") and replay.get("id") == first["id"] and not replay.get("token")
        )
        print(f"SEC-032 scope={scope} id_preserved_and_bearer_omitted={bool(matched)}")
        failures += not matched

raise SystemExit(1 if failures else 0)
