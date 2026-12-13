"""Fixture utilities for the installed SDK deployment and activation checks."""

import base64
import http.client
import json
import os
import ssl
import subprocess
import time
from datetime import datetime, timezone
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import urlsplit

import nabedra_container_apps
from nabedra_container_apps import Cluster


PREFIX = os.environ.get("LIVE_PREFIX", "nca-v3sdk")
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.235")
WORK = Path(os.environ.get("LIVE_WORK", f"/tmp/{PREFIX}"))
IMAGE = f"{SUBNET}.29:5000/live/busybox@sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f"


def key():
    return (WORK / "api_key").read_text().strip()


def endpoint(node):
    return f"https://{SUBNET}.{10 + int(node[1:])}:7400"


def sdk(node="m2", token=None, timeout="5s"):
    return Cluster(endpoint(node), api_key=token or key(), timeout=timeout)


def emit(check, **fields):
    print(json.dumps({"check": check, "observed_at": datetime.now(timezone.utc), **fields},
                     sort_keys=True, default=str), flush=True)


def installed():
    dist = distribution("nabedra-container-apps")
    assert Path(nabedra_container_apps.__file__).is_relative_to(dist.locate_file("").resolve())
    assert "site-packages" in nabedra_container_apps.__file__
    emit("fixture", prefix=PREFIX, subnet=SUBNET, sdk=dist.version,
         package=nabedra_container_apps.__file__, image=IMAGE,
         candidate=(WORK / "candidate.sha256").read_text().split()[0])


def machine(node, *args, timeout=30):
    return subprocess.run(
        ["docker", "exec", f"{PREFIX}-{node}", *args], check=True,
        capture_output=True, text=True, timeout=timeout,
    ).stdout.strip()


def tls_context(token):
    metadata = token.split(".")[1]
    decoded = json.loads(base64.urlsafe_b64decode(metadata + "=" * (-len(metadata) % 4)))
    certificate = decoded["ca_certificate"]
    if "-----BEGIN" not in certificate:
        certificate = base64.b64decode(certificate)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=certificate)
    return context


def raw(method, path, body=None, *, node="m2", token=None, headers=None, timeout=10):
    token = token or key()
    url = urlsplit(endpoint(node))
    conn = http.client.HTTPSConnection(url.hostname, url.port, context=tls_context(token),
                                      timeout=timeout)
    request_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                       **(headers or {})}
    try:
        conn.request(method, f"/v3/{path}", None if body is None else json.dumps(body),
                     request_headers)
        response = conn.getresponse()
        data = response.read()
        return response.status, response.getheader("X-Request-Id"), json.loads(data) if data else None
    finally:
        conn.close()


def ok(method, path, body=None, **options):
    status, request, data = raw(method, path, body, **options)
    assert 200 <= status < 300, (status, request, data)
    return data


def poll(read, seconds=30, interval=.25):
    start = time.monotonic()
    last = None
    while time.monotonic() - start < seconds:
        last = read()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"condition did not hold in {seconds:g}s: {last!r}")
