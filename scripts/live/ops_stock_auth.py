"""Inventory local listeners and exercise normal authorization on the hosted fleet."""

import http.client
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import uuid
from contextlib import closing
from pathlib import Path


def read_sockets(text):
    sockets = set()
    for row in text.splitlines():
        proto, _, _, _, local, *_ = row.split()
        host, port = local.rsplit(":", 1)
        sockets.add((proto, host.strip("[]").split("%", 1)[0], int(port)))
    return sockets


def check_listeners(sockets, gateway, ingress, tls_route):
    gateway_ports, external, loopback = set(), set(), set()
    for proto, host, port in sockets:
        if host == gateway:
            gateway_ports.add((proto, port))
        elif host != "*" and ipaddress.ip_address(host).is_loopback:
            loopback.add((proto, host, port))
        else:
            external.add((proto, port))
    allowed_external = {("tcp", 7400), ("udp", 7400), ("udp", 51820)}
    if ingress:
        allowed_external.add(("tcp", 80))
    if tls_route:
        allowed_external |= {("tcp", 443), ("udp", 443)}
    allowed_gateway = {("tcp", 53), ("udp", 53)}
    allowed_loopback = {("tcp", "127.0.0.1", 2019)} if ingress else set()
    return external == allowed_external and gateway_ports == allowed_gateway and loopback == allowed_loopback, {
        "external_new": sorted(external), "gateway_new": sorted(gateway_ports), "loopback_new": sorted(loopback),
        "external_extra": sorted(external - allowed_external), "external_missing": sorted(allowed_external - external),
    }


def listeners(name, stage, gateway, ingress, tls_route, baseline, current):
    base = read_sockets(Path(baseline).read_text())
    observed = read_sockets(Path(current).read_text())
    good, details = check_listeners(observed - base, gateway, ingress == "1", tls_route == "1")
    print(f"SEC-001 machine={name} stage={stage} exact={good} {json.dumps(details)}", flush=True)
    return good


def wildcard_control():
    # This process runs with an independent, empty network namespace.
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as resolver:
        resolver.bind(("0.0.0.0", 53))
        actual = read_sockets(subprocess.check_output(["ss", "-H", "-ltnup"], text=True))
        gateway = "100.64.0.1"
        baseline = {("udp", gateway, 53), ("tcp", gateway, 53), ("tcp", "0.0.0.0", 7400),
                    ("udp", "0.0.0.0", 7400), ("udp", "0.0.0.0", 51820)}
        assert check_listeners(baseline, gateway, False, False)[0]
        accepted, details = check_listeners(baseline | actual, gateway, False, False)
        assert not accepted and ("udp", 53) in details["external_extra"]
    print("SEC-001 control=actual_wildcard_dns_socket_detected")


