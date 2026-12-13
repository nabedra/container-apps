#!/usr/bin/env python3
"""Probe the peer listener (7400/tcp, /peer/v1) and /v3/join with incompatible versions.

  peer_probe.py peer   CERT KEY TARGET[,TARGET...]       peer-listener probes with a machine certificate
  peer_probe.py join   TARGET TOKENFILE CASE             one /v3/join case with a real invite's bearer

Output is one JSON line per probe: request, status, error code, message. A machine certificate and
join bearers stay in files outside the repository; nothing secret is printed.
"""
import base64
import http.client
import json
import ssl
import sys
import uuid


def tls(cert=None, key=None):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE   # test client: the fixture CA is not installed on the host
    if cert:
        ctx.load_cert_chain(cert, key)
    return ctx


def call(target, ctx, method, path, headers, body=None):
    host, port = target.rsplit(":", 1)
    connection = http.client.HTTPSConnection(host, int(port), context=ctx, timeout=20)
    try:
        payload = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        connection.request(method, path, payload, headers)
        response = connection.getresponse()
        raw = response.read()
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = {"raw": raw[:200].decode(errors="replace")}
        return response.status, data
    finally:
        connection.close()


def error_of(data):
    err = (data or {}).get("error") if isinstance(data, dict) else None
    return (err or {}).get("code"), (err or {}).get("message")


def show(target, label, method, path, headers, status, data):
    code, message = error_of(data)
    shown = {k: v for k, v in headers.items() if k.lower() != "authorization"}
    print(json.dumps({"target": target, "case": label, "request": f"{method} {path}", "headers": shown,
                      "status": status, "error": code, "message": message, "ok_body": (None if code else data)},
                     sort_keys=True), flush=True)


def peer(cert, key, targets):
    ctx = tls(cert, key)
    cases = [
        ("no daemon version header", "GET", "/peer/v1/ping", {}, None),
        ("daemon version 1.1.0", "GET", "/peer/v1/ping", {"X-NCA-Daemon-Version": "1.1.0"}, None),
        ("daemon version 1.3.0", "GET", "/peer/v1/ping", {"X-NCA-Daemon-Version": "1.3.0"}, None),
        ("daemon version 2.0.0", "GET", "/peer/v1/ping", {"X-NCA-Daemon-Version": "2.0.0"}, None),
        ("control: daemon version 1.2.0", "GET", "/peer/v1/ping", {"X-NCA-Daemon-Version": "1.2.0"}, None),
        ("propose, daemon version 1.1.0", "POST", "/peer/v1/propose", {"X-NCA-Daemon-Version": "1.1.0"}, b"{}"),
        ("control: propose, daemon version 1.2.0, empty body", "POST", "/peer/v1/propose",
         {"X-NCA-Daemon-Version": "1.2.0"}, b"{}"),
        ("raft, daemon version 1.1.0", "POST", "/peer/v1/raft", {"X-NCA-Daemon-Version": "1.1.0"}, b"{}"),
        ("control: raft, daemon version 1.2.0, empty body", "POST", "/peer/v1/raft",
         {"X-NCA-Daemon-Version": "1.2.0"}, b"{}"),
        ("relayed admin v2 path", "POST", "/peer/v1/admin/v2/deploy",
         {"X-NCA-Daemon-Version": "1.2.0", "X-NCA-API-Version": "2"}, b"{}"),
        ("relayed admin v3 path, API version 2", "POST", "/peer/v1/admin/v3/deploy",
         {"X-NCA-Daemon-Version": "1.2.0", "X-NCA-API-Version": "2"}, b"{}"),
    ]
    failed = 0
    for target in targets:
        for label, method, path, headers, body in cases:
            headers = dict(headers)
            if body is not None:
                headers["Content-Type"] = "application/json"
            status, data = call(target, ctx, method, path, headers, body)
            show(target, label, method, path, headers, status, data)
            refused = status == 410 and error_of(data)[0] == "incompatible_api"
            # Every case is refused with 410 incompatible_api except the controls, which must reach
            # the handler (any other answer).
            if refused == label.startswith("control"):
                failed += 1
                print(json.dumps({"UNEXPECTED": label, "target": target, "status": status}), flush=True)
    print(json.dumps({"summary": "peer listener probes", "targets": targets, "unexpected": failed}), flush=True)
    if failed:
        sys.exit(1)


def bearer_of(token):
    token = token.strip()
    if token.startswith("ncaj_"):
        return json.loads(base64.urlsafe_b64decode(token[5:] + "=" * (-len(token[5:]) % 4)))["bearer"]
    return token


def join_body(daemon_version, expected_role):
    body = {
        "install_id": str(uuid.uuid4()),
        "info": {
            "hostname": "probe", "addresses": [], "advertise": "172.31.201.99:7400",
            "architecture": "amd64", "operating_system": "linux", "daemon_version": daemon_version,
            "capacity": {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 1 << 30, "gpu": 0},
            "allocatable": {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 1 << 30, "gpu": 0},
            "labels": {}, "cell": None, "ingress": False,
        },
        "csr_pem": "",
    }
    if expected_role:
        body["expected_role"] = expected_role
    return body


def join(target, tokenfile, case):
    """case: daemon-header=VERSION | none, body-version=VERSION, role=worker|controller (any combination, comma-separated)."""
    opts = dict(item.split("=", 1) for item in case.split(",") if item)
    headers = {"Authorization": f"Bearer {bearer_of(open(tokenfile).read())}", "Content-Type": "application/json"}
    header = opts.get("daemon-header", "1.2.0")
    if header != "none":
        headers["X-NCA-Daemon-Version"] = header
    if "api-version" in opts:
        headers["X-NCA-API-Version"] = opts["api-version"]
    body = join_body(opts.get("body-version", "1.2.0"), opts.get("role"))
    status, data = call(target, tls(), "POST", "/v3/join", headers, body)
    show(target, case or "(defaults)", "POST", "/v3/join", headers, status, data)


if __name__ == "__main__":
    if sys.argv[1] == "peer":
        peer(sys.argv[2], sys.argv[3], sys.argv[4].split(","))
    else:
        join(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else "")
