"""Shared probes for the local three-voter coordination fixture."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

from nabedra_container_apps import Cluster
from nabedra_container_apps._key import ApiKey
from nabedra_container_apps.errors import NotFoundError


SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.237")
FIXTURE = os.environ.get("LIVE_PREFIX", "nca-v3batch")
WORK = Path(os.environ.get("LIVE_WORK", f"/tmp/{FIXTURE}"))
REGISTRY = f"{SUBNET}.29:5000"
IMAGE = f"{REGISTRY}/live/busybox:stable"
VOTERS = ("m1", "m2", "m4")
PORT = 7400


def emit(check, **data):
    print(json.dumps({"check": check, **data}, sort_keys=True), flush=True)


def endpoint(machine, subnet=SUBNET):
    return f"https://{subnet}.{10 + int(machine[1:])}:{PORT}"


def key_for(work=WORK):
    return (work / "api_key").read_text().strip()


def local(machine, *args, data=None, check=True):
    return subprocess.run(
        ["docker", "exec", "-i", f"{FIXTURE}-{machine}", *args],
        input=data, capture_output=True, check=check, timeout=60,
    )


class Http:
    """Direct HTTP/1.1 with the fixture CA and normal TLS verification."""

    def __init__(self, machine, key=None, subnet=SUBNET, tls_key=None):
        self.host = urlsplit(endpoint(machine, subnet)).hostname
        self.key = key if key is not None else key_for()
        self.context = ApiKey.parse(tls_key or self.key).tls_context()

    def connection(self):
        return http.client.HTTPSConnection(self.host, PORT, context=self.context, timeout=7)

    def send(self, connection, method, path, body=None, headers=None):
        request_id = f"req_{uuid4().hex}"
        request_headers = {
            "Authorization": f"Bearer {self.key}",
            "X-NCA-API-Version": "3",
            "X-Request-Id": request_id,
            "Accept": "application/json",
            **(headers or {}),
        }
        payload = None
        if body is not None:
            request_headers["Content-Type"] = "application/json"
            payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        connection.request(method, f"/v3/{path}", body=payload, headers=request_headers)
        return request_id

    def call(self, method, path, body=None, headers=None):
        connection = self.connection()
        try:
            request_id = self.send(connection, method, path, body, headers)
            response = connection.getresponse()
            content_type = response.getheader("Content-Type", "")
            data = response.read() if "json" in content_type and "ndjson" not in content_type else b""
            return response.status, json.loads(data) if data else None, response.getheader("X-Request-Id", request_id)
        finally:
            connection.close()

    def ok(self, method, path, body=None, headers=None):
        status, result, request_id = self.call(method, path, body, headers)
        assert 200 <= status < 300, (method, path, status, code(result), request_id)
        return result


def code(result):
    if isinstance(result, dict):
        return result.get("error", {}).get("code")
    return None


def start_fixture():
    assert FIXTURE == "nca-v3batch" and SUBNET == "172.31.237"
    first = Http("m2").ok("GET", "cluster/status")
    for machine in VOTERS:
        status = Http(machine).ok("GET", "cluster/status")
        assert status["id"] == first["id"]
        assert status["quorum_available"] and len(status["voter_ids"]) == 3 and status["machine_count"] == 4
    sha = (WORK / "candidate.sha256").read_text().split()[0]
    emit("fixture", sha256=sha, cluster=first["id"], voters=first["voter_ids"], revision=first["revision"])


def follower():
    leader = int(Http("m2").ok("GET", "cluster/status")["leader_id"])
    return next(machine for machine in VOTERS if int(machine[1:]) != leader)


def spec(kind, object_):
    return {"kind": kind, "spec": object_.to_dict()}


def snapshot(cluster, names=()):
    transport = cluster._transport
    status = transport.request("GET", "/v3/cluster/status")
    status.pop("leader_id")

    def optional(path):
        try:
            return transport.request("GET", f"/v3/{path}")
        except NotFoundError:
            return None

    return {
        "status": status,
        "objects": {resource: transport.paginate(f"/v3/{resource}") for resource in
                    ("apps", "jobs", "runs", "tokens", "secrets", "volumes", "registries", "webhooks")},
        "events": [event["id"] for event in transport.paginate("/v3/events")],
        "allocations": transport.request("GET", "/v3/cluster/resources")["allocated"],
        "apps": {name: {suffix: optional(f"apps/{name}/{suffix}") for suffix in
                         ("status", "history", "pods", "sources")} for name in names},
        "prices": optional("prices"),
    }


def equal(before, after, case):
    differences = [name for name in before if before[name] != after[name]]
    assert not differences, (case, "state changed", differences)


def sdk(machine="m2", key=None):
    return Cluster(endpoint(machine), api_key=key if key is not None else key_for(), timeout="7s")


class MutableTag:
    """Use the fixture registry and count successful tag reads in its access log."""

    def __init__(self, name):
        self.name = name
        self.image = f"{REGISTRY}/live/busybox:{name}"
        self.path = f"/v2/live/busybox/manifests/{name}"
        stable = "/v2/live/busybox/manifests/stable"
        accept = {"Accept": "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"}
        self.manifest, headers = self._registry("GET", stable, 200, headers=accept)
        self.content_type = headers["Content-Type"]

    def _registry(self, method, path, wanted, body=None, headers=None):
        conn = http.client.HTTPConnection(REGISTRY, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            reply = conn.getresponse()
            payload = reply.read()
            assert reply.status == wanted, ("registry", method, reply.status)
            return payload, dict(reply.getheaders())
        finally:
            conn.close()

    def set(self, variant):
        # Legal whitespace changes the manifest digest while keeping runnable layers.
        payload = self.manifest + b"\n" * variant
        _, headers = self._registry(
            "PUT", self.path, 201, body=payload, headers={"Content-Type": self.content_type},
        )
        digest = headers["Docker-Content-Digest"]
        assert digest == "sha256:" + hashlib.sha256(payload).hexdigest()
        return digest

    def reads(self):
        logs = subprocess.run(
            ["docker", "logs", f"{FIXTURE}-registry"], capture_output=True, check=True, timeout=15,
        )
        path = self.path.encode()
        return sum(
            any(b'"' + method + b" " + path + b' HTTP/1.1" 200 ' in line for method in (b"GET", b"HEAD"))
            for line in (logs.stdout + logs.stderr).splitlines()
        )