def request(host, context, method, path, token=None, body=None):
    headers = {"Accept": "application/json", "Connection": "close"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        with closing(http.client.HTTPSConnection(host, 7400, timeout=5, context=context)) as client:
            client.request(method, path, json.dumps(body) if body is not None else None, headers)
            reply = client.getresponse()
            wire = reply.read()
            decoded = json.loads(wire) if wire and "json" in reply.getheader("Content-Type", "") else None
            return reply.status, decoded
    except (OSError, http.client.HTTPException) as error:
        print(f"HTTPS transport_status={type(error).__name__} method={method} route={path}", flush=True)
        return 0, None


def secure_protocols(ca, hosts, stage):
    good = True
    for index, host in enumerate(hosts, 1):
        for tls in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            context = ssl.create_default_context(cafile=ca)
            context.minimum_version = context.maximum_version = tls
            with socket.create_connection((host, 7400), timeout=5) as conn:
                with context.wrap_socket(conn, server_hostname=host) as verified:
                    cipher = verified.cipher()[0]
                    valid = cipher.startswith(("ECDHE-", "TLS_")) and any(x in cipher for x in ("GCM", "CHACHA20"))
                    good &= valid
                    print(f"SEC-007 machine=m{index} stage={stage} tls={verified.version()} cipher={cipher} aead={valid}",
                          flush=True)
        wire = b""
        closed = True
        try:
            with socket.create_connection((host, 7400), timeout=3) as plain:
                plain.sendall(b"GET /v1/status HTTP/1.1\r\nHost: local\r\nConnection: close\r\n\r\n")
                while len(wire) <= 7 and (chunk := plain.recv(8)):
                    wire += chunk
        except ConnectionResetError:
            pass
        except TimeoutError:
            closed = False
        valid = closed and (not wire or (len(wire) == 7 and wire[0] == 21))
        good &= valid
        print(f"SEC-007 machine=m{index} stage={stage} plaintext_return_bytes={len(wire)} closed={valid}", flush=True)
    return good


def status_matches(record, check_name, answer, expected, code):
    status, payload = answer
    observed = payload.get("error", {}).get("code") if isinstance(payload, dict) else None
    good = status == expected and (code is None or observed == code and set(payload) == {"error"})
    print(f"{record} check={check_name} status={status} error_code={observed} matched={good}", flush=True)
    return good


def cli_role(ca, hosts, bearer):
    cli = os.environ["NCA_BIN"]
    good = True
    for index, host in enumerate(hosts, 1):
        name = f"review-viewer-m{index}"
        subprocess.run([cli, "--json", "context", "add", name, "--endpoint", f"{host}:7400",
                        "--ca", ca, "--token-stdin"], input=bearer, text=True, capture_output=True,
                       check=True, timeout=10)
        base = [cli, "--json", "--context", name, "pod"]
        logged = subprocess.run([*base, "logs", "web/nginx/0"], text=True, capture_output=True, timeout=10)
        executed = subprocess.run([*base, "exec", "web/nginx/0", "--", "true"], text=True,
                                  capture_output=True, timeout=10)
        passed = logged.returncode == 0 and executed.returncode != 0 and "forbidden" in executed.stderr.lower()
        good &= passed
        print(f"SEC-034 machine=m{index} viewer_logs_exit={logged.returncode} "
              f"viewer_exec_exit={executed.returncode} checked={passed}", flush=True)
    return good


def verify_live(ca, join_host, hosts):
    import nabedra_container_apps as nca

    ctx = ssl.create_default_context(cafile=ca)
    admin, read, join = (os.environ[f"NCA_STOCK_{kind}"] for kind in ("ADMIN", "READ", "JOIN"))
    join_id = os.environ["NCA_STOCK_JOIN_ID"]
    get_routes = ("/v1/status", "/v1/apps", "/v1/blueprint", "/v1/machines", "/v1/events",
                  "/v1/resources", "/v1/metrics", "/v1/secrets", "/v1/tokens")
    good = True
    status, roster = request(hosts[0], ctx, "GET", "/v1/machines", admin)
    assert status == 200 and len(roster["items"]) == 3
    base_info = roster["items"][0]["info"]

    for index, host in enumerate(hosts, 1):
        for method, route, body in [("GET", route, None) for route in get_routes] + [
            ("POST", "/v1/blueprint/plan", {"apps": []}),
        ]:
            good &= status_matches("SEC-031", f"m{index}:{method}:{route}",
                                   request(host, ctx, method, route, join, body), 403, "forbidden")
            for token in (None, "x"):
                good &= status_matches("SEC-028", f"m{index}:{method}:{route}",
                                       request(host, ctx, method, route, token, body), 401, "unauthenticated")
        for token in (admin, read):
            proper_body = {"install_id": str(uuid.uuid4()), "info": {**base_info,
                           "hostname": "m4", "advertise": f"{join_host}:7400"}}
            good &= status_matches("SEC-031", f"m{index}:inverse_join",
                                   request(host, ctx, "POST", "/v1/join", token, proper_body), 403, "forbidden")
        for method, path, body in (("GET", "/peer/v1/view", None), ("POST", "/peer/v1/status", {})):
            good &= status_matches("SEC-031/036", f"m{index}:no_certificate:{path}",
                                   request(host, ctx, method, path, join, body), 401, "unauthenticated")
        for method, path in (("GET", "/v1/local/webhooks"), ("POST", "/v1/local/webhooks"),
                             ("POST", "/v1/local/init"), ("POST", "/v1/local/join"),
                             ("GET", "/v1/events?scope=daemon")):
            good &= status_matches("SEC-035", f"m{index}:{method}:{path}",
                                   request(host, ctx, method, path, admin, {} if method == "POST" else None),
                                   403, "forbidden")
        # A normal SDK request with the same credential must not obtain admin data.
        try:
            sdk = nca.Cluster.connect(f"{host}:7400", nca.Credentials.from_token(join, ca=ca), timeout=5)
        except nca.ForbiddenError as error:
            good &= error.status == 403
            print(f"SEC-031 machine=m{index} sdk_status={error.status} code=forbidden", flush=True)
        else:
            sdk.disconnect()
            good = False

    status, row = request(hosts[0], ctx, "GET", f"/v1/tokens/{join_id}", admin)
    assert status == 200 and row["uses_left"] == 1
    status, roster = request(hosts[0], ctx, "GET", "/v1/machines", admin)
    assert status == 200 and len(roster["items"]) == 3
    print("SEC-031 single_use_retained=true inverse_join_unchanged=true", flush=True)

    status, _ = request(hosts[0], ctx, "POST", "/v1/roles", admin,
                        {"name": "review-viewer", "permissions": ["apps.read", "pods.read"]})
    assert status == 200
    status, minted = request(hosts[0], ctx, "POST", "/v1/tokens", admin, {"role": "review-viewer"})
    assert status == 200 and minted["token"]
    good &= status_matches("SEC-034", "declared_viewer_pod_read",
                           request(hosts[0], ctx, "GET", "/v1/apps/web/pods/nginx", minted["token"]), 200, None)
    good &= status_matches("SEC-034", "viewer_secrets_denied",
                           request(hosts[0], ctx, "GET", "/v1/secrets", minted["token"]), 403, "forbidden")
    good &= cli_role(ca, hosts, minted["token"])
    role_status, _ = request(hosts[0], ctx, "POST", "/v1/roles", admin,
                             {"name": "review-deployer", "permissions": ["apps.read", "pods.write"]})
    assert role_status == 200
    token_status, deployer = request(hosts[0], ctx, "POST", "/v1/tokens", admin, {"role": "review-deployer"})
    assert token_status == 200 and deployer["token"]
    for index, host in enumerate(hosts, 1):
        good &= status_matches("SEC-034", f"m{index}:deployer_scale",
                               request(host, ctx, "POST", "/v1/apps/web/pods/nginx:scale", deployer["token"],
                                       {"replicas": 2}), 200, None)
        good &= status_matches("SEC-034", f"m{index}:deployer_secrets",
                               request(host, ctx, "GET", "/v1/secrets", deployer["token"]), 403, "forbidden")
    good &= status_matches("SEC-034", "unknown_permission",
                           request(hosts[0], ctx, "POST", "/v1/roles", admin,
                                   {"name": "review-invalid", "permissions": ["bogus.read"]}), 400, "invalid")
    return good


def main():
    mode, *args = sys.argv[1:]
    if mode == "listeners":
        return not listeners(*args)
    if mode == "wildcard-control":
        wildcard_control()
        return 0
    if mode == "tls":
        ca, stage, *hosts = args
        return not secure_protocols(ca, hosts, stage)
    assert mode == "auth"
    ca, join_host, *hosts = args
    return not verify_live(ca, join_host, hosts)


if __name__ == "__main__":
    sys.exit(main())
